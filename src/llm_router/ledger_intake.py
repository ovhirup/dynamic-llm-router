"""Ledger intake (#550): pick up approved jobs from an external coordination ledger, write results back.

The ledger is an append-only JSONL file another tool maintains. This module never polls:
`scheduler.ledger_tick` exposes one pass for an existing tick caller, whose integration is still
required. The feature stays off unless `scheduler.ledger.enabled` is set.

Record types read from the ledger:
- job:    {'type': 'job', 'issue', 'revision', 'approval': {'owner', 'revision', 'sig'}, 'owner'?,
           'held'?, 'depends_on'?}
- revoke: {'type': 'revoke', 'issue', 'revision'}      withdraws an approval
- hold:   {'type': 'hold', 'issue'}                      holds an issue (and everything depending on it)
- pickup: {'type': 'pickup', 'issue', 'revision', 'owner', 'token'}   an assigned owner confirms
Records written back are {'type': 'event', 'id', 'kind', ...} with stable ids, so writes are idempotent.

Claims live in a local durable store (one per issue@revision, fencing token, atomic replace) and are
saved before any worker starts.
"""
import fcntl
import hashlib
import hmac
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import security

ACTIVE = {'claimed', 'offered', 'starting', 'started', 'running', 'finished', 'blocked', 'unknown'}
JOB_STATES = {'running', 'finished', 'failed'}
RESULT_STATUS = {'completion': 'finished', 'failure': 'failed', 'blocker': 'blocked'}
ESCALATE = {'failure', 'blocker'}
FIELDS = {'completion': ('branch', 'commit', 'pr', 'tests'), 'failure': ('reason',),
          'blocker': ('reason',)}
QUIET_CHANNELS = {'ledger', 'memory'}
PICKUP_TIMEOUT = timedelta(minutes=30)


def sign(material, record, owner):
    """HMAC-SHA256 over a canonical, type-preserving encoding of the whole job record (minus `approval`)
    and the approver, so no field (revision, owner, depends_on, ...) can change after approval."""
    body = {k: v for k, v in record.items() if k != 'approval'}
    payload = json.dumps({'job': body, 'approver': owner}, sort_keys=True, separators=(',', ':'))
    return hmac.new(material, payload.encode(), hashlib.sha256).hexdigest()


def _same(a, b):
    """Identifiers compare in one canonical form, so 1 and '1' cannot dodge a revoke, hold or claim."""
    return a is not None and b is not None and str(a) == str(b)


def event_id(kind, issue, revision, token):
    return hashlib.sha256(f'{kind}:{issue}:{revision}:{token}'.encode()).hexdigest()[:16]


@contextmanager
def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(f'{path}.lock', 'a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class Ledger:
    """Append-only JSONL ledger; malformed lines are ignored."""

    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        try:
            lines = self.path.read_text().splitlines()
        except FileNotFoundError:
            return []
        records = []
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
        return records

    def events(self):
        return [r for r in self.read() if r.get('type') == 'event']

    def append(self, record):
        with _locked(self.path), self.path.open('a') as handle:
            handle.write(json.dumps(record, sort_keys=True) + '\n')
            handle.flush()
            os.fsync(handle.fileno())

    def append_event(self, event):
        """Append once per stable id; returns (stored_event, created)."""
        with _locked(self.path):
            for existing in self.events():
                if existing.get('id') == event['id']:
                    return existing, False
            with self.path.open('a') as handle:
                handle.write(json.dumps(event, sort_keys=True) + '\n')
                handle.flush()
                os.fsync(handle.fileno())
        return event, True


class ClaimStore:
    """Durable claims keyed issue@revision with a monotonically increasing fencing token."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self):
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {'next_token': 1, 'claims': {}}

    def _save(self, data):
        tmp = self.path.with_suffix(self.path.suffix + '.tmp')
        with tmp.open('w') as handle:
            json.dump(data, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def all(self):
        return self._load()['claims']

    def get(self, issue, revision):
        return self.all().get(f'{issue}@{revision}')

    def for_issue(self, issue):
        return [c for c in self.all().values() if _same(c['issue'], issue)]

    def claim(self, issue, revision, owner, now, status='claimed'):
        """Create the claim and return it, or None if one already exists (another tick won)."""
        with _locked(self.path):
            data = self._load()
            key = f'{issue}@{revision}'
            if key in data['claims']:
                return None
            claim = {'issue': issue, 'revision': revision, 'owner': owner, 'status': status,
                     'token': data['next_token'], 'job_id': None, 'updated_at': now.isoformat()}
            data['next_token'] += 1
            data['claims'][key] = claim
            self._save(data)
            return claim

    def update(self, issue, revision, token=None, new_token=False, expected_status=None,
               expected_owner=None, **fields):
        """Compare and update under one lock; token, status and owner checks fence stale ticks."""
        with _locked(self.path):
            data = self._load()
            claim = data['claims'].get(f'{issue}@{revision}')
            if claim is None or (token is not None and claim['token'] != token):
                return None
            if expected_status is not None and claim['status'] not in expected_status:
                return None
            if expected_owner is not None and claim['owner'] != expected_owner:
                return None
            if new_token:
                claim['token'] = data['next_token']
                data['next_token'] += 1
            claim.update(fields)
            self._save(data)
            return claim

    def can_start(self, issue, revision, owner, token):
        """Advisory only: launch must use reserve_start's atomic transition."""
        claim = self.get(issue, revision)
        return bool(claim) and claim['owner'] == owner and claim['token'] == token \
            and claim['status'] in ('claimed', 'offered')

    def reserve_start(self, issue, revision, owner, token, now):
        """Durably reserve the single launch before invoking any worker callback."""
        return self.update(issue, revision, token=token, expected_owner=owner,
                           expected_status=('claimed', 'offered'), status='starting',
                           updated_at=now.isoformat())

    def reconcile(self, known_jobs):
        """After a restart: match in-flight claims to real job ids; anything unmatched becomes unknown."""
        for claim in list(self.all().values()):
            if claim['status'] not in ('claimed', 'starting', 'started', 'running'):
                continue
            state = known_jobs.get(claim['job_id']) if claim['job_id'] else None
            status = state if state in JOB_STATES else 'unknown'
            if status != claim['status']:
                self.update(claim['issue'], claim['revision'], token=claim['token'],
                            expected_status=(claim['status'],), status=status)


def _latest_jobs(records):
    jobs = {}
    for record in records:
        if record.get('type') == 'job' and 'issue' in record and 'revision' in record:
            jobs[(record['issue'], record['revision'])] = record
    return list(jobs.values())


def held_issues(records):
    """Directly held issues plus everything that depends on one, transitively (canonical str ids).

    Holds are sticky: any hold record or any job record ever marked held holds the issue; a later
    record cannot clear it."""
    held = {str(r.get('issue')) for r in records if r.get('type') == 'hold'}
    deps = {}
    for record in records:
        if record.get('type') != 'job' or 'issue' not in record:
            continue
        if record.get('held'):
            held.add(str(record['issue']))
        deps.setdefault(str(record['issue']), set()).update(str(d) for d in record.get('depends_on') or ())
    changed = True
    while changed:
        changed = False
        for issue, needs in deps.items():
            if issue not in held and needs & held:
                held.add(issue)
                changed = True
    return held


def approved(records, record, key, approvers):
    """True only for an approval by a listed owner, signed for this exact issue revision, not revoked."""
    appr = record.get('approval')
    if not key or not isinstance(appr, dict) or appr.get('owner') not in approvers:
        return False
    issue, revision = record['issue'], record['revision']
    if appr.get('revision') != revision or not isinstance(appr.get('sig'), str):
        return False
    if not hmac.compare_digest(appr['sig'], sign(key, record, appr['owner'])):
        return False
    return not any(r.get('type') == 'revoke' and _same(r.get('issue'), issue)
                   and _same(r.get('revision'), revision) for r in records)


def _event(kind, claim, now, **fields):
    event = {'type': 'event', 'channel': 'ledger', 'kind': kind, 'issue': claim['issue'],
             'revision': claim['revision'], 'token': claim['token'], 'at': now.isoformat()}
    event['id'] = event_id(kind, claim['issue'], claim['revision'], claim['token'])
    event.update(fields)
    return security.redact_obj(event)


def _dispatch(ledger, claims, record, claim, key, approvers, start, now, before_start, result):
    if before_start is not None:
        before_start(record)
    fresh = ledger.read()
    current = next((r for r in reversed(fresh) if r.get('type') == 'job' and _same(r.get('issue'), claim['issue'])
                    and _same(r.get('revision'), claim['revision'])), record)
    if str(record['issue']) in held_issues(fresh) or not approved(fresh, current, key, approvers):
        cancelled = claims.update(claim['issue'], claim['revision'], token=claim['token'],
                                  expected_owner=claim['owner'],
                                  expected_status=('claimed', 'offered'), status='cancelled')
        if cancelled is not None:
            result['cancelled'].append(claim['issue'])
        return
    reserved = claims.reserve_start(claim['issue'], claim['revision'], claim['owner'],
                                    claim['token'], now)
    if reserved is None:
        return
    job_id = start(current, reserved['owner'], reserved['token'])
    claims.update(claim['issue'], claim['revision'], token=reserved['token'],
                  expected_status=('starting',), status='started', job_id=job_id,
                  updated_at=now.isoformat())
    ledger.append_event(_event('start', reserved, now, worker=reserved['owner'], job_id=job_id,
                               started_at=now.isoformat()))
    result['dispatched'].append(claim['issue'])


def _offered(ledger, claims, record, claim, records, owners, choose_owner, now, pickup_timeout, ctx, result):
    picked = any(r.get('type') == 'pickup' and _same(r.get('issue'), claim['issue'])
                 and _same(r.get('revision'), claim['revision']) and r.get('owner') == claim['owner']
                 and r.get('token') == claim['token'] for r in records)
    if picked and claim['owner'] in owners \
            and choose_owner(record, [claim['owner']]) == claim['owner']:
        _dispatch(ledger, claims, record, claim, *ctx, result)
        return
    if now - datetime.fromisoformat(claim['updated_at']) < pickup_timeout:
        return
    available = [o for o in owners if o != claim['owner']]
    target = choose_owner(record, available) if available else None
    if target not in available:
        return
    moved = claims.update(claim['issue'], claim['revision'], token=claim['token'], new_token=True,
                          expected_status=('offered',), expected_owner=claim['owner'],
                          owner=target, updated_at=now.isoformat())
    if moved is not None:
        ledger.append_event(_event('transfer', moved, now, **{'from': claim['owner'], 'to': target}))
        result['transferred'].append(claim['issue'])


def tick(ledger, claims, *, key, approvers, start, choose_owner, owners, now, known_jobs=None,
         pickup_timeout=PICKUP_TIMEOUT, before_start=None):
    """One intake pass. `start(record, owner, token)` launches a worker and returns its job id.

    `known_jobs` maps real job id -> 'running' | 'finished' | 'failed'; pass it after a restart so claims
    are reconciled before any new dispatch. Claims that cannot be matched become 'unknown' and block."""
    result = {'dispatched': [], 'blocked': [], 'transferred': [], 'cancelled': []}
    if known_jobs is not None:
        claims.reconcile(known_jobs)
    records = ledger.read()
    held = held_issues(records)
    ctx = (key, approvers, start, now, before_start)
    for record in _latest_jobs(records):
        issue, revision = record['issue'], record['revision']
        existing = claims.for_issue(issue)
        if any(c['status'] == 'unknown' for c in existing):
            result['blocked'].append(issue)
            continue
        own = claims.get(issue, revision)
        if own is not None:
            if own['status'] == 'offered':
                _offered(ledger, claims, record, own, records, owners, choose_owner, now, pickup_timeout,
                         ctx, result)
            continue
        if any(c['status'] in ACTIVE for c in existing):
            continue
        if str(issue) in held or not approved(records, record, key, approvers):
            continue
        if record.get('owner'):
            offer = claims.claim(issue, revision, record['owner'], now, status='offered')
            if offer is not None:
                ledger.append_event(_event('offer', offer, now, to=record['owner']))
            continue
        owner = choose_owner(record, list(owners))
        claim = claims.claim(issue, revision, owner, now) if owner in owners else None
        if claim is not None:
            _dispatch(ledger, claims, record, claim, *ctx, result)
    return result


def record_result(ledger, claims, issue, revision, kind, details, now, escalate, to=None):
    """Append a completion, failure or blocker event once; failures and blockers also go to `escalate`."""
    if kind not in FIELDS:
        raise ValueError(f'unknown result kind: {kind}')
    claim = claims.get(issue, revision) or {'issue': issue, 'revision': revision, 'token': 0}
    fields = {name: details[name] for name in FIELDS[kind] if name in (details or {})}
    if to:
        fields['to'] = to
    event, created = ledger.append_event(_event(kind, claim, now, **fields))
    if claim.get('owner') is not None:
        claims.update(issue, revision, token=claim['token'], status=RESULT_STATUS[kind],
                      updated_at=now.isoformat())
    if kind in ESCALATE and created:
        escalate(event['id'], kind, f'issue {issue} {revision}: {kind}: {event.get("reason", "")}')
    return event


def route(event, bots):
    """Wake rule: only a bot an event is addressed to, never for ledger/memory-only or self writes.

    Returns {'wake': [...], 'deferred': [...]}; deferred bots see it at their next scheduled check."""
    target = event.get('to')
    if event.get('channel') in QUIET_CHANNELS or not target or target == event.get('author') \
            or target not in bots:
        return {'wake': [], 'deferred': []}
    if (bots[target] or {}).get('instant'):
        return {'wake': [target], 'deferred': []}
    return {'wake': [], 'deferred': [target]}


def next_check(ledger, bot, cursor):
    """Events addressed to `bot` since `cursor` (a record count); returns (events, new_cursor)."""
    records = ledger.read()
    pending = [r for r in records[cursor:] if r.get('type') == 'event' and r.get('to') == bot]
    return pending, len(records)
