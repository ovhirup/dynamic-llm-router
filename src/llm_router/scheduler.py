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
import re
from datetime import timedelta

from . import adaptive, capabilities, config, quota_service, scorecards, selection

FALLBACK = 'grok-bot'
WEEK = timedelta(days=7)
WEEKLY = 'weekly'

# Lane report / handoff paths never confer code authorship (#545).
_REPORT_ONLY_PREFIXES = ('.lane/',)
_REPORT_ONLY_PATHS = frozenset({'.lane/report.md', '.llm-router-handoff.md'})
_CODE_WORKER = re.compile(r'^Router-Code-Worker:\s*([A-Za-z0-9._-]+)\s*$', re.M)
_WORKERS = re.compile(r'^Workers:\s*(.+)$', re.M)
_WORKER_NAME = re.compile(r'^[a-z0-9][a-z0-9._-]*$')


def _normalize_paths(changed_paths):
    return tuple(str(p).replace('\\', '/').lstrip('/') for p in (changed_paths or ()))


def _worker_names(raw):
    names = []
    for part in re.split(r'[,;]\s*', (raw or '').strip()):
        name = part.strip().lower()
        if name and _WORKER_NAME.match(name):
            names.append(name)
    return names


def report_only_commit(changed_paths):
    """True when every changed path is a lane report or other non-code router note."""
    paths = _normalize_paths(changed_paths)
    if not paths:
        return False
    for path in paths:
        if path in _REPORT_ONLY_PATHS:
            continue
        if any(path.startswith(prefix) for prefix in _REPORT_ONLY_PREFIXES):
            continue
        return False
    return True


def commit_code_workers(*, message, changed_paths=()):
    """Workers that authored code in one commit, using supported body metadata (#545).

    ``Router-Code-Worker`` names the coder on manual-transfer commits whose git author is the
    repository owner. A ``Workers:`` line attributes code only when non-report paths changed; report-only
    continuations are ignored.
    """
    if report_only_commit(changed_paths):
        return []
    body = message or ''
    explicit = _CODE_WORKER.search(body)
    if explicit:
        return [explicit.group(1).lower()]
    workers = _WORKERS.search(body)
    if not workers:
        return []
    names = _worker_names(workers.group(1))
    if not names:
        return []
    paths = _normalize_paths(changed_paths)
    if not paths:
        return [names[-1]]
    if report_only_commit(paths):
        return []
    return [names[-1]]


def branch_code_authors(commits):
    """Sorted unique code-author workers across commit records with ``message`` and optional ``changed``."""
    authors = set()
    for commit in commits or ():
        if not isinstance(commit, dict):
            continue
        authors.update(commit_code_workers(message=commit.get('message', ''),
                                           changed_paths=commit.get('changed') or commit.get('changed_paths')))
    return sorted(authors)


def _review_code_authors(commits, git_author_worker=None):
    authors = set(branch_code_authors(commits))
    if git_author_worker:
        authors.add(str(git_author_worker).lower())
    return sorted(authors)


def choose_independent_reviewer(policy, *, commits, owners, evidences, now, git_author_worker=None):
    """Pick an eligible reviewer who did not author the branch code (#545)."""
    eligible = [w for w in (owners or ()) if w]
    if git_author_worker is None and not branch_code_authors(commits):
        return None
    code_authors = set(_review_code_authors(commits, git_author_worker))
    candidates = [w for w in eligible if w not in code_authors]
    if not candidates:
        return None
    scores = assign(policy, 'code', evidences or {}, now).get('scores') or {}
    order = {w: index for index, w in enumerate(policy['worker_order'])}

    def rank(worker):
        return (-(scores.get(worker) or {}).get('score', 0), order.get(worker, len(order)))

    for reviewer in sorted(candidates, key=rank):
        decision = independent_review_decision(
            commits=commits, reviewer=reviewer, eligible_reviewers=eligible,
            git_author_worker=git_author_worker)
        if decision['allowed']:
            return reviewer
    return None


def independent_review_decision(*, commits, reviewer, eligible_reviewers, git_author_worker=None):
    """Whether an independent review may proceed (#545).

    Unknown git author alone does not block review when supported metadata names code authors and
    another eligible non-author reviewer remains.
    """
    code_authors = _review_code_authors(commits, git_author_worker)
    eligible = [w for w in (eligible_reviewers or ()) if w]
    if reviewer in code_authors:
        return {'allowed': False, 'reason': 'reviewer_authored_code', 'code_authors': code_authors}
    if reviewer not in eligible:
        return {'allowed': False, 'reason': 'reviewer_ineligible', 'code_authors': code_authors}
    non_author_eligible = [w for w in eligible if w not in code_authors]
    if git_author_worker is None and not branch_code_authors(commits):
        return {'allowed': False, 'reason': 'unknown_git_author', 'code_authors': code_authors}
    if not non_author_eligible:
        return {'allowed': False, 'reason': 'no_eligible_reviewer', 'code_authors': code_authors}
    if reviewer not in non_author_eligible:
        return {'allowed': False, 'reason': 'reviewer_ineligible', 'code_authors': code_authors}
    return {'allowed': True, 'reason': 'ok', 'code_authors': code_authors}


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
