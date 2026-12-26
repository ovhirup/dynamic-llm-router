"""Policy-diff proposals with a human-approval gate for DLR governance files (#524).

An agent proposes a change to a JSON governance file (repos.json, routing/pacing thresholds,
protected_paths, gate settings) as a proposed copy of that file. `diff_files` computes a
deterministic structural diff grouped into Added / Changed / Removed leaves and a canonical
`diff_sha256`. Nothing is written until `apply_proposal` sees an approval record a human created
for that exact hash, unused and unexpired. Apply consumes the approval, keeps a timestamped
`.bak` backup and replaces the file atomically.

Read-only by default: `diff` and `approve` never touch the policy file. Rendered output
(human and JSON) redacts sensitive fields, secret-shaped strings and caller-supplied private
terms. Sensitive files (private terms, .env, keys) are refused before they are read.

Command line: python -m llm_router.policy_diff {diff,approve,apply} ...
"""
import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

from . import security

REDACTED = security.REDACTED
DEFAULT_TTL_SECONDS = 15 * 60
MAX_TTL_SECONDS = 24 * 60 * 60

# A key segment naming a credential. Segment-bounded so `max_tokens` or `keyboard` stay visible.
SENSITIVE_KEY = re.compile(
    r'(?i)(?:^|[_\-.])(?:secret|secrets|token|password|passwd|passphrase|credential|credentials|auth|'
    r'api[_\-]?key|apikey|key|private[_\-]?key|access[_\-]?key|private[_\-]?terms|cookie|session)(?:$|[_\-.])')
SENSITIVE_FILE = re.compile(
    r'(?i)^(?:private_terms(?:\..*)?|\.env(?:\..*)?|.*\.(?:pem|key|p12|pfx)|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|'
    r'credentials(?:\.json)?|\.netrc|\.npmrc|\.pypirc)$')


class PolicyError(ValueError):
    """The policy files cannot be diffed (unreadable, not JSON, or sensitive)."""


class ApprovalError(PermissionError):
    """Apply was refused; `reason` is a stable code (missing, invalid, used, expired, hash_mismatch, no_changes)."""

    def __init__(self, reason, message):
        super().__init__(f'{reason}: {message}')
        self.reason = reason


# ---------------------------------------------------------------- loading and diffing

def _check_path(path):
    path = Path(path)
    if SENSITIVE_FILE.match(path.name):
        raise PolicyError(f'refusing sensitive file: {path.name}')
    return path


def _load(path):
    """Return (raw bytes, parsed JSON). A missing file is an empty policy (proposal creates it)."""
    path = _check_path(path)
    if not path.exists():
        return b'', {}
    raw = path.read_bytes()
    try:
        return raw, json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PolicyError(f'{path.name} is not valid JSON: {exc.__class__.__name__}') from None


def _escape(segment):
    return str(segment).replace('~', '~0').replace('/', '~1')


def _flatten(value, prefix=''):
    """Map JSON-pointer paths to leaf values. Objects recurse; lists and scalars are leaves."""
    if isinstance(value, dict) and value:
        out = {}
        for key, item in value.items():
            out.update(_flatten(item, f'{prefix}/{_escape(key)}'))
        return out
    return {prefix or '/': value}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def compute_diff(current, proposed):
    """Structural diff of two parsed policies plus its canonical diff_sha256.

    The hash covers the unredacted changes, so any change to the proposal (including to a
    sensitive value) yields a different hash."""
    before, after = _flatten(current), _flatten(proposed)
    added = [{'path': p, 'value': after[p]} for p in sorted(after.keys() - before.keys())]
    removed = [{'path': p, 'value': before[p]} for p in sorted(before.keys() - after.keys())]
    changed = [{'path': p, 'old': before[p], 'new': after[p]} for p in sorted(before.keys() & after.keys())
               if _canonical(before[p]) != _canonical(after[p])]
    body = {'added': added, 'changed': changed, 'removed': removed}
    return dict(body, diff_sha256=hashlib.sha256(_canonical(body).encode('utf-8')).hexdigest())


def diff_files(current_path, proposed_path, terms=()):
    """Diff two JSON policy files. Read-only. Returns the raw diff; render it to redact."""
    _check_path(current_path)
    _check_path(proposed_path)
    current_raw, current = _load(current_path)
    proposed_raw, proposed = _load(proposed_path)
    result = compute_diff(current, proposed)
    result.update(current=Path(current_path).name, proposed=Path(proposed_path).name,
                  terms=tuple(t for t in terms or () if t))
    result['_proposed_raw'] = proposed_raw
    return result


# ---------------------------------------------------------------- redaction and rendering

def _is_sensitive_path(path):
    return any(SENSITIVE_KEY.search(seg.replace('~1', '/').replace('~0', '~')) for seg in path.split('/') if seg)


def _mask_terms(text, terms):
    for term in terms:
        text = re.sub(re.escape(term), REDACTED, text, flags=re.I)
    return text


def redact_value(value, terms=()):
    """Copy of value with sensitive keys, secret-shaped strings and private terms masked."""
    if isinstance(value, dict):
        return {_mask_terms(str(k), terms): REDACTED if SENSITIVE_KEY.search(str(k)) else redact_value(v, terms)
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v, terms) for v in value]
    if isinstance(value, str):
        return _mask_terms(security.redact(value), terms)
    return value


def redacted_view(result):
    """The diff as a JSON-safe dict with every value redacted. Paths stay visible (term-masked)."""
    terms = result.get('terms', ())

    def leaf(path, value):
        return REDACTED if _is_sensitive_path(path) else redact_value(value, terms)

    view = {
        'current': _mask_terms(result.get('current', ''), terms),
        'proposed': _mask_terms(result.get('proposed', ''), terms),
        'diff_sha256': result['diff_sha256'],
        'added': [{'path': _mask_terms(e['path'], terms), 'value': leaf(e['path'], e['value'])}
                  for e in result['added']],
        'changed': [{'path': _mask_terms(e['path'], terms), 'old': leaf(e['path'], e['old']),
                     'new': leaf(e['path'], e['new'])} for e in result['changed']],
        'removed': [{'path': _mask_terms(e['path'], terms), 'value': leaf(e['path'], e['value'])}
                    for e in result['removed']],
    }
    return view


def render_json(result):
    return json.dumps(redacted_view(result), sort_keys=True, indent=2, ensure_ascii=False)


def _show(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def render_human(result):
    view = redacted_view(result)
    lines = [f"Policy diff: {view['current']} -> {view['proposed']}", f"diff_sha256: {view['diff_sha256']}"]
    lines.append(f"Added ({len(view['added'])}):")
    lines += [f"  + {e['path']} = {_show(e['value'])}" for e in view['added']]
    lines.append(f"Changed ({len(view['changed'])}):")
    lines += [f"  ~ {e['path']}: {_show(e['old'])} -> {_show(e['new'])}" for e in view['changed']]
    lines.append(f"Removed ({len(view['removed'])}):")
    lines += [f"  - {e['path']} = {_show(e['value'])}" for e in view['removed']]
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- approval records

def _target_id(path):
    return str(Path(path).resolve())


def create_approval(diff_sha256, approver, target, ttl_seconds=DEFAULT_TTL_SECONDS, now=None):
    """A single-use approval bound to one diff_sha256 and one target file. A human runs this.

    Not cryptographically authenticated: whoever can write the record file can forge it. Keep
    approval records where the proposing agent cannot write (see docs/policy-diff.md)."""
    if not re.fullmatch(r'[0-9a-f]{64}', str(diff_sha256 or '')):
        raise ApprovalError('invalid', 'diff_sha256 must be 64 lowercase hex characters')
    if not str(approver or '').strip():
        raise ApprovalError('invalid', 'approver is required')
    ttl = int(ttl_seconds)
    if ttl <= 0 or ttl > MAX_TTL_SECONDS:
        raise ApprovalError('invalid', f'ttl_seconds must be between 1 and {MAX_TTL_SECONDS}')
    now = time.time() if now is None else float(now)
    return {'diff_sha256': diff_sha256, 'approver': str(approver).strip(), 'target': _target_id(target),
            'created_at': now, 'expires_at': now + ttl, 'used': False, 'used_at': None}


def _atomic_write(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_approval(path, record):
    _atomic_write(path, (json.dumps(record, sort_keys=True, indent=2) + '\n').encode('utf-8'))


def _read_approval(path):
    path = Path(path)
    if not path.exists():
        raise ApprovalError('missing', 'no approval record')
    try:
        record = json.loads(path.read_text())
    except ValueError:
        raise ApprovalError('invalid', 'approval record is not JSON') from None
    number = (int, float)
    if not isinstance(record, dict) or not isinstance(record.get('diff_sha256'), str) \
            or not isinstance(record.get('expires_at'), number) or isinstance(record.get('expires_at'), bool) \
            or not isinstance(record.get('created_at'), number) or isinstance(record.get('created_at'), bool) \
            or not isinstance(record.get('target'), str) or not record.get('approver'):
        raise ApprovalError('invalid', 'approval record is malformed')
    lifetime = float(record['expires_at']) - float(record['created_at'])
    if lifetime <= 0 or lifetime > MAX_TTL_SECONDS:
        raise ApprovalError('invalid', f'approval lifetime must be between 1 and {MAX_TTL_SECONDS} seconds')
    return record


def _backup_path(path, now):
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    candidate = path.with_name(f'{path.name}.{stamp}.bak')
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f'{path.name}.{stamp}.{counter}.bak')
        counter += 1
    return candidate


def apply_proposal(current_path, proposed_path, approval_path, now=None):
    """Write the proposal over the current file only under a matching, unused, unexpired approval.

    Order: validate the approval, recompute the diff from the files on disk and compare hashes,
    consume the approval (so a crash can never leave it replayable), back up the current file,
    then atomically replace it with the exact proposed bytes that were hashed."""
    now = time.time() if now is None else float(now)
    current_path = _check_path(current_path)
    record = _read_approval(approval_path)
    if record.get('used'):
        raise ApprovalError('used', 'approval was already consumed')
    if record['target'] != _target_id(current_path):
        raise ApprovalError('invalid', 'approval is for a different target file')
    if now < float(record['created_at']) or now >= float(record['expires_at']):
        raise ApprovalError('expired', 'approval has expired')
    result = diff_files(current_path, proposed_path)
    if not hmac.compare_digest(result['diff_sha256'], record['diff_sha256']):
        raise ApprovalError('hash_mismatch', 'files no longer match the approved diff')
    if not (result['added'] or result['changed'] or result['removed']):
        raise ApprovalError('no_changes', 'proposal makes no changes')

    record.update(used=True, used_at=now)
    write_approval(approval_path, record)
    backup = None
    if current_path.exists():
        backup = _backup_path(current_path, now)
        shutil.copy2(current_path, backup)
    _atomic_write(current_path, result['_proposed_raw'])
    return {'status': 'applied', 'diff_sha256': result['diff_sha256'], 'path': str(current_path),
            'backup': str(backup) if backup else None,
            'counts': {k: len(result[k]) for k in ('added', 'changed', 'removed')}}


# ---------------------------------------------------------------- command line

def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m llm_router.policy_diff',
                                     description='Propose, approve and apply DLR policy changes as one diff.')
    sub = parser.add_subparsers(dest='command', required=True)
    d = sub.add_parser('diff', help='show the structural diff (read-only)')
    d.add_argument('current')
    d.add_argument('proposed')
    d.add_argument('--json', action='store_true')
    a = sub.add_parser('approve', help='record human approval for one exact diff_sha256')
    a.add_argument('current')
    a.add_argument('proposed')
    a.add_argument('--sha', required=True, help='the diff_sha256 the human reviewed')
    a.add_argument('--approver', required=True)
    a.add_argument('--out', required=True, help='approval record path')
    a.add_argument('--ttl', type=int, default=DEFAULT_TTL_SECONDS)
    p = sub.add_parser('apply', help='apply under a valid approval (writes the policy file)')
    p.add_argument('current')
    p.add_argument('proposed')
    p.add_argument('--approval', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'diff':
            result = diff_files(args.current, args.proposed)
            sys.stdout.write(render_json(result) + '\n' if args.json else render_human(result))
            return 0
        if args.command == 'approve':
            result = diff_files(args.current, args.proposed)
            if not hmac.compare_digest(result['diff_sha256'], args.sha):
                raise ApprovalError('hash_mismatch', 'the reviewed sha does not match the current diff')
            write_approval(args.out, create_approval(args.sha, args.approver, args.current, args.ttl))
            sys.stdout.write(f"approved {args.sha} (expires in {args.ttl}s)\n")
            return 0
        outcome = apply_proposal(args.current, args.proposed, args.approval)
        sys.stdout.write(json.dumps(outcome, sort_keys=True) + '\n')
        return 0
    except (PolicyError, ApprovalError) as exc:
        sys.stderr.write(f'policy_diff: {exc}\n')
        return 2


if __name__ == '__main__':
    sys.exit(main())
