"""Pure collector for the dashboard's metrics.json schema_version 1.0.

No files, clocks, processes, network, or provider APIs are accessed. Callers supply
an aware ``now`` and iterable mappings (one record per observation/job/PR/window):

* quota_snapshots: worker, window, percent_used, read_at, reset_at; optional expires_at
  (observation freshness, distinct from quota reset), label and status (omitted or 'ok').
  Timestamps accept aware datetimes or ISO strings.
  Only cached observation rows supply current state. Usage-history rows carry
  ``_history=True`` and supply burn-rate samples only; their windows do not
  affect observation freshness. Supply earlier samples to obtain a burn rate.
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
from pathlib import Path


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


def _optional_count(value):
    if value is None:
        return None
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
    """Latest observation per worker/window; unknown observations make workers stale.

    Freshness is inclusive at the cutoff (default 30 minutes). Future, malformed,
    expired-reset or explicitly unknown readings fail closed. The most-used window
    supplies utilization, countdown and burn rate. An exhausted fresh window wins
    over activity; otherwise fresh workers are active or idle according to WIP.
    History rows contribute only to burn rate, never current state or freshness.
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
        stale = False
        for window, rows in sorted(grouped[worker].items()):
            observations = [r for r in rows if not r.get('_history')]
            if not observations:
                continue
            # An undated reading cannot safely be ordered against known evidence.
            if any(_time(r.get('read_at')) is None for r in observations):
                stale = True
                continue
            row = max(enumerate(observations),
                      key=lambda pair: (_time(pair[1]['read_at']), pair[0]))[1]
            read, reset = _time(row['read_at']), _time(row.get('reset_at'))
            expires = _time(row.get('expires_at'))
            if (not _valid_reading(row, now) or (now - read).total_seconds() > stale_after_seconds
                    or (expires is not None and expires <= now)
                    or (reset is not None and reset <= now)):
                stale = True
            latest.append((window, row))
        stale = stale or not latest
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
    if reset_history is None:
        return dict(utilized_pct_avg=None, wasted_pct_avg=None,
                    completed_windows=None, history=[])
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
    ``pr_records=None`` means the PR source was unavailable (counts stay null).
    """
    now = _clock(now)
    cutoff = now - timedelta(days=7)
    job_records = list(job_records)

    def recent(value):
        moment = _time(value)
        return moment is not None and cutoff <= moment <= now

    finished = [job for job in job_records if recent(job.get('finished_at'))]
    passed = sum(job.get('tests_status') == 'passed'
                 and type(job.get('tests_skipped')) is int and job['tests_skipped'] == 0
                 for job in finished)
    if pr_records is None:
        pr_fields = dict(prs_merged_7d=None, prs_open_waiting_ci=None, prs_open_waiting_review=None)
    else:
        prs = list(pr_records)
        pr_fields = dict(
            prs_merged_7d=sum(pr.get('state') == 'merged' and recent(pr.get('merged_at')) for pr in prs),
            prs_open_waiting_ci=sum(pr.get('state') == 'open' and pr.get('waiting') == 'ci' for pr in prs),
            prs_open_waiting_review=sum(pr.get('state') == 'open' and pr.get('waiting') == 'review'
                                         for pr in prs))
    return dict(**pr_fields,
                zero_skip_pass_rate_pct=100.0 * passed / len(finished) if finished else None,
                wip_active_jobs=sum(_active(job) for job in job_records))


def compute_backlog(issue_counts, *, completed_issues_7d):
    """Ready issues / (delivered issues in seven days / 7), without counting ideas.

    Runway <2 days is critical, [2,7) low, >=7 healthy. Zero ready is always
    critical. No delivery evidence means null runway; positive ready is healthy
    until a measured consumption rate establishes a finite threshold crossing.
    Explicit null counts stay unknown instead of becoming zero.
    """
    issue_counts = issue_counts or {}
    ready = _optional_count(issue_counts.get('ready_issues_count'))
    ideas = _optional_count(issue_counts.get('ideas_backlog_count'))
    delivered = (_optional_count(completed_issues_7d) if completed_issues_7d is not None
                 else None)
    runway = ready * 7.0 / delivered if (ready is not None and delivered) else None
    if ready is None:
        health = 'healthy'
    elif ready == 0 or (runway is not None and runway < 2):
        health = 'critical'
    elif runway is not None and runway < 7:
        health = 'low'
    else:
        health = 'healthy'
    return dict(ready_issues_count=ready, ideas_backlog_count=ideas,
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


def correct_optimization_score(metrics):
    """Recompute optimization score from factors and completed reset history.

    While reset history is empty and completed_windows is not above 0,
    waste_avoidance is omitted (null) and the score averages utilization balance
    and gate throughput. Once completed reset history exists, all three factors
    contribute and a recorded zero still counts as zero.
    """
    if not isinstance(metrics, dict):
        raise TypeError('metrics must be a dict')
    final = dict(metrics)
    opt = dict(final['optimization_score'])
    factors = dict(opt['factors'])
    resets = final.get('resets') if isinstance(final.get('resets'), dict) else {}
    history = resets.get('history') or []
    completed = resets.get('completed_windows')
    has_history = bool(history) or (type(completed) is int and completed > 0)
    balance = float(factors['utilization_balance'])
    gate = float(factors['gate_throughput'])
    if has_history:
        waste = factors['waste_avoidance']
        waste = 0.0 if waste is None else float(waste)
        factors['waste_avoidance'] = waste
        score = round((balance + waste + gate) / 3, 2)
    else:
        factors['waste_avoidance'] = None
        score = round((balance + gate) / 2, 2)
    grade = 'A' if score >= 90 else 'B' if score >= 75 else 'C' if score >= 60 else 'D'
    opt['factors'] = factors
    opt['score'] = score
    opt['grade'] = grade
    final['optimization_score'] = opt
    return final


def build_metrics(quota_snapshots=(), job_records=(), reset_history=(), issue_counts=None,
                  *, now=None, workers=(), pr_records=(), stale_after_seconds=STALE_AFTER_SECONDS):
    """Return exactly metrics.json v1.0, using only supplied data and explicit time.

    Iterables are materialized once, so generators work too. Inputs must use the
    record shapes described in the module docstring. This returns a JSON-safe dict;
    serialization, collection of source data, privacy filtering and I/O belong to
    callers. ``pr_records=None`` and ``issue_counts=None`` keep unknown fields null.
    """
    now = _clock(now)
    jobs = list(job_records)
    worker_metrics = compute_workers(quota_snapshots, jobs, now=now, workers=workers,
                                     stale_after_seconds=stale_after_seconds)
    resets = compute_resets(reset_history, now=now)
    flow = compute_flow(jobs, pr_records, now=now)
    backlog_counts = (issue_counts if issue_counts is not None
                      else dict(ready_issues_count=None, ideas_backlog_count=None))
    return dict(schema_version='1.0', generated_at=_iso(now), refresh_interval_seconds=300,
                optimization_score=compute_optimization_score(worker_metrics, resets, flow),
                workers=worker_metrics, resets=resets, repo_allocation=compute_repo_allocation(jobs),
                flow=flow, backlog=compute_backlog(backlog_counts,
                                                  completed_issues_7d=flow['prs_merged_7d']))


_PUBLIC_REPO_NAMES = frozenset(('dynamic-llm-router', 'ovhirup/dynamic-llm-router'))


def classify_repo_path(path):
    """Map a local repo path to a metrics repo name and visibility (no I/O)."""
    name = Path(str(path or '')).name
    if (name in _PUBLIC_REPO_NAMES or name.startswith('dlr-day-')
            or name == 'dlr-lane'
            or (name.startswith('dlr-lane-') and name != 'dlr-lane-')):
        return 'dynamic-llm-router', 'public'
    if not name:
        return 'unknown', 'private'
    return name, 'private'


def tests_skipped_from_job(data):
    """Integer tests_skipped from a run-job record, or None when not derivable."""
    if not isinstance(data, dict):
        return None
    skipped = data.get('tests_skipped')
    if type(skipped) is int and skipped >= 0:
        return skipped
    tests = data.get('tests') or ()
    last = tests[-1] if tests else {}
    if isinstance(last, dict):
        if type(last.get('skipped')) is int:
            return max(0, last['skipped'])
        tail = last.get('tail') or ''
        code = last.get('returncode')
        if tail and type(code) is int:
            from . import gate
            summary = gate.parse_pytest_summary(tail)
            if summary['authentic']:
                return summary['skipped']
            unit = gate.evaluate_unittest_output(code, tail)
            if unit.get('ok'):
                return 0
            if unit.get('ran'):
                return None
    return None


def job_record_from_stored(data, *, repo=None, visibility=None):
    """Normalize a saved ``logs/jobs/*.json`` dict into a ``job_records`` row."""
    if not isinstance(data, dict):
        return None
    workers = data.get('workers') or ()
    worker = workers[-1] if isinstance(workers, list) and workers else data.get('worker')
    repo_name = repo
    vis = visibility
    if repo_name is None:
        repo_name, vis = classify_repo_path(data.get('repo'))
    row = dict(worker=worker, repo=repo_name, visibility=vis or 'private',
               status=data.get('status'), state=data.get('status'),
               finished_at=data.get('finished_at'), tests_status=data.get('tests_status'),
               tests_skipped=tests_skipped_from_job(data))
    return row


def job_record_from_running(feed_row, *, repo=None, visibility=None):
    """Normalize a live jobs feed running row into a ``job_records`` row."""
    if not isinstance(feed_row, dict):
        return None
    repo_name = repo
    vis = visibility
    if repo_name is None:
        repo_name, vis = classify_repo_path(feed_row.get('repo'))
    state = feed_row.get('state') or feed_row.get('status')
    return dict(worker=feed_row.get('worker'), repo=repo_name, visibility=vis or 'private',
                status=state, state=state, finished_at=None,
                liveness_verified=feed_row.get('liveness_verified') is True,
                tests_status=feed_row.get('tests_status'),
                tests_skipped=tests_skipped_from_job(feed_row))


def merge_job_records_for_metrics(saved_rows, running_rows):
    """Merge saved jobs with verified live runs, including runs not yet saved.

    Unverified orphan worktrees are ignored. Stale saved rows absent from the
    live set lose their active state; no completion timestamp is invented.
    """
    saved = [row for row in saved_rows if isinstance(row, dict) and row.get('job_id')]
    saved_ids = {row['job_id'] for row in saved}
    scheduler_running = []
    for row in running_rows:
        if not isinstance(row, dict):
            continue
        job_id = row.get('job_id')
        if not job_id or (job_id not in saved_ids and row.get('liveness_verified') is not True):
            continue
        scheduler_running.append(row)
    running_ids = {row['job_id'] for row in scheduler_running}
    normalized = []
    for row in saved:
        payload = {key: value for key, value in row.items() if key != 'job_id'}
        job_id = row['job_id']
        if job_id not in running_ids:
            state = payload.get('state', payload.get('status'))
            if not payload.get('finished_at') and state in ACTIVE_STATES:
                payload = dict(payload, state='done', status='committed')
        normalized.append({**payload, 'job_id': job_id})
    return merge_job_records(normalized, scheduler_running)


def merge_job_records(saved_rows, running_rows):
    """Saved jobs plus scheduler running jobs; running entries override same job_id."""
    by_id = {}
    order = []
    for row in saved_rows:
        if not isinstance(row, dict):
            continue
        job_id = row.get('job_id')
        key = job_id or id(row)
        if key not in by_id:
            order.append(key)
        by_id[key] = {k: v for k, v in row.items() if k != 'job_id'}
    for row in running_rows:
        if not isinstance(row, dict):
            continue
        job_id = row.get('job_id')
        if not job_id:
            continue
        payload = {k: v for k, v in row.items() if k != 'job_id'}
        if job_id not in by_id:
            order.append(job_id)
        by_id[job_id] = payload
    return [by_id[key] for key in order]


def quota_snapshots_from_observation(worker, observation):
    """Expand one cached ``*_quota_observation.json`` payload into snapshot rows."""
    if not isinstance(observation, dict):
        return []
    evidence = observation.get('evidence') or {}
    windows = evidence.get('windows') if isinstance(evidence, dict) else None
    if not isinstance(windows, dict):
        return []
    read_at = observation.get('read_at')
    status = observation.get('status') or 'ok'
    rows = []
    for window, row in windows.items():
        if not isinstance(row, dict):
            continue
        rows.append(dict(worker=worker, window=window,
                         percent_used=row.get('percent_used'),
                         read_at=row.get('read_at') or row.get('observed_at') or read_at,
                         reset_at=row.get('reset_at'),
                         expires_at=row.get('expires_at'),
                         status=status))
    return rows


def quota_snapshots_from_usage_history(history_rows):
    """Map burn-down history to burn-rate samples, never current quota state."""
    rows = []
    for item in history_rows or ():
        if not isinstance(item, dict) or not item.get('worker'):
            continue
        rows.append(dict(worker=item['worker'], window=item.get('window') or 'weekly',
                         percent_used=item.get('percent_used'),
                         read_at=item.get('collected_at'),
                         reset_at=item.get('reset_at'),
                         status='ok', _history=True))
    return rows


def _close_usage_window(history, seen, worker, window, window_reset, window_used):
    key = (worker, window, window_reset)
    if window_used is None or key in seen:
        return
    seen.add(key)
    history.append(dict(worker=worker, window_end=_iso(window_reset), utilized_pct=window_used))


def reset_history_from_usage_history(history_rows, *, now):
    """Completed quota windows from usage history (utilization at the prior reset_at).

    A window counts only after the provider reset time passed and only when at
    least two distinct collected_at readings share that reset_at. A later
    reading whose reset_at rolled forward closes the prior window only when
    collected_at is at or after the prior reset_at; rollover alone with a single
    distinct sample is not enough. A real window seen only once is deliberately
    not counted. Sliding one-off reset_at timestamps (quota refresh) and small
    used-percent dips without rollover are ignored.
    """
    now = _clock(now)
    if history_rows is None:
        return None
    grouped = defaultdict(list)
    for item in history_rows or ():
        if not isinstance(item, dict) or not item.get('worker'):
            continue
        read = _time(item.get('collected_at'))
        reset = _time(item.get('reset_at'))
        used = _percent(item.get('percent_used'))
        if read is None or reset is None or used is None or read > now or read >= reset:
            continue
        grouped[(item['worker'], item.get('window') or 'weekly')].append((read, reset, used))
    history, seen = [], set()
    for (worker, window), points in sorted(grouped.items()):
        window_reset = window_used = None
        window_sample_reads = set()
        for read, reset, used in sorted(points, key=lambda row: row[0]):
            if window_reset is None:
                window_reset, window_used = reset, used
                window_sample_reads = {read}
                continue
            if reset > window_reset:
                if window_reset <= read and len(window_sample_reads) >= 2:
                    _close_usage_window(history, seen, worker, window, window_reset, window_used)
                window_reset, window_used = reset, used
                window_sample_reads = {read}
            elif reset == window_reset:
                window_used = used
                window_sample_reads.add(read)
            else:
                window_reset, window_used = reset, used
                window_sample_reads = {read}
        if (window_reset is not None and window_reset <= now
                and len(window_sample_reads) >= 2):
            _close_usage_window(history, seen, worker, window, window_reset, window_used)
    history.sort(key=lambda row: (row['window_end'], row['worker'], row['utilized_pct']))
    return history


def _status_check_awaiting_ci(row):
    """True when a CheckRun or StatusContext rollup row is still waiting on CI."""
    if not isinstance(row, dict):
        return False
    for key in ('state', 'status'):
        value = row.get(key)
        if isinstance(value, str) and value.upper() in ('PENDING', 'IN_PROGRESS', 'QUEUED'):
            return True
    return False


def pr_record_from_github_item(item):
    """Convert one ``gh pr list --json`` object into a pr_records row."""
    if not isinstance(item, dict):
        return None
    state = item.get('state', '').lower()
    merged = item.get('mergedAt')
    if merged:
        state = 'merged'
    waiting = None
    if state == 'open':
        rollup = item.get('statusCheckRollup') or []
        pending = any(_status_check_awaiting_ci(row) for row in rollup)
        waiting = 'ci' if pending else 'review'
    return dict(state=state, merged_at=merged, waiting=waiting)


def pr_records_from_github_json(payload):
    """Parse gh JSON output (list or {"data": [...]}) into pr_records rows."""
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get('data') or payload.get('items') or ()
    else:
        return None
    rows = []
    for item in items:
        row = pr_record_from_github_item(item)
        if row:
            rows.append(row)
    return rows


def issue_counts_from_github_json(payload):
    """Parse gh issue-count JSON into issue_counts; None when unavailable."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        ready = payload.get('ready_issues_count', payload.get('ready'))
        ideas = payload.get('ideas_backlog_count', payload.get('ideas'))
        if ready is None and ideas is None:
            return None
        return dict(ready_issues_count=ready, ideas_backlog_count=ideas)
    return None
