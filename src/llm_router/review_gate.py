"""Independent review ledger per exact head (#580).

Records every stronger-model / lane review verdict for a job head. Merge and CI refuse while any
rejection at that exact head is unresolved (another reviewer's approval does not clear it). Revision
rounds are counted per GitHub issue across jobs and replacement PRs. Persistent holds on an issue
block merge and CI reruns until cleared.

Never pushes, never merges, never opens a PR.
"""
from datetime import datetime
import fcntl
import hashlib
import json
import os
import re

from . import config, security

VERDICTS = ('approve', 'reject')
DEFAULT_REVISION_ROUND_LIMIT = 2
LEDGER_BYTES = 8 << 20
HOLDS_BYTES = 1 << 20


class Refused(Exception):
    """Review gate blocks merge or CI."""


def _cfg(policy):
    return (policy or {}).get('review_gate') or {}


def _ledger_path(policy):
    return config.policy_path(policy, 'review_gate', 'ledger_file', 'state/review-gate.jsonl')


def _holds_path(policy):
    return config.policy_path(policy, 'review_gate', 'holds_file', 'state/review-holds.json')


def revision_round_limit(policy):
    sched = (policy or {}).get('scheduler') or {}
    if 'revision_round_limit' in sched:
        return max(0, int(sched['revision_round_limit']))
    return max(0, int(_cfg(policy).get('revision_round_limit', DEFAULT_REVISION_ROUND_LIMIT)))


def _read_capped(path, limit):
    from . import pr_gate
    return pr_gate._read_capped(path, limit)


def _load_ledger(policy):
    text = _read_capped(_ledger_path(policy), LEDGER_BYTES)
    if text is None:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _append_ledger(policy, record):
    path = _ledger_path(policy)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps(security.redact_obj(record), sort_keys=True) + '\n')
    os.chmod(path, 0o600)
    return record


def _load_holds(policy):
    text = _read_capped(_holds_path(policy), HOLDS_BYTES)
    if text is None:
        return {}
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_holds(policy, holds):
    path = _holds_path(policy)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(security.redact_obj(holds), indent=2))
    os.chmod(path, 0o600)


def _now_iso(now=None):
    if now is not None:
        return now.astimezone().isoformat(timespec='seconds')
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _issue_key(number):
    return str(int(number))


_TASK_ISSUE_LINE = re.compile(
    r'^\s*(?:Related|Closes|Fixes|Resolves)\s*:?\s*#?(\d+)\s*$', re.I | re.M)
_TASK_ISSUE_HEADER = re.compile(r'^\s*#\s*Issue\s*#(\d+)', re.I | re.M)


def issues_from_task_text(text):
    """GitHub issue numbers referenced in a router task brief."""
    found = []
    for pattern in (_TASK_ISSUE_HEADER, _TASK_ISSUE_LINE):
        for match in pattern.finditer(text or ''):
            found.append(int(match.group(1)))
    return sorted(set(found))


def issue_numbers(job, gate=None):
    """GitHub issue numbers tied to a run-job and optional pr_gate state."""
    issues = []
    job = job or {}
    gate = gate or {}
    for key in ('issues',):
        raw = job.get(key)
        if isinstance(raw, list):
            for item in raw:
                text = str(item).lstrip('#').strip()
                if text.isdigit():
                    issues.append(int(text))
    for key in ('issue',):
        for source in (job, gate):
            value = source.get(key)
            if value is None:
                continue
            text = str(value).lstrip('#').strip()
            if text.isdigit():
                issues.append(int(text))
    return sorted(set(issues))


def revision_rounds(policy, issue, records=None):
    """Count reject verdicts recorded for one issue across every job and PR."""
    if records is None:
        records = _load_ledger(policy)
    key = _issue_key(issue)
    total = 0
    for row in records:
        if row.get('verdict') != 'reject':
            continue
        issues = row.get('issues') or []
        if key in {_issue_key(n) for n in issues}:
            total += 1
    return total


def persistent_hold(policy, issue, holds=None):
    """Return the active hold dict for an issue, or None."""
    holds = _load_holds(policy) if holds is None else holds
    entry = holds.get(_issue_key(issue))
    if not isinstance(entry, dict) or not entry.get('active'):
        return None
    return entry


def set_persistent_hold(policy, issue, reason='', now=None):
    holds = _load_holds(policy)
    holds[_issue_key(issue)] = {'active': True, 'reason': security.redact(reason or ''),
                                 'at': _now_iso(now)}
    _save_holds(policy, holds)
    return holds[_issue_key(issue)]


def clear_persistent_hold(policy, issue):
    holds = _load_holds(policy)
    key = _issue_key(issue)
    if key not in holds:
        return False
    holds.pop(key, None)
    _save_holds(policy, holds)
    return True


def _record_id(record):
    payload = {k: record[k] for k in sorted(record) if k != 'id'}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]


def _resolve_reviewer_rejections(policy, job_id, head, reviewer, stamp):
    """An approve from the same reviewer at the same head resolves that reviewer's open rejection."""
    ledger = _load_ledger(policy)
    path = _ledger_path(policy)
    if not ledger:
        return
    updated = []
    changed = False
    for row in ledger:
        if (row.get('verdict') == 'reject' and not row.get('resolved_at')
                and row.get('job') == job_id and row.get('head') == head
                and row.get('reviewer') == reviewer):
            row = dict(row)
            row['resolved_at'] = stamp
            row['resolved_by'] = reviewer
            changed = True
        updated.append(row)
    if not changed:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(security.redact_obj(r), sort_keys=True) + '\n' for r in updated))
    os.chmod(path, 0o600)


def record(policy, job_id, head, reviewer, verdict, notes='', issues=(), pr_number=None, now=None):
    """Append one independent review verdict bound to the exact head."""
    if verdict not in VERDICTS:
        raise Refused(f'verdict must be one of {VERDICTS}')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', reviewer or ''):
        raise Refused('reviewer identity is required')
    # Ledger keys are not paths: allow a flat job id or one batch/unit pair,
    # but never empty components, traversal, or additional separators.
    if (not re.fullmatch(r'[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?', job_id or '')
            or any(part in ('.', '..') for part in job_id.split('/'))):
        raise Refused('invalid job id')
    if not head:
        raise Refused('head sha is required')
    stamp = _now_iso(now)
    issue_list = sorted({_issue_key(n) for n in (issues or ())})
    record = {'job': job_id, 'head': head, 'reviewer': reviewer, 'verdict': verdict,
              'notes': security.redact((notes or '').strip()[-4000:]),
              'issues': [int(k) for k in issue_list], 'pr_number': pr_number,
              'recorded_at': stamp}
    record['id'] = _record_id(record)
    saved = _append_ledger(policy, record)
    if verdict == 'approve':
        _resolve_reviewer_rejections(policy, job_id, head, reviewer, stamp)
    return saved


def record_job_review(policy, job, verdict, reviewer, notes='', gate=None, now=None):
    """Record a run-job review verdict on the ledger at the reviewed head."""
    job = job or {}
    job_id = job.get('job_id')
    review = job.get('review') or {}
    head = review.get('head') or job.get('commit')
    if not job_id or not head:
        raise Refused('job review recording needs job_id and head')
    issues = issue_numbers(job, gate)
    pr_number = ((gate or {}).get('pr') or {}).get('number')
    return record(policy, job_id, head, reviewer, verdict, notes=notes or review.get('notes') or '',
                  issues=issues, pr_number=pr_number, now=now)


def unresolved_rejections(policy, job_id, head, records=None):
    """Rejections at this exact head that are not resolved (including after another reviewer approved)."""
    if records is None:
        records = _load_ledger(policy)
    return [row for row in records
            if row.get('verdict') == 'reject' and not row.get('resolved_at')
            and row.get('job') == job_id and row.get('head') == head]


def head_status(policy, job, head, gate=None, records=None, holds=None):
    """Whether merge/CI may proceed for this head; explains the first blocker."""
    job = job or {}
    gate = gate or {}
    issues = issue_numbers(job, gate)
    if records is None:
        records = _load_ledger(policy)
    if holds is None:
        holds = _load_holds(policy)
    job_id = job.get('job_id')
    for issue in issues:
        hold = persistent_hold(policy, issue, holds)
        if hold:
            return {'ok': False, 'why': f'issue #{issue} is on persistent hold',
                    'hold': {'issue': issue, 'reason': hold.get('reason') or ''}}
        limit = revision_round_limit(policy)
        count = revision_rounds(policy, issue, records)
        if limit and count >= limit:
            return {'ok': False, 'why': f'issue #{issue} reached the {limit}-round revision limit ({count} rejections)',
                    'revision_rounds': count, 'revision_round_limit': limit}
    open_rejects = unresolved_rejections(policy, job_id, head, records) if job_id and head else []
    if open_rejects:
        reviewers = ', '.join(sorted({r.get('reviewer') or '?' for r in open_rejects}))
        return {'ok': False, 'why': f'unresolved rejection at {head[:10]} from {reviewers}',
                'unresolved_rejections': len(open_rejects)}
    return {'ok': True, 'why': 'clear', 'issues': issues}


def require_head_clear(policy, job, head, gate=None):
    """Refuse when merge or CI would ignore an unresolved rejection, hold, or round limit."""
    status = head_status(policy, job, head, gate=gate)
    if not status['ok']:
        raise Refused(status['why'])
    return status


__all__ = ['Refused', 'VERDICTS', 'revision_round_limit', 'revision_rounds', 'persistent_hold',
           'set_persistent_hold', 'clear_persistent_hold', 'issues_from_task_text', 'issue_numbers',
           'record', 'record_job_review', 'unresolved_rejections', 'head_status', 'require_head_clear']
