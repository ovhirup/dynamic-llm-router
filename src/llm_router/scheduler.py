"""Unit scheduler: worker scoring and PR admission helpers (Related: #587).

Unit scheduler — score each parallel worker by capability x quota headroom x week-curve pace.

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
import re
from datetime import timedelta

from . import adaptive, capabilities, config, quota_service, scorecards, selection

FALLBACK = 'grok-bot'
WEEK = timedelta(days=7)
WEEKLY = 'weekly'
DEFAULT_OPEN_PR_CAP = 8
NON_BLOCKING_UNIT_KINDS = frozenset({'review', 'revision', 'merge'})
DLR_BRANCH_PREFIXES = ('router/', 'cursor/', 'dlr/')
_ISSUE_REF = re.compile(r'(?i)\b(?:closes|related|fix(?:es)?)\s*:?\s*#(\d+)\b')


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


# ---- open PR admission (#587) -----------------------------------------------------------


def _sched_cfg(policy):
    return (policy or {}).get('scheduler') or {}


def open_pr_cap(policy):
    """Maximum open DLR pull requests before new coding units are held (default 8)."""
    value = _sched_cfg(policy).get('open_pr_cap', DEFAULT_OPEN_PR_CAP)
    try:
        cap = int(value)
    except (TypeError, ValueError):
        cap = DEFAULT_OPEN_PR_CAP
    return max(cap, 0)


def open_pr_cap_enabled(policy):
    """The open-PR cap is opt-in (``scheduler.open_pr_cap_enabled: true``); off by default (#587)."""
    return _sched_cfg(policy).get('open_pr_cap_enabled') is True


def dlr_branch_prefixes(policy):
    prefixes = []
    configured = _sched_cfg(policy).get('branch_prefixes')
    if configured is None:
        prefixes.extend(DLR_BRANCH_PREFIXES)
    else:
        prefixes.extend(str(p) for p in configured if p)
    run_prefix = ((policy or {}).get('run_job') or {}).get('branch_prefix')
    if run_prefix:
        prefixes.append(str(run_prefix))
    return tuple(dict.fromkeys(prefixes))


def is_dlr_pr(pr, policy=None):
    """True for an open PR managed on a DLR branch prefix (or explicit ``dlr: true``)."""
    if not isinstance(pr, dict):
        return False
    if (pr.get('state') or 'open').lower() != 'open':
        return False
    if pr.get('dlr') is True:
        return True
    head = pr.get('head') or pr.get('headRefName') or ''
    return any(str(head).startswith(prefix) for prefix in dlr_branch_prefixes(policy))


def pr_issue_numbers(pr):
    """Issue numbers linked to a PR record via ``issues`` or closing/related lines in ``body``."""
    if not isinstance(pr, dict):
        return ()
    explicit = pr.get('issues')
    numbers = []
    if explicit is not None:
        for raw in explicit:
            if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                continue
            numbers.append(raw)
    if not numbers:
        body = pr.get('body') or ''
        numbers = [int(match) for match in _ISSUE_REF.findall(body)]
    return tuple(dict.fromkeys(numbers))


def open_dlr_prs(prs, policy=None):
    return [pr for pr in (prs or []) if is_dlr_pr(pr, policy)]


def open_dlr_pr_for_issue(issue_number, prs, policy=None):
    """Return the open DLR PR for ``issue_number``, or None."""
    target = int(issue_number)
    for pr in open_dlr_prs(prs, policy):
        if target in pr_issue_numbers(pr):
            return pr
    return None


def refuse_new_pr(issue_number, prs, policy=None):
    """Refuse opening another PR when the issue already has an open DLR PR (#587)."""
    existing = open_dlr_pr_for_issue(issue_number, prs, policy)
    if existing is None:
        return {'allowed': True, 'reason': 'no_open_dlr_pr_for_issue'}
    number = existing.get('number')
    if type(number) is not int or number <= 0:
        raise ValueError('open DLR PR record must include a positive integer number')
    return {'allowed': False, 'reason': 'issue_has_open_dlr_pr', 'pr_number': number,
            'branch': existing.get('head') or existing.get('headRefName')}


def holds_for_open_pr_cap(unit_kind):
    """Coding units honor the open-PR cap; review, revision and merge units do not."""
    kind = (unit_kind or 'coding').lower()
    return kind not in NON_BLOCKING_UNIT_KINDS


def admit_scheduled_unit(unit_kind, prs, policy=None):
    """Whether a scheduled unit may start given current open DLR PRs (#587)."""
    if not holds_for_open_pr_cap(unit_kind):
        return {'admitted': True, 'reason': 'not_subject_to_open_pr_cap', 'unit_kind': unit_kind}
    open_count = len(open_dlr_prs(prs, policy))
    cap = open_pr_cap(policy)
    if open_count >= cap:
        return {'admitted': False, 'reason': 'open_pr_cap', 'open_count': open_count, 'cap': cap,
                'unit_kind': unit_kind}
    return {'admitted': True, 'reason': 'below_open_pr_cap', 'open_count': open_count, 'cap': cap,
            'unit_kind': unit_kind}
