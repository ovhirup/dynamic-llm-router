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


def assign(policy, unit_kind, evidences, now):
    """Return {'worker', 'reason', 'scores'} for one unit; evidences maps worker -> evidence or None."""
    scores, deadlines = {}, {}
    for worker in pool(policy):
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
    if FALLBACK in policy['worker_order'] and FALLBACK not in (policy.get('ineligible') or {}) \
            and not config.blocked_worker(policy, FALLBACK):
        return {'worker': FALLBACK, 'reason': 'no_capable_worker_with_quota', 'scores': scores}
    return {'worker': None, 'reason': 'no_capable_worker_with_quota', 'scores': scores}


def eligible_parallel_workers(policy, unit, evidences, now):
    """Parallel-pool workers allowed for `unit` with positive capability x headroom x pace."""
    from . import task_dag
    kind = 'code'
    allowed = unit.get('workers')
    eligible, excluded = [], {}
    for worker in pool(policy):
        if worker not in task_dag.PARALLEL_POOL:
            continue
        if allowed is not None and worker not in allowed:
            excluded[worker] = 'unit_worker_restriction'
            continue
        if capability(policy, worker, kind) <= 0:
            excluded[worker] = 'unit_capability'
            continue
        evidence = (evidences or {}).get(worker)
        cap = capability(policy, worker, kind)
        room = headroom(policy, worker, evidence, now)
        if cap * room * pace(evidence, now) <= 0:
            excluded[worker] = 'no_quota_headroom'
            continue
        eligible.append(worker)
    return eligible, excluded


def lane_limits(policy):
    lane = ((policy.get('scheduler') or {}).get('lane') or {})
    slots = max(1, int(lane.get('start_slots', 1)))
    interval = timedelta(seconds=max(0.0, float(lane.get('start_interval_seconds', 0))))
    return slots, interval


def unit_lane_state(units=()):
    """Mutable lane state for `unit_lane_tick` (queue order, in-flight units, pacing)."""
    return {'queue': [unit['id'] for unit in units], 'running': {}, 'parked': {}, 'launches': 0}


def unit_lane_tick(policy, units, state, now, start, *, evidences=None):
    """Try to start at most one queued unit when lane slots and start interval allow.

    Units with no eligible allowed worker stay queued/parked: they do not consume a start slot, do not
    advance the start interval, and are not passed to `start`.
    """
    by_id = {unit['id']: unit for unit in units}
    slots, interval = lane_limits(policy)
    result = {'started': [], 'parked': [], 'slots_full': False, 'interval_wait': False}
    running = state.setdefault('running', {})
    parked = state.setdefault('parked', {})
    if len(running) >= slots:
        result['slots_full'] = True
        return result
    anchor = state.get('interval_anchor')
    if anchor is not None and interval.total_seconds() > 0:
        if now - selection._timestamp(anchor) < interval:
            result['interval_wait'] = True
            return result
    for uid in state.get('queue') or []:
        if uid in running:
            continue
        unit = by_id.get(uid)
        if unit is None:
            continue
        eligible, excluded = eligible_parallel_workers(policy, unit, evidences, now)
        if not eligible:
            parked[uid] = {'reason': 'no_eligible_worker', 'excluded': excluded}
            if uid not in result['parked']:
                result['parked'].append(uid)
            continue
        parked.pop(uid, None)
        worker = eligible[0]
        job_id = start(unit, worker)
        running[uid] = {'worker': worker, 'job_id': job_id}
        state['interval_anchor'] = now.isoformat()
        state['launches'] = state.get('launches', 0) + 1
        result['started'].append({'id': uid, 'worker': worker, 'job_id': job_id})
        break
    return result
