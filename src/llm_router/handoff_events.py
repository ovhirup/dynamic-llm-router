"""Handoff events (#543): structured JSON Lines events that external coordinators can tail.

Two kinds of line go to one append-only file:

- Job events, emitted the moment a job ends blocked, failed, refused, or exits without a result
  (`job_blocked`, `job_failed`, `job_refused`, `job_no_result`). Each carries the job id, unit id,
  exit code, status, a sanitized reason and `retry_allowed`.
- Completion-hook events: `pr_opened`, `ci_green`, `pr_merged`.

Reasons pass through `security.redact` and lose absolute local paths. Emission is
best-effort: every public emit function swallows its own errors and never changes a job result.
A job refused by a safety, permission or leak-check control has `retry_allowed: false`; callers
must not retry it automatically.

`emit_job_result` is the callable a job_dispatch hook (#545) wires in; overnight_runner and
wave_runner call it where they observe job results.
"""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import config, security

SCHEMA = 'llm-router.handoff-event/1'
DEFAULT_PATH = 'logs/handoff-events.jsonl'
MAX_REASON = 500
COMPLETION_KINDS = ('pr_opened', 'ci_green', 'pr_merged')
JOB_EVENTS = {'failed': 'job_failed', 'blocked': 'job_blocked', 'refused': 'job_refused',
              'no_result': 'job_no_result'}
SAFETY_STATUSES = frozenset({'refused', 'leak_blocked', 'permission_denied', 'safety_refused'})
SAFETY_PREFIXES = ('blocked_leak', 'blocked_permission', 'blocked_safety', 'refused_',
                   'blocked_by_leak', 'blocked_by_permission', 'blocked_by_safety')
BLOCKED_STATUSES = frozenset({'blocked', 'no_tests', 'diff_out_of_scope', 'handoff_to_orchestrator',
                              'review_rejected', 'blocked_by_dependency'})
FAILED_STATUSES = frozenset({'failed', 'error', 'timeout', 'crashed'})
SUCCESS_STATUSES = frozenset({'committed', 'finished', 'ok', 'adopted_retained_output',
                              'retained_after_timeout'})
_LOCAL_PATH = re.compile(
    r'file:///[^\s\"\'<>),;]+|(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"\'<>),;]+'
    r'|/(?:Users|home|private|var|tmp|Volumes)/[^\s\"\'<>),;]+'
    r'|(?<![\w:/])/(?!/)[^\s\"\'<>),;]+')
_REFUSAL_REASON = re.compile(
    r'permission denied|operation not permitted|(?:safety|permission|leak[-_ ]check|privacy)'
    r'[\w -]*(?:refus|block|denied)', re.I)


def event_path(policy=None):
    """Default event file under the state dir (`run_job.handoff_events_file`)."""
    return config.policy_path(policy or {}, 'run_job', 'handoff_events_file', DEFAULT_PATH)


def sanitize_reason(text, limit=MAX_REASON):
    """Redacted, single-line, home-path-free, bounded reason text."""
    text = security.redact(str(text or ''))
    text = _LOCAL_PATH.sub('[local-path]', str(text or ''))
    text = ' '.join(text.split())
    return text[:limit]


def _text(value):
    return sanitize_reason(value)


def _explicit_refusal_text(result):
    """Reason fields set by the runner; stderr is excluded (it may echo shell permission errors)."""
    if not isinstance(result, dict):
        return ''
    attempts = result.get('attempts') or []
    last = attempts[-1] if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict) else {}
    return (_text(result.get('reason')) or _text(result.get('failure_reason'))
            or _text(last.get('failure_reason')) or _text(last.get('error'))
            or _text(result.get('error')))


def is_safety_refusal(result):
    """True when a safety, permission or leak-check control refused the job."""
    if not isinstance(result, dict):
        return False
    if result.get('safety_refusal'):
        return True
    status = _text(result.get('status')).lower()
    if status in SAFETY_STATUSES or status.startswith(SAFETY_PREFIXES):
        return True
    explicit = _explicit_refusal_text(result)
    return bool(explicit and _REFUSAL_REASON.search(explicit))


def classify(result):
    """'failed' | 'blocked' | 'refused' | 'no_result', or None for success or a still-running job."""
    if not isinstance(result, dict):
        return 'no_result'
    if is_safety_refusal(result):
        return 'refused'
    status = _text(result.get('status')).lower()
    if status == 'no_result':
        return 'no_result'
    if status in SUCCESS_STATUSES or (not status and result.get('ok') is True):
        return None
    if status in BLOCKED_STATUSES or status.startswith('blocked_'):
        return 'blocked'
    if (status in FAILED_STATUSES or status.endswith('_failed')
            or (status and result.get('ok') is False)):
        return 'failed'
    if status:
        if status in ('pending', 'running', 'started', 'queued'):
            return None
        return 'no_result' if _exit_code(result) is not None or result.get('finished_at') else None
    code = _exit_code(result)
    if code is not None or result.get('finished_at') or result.get('ok') is False:
        return 'no_result'
    if result.get('pid') is not None:
        return None
    return 'no_result'


def retry_allowed(result):
    """Failed and no-result jobs may be retried; safety refusals, blocks and successes may not."""
    return classify(result) in ('failed', 'no_result')


def _exit_code(result):
    for key in ('exit_code', 'returncode', 'rc'):
        value = result.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    attempts = result.get('attempts')
    if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict):
        last = attempts[-1]
        for key in ('exit_code', 'returncode', 'rc'):
            value = last.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _reason(result, kind):
    if not isinstance(result, dict):
        return 'job exited without a result'
    attempts = result.get('attempts') or []
    last = attempts[-1] if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict) else {}
    reason = (_text(result.get('reason')) or _text(result.get('failure_reason'))
              or _text(last.get('failure_reason')) or _text(last.get('error'))
              or _text(result.get('stderr_tail')) or _text(result.get('stderr'))[-MAX_REASON:]
              or _text(result.get('error')))
    if reason:
        return reason
    code = _exit_code(result)
    if kind == 'no_result':
        return f'job exited with code {code} without a result' if code is not None else 'job exited without a result'
    return _text(result.get('status')) or kind


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def build_job_event(result, *, job_id=None, unit_id=None, exit_code=None, source=''):
    """The job event dict for a terminal non-success result, or None."""
    kind = classify(result)
    if kind is None:
        return None
    data = result if isinstance(result, dict) else {}
    code = exit_code if exit_code is not None else _exit_code(data)
    return {
        'schema': SCHEMA, 'event': JOB_EVENTS[kind], 'ts': _now(), 'source': _text(source),
        'job_id': _text(job_id or data.get('job_id')) or None,
        'unit_id': _text(unit_id or data.get('unit_id') or data.get('id')) or None,
        'exit_code': code, 'status': kind if kind == 'no_result' else (_text(data.get('status')) or kind),
        'reason': sanitize_reason(_reason(result, kind)),
        'retry_allowed': kind in ('failed', 'no_result'),
    }


def emit(path, event):
    """Append one JSON line. Returns True on success; never raises."""
    if path is None:
        return False
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(security.redact_obj(event), sort_keys=True) + '\n'
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            data = line.encode('utf-8')
            # One append syscall per line keeps concurrent coordinators' records together.
            if os.write(fd, data) != len(data):
                return False
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def emit_job_result(path, result, *, job_id=None, unit_id=None, exit_code=None, source=''):
    """Emit a job event now if `result` ended blocked, failed, refused or without a result.

    Returns the event written, else None. Never raises and never changes `result`."""
    try:
        if path is None:
            return None
        event = build_job_event(result, job_id=job_id, unit_id=unit_id, exit_code=exit_code, source=source)
        if event is None:
            return None
        return event if emit(path, event) else None
    except Exception:
        return None


def notify_job_result(result, *, path=None, policy=None, **metadata):
    """Runner hook using the default event file unless a path was supplied; never raises."""
    try:
        return emit_job_result(path if path is not None else event_path(policy), result, **metadata)
    except Exception:
        return None


def emit_completion(path, kind, *, job_id=None, unit_id=None, pr_number=None, url=None,
                    head_sha=None, source=''):
    """Completion hook: emit `pr_opened`, `ci_green` or `pr_merged`. Unknown kinds raise ValueError;
    write failures return None and never raise."""
    if kind not in COMPLETION_KINDS:
        raise ValueError(f'unknown completion event {kind!r}')
    try:
        event = {'schema': SCHEMA, 'event': kind, 'ts': _now(), 'source': _text(source),
                 'job_id': _text(job_id) or None, 'unit_id': _text(unit_id) or None,
                 'pr_number': pr_number, 'url': _text(url) or None, 'head_sha': _text(head_sha) or None}
        return event if emit(path, event) else None
    except Exception:
        return None


def tail_events(path, offset=0):
    """(events, new_offset): parsed lines appended after byte `offset`. A missing file is ([], 0)."""
    try:
        with open(path, 'rb') as handle:
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return [], 0
    complete = data[:data.rfind(b'\n') + 1]
    events = []
    for line in complete.decode('utf-8', 'replace').splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events, offset + len(complete)
