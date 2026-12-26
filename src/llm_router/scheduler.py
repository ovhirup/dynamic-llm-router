"""Unit scheduler: score each parallel worker by capability x quota headroom x week-curve pace.

score = capability * headroom * pace
- capability: policy scheduler.capabilities[worker][unit_kind] in [0, 1]. A worker with no entry
  falls back to the sourced claim in capabilities.json for that kind, else 1.0; a listed worker is
  capable only of the kinds it lists.
- headroom: smallest (threshold - used) / threshold over the required windows, clamped to [0, 1].
  Evidence that is not quota_available (unknown, stale, exhausted, ...) means 0. Unmetered workers get 1.
- pace: on the weekly window with a reset_at, remaining budget / budget a linear week curve leaves for
  the rest of the week, clamped to [0, 2]. Behind the curve (unused quota will expire) scores above 1;
  ahead of it scores below 1. No weekly reset known means 1.

grok-bot is never in the parallel pool: it is chosen for a unit only when no pool worker is both
capable and has headroom left.
An explicit allocation.reset_rule prioritizes fresh required 5-hour, weekly or monthly
allowances inside its reset cutoff, before comparing ordinary scores.
"""
from datetime import timedelta

from . import adaptive, capabilities, config, quota_service, scorecards, selection

FALLBACK = 'grok-bot'
WEEK = timedelta(days=7)
WEEKLY = 'weekly'


def capability(policy, worker, unit_kind):
    sched = (policy.get('scheduler') or {})
    table = (sched.get('capabilities') or {})
    if worker not in table:
        empirical = scorecards.class_score(policy, worker, unit_kind)
        if empirical is not None:
            base = empirical
        else:
            sourced = capabilities.score_for(worker, unit_kind)
            base = 1.0 if sourced is None else sourced
    else:
        value = (table[worker] or {}).get(unit_kind, 0)
        base = min(max(float(value), 0.0), 1.0) if type(value) in (int, float) else 0.0
    adapt = sched.get('adaptive') or {}
    if not adapt.get('enabled') or base <= 0:
        return base
    stats_table = (adapt.get('stats') or {}).get(unit_kind) or (adapt.get('stats') or {})
    entry = stats_table.get(worker) if isinstance(stats_table, dict) else None
    if not isinstance(entry, dict) or 'runs' not in entry:
        entry = {}
    total = sum(int(v.get('runs', 0)) for v in stats_table.values()
                if isinstance(v, dict) and 'runs' in v) if isinstance(stats_table, dict) else 0
    return adaptive.compute_weight(
        prior=base,
        runs=entry.get('runs', 0),
        passed=entry.get('passed', 0),
        total_runs=total,
        safety_floor=adapt.get('safety_floor', adaptive.SAFETY_FLOOR),
        c=adapt.get('exploration_c', adaptive.EXPLORATION_C),
        min_runs=adapt.get('min_runs', adaptive.MIN_RUNS),
    )['weight']


def headroom(policy, worker, evidence, now):
    quota = config.quota_cfg(policy, worker)
    if quota is None:
        return 1.0 if worker in (policy.get('unmetered_workers') or []) else 0.0
    if selection.evidence_reason(worker, evidence, now) != 'quota_available':
        return 0.0
    if quota_service.over_max_age(evidence, now, quota_service.max_age_seconds(policy, worker)):
        return 0.0
    for name in evidence['required_windows']:
        reset = evidence['windows'][name].get('reset_at')
        if reset is not None and selection._timestamp(reset) <= now:
            return 0.0
    limit = quota.get('usage_threshold_percent', 85)
    if limit <= 0:
        return 0.0
    used = max(evidence['windows'][name]['percent_used'] for name in evidence['required_windows'])
    return min(max((limit - used) / limit, 0.0), 1.0)


def pace(evidence, now):
    reading = ((evidence or {}).get('windows') or {}).get(WEEKLY)
    if not isinstance(reading, dict) or reading.get('reset_at') is None or 'percent_used' not in reading:
        return 1.0
    try:
        reset = selection._timestamp(reading['reset_at'])
    except selection.SelectionError:
        return 1.0
    left = min(max((reset - now) / WEEK, 0.0), 1.0)
    if left == 0:
        return 1.0
    return min(max((100 - reading['percent_used']) / (100 * left), 0.0), 2.0)


def pool(policy):
    """Parallel workers in worker_order: never grok-bot, never blocked or ineligible ones."""
    ineligible = policy.get('ineligible') or {}
    return [w for w in policy['worker_order']
            if w != FALLBACK and w not in ineligible and not config.blocked_worker(policy, w)]


def assign(policy, unit_kind, evidences, now, *, candidates=None, allow_fallback=True):
    """Return {'worker', 'reason', 'scores'} for one unit; evidences maps worker -> evidence or None."""
    scores, deadlines = {}, {}
    workers = list(candidates) if candidates is not None else pool(policy)
    for worker in workers:
        evidence = evidences.get(worker)
        cap, room = capability(policy, worker, unit_kind), headroom(policy, worker, evidence, now)
        scores[worker] = {'capability': cap, 'headroom': room, 'pace': pace(evidence, now),
                          'score': 0.0}
        scores[worker]['score'] = cap * room * scores[worker]['pace']
        if scores[worker]['score'] > 0 and config.quota_cfg(policy, worker) is not None:
            deadline = selection.refill_deadline(
                ((name, evidence['windows'][name]) for name in evidence['required_windows']),
                now, (policy.get('allocation') or {}).get('reset_rule'))
            if deadline is not None:
                deadlines[worker] = deadline
                scores[worker]['refill_at'] = deadline.isoformat()
    ranked = [w for w in scores if scores[w]['score'] > 0]
    if ranked:
        if deadlines:
            best = min(deadlines, key=lambda w: (deadlines[w], -scores[w]['score']))
            return {'worker': best, 'reason': 'expiring_allowance', 'scores': scores}
        best = max(ranked, key=lambda w: scores[w]['score'])  # ties keep worker_order
        return {'worker': best, 'reason': 'best_score', 'scores': scores}
    if allow_fallback and FALLBACK in policy['worker_order'] and FALLBACK not in (policy.get('ineligible') or {}) \
            and not config.blocked_worker(policy, FALLBACK):
        return {'worker': FALLBACK, 'reason': 'no_capable_worker_with_quota', 'scores': scores}
    return {'worker': None, 'reason': 'no_capable_worker_with_quota', 'scores': scores}


def ledger_tick(policy, now, *, key=None, start=None, owners=None, known_jobs=None, evidences=None):
    """Optional ledger intake pass for the caller's existing tick (#550); off unless explicitly enabled.

    `key` is the approval signing material, supplied by the caller and never read from policy. Owners are
    chosen with `assign` when the policy has a worker order, else the first available owner."""
    cfg = (policy.get('scheduler') or {}).get('ledger') or {}
    if cfg.get('enabled') is not True:
        return {'enabled': False}
    if not key:
        return {'enabled': True, 'blocked': 'no_signing_material'}
    if start is None or not owners:
        return {'enabled': True, 'blocked': 'no_start_or_owners'}
    from . import ledger_intake, lessons_jobs

    ledger, claims = _ledger_stores(cfg)
    lessons_cfg = cfg.get('lessons') or {}
    lessons_on = lessons_cfg.get('enabled') is True
    ingest = {'created': [], 'skipped': []}
    if lessons_on:
        ingest = lessons_jobs.ingest(ledger, key=key, approvers=tuple(cfg.get('approvers') or ()),
                                     now=now, enabled=True)
    timeout = timedelta(minutes=cfg.get('pickup_timeout_minutes', 30))
    choose_reviewer = lessons_jobs.make_choose_reviewer(policy, evidences, now) if lessons_on else None

    def after_start(phase, claim, fields, at):
        if lessons_on and phase == 'start':
            lessons_jobs.notify_once(ledger, claim, 'started', at, to=fields.get('worker'),
                                     worker=fields.get('worker'), job_id=fields.get('job_id'))

    def on_no_reviewer(ledger, record, claim, at):
        lessons_jobs.notify_once(ledger, claim, 'blocked', at, reason='no_eligible_reviewer',
                                 to=claim.get('owner'))

    def choose_owner(record, available):
        if not available:
            return None
        if policy.get('worker_order'):
            pick = assign(policy, record.get('kind', 'code'), evidences or {}, now)['worker']
            if pick in available:
                return pick
            if pick is None:
                return None
        return available[0]

    result = ledger_intake.tick(
        ledger, claims, key=key, approvers=tuple(cfg.get('approvers') or ()), start=start,
        choose_owner=choose_owner, owners=list(owners), now=now, known_jobs=known_jobs,
        pickup_timeout=timeout, choose_reviewer=choose_reviewer, after_start=after_start if lessons_on else None,
        on_no_worker=lessons_jobs.check_no_worker if lessons_on else None,
        on_no_reviewer=on_no_reviewer if lessons_on else None)
    result['enabled'] = True
    result['lessons'] = ingest
    return result


def _ledger_stores(cfg):
    from . import ledger_intake
    return (ledger_intake.Ledger(config.resolve(cfg['path'])),
            ledger_intake.ClaimStore(config.resolve(cfg.get('claims', 'ledger/claims.json'))))


def ledger_result(policy, issue, revision, kind, details, now, escalate=None, to=None):
    """Write a completion/failure/blocker back to the ledger; failures and blockers also raise a router
    alert for the existing runner owner (deduplicated by the stable event id)."""
    cfg = (policy.get('scheduler') or {}).get('ledger') or {}
    if cfg.get('enabled') is not True:
        return None
    from . import alerts, ledger_intake

    def to_runner_owner(event_key, alert_kind, message):
        alerts.raise_alert(policy, f'ledger:{event_key}', f'ledger_{alert_kind}', message, level='warning',
                           now=now)

    ledger, claims = _ledger_stores(cfg)
    event = ledger_intake.record_result(ledger, claims, issue, revision, kind, details, now,
                                        escalate or to_runner_owner, to=to)
    lessons_cfg = (cfg.get('lessons') or {})
    if lessons_cfg.get('enabled') is True and event and kind == 'completion':
        from . import lessons_jobs
        claim = claims.get(issue, revision) or {'issue': issue, 'revision': revision, 'token': event.get('token', 0)}
        lessons_jobs.notify_once(ledger, claim, 'finished', now, to=claim.get('owner'))
    return event
