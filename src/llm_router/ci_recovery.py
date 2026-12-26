"""Recovery for cancelled GitHub Actions checks and idle PR gates (#539).

Pure planning helpers plus thin, injectable executors:

* ``classify_head`` sorts a PR head commit's checks into passed, failed,
  cancelled (with infrastructure cancellations split out) and pending.
  A cancelled check is never counted as passing.
* ``plan_rerun`` plans a rerun of cancelled jobs only when the head has zero
  failed checks, bounded by ``DEFAULT_MAX_RERUNS`` per head SHA. Jobs GitHub
  never assigned to a runner are infrastructure cancellations and are retried
  with exponential backoff inside the same cap; reaching the cap emits an
  alert record instead of another rerun.
* ``watchdog_check`` emits a wake/enqueue event for the next non-author review
  or 4-gate merge check when CI is green and the gate is idle. It never
  approves, merges or bypasses a gate.

Every decision returns JSON-serialisable structured records; ``emit`` appends
them to a JSON-lines file. No network calls happen here unless a caller passes
a real ``runner`` to ``execute_rerun``.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess

DEFAULT_MAX_RERUNS = 2
DEFAULT_BACKOFF_SECONDS = 120
MAX_BACKOFF_SECONDS = 1800
DEFAULT_IDLE_MINUTES = 10

STATE_GREEN = 'green'
STATE_FAILED = 'failed'
STATE_CANCELLED_ONLY = 'cancelled_only'
STATE_PENDING = 'pending'

ACTION_RERUN = 'rerun'
ACTION_WAIT = 'wait'
ACTION_ALERT = 'alert'
ACTION_NONE = 'none'

PASSING = {'success', 'neutral', 'skipped'}
FAILING = {'failure', 'timed_out', 'action_required', 'startup_failure', 'stale', 'error'}
CANCELLED = {'cancelled'}

_JOB_URL = re.compile(r'/actions/runs/(\d+)(?:/job/(\d+))?')


def _iso(when):
    return when.astimezone(timezone.utc).isoformat() if when else None


def _parse_time(value):
    if value is None or isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalise_check(raw):
    """Normalise a check-run dict (REST job or GraphQL rollup) to one shape."""
    status = str(raw.get('status') or '').lower() or None
    conclusion = raw.get('conclusion')
    if conclusion is None and raw.get('state'):  # StatusContext rollup entries
        conclusion = {'success': 'success', 'failure': 'failure', 'error': 'error'}.get(str(raw['state']).lower())
        status = 'completed' if conclusion else 'pending'
    conclusion = str(conclusion).lower() if conclusion else None
    run_id, job_id = _int(raw.get('run_id')), _int(raw.get('job_id', raw.get('id')))
    match = _JOB_URL.search(str(raw.get('detailsUrl') or raw.get('html_url') or ''))
    if match:
        run_id = run_id or _int(match.group(1))
        job_id = job_id or _int(match.group(2))
    return {
        'name': raw.get('name') or raw.get('context') or '',
        'status': status,
        'conclusion': conclusion,
        'runner_name': raw.get('runner_name'),
        'runner_id': raw.get('runner_id'),
        'started_at': raw.get('started_at', raw.get('startedAt')),
        'run_id': run_id,
        'job_id': job_id,
    }


def is_infra_cancellation(raw):
    """True when a cancelled job was never assigned to a runner by GitHub."""
    c = normalise_check(raw)
    if c['conclusion'] not in CANCELLED:
        return False
    return not c['runner_name'] and not c['runner_id']


def classify_head(checks):
    """Classify a head commit's checks. Cancelled is never passing."""
    out = {'passed': [], 'failed': [], 'cancelled': [], 'infra_cancelled': [], 'pending': []}
    for raw in checks or []:
        c = normalise_check(raw)
        if c['status'] != 'completed' or c['conclusion'] is None:
            out['pending'].append(c)
        elif c['conclusion'] in PASSING:
            out['passed'].append(c)
        elif c['conclusion'] in CANCELLED:
            out['cancelled'].append(c)
            if is_infra_cancellation(raw):
                out['infra_cancelled'].append(c)
        else:  # unknown conclusions fail closed
            out['failed'].append(c)
    if out['failed']:
        state = STATE_FAILED
    elif out['pending'] or not checks:
        state = STATE_PENDING
    elif out['cancelled']:
        state = STATE_CANCELLED_ONLY
    else:
        state = STATE_GREEN
    out['state'] = state
    return out


def is_green(checks):
    return classify_head(checks)['state'] == STATE_GREEN


def backoff_seconds(attempts, base=DEFAULT_BACKOFF_SECONDS):
    return min(MAX_BACKOFF_SECONDS, base * (2 ** max(0, attempts)))


def _record(event, pr, head_sha, now, **extra):
    rec = {'event': event, 'pr': pr, 'head_sha': head_sha, 'at': _iso(now), 'level': 'info'}
    rec.update(extra)
    return rec


def plan_rerun(pr, head_sha, checks, state, now=None, max_reruns=DEFAULT_MAX_RERUNS,
               backoff_base=DEFAULT_BACKOFF_SECONDS):
    """Plan what to do for one PR head. ``state`` maps head SHA -> rerun history.

    Never mutates ``state``; call ``record_rerun`` (or ``execute_rerun``) once
    the rerun is actually requested.
    """
    now = now or datetime.now(timezone.utc)
    result = classify_head(checks)
    entry = (state or {}).get(head_sha) or {}
    count = int(entry.get('count', 0))
    plan = {'pr': pr, 'head_sha': head_sha, 'state': result['state'], 'action': ACTION_NONE,
            'jobs': [], 'attempt': count, 'infra': bool(result['infra_cancelled']),
            'delay_seconds': 0, 'records': []}
    if result['state'] != STATE_CANCELLED_ONLY:
        return plan
    jobs = result['cancelled']
    reason = 'infrastructure_cancellation' if plan['infra'] else 'cancelled_only'
    names = [j['name'] for j in jobs]
    if count >= max_reruns:
        plan['action'] = ACTION_ALERT
        plan['records'].append(_record(
            'ci_rerun_cap_reached', pr, head_sha, now, level='alert', reason=reason,
            infra=plan['infra'], reruns=count, cap=max_reruns, jobs=names))
        return plan
    if plan['infra'] and count:
        delay = backoff_seconds(count - 1, backoff_base)
        last = _parse_time(entry.get('last_at'))
        ready_at = (last or now) + timedelta(seconds=delay)
        if now < ready_at:
            plan['action'] = ACTION_WAIT
            plan['delay_seconds'] = int((ready_at - now).total_seconds()) or 1
            plan['records'].append(_record(
                'ci_rerun_backoff', pr, head_sha, now, reason=reason, infra=True,
                reruns=count, cap=max_reruns, delay_seconds=plan['delay_seconds'], jobs=names))
            return plan
    plan['action'] = ACTION_RERUN
    plan['jobs'] = jobs
    plan['attempt'] = count + 1
    plan['records'].append(_record(
        'ci_rerun_planned', pr, head_sha, now, reason=reason, infra=plan['infra'],
        attempt=count + 1, cap=max_reruns, jobs=names))
    return plan


def record_rerun(state, head_sha, now=None):
    now = now or datetime.now(timezone.utc)
    entry = state.setdefault(head_sha, {'count': 0})
    entry['count'] = int(entry.get('count', 0)) + 1
    entry['last_at'] = _iso(now)
    return entry


def _default_runner(argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=120).returncode


def execute_rerun(plan, state, now=None, runner=None):
    """Request reruns for a planned ``rerun`` action; other actions do nothing."""
    if plan.get('action') != ACTION_RERUN or not plan.get('jobs'):
        return []
    now = now or datetime.now(timezone.utc)
    runner = runner or _default_runner
    records = list(plan.get('records') or [])
    codes = []
    accepted = 0
    for job in plan['jobs']:
        if job.get('run_id') and job.get('job_id'):
            argv = ['gh', 'run', 'rerun', str(job['run_id']), '--job', str(job['job_id'])]
        elif job.get('run_id'):
            argv = ['gh', 'run', 'rerun', str(job['run_id']), '--failed']
        else:
            continue
        code = runner(argv)
        codes.append(code)
        if code == 0:
            accepted += 1
    if accepted:
        record_rerun(state, plan['head_sha'], now=now)
        records.append(_record('ci_rerun_requested', plan['pr'], plan['head_sha'], now,
                               attempt=plan['attempt'], infra=plan['infra'],
                               jobs=[j['name'] for j in plan['jobs']], exit_codes=codes))
    return records


def checks_from_gh(rows):
    """Adapt ``gh pr checks --json`` rows for :func:`classify_head`."""
    out = []
    for raw in rows or []:
        bucket = (raw.get('bucket') or '').lower()
        state = (raw.get('state') or '').upper()
        conclusion, status = None, 'completed'
        if bucket == 'cancel' or state == 'CANCELLED':
            conclusion = 'cancelled'
        elif bucket in ('pass',) or state in ('SUCCESS', 'NEUTRAL'):
            conclusion = 'success'
        elif bucket == 'skipping' or state == 'SKIPPED':
            conclusion = 'skipped'
        elif bucket == 'fail' or state in ('FAILURE', 'ERROR', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE'):
            conclusion = 'failure'
        else:
            status = 'in_progress'
        entry = dict(raw)
        if entry.get('databaseId') is not None and entry.get('id') is None:
            entry['id'] = entry['databaseId']
        entry.update(conclusion=conclusion, status=status, html_url=raw.get('link'))
        out.append(entry)
    return out


def tick_recovery(pr_number, head_sha, checks, state, now=None, *, runner=None, log_path=None,
                  pr_meta=None, idle_minutes=DEFAULT_IDLE_MINUTES):
    """Plan reruns and idle-gate wakeups for one poll; persist ``state`` and append records when configured."""
    now = now or datetime.now(timezone.utc)
    plan = plan_rerun(pr_number, head_sha, checks, state, now=now)
    if plan.get('action') == ACTION_RERUN:
        records = execute_rerun(plan, state, now=now, runner=runner)
    else:
        records = list(plan.get('records') or [])
    wake = None
    if pr_meta is not None:
        wake = watchdog_check({**pr_meta, 'number': pr_number, 'head_sha': head_sha}, checks,
                              now=now, idle_minutes=idle_minutes)
        if wake:
            records.append(wake)
    if records and log_path:
        emit(records, log_path)
    return {'plan': plan, 'wake': wake, 'records': records}


def load_state(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


def emit(records, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + '\n')


def watchdog_check(pr, checks, now=None, idle_minutes=DEFAULT_IDLE_MINUTES):
    """Return a wake/enqueue event for an idle, CI-green open PR, else None.

    ``pr`` keys: number, author, head_sha, state (default OPEN), review_done,
    gate_last_activity (datetime/ISO or None when the gate never started).
    The event only asks for the next gate; it never approves or merges.
    """
    now = now or datetime.now(timezone.utc)
    if str(pr.get('state') or 'OPEN').upper() != 'OPEN' or not is_green(checks):
        return None
    last = _parse_time(pr.get('gate_last_activity'))
    idle = None if last is None else (now - last)
    if idle is not None and idle <= timedelta(minutes=idle_minutes):
        return None
    enqueue = 'merge_gate_check' if pr.get('review_done') else 'non_author_review'
    return _record(
        'pr_watchdog_wake', pr.get('number'), pr.get('head_sha'), now,
        enqueue=enqueue, exclude_reviewer=pr.get('author'),
        reason='gate_not_started' if last is None else 'gate_idle',
        idle_minutes=None if idle is None else int(idle.total_seconds() // 60),
        approve=False, merge=False, bypass_gate=False)
