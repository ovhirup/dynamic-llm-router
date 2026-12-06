"""Watchdog for stalled, looping, or drifting workers (#131).

Monitors running DLR jobs:
  1. Per-job heartbeat file (`<state>/logs/heartbeats/<job_id>.json`, mode `0600`) recording
     `job_id`, `worker`, `pid`, `worktree`, `allowed_paths`, `log_path`, `updated_at`.
  2. Detects four failure modes:
     - `stalled`: no heartbeat or log update for `stall_seconds` (default 300s).
     - `looping`: >= `max_identical_lines` (default 3) repeated identical command/error lines in the output log.
     - `drifting`: modified/untracked files in `worktree` fall outside `allowed_paths`.
     - `infra_failure`: worker output log shows auth expiration or quota exhaustion mid-job.
  3. Recovery (`recover_job`): terminates the stuck process group (preserving the worktree and logs for
     review, never pushing), selects the next eligible worker from live budget (`selection.select`),
     and notifies (`alerts.raise_alert`) only when no eligible worker remains and a human must act.
  4. Advisor escalation (`escalate_to_advisor`, #135 D3/A3): when an injected `advisor_fn` is given,
     repeated errors, a loop, or an uncertain-done signal in the worker log trigger
     `roles.needs_advisor_escalation`; a redacted transcript summary goes to the advisor through
     `roles.build_advisor_prompt`, and the redacted guidance is handed to the resumed coder
     (`coder_fn`). Escalation never kills a process on its own; each distinct signal is marked advised
     only after its guidance is delivered, so a transient advisor failure is retried on a later scan.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal

from . import alerts, config, roles, security, selection, task_dag, task_dispatch as td

DEFAULT_STALL_SECONDS = 300
DEFAULT_LOOP_THRESHOLD = 3
SUMMARY_LINES = 20
ERROR_LINE = re.compile(r'(?i)\b(?:[A-Za-z]*Error|Exception|Traceback|FAILED|FAIL:|fatal)\b')
UNCERTAIN_DONE = re.compile(
    r'(?i)\b(?:not sure (?:if|whether)|unsure (?:if|whether)|unclear (?:if|whether)|'
    r'(?:cannot|can\'t|could not|couldn\'t|unable to) (?:verify|confirm)|'
    r'may not be (?:done|complete|finished)|might not be (?:done|complete|finished))\b'
)
EMAIL = re.compile(r'\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b')
KEY_BEGIN = re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----')
KEY_END = re.compile(r'-----END [A-Z0-9 ]*PRIVATE KEY-----')


def heartbeats_dir(policy=None):
    return config.policy_path(policy or {}, 'run_job', 'heartbeats_dir', 'logs/heartbeats')


def heartbeat_path(policy, job_id):
    return heartbeats_dir(policy) / f'{job_id}.json'


def write_heartbeat(policy, job_id, worker, worktree, pid=None, allowed_paths=None, log_path=None, now=None):
    """Write or update the per-job heartbeat file (`0600`)."""
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec='seconds')
    path = heartbeat_path(policy, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = security.redact_obj({
        'job_id': str(job_id),
        'worker': str(worker),
        'pid': int(pid) if pid is not None else None,
        'worktree': str(worktree),
        'allowed_paths': list(allowed_paths) if allowed_paths else None,
        'log_path': str(log_path) if log_path else None,
        'updated_at': stamp,
    })
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump(payload, handle, indent=2)
        handle.write('\n')
    os.chmod(path, 0o600)
    return path


def read_heartbeat(policy, job_id):
    path = heartbeat_path(policy, job_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _parse_ts(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value or '').replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def detect_looping(log_text, threshold=DEFAULT_LOOP_THRESHOLD):
    """Return `(True, repeated_line)` when `threshold` consecutive non-trivial lines are identical."""
    lines = [re.sub(r'\s+', ' ', l.strip()) for l in (log_text or '').splitlines() if len(l.strip()) >= 8]
    if len(lines) < threshold:
        return False, None
    streak = 1
    for idx in range(1, len(lines)):
        if lines[idx] == lines[idx - 1]:
            streak += 1
            if streak >= threshold:
                return True, security.redact(lines[idx][:200])
        else:
            streak = 1
    return False, None


def detect_drifting(changed_paths, allowed_paths):
    """Return `(True, out_of_scope_list)` when `allowed_paths` is set and edits escape it."""
    if not allowed_paths:
        return False, []
    outside = sorted(
        p for p in (changed_paths or ())
        if not any(s == p or task_dag._covers(s, p) for s in allowed_paths)
    )
    return bool(outside), outside


def _scrub(text):
    """Redact secrets (`security.redact`) and email addresses from one piece of worker text."""
    return EMAIL.sub('[REDACTED:email]', security.redact(str(text or '')))


def _redact_log(text):
    """Redact a whole worker log before any line selection or truncation.

    `security.redact_lines` also decodes JSONL string values, where quotes around config-style
    credentials are escaped and raw `security.redact` cannot see them; emails are scrubbed after."""
    return EMAIL.sub('[REDACTED:email]', security.redact_lines(str(text or '')))


def _read_log_tail(heartbeat, limit=8000):
    """Last `limit` characters of the worker log, cut at a record boundary, with multiline state kept.

    The partial first record is dropped, and when the cut lands inside a private-key block whose
    opening delimiter lies before the window, that delimiter is restored so redaction still matches."""
    log_path = Path(heartbeat.get('log_path') or '/nonexistent')
    try:
        text = log_path.read_text(errors='replace') if log_path.is_file() else ''
    except OSError:
        return ''
    if len(text) <= limit:
        return text
    head, tail = text[:-limit], text[-limit:]
    if not head.endswith('\n'):
        tail = tail.split('\n', 1)[1] if '\n' in tail else ''
    opens = list(KEY_BEGIN.finditer(head))
    if opens and not KEY_END.search(head, opens[-1].end()):
        tail = opens[-1].group(0) + '\n' + tail
    return tail


def extract_error_lines(log_text):
    """Return the redacted error lines (in order) from a worker log tail."""
    return [_scrub(re.sub(r'\s+', ' ', l.strip()))[:300]
            for l in (log_text or '').splitlines() if l.strip() and ERROR_LINE.search(l)]


def detect_uncertain_done(log_text):
    """Return True when the worker says it cannot tell whether the task is finished."""
    return bool(UNCERTAIN_DONE.search(log_text or ''))


def summarize_transcript(log_text, max_lines=SUMMARY_LINES):
    """Redacted summary of the last `max_lines` non-empty log lines (secrets and emails removed)."""
    lines = [l.rstrip() for l in (log_text or '').splitlines() if l.strip()]
    return _scrub('\n'.join(lines[-max_lines:]))[:2000]


def _advised_marker(policy, job_id):
    # Not `.json`: `check_all` treats every `*.json` in the directory as a heartbeat.
    return heartbeats_dir(policy) / f'{job_id}.advised'


def _already_advised(policy, job_id, fingerprint):
    try:
        return fingerprint in _advised_marker(policy, job_id).read_text().split()
    except OSError:
        return False


def _record_advised(policy, job_id, fingerprint):
    path = _advised_marker(policy, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, 'a') as handle:
        handle.write(fingerprint + '\n')


def escalate_to_advisor(policy, heartbeat, advisor_fn, coder_fn=None, task_text=None, log_text=None,
                        loop_detected=None, worker=None, loop_threshold=DEFAULT_LOOP_THRESHOLD):
    """Escalate a stuck coder to the injected advisor and hand its guidance to the resumed coder.

    Signals come from the worker log: repeated error lines, a loop (`detect_looping`, or
    `loop_detected=True` from a diagnosis), or an uncertain-done statement. Detection and the prompt
    reuse `roles.needs_advisor_escalation` and `roles.build_advisor_prompt`. The advisor receives only
    a redacted summary; its guidance is redacted before `coder_fn(job_id, worker, worktree, guidance)`
    runs. This never kills a process, and each distinct escalation reason is marked as advised only
    after guidance was delivered, so a transient advisor failure or empty answer is retried later.
    """
    job_id = str(heartbeat.get('job_id'))
    worker = worker or heartbeat.get('worker')
    # Redact complete records first: summaries and error lines are selected from redacted text only.
    text = _redact_log(_read_log_tail(heartbeat) if log_text is None else str(log_text))
    if loop_detected is None:
        loop_detected = detect_looping(text, threshold=loop_threshold)[0]
    errors = extract_error_lines(text)
    decision = roles.needs_advisor_escalation(
        errors=errors, loop_detected=bool(loop_detected), uncertain_done=detect_uncertain_done(text))
    result = {'job_id': job_id, 'worker': worker, 'escalated': False,
              'reason': decision['reason'], 'guidance': None, 'coder_result': None}
    if not decision['escalate'] or advisor_fn is None:
        return result
    reason = _scrub(decision['reason'])
    result['reason'] = reason
    fingerprint = hashlib.sha256(reason.encode()).hexdigest()[:16]
    if _already_advised(policy, job_id, fingerprint):
        result['skipped'] = 'already_advised'
        return result

    prompt = roles.build_advisor_prompt(
        _scrub(task_text if task_text is not None else heartbeat.get('task') or ''),
        summarize_transcript(text),
        errors[-5:],
    )
    result['escalated'] = True
    try:
        answer = advisor_fn(prompt)
    except Exception as exc:  # an advisor failure must not take the watchdog down
        result['advisor_error'] = _scrub(f'{type(exc).__name__}: {exc}')[:300]
        return result
    guidance = _scrub(answer).strip()
    if not guidance:
        result['advisor_error'] = 'empty advisor answer'
        return result
    result['guidance'] = guidance
    if coder_fn is not None:
        result['coder_result'] = coder_fn(job_id, worker, heartbeat.get('worktree'), guidance)
    # Record delivery only now: a failed or empty advisor answer above leaves the signal retryable.
    _record_advised(policy, job_id, fingerprint)
    return result


def inspect_job(policy, heartbeat, now=None, changed_paths_fn=None, stall_seconds=DEFAULT_STALL_SECONDS,
                loop_threshold=DEFAULT_LOOP_THRESHOLD):
    """Inspect one running job's heartbeat, output log, and worktree diff.

    Returns `{'job_id', 'worker', 'status': 'healthy'|'stalled'|'looping'|'drifting'|'infra_failure', 'detail'}`.
    """
    now_dt = _parse_ts(now) or datetime.now(timezone.utc)
    job_id = heartbeat.get('job_id')
    worker = heartbeat.get('worker')
    hb_ts = _parse_ts(heartbeat.get('updated_at'))
    log_path = Path(heartbeat.get('log_path') or '/nonexistent')
    log_text = ''
    if log_path.is_file():
        try:
            log_text = log_path.read_text(errors='replace')[-8000:]
            mtime = datetime.fromtimestamp(log_path.stat().st_mtime, tz=timezone.utc)
            if hb_ts is None or mtime > hb_ts:
                hb_ts = mtime
        except OSError:
            pass

    quota_re = re.compile(policy['run_task']['quota_error_pattern'])
    if log_text and (td.AUTH_ERROR.search(log_text) or quota_re.search(log_text)):
        kind = 'auth_expired' if td.AUTH_ERROR.search(log_text) else 'quota_exhausted'
        return {'job_id': job_id, 'worker': worker, 'status': 'infra_failure', 'detail': kind}

    looping, line = detect_looping(log_text, threshold=loop_threshold)
    if looping:
        return {'job_id': job_id, 'worker': worker, 'status': 'looping', 'detail': line}

    worktree = heartbeat.get('worktree')
    allowed = heartbeat.get('allowed_paths')
    if allowed and worktree and Path(worktree).is_dir():
        if changed_paths_fn is None:
            from . import job_dispatch
            changed_paths_fn = job_dispatch.changed_paths
        changed = changed_paths_fn(Path(worktree))
        drifting, outside = detect_drifting(changed, allowed)
        if drifting:
            return {'job_id': job_id, 'worker': worker, 'status': 'drifting',
                    'detail': 'out_of_scope: ' + ', '.join(outside)}

    if hb_ts is not None and (now_dt - hb_ts).total_seconds() >= float(stall_seconds):
        elapsed = round((now_dt - hb_ts).total_seconds(), 1)
        return {'job_id': job_id, 'worker': worker, 'status': 'stalled',
                'detail': f'no heartbeat or log output for {elapsed}s'}

    return {'job_id': job_id, 'worker': worker, 'status': 'healthy', 'detail': None}


def recover_job(policy, heartbeat, diagnosis, select_fn=None, kill_fn=None, re_runner=None,
                advisor_fn=None, coder_fn=None):
    """Kill the stuck worker (preserving worktree/logs), reassign to next eligible worker, or alert human.

    With `advisor_fn` and `coder_fn`, an escalation-worthy log (see `escalate_to_advisor`) is first sent
    to the advisor, and the reassigned worker is resumed through `coder_fn` with the guidance instead
    of the plain `re_runner`.
    """
    job_id = heartbeat.get('job_id')
    failed_worker = heartbeat.get('worker')
    pid = heartbeat.get('pid')
    if pid:
        killer = kill_fn or (lambda p: td._kill_group(p, signal.SIGTERM))
        killer(pid)

    sel = (select_fn or (lambda: selection.select(0, policy=policy, cached_only=True)))()
    eligible = [w for w in (sel.get('eligible') or []) if w != failed_worker and w != config.ORCHESTRATOR]
    next_worker = eligible[0] if eligible else None
    action = 'reassigned' if next_worker else 'human_attention_required'
    reassigned_result = None
    advice = None
    if next_worker and advisor_fn is not None and coder_fn is not None:
        advice = escalate_to_advisor(
            policy, heartbeat, advisor_fn, coder_fn=coder_fn, worker=next_worker,
            loop_detected=diagnosis.get('status') == 'looping' or None,
        )
        if advice.get('guidance'):
            reassigned_result = advice['coder_result']
    if next_worker and re_runner is not None and not (advice and advice.get('guidance')):
        reassigned_result = re_runner(job_id, next_worker, heartbeat.get('worktree'))
    if not next_worker:
        alerts.raise_alert(
            policy,
            f'watchdog:{job_id}:{diagnosis["status"]}',
            'watchdog',
            f"Watchdog stopped {job_id} ({failed_worker}, {diagnosis['status']}): no eligible worker left for reassignment",
            worker=failed_worker,
            level='warn',
        )
    return {
        'job_id': job_id,
        'stopped_worker': failed_worker,
        'status': diagnosis['status'],
        'detail': diagnosis.get('detail'),
        'action': action,
        'next_worker': next_worker,
        'worktree_preserved': True,
        'reassigned_result': reassigned_result,
        'advisor': advice,
    }


def check_all(policy=None, now=None, stall_seconds=DEFAULT_STALL_SECONDS, loop_threshold=DEFAULT_LOOP_THRESHOLD,
              recover=False, select_fn=None, kill_fn=None, re_runner=None, advisor_fn=None, coder_fn=None):
    """Scan all heartbeat files under `<state>/logs/heartbeats/` and optionally recover unhealthy jobs.

    With `advisor_fn`, healthy (or, without `recover`, looping) jobs whose logs show repeated errors,
    a loop, or an uncertain-done signal are escalated to the advisor without being killed; recovered
    jobs escalate inside `recover_job`. Every escalation that reached the advisor is in `escalations`.
    """
    policy = policy or config.load_policy()
    directory = heartbeats_dir(policy)
    files = sorted(directory.glob('*.json')) if directory.is_dir() else []
    checked, actions, escalations = [], [], []
    for path in files:
        try:
            hb = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        diag = inspect_job(policy, hb, now=now, stall_seconds=stall_seconds, loop_threshold=loop_threshold)
        checked.append(diag)
        if recover and diag['status'] != 'healthy':
            action = recover_job(policy, hb, diag, select_fn=select_fn, kill_fn=kill_fn, re_runner=re_runner,
                                 advisor_fn=advisor_fn, coder_fn=coder_fn)
            actions.append(action)
            if action.get('advisor') and action['advisor']['escalated']:
                escalations.append(action['advisor'])
        elif advisor_fn is not None and diag['status'] in ('healthy', 'looping'):
            advice = escalate_to_advisor(policy, hb, advisor_fn, coder_fn=coder_fn,
                                         loop_detected=diag['status'] == 'looping' or None,
                                         loop_threshold=loop_threshold)
            if advice['escalated']:
                escalations.append(advice)
    return {'checked': checked, 'actions': actions, 'escalations': escalations,
            'ok': all(c['status'] == 'healthy' for c in checked)}
