"""Pure collector for the dashboard's metrics.json schema_version 1.0.

No files, clocks, processes, network, or provider APIs are accessed. Callers supply
an aware ``now`` and iterable mappings (one record per observation/job/PR/window):

* quota_snapshots: worker, window, percent_used, read_at, reset_at; optional label
  and status (omitted or 'ok'). Timestamps accept aware datetimes or ISO strings.
  Supply historical observations as well to obtain a burn rate.
* job_records: worker (or final entry in workers), repo, visibility, status/state,
  finished_at, tests_status, tests_skipped. Running/testing/committing/active jobs
  without a finish time are WIP. Missing worker/repo names become 'unknown'.
* reset_history: worker, window_end, utilized_pct (or percent_used); only completed
  windows with measured utilization count. Each input row represents one window.
* pr_records: state ('merged'/'open'/'closed'), merged_at, waiting ('ci'/'review').
  Each row represents one PR, not an event. The seven-day merged count is the
  delivery-rate proxy used for backlog runway (one delivered issue per merged PR).
* issue_counts: ready_issues_count and ideas_backlog_count, nonnegative integers.

``workers`` additionally lists configured worker IDs, so absent meters remain
visible as stale. All output lists are sorted, inputs are never modified, and
unknown utilization/burn/throughput is null rather than an invented measurement.
Only the returned contract fields are emitted; publishing/sanitization is separate.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import math


STALE_AFTER_SECONDS = 1800
ACTIVE_STATES = frozenset(('running', 'testing', 'committing', 'active'))


def _time(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _clock(now):
    result = _time(now)
    if result is None:
        raise ValueError('now must be a timezone-aware datetime or ISO timestamp')
    return result


def _iso(value):
    return value.isoformat().replace('+00:00', 'Z') if value is not None else None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _percent(value):
    return float(value) if _number(value) and 0 <= value <= 100 else None


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _name(value):
    return value if isinstance(value, str) and value else 'unknown'


def _worker(job):
    chain = job.get('workers') or ()
    return _name(job.get('worker') or (chain[-1] if chain else None))


def _active(job):
    return (not job.get('finished_at')
            and job.get('state', job.get('status')) in ACTIVE_STATES)


def _valid_reading(row, now):
    read = _time(row.get('read_at'))
    reset = _time(row.get('reset_at'))
    return (read is not None and read <= now
            and _percent(row.get('percent_used')) is not None
            and row.get('status', 'ok') == 'ok'
            and (row.get('reset_at') is None or (reset is not None and read < reset)))


def _burn_rate(rows, latest, now):
    """Percentage-point delta/hour for the nearest valid earlier same-reset sample.

    Old samples may precede the freshness cutoff; only the current sample must be
    fresh. Unknown resets, equal timestamps, decreasing counters and reset/window
    crossings cannot establish a rate and yield None. An observed zero delta is 0.
    """
    reset = _time(latest.get('reset_at'))
    if reset is None:
        return None
    read = _time(latest['read_at'])
    earlier = [r for r in rows if _valid_reading(r, now)
               and _time(r.get('reset_at')) == reset and _time(r['read_at']) < read]
    if not earlier:
        return None
    previous = max(earlier, key=lambda r: _time(r['read_at']))
    delta = latest['percent_used'] - previous['percent_used']
    if delta < 0:
        return None
    rate = delta / ((read - _time(previous['read_at'])).total_seconds() / 3600)
    return round(rate, 6) if math.isfinite(rate) else None


def compute_workers(quota_snapshots, job_records, *, now, workers=(),
                    stale_after_seconds=STALE_AFTER_SECONDS):
    """Latest reading per worker/window; any unknown window makes a worker stale.

    Freshness is inclusive at the cutoff (default 30 minutes). Future, malformed,
    expired-reset or explicitly unknown readings fail closed. The most-used window
    supplies utilization, countdown and burn rate. An exhausted fresh window wins
    over activity; otherwise fresh workers are active or idle according to WIP.
    """
    now = _clock(now)
    if not _number(stale_after_seconds) or stale_after_seconds < 0:
        raise ValueError('stale_after_seconds must be a finite nonnegative number')
    job_records = list(job_records)
    grouped = defaultdict(lambda: defaultdict(list))
    for row in quota_snapshots:
        grouped[_name(row.get('worker'))][_name(row.get('window'))].append(row)
    active = Counter(_worker(job) for job in job_records if _active(job))
    ids = set(grouped) | set(active) | {_name(w) for w in workers}
    # Include workers known only through completed jobs, even without a meter.
    ids.update(_worker(job) for job in job_records)
    result = []
    for worker in sorted(ids):
        latest = []
        stale = not grouped[worker]
        for window, rows in sorted(grouped[worker].items()):
            # An undated reading cannot safely be ordered against known evidence.
            if any(_time(r.get('read_at')) is None for r in rows):
                stale = True
                continue
            row = max(enumerate(rows), key=lambda pair: (_time(pair[1]['read_at']), pair[0]))[1]
            read, reset = _time(row['read_at']), _time(row.get('reset_at'))
            if (not _valid_reading(row, now) or (now - read).total_seconds() > stale_after_seconds
                    or (reset is not None and reset <= now)):
                stale = True
            latest.append((window, row))
        selected = max(latest, key=lambda item: (
            _percent(item[1].get('percent_used')) or 0, item[0])) if latest else None
        row = selected[1] if selected else {}
        used = None if stale else _percent(row.get('percent_used'))
        reset = _time(row.get('reset_at'))
        status = ('stale' if stale else 'exhausted' if used == 100
                  else 'active' if active[worker] else 'idle')
        result.append(dict(id=worker, label=_name(row.get('label') or worker),
                           used_pct=used, remaining_pct=None if stale else 100.0 - used,
                           burn_rate_pct_per_hour=None if stale else _burn_rate(
                               grouped[worker][selected[0]], row, now),
                           reset_at=_iso(reset), seconds_to_reset=None if reset is None
                           else max(0, int((reset - now).total_seconds())),
                           status=status, active_jobs=active[worker]))
    return result


def compute_resets(reset_history, *, now):
    """Equal-weight mean across measured completed windows; waste = 100 - used.

    Invalid, future or unmeasured windows are omitted. With no completed windows
    both contract-required averages are 0.0; completed_windows distinguishes this
    absence from measured zero utilization. Caller supplies one row per window.
    """
    now = _clock(now)
    history = []
    for row in reset_history:
        end = _time(row.get('window_end'))
        used = _percent(row.get('utilized_pct', row.get('percent_used')))
        if end is not None and end <= now and used is not None:
            history.append(dict(window_end=_iso(end), worker=_name(row.get('worker')),
                                utilized_pct=used, wasted_pct=100.0 - used))
    history.sort(key=lambda row: (row['window_end'], row['worker'], row['utilized_pct']))
    count = len(history)
    used_avg = sum(row['utilized_pct'] for row in history) / count if count else 0.0
    return dict(utilized_pct_avg=used_avg, wasted_pct_avg=100.0 - used_avg if count else 0.0,
                completed_windows=count, history=history)


def _shares(counts):
    """Percentages of counts, with the final cell absorbing rounding residue."""
    total = sum(counts.values())
    result = {key: round(100.0 * counts[key] / total, 6) for key in sorted(counts)}
    if result:
        last = next(reversed(result))
        result[last] = round(100.0 - sum(v for k, v in result.items() if k != last), 6)
    return result


def compute_repo_allocation(job_records):
    """Equal job weight: repo shares sum to 100; workers sum to 100 within each repo.

    Missing worker/repo is 'unknown', never silently dropped from the denominator.
    Visibility is private unless every record for that repository says public.
    These are job-count shares, not inferred token or subscription cost shares.
    """
    counts = defaultdict(Counter)
    public = {}
    for job in job_records:
        repo = _name(job.get('repo'))
        counts[repo][_worker(job)] += 1
        public[repo] = public.get(repo, True) and job.get('visibility') == 'public'
    shares = _shares({repo: sum(workers.values()) for repo, workers in counts.items()})
    return [dict(repo=repo, visibility='public' if public[repo] else 'private',
                 share_pct=shares[repo], jobs_count=sum(counts[repo].values()),
                 by_worker=_shares(counts[repo])) for repo in sorted(counts)]


def compute_flow(job_records, pr_records, *, now):
    """Flow over inclusive [now - 7 days, now]; open PRs and WIP are current counts.

    Zero-skip pass rate uses all jobs finished in that interval as denominator.
    Only tests_status='passed' with explicit integer tests_skipped=0 passes;
    absent/failed/skipped evidence cannot inflate the numerator. No runs -> null.
    """
    now = _clock(now)
    cutoff = now - timedelta(days=7)
    job_records, pr_records = list(job_records), list(pr_records)

    def recent(value):
        moment = _time(value)
        return moment is not None and cutoff <= moment <= now

    finished = [job for job in job_records if recent(job.get('finished_at'))]
    passed = sum(job.get('tests_status') == 'passed'
                 and type(job.get('tests_skipped')) is int and job['tests_skipped'] == 0
                 for job in finished)
    return dict(prs_merged_7d=sum(pr.get('state') == 'merged' and recent(pr.get('merged_at'))
                                 for pr in pr_records),
                prs_open_waiting_ci=sum(pr.get('state') == 'open' and pr.get('waiting') == 'ci'
                                        for pr in pr_records),
                prs_open_waiting_review=sum(pr.get('state') == 'open'
                                            and pr.get('waiting') == 'review' for pr in pr_records),
                zero_skip_pass_rate_pct=100.0 * passed / len(finished) if finished else None,
                wip_active_jobs=sum(_active(job) for job in job_records))


def compute_backlog(issue_counts, *, completed_issues_7d):
    """Ready issues / (delivered issues in seven days / 7), without counting ideas.

    Runway <2 days is critical, [2,7) low, >=7 healthy. Zero ready is always
    critical. No delivery evidence means null runway; positive ready is healthy
    until a measured consumption rate establishes a finite threshold crossing.
    Invalid or missing counts default to zero, not speculative throughput.
    """
    ready = _count(issue_counts.get('ready_issues_count'))
    delivered = _count(completed_issues_7d)
    runway = ready * 7.0 / delivered if delivered else None
    health = ('critical' if ready == 0 or (runway is not None and runway < 2)
              else 'low' if runway is not None and runway < 7 else 'healthy')
    return dict(ready_issues_count=ready,
                ideas_backlog_count=_count(issue_counts.get('ideas_backlog_count')),
                estimated_runway_days=runway, health=health)


def compute_optimization_score(workers, resets, flow):
    """Deterministic equal-weight mean of three factors, rounded to two decimals.

    utilization_balance = (100 - range of known used_pct) * known/total workers;
    no known meters -> 0. A single known worker has no measured imbalance.
    waste_avoidance = completed windows' mean utilization; no windows -> 0.
    gate_throughput = zero-skip pass rate; no gate evidence -> 0.
    Each factor is bounded to [0,100]; invalid/nonfinite inputs contribute zero.
    Score = sum(factors)/3. Grades: A >=90, B >=75, C >=60, otherwise D.
    """
    def bounded(value):
        return max(0.0, min(100.0, float(value))) if _number(value) else 0.0

    workers = list(workers)
    known = [value for worker in workers if (value := _percent(worker.get('used_pct')))
             is not None]
    balance = (100.0 - max(known) + min(known)) * len(known) / len(workers) if known else 0.0
    waste = resets.get('utilized_pct_avg') if _count(resets.get('completed_windows')) else 0.0
    factors = dict(utilization_balance=round(bounded(balance), 2),
                   waste_avoidance=round(bounded(waste), 2),
                   gate_throughput=round(bounded(flow.get('zero_skip_pass_rate_pct')), 2))
    score = round(sum(factors.values()) / 3, 2)
    grade = 'A' if score >= 90 else 'B' if score >= 75 else 'C' if score >= 60 else 'D'
    return dict(score=score, grade=grade, factors=factors)


def build_metrics(quota_snapshots=(), job_records=(), reset_history=(), issue_counts=None,
                  *, now=None, workers=(), pr_records=(), stale_after_seconds=STALE_AFTER_SECONDS,
                  run_records=()):
    """Return exactly metrics.json v1.0, using only supplied data and explicit time.

    Iterables are materialized once, so generators work too. Inputs must use the
    record shapes described in the module docstring. This returns a JSON-safe dict;
    serialization, collection of source data, privacy filtering and I/O belong to
    callers. No contribution from absent evidence is treated as a measurement.
    """
    now = _clock(now)
    jobs, prs = list(job_records), list(pr_records)
    worker_metrics = compute_workers(quota_snapshots, jobs, now=now, workers=workers,
                                     stale_after_seconds=stale_after_seconds)
    resets = compute_resets(reset_history, now=now)
    flow = compute_flow(jobs, prs, now=now)
    payload = dict(schema_version='1.0', generated_at=_iso(now), refresh_interval_seconds=300,
                   optimization_score=compute_optimization_score(worker_metrics, resets, flow),
                   workers=worker_metrics, resets=resets, repo_allocation=compute_repo_allocation(jobs),
                   flow=flow, backlog=compute_backlog(issue_counts or {},
                                                      completed_issues_7d=flow['prs_merged_7d']))
    if run_records:
        from . import worker_ranking
        payload['worker_ranking'] = worker_ranking.build_worker_ranking(
            run_records, worker_metrics, now=now)
    return payload
