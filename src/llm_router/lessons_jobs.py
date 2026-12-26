"""Turn recorded lessons that need a safe code change into ledger jobs (#541).

Runs inside the existing scheduler ledger tick (#550): reads `lesson` records from the append-only
ledger, deduplicates them against prior lesson jobs, writes signed `job` records for eligible safe
changes, and relies on `ledger_intake.tick` for claims, worker assignment and write-back.
"""
import hashlib
import re
from datetime import datetime

from . import ledger_intake as li
from . import security

REVISION = 'r1'
SENSITIVE_HINTS = (
    'security', 'secret', 'credential', 'password', 'token', 'config', 'spending', 'billing',
    'public api', 'publish', 'deploy', 'permission',
)


def fingerprint(rule):
    normalized = re.sub(r'\s+', ' ', (rule or '').strip().lower())
    return hashlib.sha256(normalized.encode()).hexdigest()[:12]


def is_sensitive(rule, record=None):
    if isinstance(record, dict) and record.get('sensitive') is True:
        return True
    text = (rule or '').lower()
    return any(hint in text for hint in SENSITIVE_HINTS)


def _lesson_records(records):
    return [r for r in records if r.get('type') == 'lesson' and r.get('id')]


def _known_lesson_refs(records):
    refs, fps = set(), set()
    for record in records:
        if record.get('type') == 'job' and record.get('lesson_ref'):
            refs.add(str(record['lesson_ref']))
            fps.add(record.get('rule_fp') or fingerprint(record.get('rule', '')))
    return refs, fps


def _issue_for(lesson, fp):
    if lesson.get('issue'):
        return lesson['issue']
    return f'lesson-{fp}'


def ingest(ledger, *, key, approvers, now, enabled=True):
    """Append job records for new eligible lessons; returns {'created': [...], 'skipped': [...]}."""
    result = {'created': [], 'skipped': []}
    if enabled is not True:
        return result
    records = ledger.read()
    refs, fps = _known_lesson_refs(records)
    issued = {str(r.get('issue')) for r in records if r.get('type') == 'job' and 'issue' in r}
    for lesson in _lesson_records(records):
        lid = str(lesson['id'])
        if not lesson.get('code_change'):
            result['skipped'].append(lid)
            continue
        fp = fingerprint(lesson.get('rule', ''))
        issue = _issue_for(lesson, fp)
        dup = lid in refs or fp in fps or str(issue) in issued
        if dup:
            result['skipped'].append(lid)
            continue
        rule_text = lesson.get('rule') or ''
        job = {'type': 'job', 'issue': issue, 'revision': REVISION, 'kind': 'code',
               'lesson_ref': lid, 'rule_fp': fp, 'rule': security.redact(rule_text[:200])}
        deps = lesson.get('depends_on')
        if deps:
            job['depends_on'] = [str(d) for d in deps]
        if lesson.get('held'):
            job['held'] = True
        elif is_sensitive(lesson.get('rule', ''), lesson):
            pass
        elif key and approvers:
            signer = approvers[0]
            job['approval'] = {'owner': signer, 'revision': REVISION,
                               'sig': li.sign(key, job, signer)}
        else:
            result['skipped'].append(lid)
            continue
        ledger.append(job)
        issued.add(str(issue))
        refs.add(lid)
        fps.add(fp)
        result['created'].append(issue)
    return result


def notify_once(ledger, claim, phase, now, *, to=None, **fields):
    """Idempotent user-visible notification tied to one job lifecycle phase."""
    base = {'type': 'event', 'channel': 'notify', 'kind': 'notify', 'phase': phase,
            'issue': claim['issue'], 'revision': claim['revision'], 'token': claim['token'],
            'at': now.isoformat(), 'author': 'router'}
    base['id'] = li.event_id(f'notify-{phase}', claim['issue'], claim['revision'], claim['token'])
    if to:
        base['to'] = to
    base.update(fields)
    return ledger.append_event(security.redact_obj(base))


def make_choose_reviewer(policy, evidences, now):
    """Return a callable (record, owner, owners) -> reviewer distinct from owner."""

    def choose(record, owner, owners):
        if not record.get('lesson_ref'):
            return None
        from . import scheduler
        allowed = set(owners or ())
        candidates = [w for w in scheduler.pool(policy) if w in allowed and w != owner]
        if not candidates:
            return None
        return scheduler.assign(policy, record.get('kind', 'code'), evidences or {}, now,
                                candidates=candidates, allow_fallback=False)['worker']
    return choose


def waiting_key(issue, revision):
    return li.event_id('waiting', issue, revision, 0)


def check_no_worker(ledger, record, now, pickup_timeout):
    """After pickup_timeout with no eligible owner, emit one blocker + notify."""
    issue, revision = record['issue'], record.get('revision', REVISION)
    events = ledger.events()
    waiting = next((e for e in events if e.get('kind') == 'waiting' and li._same(e.get('issue'), issue)
                    and li._same(e.get('revision'), revision)), None)
    claim_stub = {'issue': issue, 'revision': revision, 'token': 0}
    if waiting is None:
        ev = {'type': 'event', 'channel': 'ledger', 'kind': 'waiting', 'issue': issue,
              'revision': revision, 'token': 0, 'at': now.isoformat()}
        ev['id'] = waiting_key(issue, revision)
        ledger.append_event(security.redact_obj(ev))
        return False
    started = datetime.fromisoformat(waiting['at'])
    if now - started < pickup_timeout:
        return False
    claim_stub['token'] = waiting.get('token', 0)
    blocker = li._event('blocker', claim_stub, now, reason='no_eligible_worker')
    _, created = ledger.append_event(blocker)
    if created:
        notify_once(ledger, claim_stub, 'blocked', now, reason='no_eligible_worker',
                    to=(record.get('approval') or {}).get('owner'))
    return created