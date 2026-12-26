"""Headless overnight runner (#340): dispatch Ready board items through `llm-router run-job`.

The runner reads the roadmap board (read only, never edits status or assignees), keeps
well-scoped Ready issues, orders P1 bugs first, runs `llm-router preflight` once before the
wave, and starts one `llm-router run-job --repo <repo> --task-file <file>` per selected item.
It never passes `--worker`: run-job keeps choosing the worker, and every existing gate (no
push to main, SHA-bound approval, zero-skip suite, different-worker review) stays inside
run-job and the approval commands. The runner never pushes and never opens a PR.

Board reads, command runs and process starts are injectable so tests use fakes only.
"""
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import handoff_events, run_log, security

BOARD_OWNER = '@me'
BOARD_NUMBER = 2
READY = 'ready'
IN_PROGRESS = 'in progress'
NOT_WELL_SCOPED_LABELS = frozenset({'epic', 'needs-design', 'needs-triage', 'blocked', 'question',
                                    'wontfix', 'duplicate'})
DEFAULT_LIMIT = 3
_PRIORITY = re.compile(r'\bP(\d)\b', re.IGNORECASE)


def board_command(limit=200):
    """The read-only gh call that lists board items as JSON."""
    return ['gh', 'project', 'item-list', str(BOARD_NUMBER), '--owner', BOARD_OWNER,
            '--format', 'json', '--limit', str(limit)]


def default_run(argv, timeout=600):
    """Run a command to completion and return {returncode, stdout, stderr}."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'returncode': 127, 'stdout': '', 'stderr': type(error).__name__}
    return {'returncode': proc.returncode, 'stdout': proc.stdout or '', 'stderr': proc.stderr or ''}


def default_read_board(run=default_run, limit=200):
    """Board items from `gh project item-list` (raw dicts). Raises RuntimeError on failure."""
    result = run(board_command(limit))
    if result.get('returncode') != 0:
        raise RuntimeError('board read failed')
    try:
        data = json.loads(result.get('stdout') or '{}')
    except json.JSONDecodeError as error:
        raise RuntimeError('board read returned invalid JSON') from error
    items = data.get('items') if isinstance(data, dict) else data
    return list(items or [])


def default_start(argv):
    """Start one headless job process and return {pid, argv}. Does not wait for it."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    return {'pid': proc.pid, 'argv': list(argv)}


def _text(value):
    return str(value or '').strip()


def _labels(raw):
    labels = raw.get('labels') or (raw.get('content') or {}).get('labels') or []
    names = []
    for label in labels:
        name = label.get('name') if isinstance(label, dict) else label
        if _text(name):
            names.append(_text(name).lower())
    return names


def _repo_slug(value):
    text = _text(value)
    if text.startswith('https://github.com/'):
        text = text[len('https://github.com/'):]
    return text.strip('/')


def normalize_item(raw):
    """Flatten one gh board item into {number, title, repo, status, priority, bug, labels, ...}."""
    content = raw.get('content') or {}
    labels = _labels(raw)
    priority_text = _text(raw.get('priority')) or next(
        (label for label in labels if _PRIORITY.search(label)), '')
    match = _PRIORITY.search(priority_text)
    issue_type = _text(raw.get('type') or content.get('issueType') or '').lower()
    return {
        'number': content.get('number') or raw.get('number'),
        'title': _text(content.get('title') or raw.get('title')),
        'body': _text(content.get('body') or raw.get('body')),
        'repo': _repo_slug(content.get('repository') or raw.get('repository')),
        'kind': _text(content.get('type') or 'Issue'),
        'state': _text(content.get('state') or raw.get('state') or 'OPEN').upper(),
        'status': _text(raw.get('status')).lower(),
        'priority': int(match.group(1)) if match else None,
        'bug': 'bug' in labels or issue_type == 'bug',
        'labels': labels,
    }


def _scope_problem(item):
    if item['kind'].lower() != 'issue':
        return 'not_an_issue'
    if not item['number'] or not item['repo']:
        return 'missing_issue_or_repo'
    if item['state'] != 'OPEN':
        return 'closed'
    if NOT_WELL_SCOPED_LABELS.intersection(item['labels']):
        return 'not_well_scoped_label'
    if not item['title'] or not item['body']:
        return 'missing_title_or_body'
    return None


def sort_key(item):
    """P1 bugs first, then by priority (unset last), bugs before other work, then issue number."""
    p1_bug = item['priority'] == 1 and item['bug']
    rank = item['priority'] if item['priority'] is not None else 99
    return (0 if p1_bug else 1, rank, 0 if item['bug'] else 1, int(item['number'] or 0))


def select_items(raw_items):
    """Return (selected, skipped). Only Ready, well-scoped, open issues are selected.

    An issue that is In progress anywhere on the board is never selected, even if another
    board item for the same issue says Ready. The board is never written.
    """
    items = [normalize_item(raw) for raw in raw_items]
    in_progress = {(i['repo'], i['number']) for i in items if i['status'] == IN_PROGRESS}
    selected, skipped, seen = [], [], set()
    for item in items:
        ref = (item['repo'], item['number'])
        if item['status'] == IN_PROGRESS:
            skipped.append({**_ref(item), 'reason': 'in_progress'})
            continue
        if item['status'] != READY:
            continue
        if ref in in_progress:
            skipped.append({**_ref(item), 'reason': 'in_progress'})
            continue
        problem = _scope_problem(item)
        if problem:
            skipped.append({**_ref(item), 'reason': problem})
            continue
        if ref in seen:
            continue
        seen.add(ref)
        selected.append(item)
    selected.sort(key=sort_key)
    return selected, skipped


def _ref(item):
    return {'repo': item['repo'], 'number': item['number'], 'title': item['title']}


def preflight_command(executable='llm-router'):
    return [executable, 'preflight', '--json']


def _skip_reason(row):
    return _text((row or {}).get('reason')) or 'sign_in_failed'


def _skip_message(row):
    """The human preflight message as plain, redacted, single-line text ('' if absent)."""
    message = (row or {}).get('message')
    if not isinstance(message, str):
        return ''
    return ' '.join(security.redact(message).split())


def sign_out_notice(skipped, messages=None):
    """One-line summary naming each skipped worker, its reason and its preflight message."""
    if not skipped:
        return ''
    messages = messages or {}
    parts = []
    for name in sorted(skipped):
        reason = _text(skipped[name])
        message = _text(messages.get(name))
        parts.append(f'{name} ({reason}: {message})' if message else f'{name} ({reason})')
    return 'Preflight skipped: ' + '; '.join(parts) + '.'


def wave_run_log_text(plan):
    """Wave run-log title and comment; comment carries the sign-out notice when present."""
    title = _text(plan.get('run_log_title'))
    comment = _text(plan.get('sign_out_notice'))
    return {'title': title, 'comment': comment}


def run_preflight(run=default_run, executable='llm-router'):
    """Run `llm-router preflight --json` once. Returns {ran, usable, skipped, messages}.

    `skipped[worker]` is the machine reason; `messages[worker]` is the redacted human
    preflight message, both plain strings so they survive json.dumps and redact_obj.
    Fails closed.
    """
    result = run(preflight_command(executable))
    try:
        report = json.loads(result.get('stdout') or '')
        workers = report.get('workers') or {}
        if not isinstance(workers, dict):
            raise ValueError('workers is not a mapping')
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return {'ran': True, 'usable': [], 'skipped': {}, 'messages': {},
                'error': 'preflight output unreadable'}
    usable = [name for name, row in workers.items() if (row or {}).get('ok')]
    failed = {name: row for name, row in workers.items() if not (row or {}).get('ok')}
    skipped = {name: _skip_reason(row) for name, row in failed.items()}
    messages = {name: _skip_message(row) for name, row in failed.items() if _skip_message(row)}
    return {'ran': True, 'usable': usable, 'skipped': skipped, 'messages': messages}


def job_argv(repo_path, task_file, executable='llm-router'):
    """The exact run-job command. Never carries --worker; run-job picks the worker itself."""
    return [executable, 'run-job', '--repo', str(repo_path), '--task-file', str(task_file)]


def task_text(item):
    return (f"# {item['title']} (Related: #{item['number']})\n\n"
            f"Issue: {item['repo']}#{item['number']}\n\n"
            f"{item['body']}\n\n"
            f"Commit text: conventional style, Related: #{item['number']}, never Closes/Fixes/Resolves.\n")


def task_file_path(tasks_dir, item):
    """One task file per (repository, issue). The readable slug alone is lossy (`example/a-b` and
    `example-a/b` both slug to `example-a-b`), so a short stable hash of the exact owner/name keeps
    repository identity and two repositories never share a file within a wave."""
    slug = re.sub(r'[^A-Za-z0-9]+', '-', item['repo']).strip('-').lower()
    digest = hashlib.sha256(item['repo'].encode('utf-8')).hexdigest()[:10]
    return Path(tasks_dir) / f"{slug}-{digest}-{item['number']}.md"


def record_job_result(result, *, repository, title, issues, github, private_terms=(), dry_run=False,
                      events_path=None, unit_id=None):
    """Record one completed run-job JSON object using the caller's GitHub transport.

    Pass the decoded saved result, not process stdout or worker output. PID-only and
    unfinished run-job snapshots return pending without calling GitHub. This is the
    completion path for asynchronous waves: supply the repository, issue references
    and run_log_title from the plan once run-job has saved its final result JSON.

    The input result is never changed. Publication status is separate from job status;
    a privacy block returns a fixed safe reason, never scanner or exception text.
    Transport errors propagate for caller retry, as in write_run_log. Serialize calls
    for a shared title; replaying a completed result appends another entry.

    A blocked, failed, refused or no-result job emits a
    handoff event (#543) before any GitHub call, so coordinators see it at once.
    Emission is best-effort and never changes the returned status.
    """
    if dry_run:
        return {'status': 'dry_run'}
    handoff_events.notify_job_result(result, path=events_path, unit_id=unit_id, source='overnight_runner')
    result = result if isinstance(result, dict) else {}
    status = _text(result.get('status'))
    if status in ('finished', 'failed', 'blocked'):
        outcome = status
    elif not result.get('finished_at'):
        return {'status': 'pending'}
    elif status == 'committed' and result.get('ok'):
        outcome = 'finished'
    elif status.startswith('blocked_') or status in (
            'refused', 'no_tests', 'diff_out_of_scope', 'handoff_to_orchestrator', 'review_rejected'):
        outcome = 'blocked'
    elif result.get('ok') is False:
        outcome = 'failed'
    else:
        raise ValueError('Unrecognized completed run-job outcome')

    workers = result.get('workers') or []
    tests = result.get('tests') or []
    attempts = result.get('attempts') or []
    warnings = result.get('warnings') or []
    reason = (_text(result.get('reason'))
              or _text(result.get('failure_reason'))
              or (_text(attempts[-1].get('failure_reason')) if attempts else '')
              or (_text(warnings[-1]) if warnings else '') or status)
    entry = run_log.RunEntry(
        started_at=_text(result.get('started_at')),
        finished_at=_text(result.get('finished_at')),
        worker=_text(result.get('worker')) or (_text(workers[-1]) if workers else '') or 'not selected',
        job_id=_text(result.get('job_id')), issues=issues,
        commit=_text(result.get('commit')) or 'none',
        test_result=(_text(result.get('tests_status'))
                     or (_text(tests[-1].get('status')) if tests else '') or 'not run'),
        outcome=outcome, reason=reason,
    )
    try:
        number = run_log.write_run_log(repository, title, entry, github, private_terms=private_terms)
    except run_log.RunLogBlocked:
        return {'status': 'blocked', 'reason': 'Run log publication blocked by privacy scan'}
    return {'status': 'written', 'issue_number': number}


def run_wave(*, repo_paths, tasks_dir=None, read_board=None, run=default_run, start=default_start,
             limit=DEFAULT_LIMIT, dry_run=True, executable='llm-router', github=None,
             run_log_title=None, private_terms=(), events_path=None):
    """Plan (and unless dry_run, start) one overnight wave. Returns the plan dict.

    Order of work: preflight first, then the board read, then selection. No job starts if no
    worker passed preflight. The wave size is capped by both `limit` and the number of
    workers that passed preflight, so a failed sign-in removes that worker's slot.

    Terminal results supplied by start are logged when github is configured. The
    default starter returns only a PID: retain dispatch metadata and mark the log
    pending for record_job_result rather than inventing a completed outcome.
    A start result that already ended blocked, failed or without a result emits a
    handoff event (#543) immediately, with or without github. events_path overrides
    the default append-only event file.
    """
    wave_started_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    preflight = run_preflight(run, executable)
    plan = {'dry_run': bool(dry_run), 'preflight': preflight, 'jobs': [], 'skipped': [],
            'started': [], 'ok': True,
            'run_log_title': run_log_title or f'Overnight {wave_started_at[:10]}'}
    notice = sign_out_notice(preflight.get('skipped') or {}, preflight.get('messages') or {})
    if notice:
        plan['sign_out_notice'] = notice
    if preflight.get('error'):
        plan['ok'] = False
        plan['stopped'] = 'preflight_unreadable'
        return plan
    usable = preflight['usable']
    if not usable:
        plan['ok'] = False
        plan['stopped'] = 'no_signed_in_worker'
        return plan
    reader = read_board or (lambda: default_read_board(run))
    try:
        raw_items = reader()
    except RuntimeError as error:
        plan['ok'] = False
        plan['stopped'] = str(error)
        return plan
    selected, skipped = select_items(raw_items)
    plan['skipped'].extend(skipped)
    slots = max(0, min(int(limit), len(usable)))
    repo_paths = dict(repo_paths or {})
    planned = []
    for item in selected:
        repo_path = repo_paths.get(item['repo'])
        if not repo_path:
            plan['skipped'].append({**_ref(item), 'reason': 'repo_not_mapped'})
            continue
        if len(plan['jobs']) >= slots:
            plan['skipped'].append({**_ref(item), 'reason': 'wave_full'})
            continue
        task_file = task_file_path(tasks_dir or '.', item)
        planned.append(item)
        plan['jobs'].append({**_ref(item), 'priority': item['priority'], 'bug': item['bug'],
                             'task_file': str(task_file),
                             'argv': job_argv(repo_path, task_file, executable)})
    if dry_run:
        return plan
    if not tasks_dir:
        raise ValueError('tasks_dir is required to start jobs')
    private_terms = tuple(private_terms)
    if github is not None and notice and plan['jobs']:
        log_repo = plan['jobs'][0]['repo']
        wave = wave_run_log_text(plan)
        record_job_result(
            {'started_at': wave_started_at, 'finished_at': wave_started_at, 'status': 'blocked',
             'ok': False, 'reason': wave['comment'], 'worker': 'preflight', 'job_id': 'wave-preflight',
             'workers': ['preflight'], 'commit': 'none', 'tests_status': 'not run'},
            repository=log_repo, title=wave['title'], issues=tuple(),
            github=github, private_terms=private_terms,
        )
    Path(tasks_dir).mkdir(parents=True, exist_ok=True)
    for job, item in zip(plan['jobs'], planned):
        Path(job['task_file']).write_text(task_text(item), encoding='utf-8')
        job['started_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        try:
            result = start(job['argv'])
        except Exception as error:
            result = {'status': 'refused' if isinstance(error, PermissionError) else 'error',
                      'ok': False, 'reason': f'{type(error).__name__}: {error}'}
        plan['started'].append(result)
        snapshot = {'started_at': job['started_at'], **(result if isinstance(result, dict) else {})}
        snapshot.setdefault('job_id', f"overnight-{job['started_at']}-{job['number']}")
        unit_id = f"{job['repo']}#{job['number']}"
        if github is None:
            handoff_events.notify_job_result(snapshot, path=events_path, unit_id=unit_id,
                                             source='overnight_runner')
        job['run_log'] = record_job_result(
            snapshot, repository=job['repo'], title=plan['run_log_title'],
            issues=(job['number'],), github=github, private_terms=private_terms,
            events_path=events_path, unit_id=unit_id,
        ) if github is not None else {'status': 'pending', 'reason':
                                     'Record saved run-job JSON with record_job_result and a GitHub transport'}
    return plan
