"""run-job: one task in a fresh disposable clone + branch, tested, retried once, committed locally.

Never touches the user's main checkout (its HEAD, branch, index or files), never commits on
the base branch, never pushes. A leak-check hit blocks the commit.
"""
from copy import deepcopy
from collections import Counter
from datetime import datetime, timedelta
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import agent_map, alerts, brain, config, cooldown, context_navigator, fail_first, feedback, forget_restart, gate, handoff, lessons, orchestrator as orch_module, retry_feedback, risk_tiers, security, stackwich, task_dag, tool_gateway, traces, triage
from . import task_dispatch as td
from . import shared_skills
from .adapters import NativeOrchestrator, Orchestrator, structured_outputs
from .adapters.tracing import TracingOrchestrator, record_approval_wait

Refused = td.Refused

_ISSUE_HEADER = re.compile(r'(?im)^#\s*Issue\s*#(\d+)\b')

# Output from these (weaker or local) workers needs a stronger-model review before the owner sees it.
REVIEWED_WORKERS = ('codex', 'cursor', 'local', 'developer', 'nativ')
DEFAULT_REVIEWER = 'grok-bot'


def review_required(worker):
    return worker in REVIEWED_WORKERS or str(worker or '').startswith('aider')


def _review_artifact_commit(worktree, commit, paths):
    """A verdict-only review job is already the independent review, not another code change.

    Classify the committed blobs, never the task label or mutable worktree contents. Mixed
    changes, deleted files, symlinks and documents without a review verdict still need review.
    This is called only after the normal scope, test and leak gates have passed.
    """
    if not paths or any(not p.startswith('reviews/') or not p.endswith('.md') for p in paths):
        return False
    env = _isolated_git_env()
    tree = _git(worktree, 'ls-tree', '-r', '-z', commit, '--', *sorted(paths), env=env)
    if tree.returncode:
        return False
    entries = [entry.split('\t', 1) for entry in tree.stdout.split('\0') if entry]
    if {name for _, name in entries} != set(paths):
        return False
    for metadata, _ in entries:
        mode, kind, blob = metadata.split()
        if mode != '100644' or kind != 'blob':
            return False
        content = _git(worktree, 'cat-file', 'blob', blob, env=env, binary=True)
        if content.returncode or b'\0' in content.stdout:
            return False
        try:
            header = content.stdout.decode('utf-8').partition('\n')[0]
        except UnicodeDecodeError:
            return False
        if not re.fullmatch(r'Verdict — (approve|revise|reject)', header):
            return False
    return True


def _previous_job_evidence(summary, policy):
    """Evidence from earlier runs of this PR, scoped to its repository, issue and ancestry."""
    jobs_dir = _path(policy, 'jobs_dir', 'logs/jobs')
    sources = []
    for record in sorted(jobs_dir.glob('*.json')):
        try:
            previous = json.loads(record.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(previous, dict):
            continue
        if (previous.get('job_id') == summary['job_id']
                or previous.get('repo') != summary['repo']
                or previous.get('branch') != summary.get('branch')
                or previous.get('issue_number') != summary.get('issue_number')
                or not (previous.get('commit') or previous.get('base_sha'))):
            continue
        if _git(summary['repo'], 'merge-base', '--is-ancestor', previous.get('commit') or previous['base_sha'],
                summary['base_sha']).returncode != 0:
            continue
        sources.append(str(record))  # includes the previous head-bound reviewer verdict/notes
        snapshot = jobs_dir / record.stem / 'review-evidence'
        if snapshot.is_dir():
            sources.extend(str(p) for p in sorted(snapshot.rglob('*')) if p.is_file())
        else:  # older jobs predate snapshots; use their original evidence rather than inventing it
            if previous.get('vault_note'):
                sources.append(previous['vault_note'])
            for test in previous.get('tests') or ():
                if test.get('log'):
                    sources.append(test['log'])
            for attempt in previous.get('attempts') or ():
                sources.extend(run['output_path'] for run in attempt.get('runs') or ()
                               if run.get('output_path'))
            for name in ('WORKFLOW-report.md', '.llm-router-handoff.md'):
                source = Path(previous.get('worktree') or '') / name
                if source.is_file():
                    sources.append(str(source))
    return sources


def _job_review_packet(summary, worktree, paths, policy=None):
    """Evidence packet in the same shape `unit_review.review_prompt` already reviews."""
    from . import unit_review
    diff = _git(worktree, 'diff', '--no-renames', '--no-color', '--no-ext-diff', '--no-textconv',
                f'{summary["base_sha"]}..{summary["commit"]}').stdout
    changed = sorted(paths)
    scope = list(summary.get('allowed_paths') or changed)
    tests = (summary.get('tests') or [{}])[-1] or {}
    producer = ((summary.get('attempts') or [{}])[-1]).get('worker')
    report_parts = []
    evidence = summary.get('evidence') or {}
    for command, code, tail in zip(evidence.get('commands', []), evidence.get('exit_codes', []),
                                   evidence.get('output_tail', [])):
        report_parts.append(f'Command: {command}\nExit: {code}\n{tail}')
    note = summary.get('vault_note')
    if note:
        report_parts.append(unit_review._read_optional(note))
    implementer_report = '\n\n'.join(part for part in report_parts if part.strip())
    reports = [run['output_path'] for attempt in summary.get('attempts') or ()
               for run in attempt.get('runs') or () if run.get('output_path')]
    reports.extend(note['path'] for note in summary.get('handoffs') or () if note.get('path'))
    if (summary.get('stackwich') or {}).get('report'):
        implementer_report += '\n\n' + json.dumps(summary['stackwich']['report'], indent=2)
    prior = list(summary.get('prior_evidence_paths') or ())
    if policy is not None:
        prior.extend(_previous_job_evidence(summary, policy))
    return {'subject': 'job', 'batch_id': summary['job_id'], 'unit': summary['job_id'],
            'repo': summary.get('repo'), 'issue_number': summary.get('issue_number'),
            'worker': producer or (summary.get('workers') or ['unknown'])[-1],
            'head': summary['commit'], 'base_sha': summary['base_sha'], 'branch': summary.get('branch'),
            'worktree': str(worktree), 'scope': scope, 'changed': changed,
            'diff': security.redact(diff[:unit_review.MAX_DIFF_CHARS]),
            'diff_truncated': len(diff) > unit_review.MAX_DIFF_CHARS,
            'tests': {'command': tests.get('command'), 'status': tests.get('status') or summary.get('tests_status'),
                      'returncode': tests.get('returncode'), 'tail': tests.get('tail') or '',
                      'log': tests.get('log')},
            'task_file': summary.get('task'),
            'prior_evidence_paths': list(dict.fromkeys(prior)),
            'implementer_report_paths': list(dict.fromkeys(reports)),
            **({'implementer_report': implementer_report} if implementer_report else {})}


def record_review(job_id, verdict, notes='', reviewer=DEFAULT_REVIEWER, policy=None):
    """Record an out-of-band verdict on a run-job. Merge-queue `units review --verdict` is unchanged.

    Notes use the same redaction as a parsed batch verdict. A reject fails the job.
    """
    policy = policy or config.load_policy()
    if verdict not in ('approve', 'reject'):
        raise Refused('verdict must be approve or reject')
    if not reviewer:
        raise Refused('reviewer identity is required')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', job_id or ''):
        raise Refused('invalid job id')
    path = _path(policy, 'jobs_dir', 'logs/jobs') / f'{job_id}.json'
    try:
        job = json.loads(path.read_text())
    except FileNotFoundError:
        raise Refused(f'no run-job record for {job_id}') from None
    except json.JSONDecodeError:
        raise Refused(f'job {job_id} record is unreadable') from None
    with RepoLock(_path(policy, 'lock_dir', 'logs/locks'), Path(job.get('repo') or '.')):
        job = json.loads(path.read_text())
        if job.get('review_required') is not True:
            raise Refused(f'job {job_id} does not require a stronger-model review')
        review = dict(job.get('review') or {})
        if review.get('status') != 'pending':
            raise Refused(f'job {job_id} review is {review.get("status")}, not pending')
        if not job.get('commit'):
            raise Refused(f'job {job_id} has no commit to bind the verdict to')
        review.update(status='recorded', verdict=verdict, reviewer=reviewer,
                      notes=security.redact((notes or '').strip()[-4000:]), head=job['commit'])
        job['review'] = review
        if verdict == 'reject':
            job['ok'] = False
            job['status'] = 'review_rejected'
        _validate_job_result(job)
        path.write_text(json.dumps(job, indent=2))
    return job


def _job_review_record(report, prompt_path):
    """Store a batch-review report on the job. A verdict is stored only when one was actually parsed."""
    tried = []
    for item in report.get('tried') or []:
        row = {'reviewer': item.get('reviewer'), 'status': item.get('status')}
        if item.get('reason'):
            row['reason'] = security.redact(str(item['reason']))[:300]
        tried.append(row)
    prompt_file = str(report.get('task_file') or prompt_path)
    if report.get('status') == 'recorded':
        return {'status': 'recorded', 'verdict': report['verdict'], 'reviewer': report.get('reviewer'),
                'notes': report.get('notes') or '', 'head': report.get('head'),
                'prompt_file': prompt_file, 'tried': tried}
    reviewer_name = report.get('reviewer')
    if report.get('status') == 'handoff_to_orchestrator':
        reviewer_name = reviewer_name or DEFAULT_REVIEWER
    review = {'status': 'pending', 'reviewer': reviewer_name, 'prompt_file': prompt_file, 'tried': tried}
    if report.get('reason'):
        review['reason'] = security.redact(str(report['reason']))[:300]
    return review


def _stronger_review(summary, worktree, paths, reviewer, policy):
    """Dispatch the batch stronger-model review and store its verdict on the job, or leave it pending."""
    from . import unit_review
    prompt_path = None
    try:
        packet = _job_review_packet(summary, worktree, paths, policy)
        prompt = unit_review.review_prompt(packet)
        prompt_path = unit_review._write_prompt(Path(worktree), prompt)
        report = unit_review.dispatch_review(packet, prompt, policy, reviewer=reviewer)
    except Exception as error:  # an unreviewed change is never treated as approved
        return {'status': 'error', 'reviewer': getattr(reviewer, '__name__', 'reviewer'),
                'prompt_file': None if prompt_path is None else str(prompt_path),
                'notes': f'{type(error).__name__}: {security.redact(str(error))[:300]}'}
    review = _job_review_record(report, prompt_path)
    if review.get('status') == 'pending' and review.get('reviewer') == DEFAULT_REVIEWER:
        review['next'] = (f'record the verdict: jobs --job {summary["job_id"]} '
                          f'--verdict approve|reject --reviewer {DEFAULT_REVIEWER}')
    return review


_SCOPE_HEADING = re.compile(r'^\s*#{1,6}\s*(?:allowed\s+(?:paths|files)|scope)\s*:?\s*$', re.I)
_SCOPE_INLINE = re.compile(r'^\s*(?:allowed\s+(?:paths|files)|scope)\s*:\s*(.+)$', re.I)
_HEADING = re.compile(r'^\s*#{1,6}\s+\S')
_BULLET = re.compile(r'^\s*[-*]\s+(.+?)\s*$')


def parse_allowed_paths(task_text):
    """Repo-relative files or trailing-'/' directories declared in a task file, or None when undeclared."""
    raw = []
    in_section = False
    for line in (task_text or '').splitlines():
        if _SCOPE_HEADING.match(line):
            in_section = True
            continue
        if in_section and _HEADING.match(line):
            in_section = False
        inline = _SCOPE_INLINE.match(line)
        if inline:
            for item in re.split(r'[,\s]+', inline.group(1).strip()):
                cleaned = item.strip().strip('`\'"')
                if cleaned:
                    raw.append(cleaned)
            continue
        if in_section:
            bullet = _BULLET.match(line)
            if bullet:
                cleaned = bullet.group(1).strip().strip('`\'"')
                if cleaned:
                    raw.append(cleaned)
    if not raw:
        return None
    try:
        return sorted({task_dag._scope_path(p) for p in raw})
    except task_dag.DagError as error:
        raise Refused(f'invalid allowed path in task file: {error}') from None


def out_of_scope(paths, scope):
    """Changed paths not covered by any scope entry (exact match or under a trailing-'/' directory)."""
    return sorted(p for p in paths if not any(s == p or task_dag._covers(s, p) for s in scope))


def _isolated_git_env(env=None):
    """Git environment for leak scans and job-tree reads: no ambient config or attribute drivers."""
    isolated = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    isolated.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_SYSTEM='/dev/null', GIT_CONFIG_GLOBAL='/dev/null',
                    GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0')
    if env:
        isolated.update({key: value for key, value in env.items() if not key.startswith('GIT_')})
    return isolated


def _git(cwd, *args, check=False, env=None, errors=None, binary=False):
    done = subprocess.run(['git', '-C', str(cwd), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=not binary, timeout=120, env=env, errors=errors)
    if check and done.returncode != 0:
        stderr = done.stderr.decode(errors='replace') if binary else done.stderr
        raise Refused(f'git {args[0]} failed: ' + security.redact(stderr.strip())[:300])
    return done


def _deletion_hunks(patch):
    """Nonblank removed/added line multisets for each zero-context text hunk."""
    hunks = []
    removed, added = Counter(), Counter()
    active = False
    for line in patch.splitlines():
        if line.startswith('@@ '):
            if active:
                hunks.append((removed, added))
            removed, added = Counter(), Counter()
            active = True
        elif active and line[:1] in ('-', '+') and line[1:].strip():
            (removed if line[0] == '-' else added)[line[1:]] += 1
    if active:
        hunks.append((removed, added))
    return hunks


def _deletion_guard_flags(worktree, base_sha, head):
    """Advisory flags, attached to job warnings before review (#398).

    Large means at least 100 deleted text lines across the committed diff, regardless
    of additions. Recent means the latest 20 first-parent commits reachable from the
    pinned base (merge, squash and fast-forward integrations); root commits are ignored.
    A revert removes every nonblank added line and restores every nonblank removed line
    of at least one historical hunk in the same file. Counts preserve duplicate lines;
    unrelated edits can coexist. This is a textual heuristic, not semantic verification.
    Binary changes and history outside that window are not inspected for reversals.
    Git read failures refuse the job rather than presenting an unchecked diff as clean.
    """
    env = _isolated_git_env()

    def read(*args):
        return _git(worktree, *args, check=True, env=env, errors='replace').stdout

    options = ('--no-color', '--no-ext-diff', '--no-textconv', '--no-renames')
    # One A..B range argument (same as A B) keeps these reads distinct from the
    # dedicated summary diff, which must run exactly once (test_job_external_diff_305).
    span = f'{base_sha}..{head}'
    stats = read('diff', *options, '--numstat', '-z', span, '--')
    paths, deleted = [], 0
    for entry in stats.split('\0'):
        if not entry:
            continue
        additions, deletions, path = entry.split('\t', 2)
        if additions == '-' or deletions == '-':
            continue
        deleted += int(deletions)
        if int(additions) or int(deletions):
            paths.append(path)
    flags = []
    if deleted >= 100:
        flags.append(f'unintended_deletion: large_deletion: {deleted} text lines removed '
                     '(threshold 100 across the diff)')
    if not paths:
        return flags
    history = read('rev-list', '--first-parent', '-20', '--parents', base_sha, '--')
    for path in paths:
        # Literal pathspecs also handle names containing tabs, newlines or Git magic.
        spec = ':(literal)' + path
        current = _deletion_hunks(read('diff', *options, '-U0', span, '--', spec))
        removed, added = Counter(), Counter()
        for minus, plus in current:
            removed.update(minus)
            added.update(plus)
        for row in history.splitlines():
            commit, *parents = row.split()
            if not parents:
                continue
            previous = read('diff', *options, '-U0', parents[0], commit, '--', spec)
            if any((minus or plus) and plus <= removed and minus <= added
                   for minus, plus in _deletion_hunks(previous)):
                flags.append(f'unintended_deletion: recent_revert: {path!r} reverses a hunk '
                             f'from {commit[:12]} (latest 20 first-parent base commits)')
                break
    return flags


def resolve_base(repo, ref, *, env=None):
    """Commit sha for a base ref, or ''. A branch name wins over a same-named tag (git's own order prefers the tag,
    so `main` could resolve to a stale `main` tag): try refs/heads/, then refs/remotes/, then the ref as given."""
    candidates = [ref] if ref == 'HEAD' or ref.startswith('refs/') else [f'refs/heads/{ref}', f'refs/remotes/{ref}', ref]
    for candidate in candidates:
        sha = _git(repo, 'rev-parse', '-q', '--verify', '--end-of-options', candidate + '^{commit}', env=env).stdout.strip()
        if sha:
            return sha
    return ''


def _path(policy, key, default):
    return config.policy_path(policy, 'run_job', key, default)


def slugify(text, limit=40):
    slug = re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')
    return (slug[:limit].rstrip('-') or 'task')


def main_state(repo):
    """Fingerprint of the user's checkout: HEAD sha, branch, index/worktree status."""
    return {'head': _git(repo, 'rev-parse', '-q', '--verify', 'HEAD').stdout.strip(),
            'branch': _git(repo, 'symbolic-ref', '-q', 'HEAD').stdout.strip(),
            'status': _git(repo, 'status', '--porcelain', '--untracked-files=all',
                           env=_isolated_git_env()).stdout}


def _clone_home(policy, job_id):
    """Router-chosen directory holding one job's private repository. Never derived from worker-writable files."""
    return _path(policy, 'jobs_dir', 'logs/jobs') / 'clones' / job_id


_PUBLISH_HOOK = '''#!/bin/sh
set -e
common=$(git rev-parse --git-common-dir)
source=$(git -C "$common" config --local --get router.source)
branch=$(git -C "$common" config --local --get router.branch)
[ -n "$source" ] && [ -n "$branch" ] || exit 0
git push -q "$source" "HEAD:refs/heads/${branch}"
'''


def _install_publish_hook(clone, repo, branch):
    hooks = clone / 'hooks'
    hooks.mkdir(exist_ok=True)
    hook = hooks / 'post-commit'
    hook.write_text(_PUBLISH_HOOK)
    hook.chmod(0o755)
    _git(clone, 'config', '--local', 'router.source', str(repo), check=True)
    _git(clone, 'config', '--local', 'router.branch', branch, check=True)


def _create_job_clone(repo, home, worktree, branch, base_sha, *, reuse_branch=False):
    """Check out `branch` at `worktree` from a private clone of `repo` (#402).

    The job gets its own objects, refs, hooks and info files, so Git writes in the job never reach the
    source .git or another job. This is not a sandbox: a process may still open the source by path.
    The branch name is reserved in the source at the base; publish moves it to the job result and later commits.
  When ``reuse_branch`` is true the branch already exists on the source (revision onto an open PR branch).
    """
    clone = home / '.git'  # this name also works when safe.bareRepository=explicit
    home.mkdir(parents=True, mode=0o700)
    reserved = False
    try:
        (home / 'source').write_text(str(repo))  # lets cleanup work for a job that crashed before its record
        if reuse_branch:
            if _git(repo, 'rev-parse', '-q', '--verify', f'refs/heads/{branch}').returncode != 0:
                raise Refused(f'revision branch {branch!r} is missing from the source repository')
            base_sha = _git(repo, 'rev-parse', f'refs/heads/{branch}', check=True).stdout.strip()
        else:
            _git(repo, 'branch', '--no-track', branch, base_sha, check=True)
            reserved = True
        # --no-local sends a pack: no hard links or alternates into the source object store.
        _git(repo, 'clone', '-q', '--mirror', '--no-local', '--template=', '-o', 'origin', '--',
             str(repo), str(clone), check=True)
        _git(clone, 'config', '--local', '--remove-section', 'remote.origin', check=True)
        common = Path(_git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir',
                           check=True).stdout.rstrip('\n'))
        _git(clone, 'config', '--local', 'include.path', str(common / 'config'), check=True)
        config_text = (clone / 'config').read_text()
        if not config_text.endswith('\n'):
            config_text += '\n'
        (clone / 'config').write_text(config_text + '[core]\n\tbare = true\n')
        for name in ('hooks', 'info'):
            if (common / name).is_dir():
                shutil.copytree(common / name, clone / name, dirs_exist_ok=True,
                                ignore_dangling_symlinks=True)
        _install_publish_hook(clone, repo, branch)
        # Included source config can point hooksPath elsewhere; keep hooks on the private clone.
        _git(clone, 'config', '--local', 'core.hooksPath', str(clone / 'hooks'), check=True)
        _git(clone, 'update-ref', '-d', f'refs/heads/{branch}', check=False)
        if reuse_branch:
            _git(clone, 'branch', '--no-track', branch, base_sha, check=True)
            _git(clone, 'worktree', 'add', '-q', str(worktree), branch, check=True)
        else:
            _git(clone, 'worktree', 'add', '-q', '-b', branch, str(worktree), base_sha, check=True)
        _git(worktree, 'config', 'core.hooksPath', str(clone / 'hooks'), check=True)
    except BaseException:
        shutil.rmtree(worktree, ignore_errors=True)
        shutil.rmtree(home, ignore_errors=True)
        if reserved:
            _git(repo, 'update-ref', '-d', f'refs/heads/{branch}', base_sha)
        raise


def _publish_branch(repo, clone, branch, sha):
    """Fast-forward the source branch to `sha` from the job clone. Returns an error text, or '' on success."""
    ref = f'refs/heads/{branch}'
    env = _isolated_git_env()
    expect = _git(repo, 'rev-parse', '-q', '--verify', ref, env=env).stdout.strip()
    if expect and _git(repo, 'cat-file', '-e', sha + '^{commit}').returncode == 0:
        if _git(repo, 'merge-base', '--is-ancestor', expect, sha).returncode != 0:
            return 'job branch diverged from the source'
    fetched = _git(repo, '-c', 'fetch.fsckObjects=true', 'fetch', '-q', '--no-tags',
                   '--no-write-fetch-head', '--no-recurse-submodules', '--no-auto-maintenance', '--',
                   str(clone), sha, env=env)
    if fetched.returncode:
        return security.redact(fetched.stderr.strip())[:300] or 'git fetch failed'
    if expect and _git(repo, 'merge-base', '--is-ancestor', expect, sha).returncode != 0:
        return 'job branch diverged from the source'
    update = ['update-ref', ref, sha]
    if expect:
        update.append(expect)
    else:
        update.append('0' * len(sha))
    moved = _git(repo, *update, env=env)
    if moved.returncode:
        return security.redact(moved.stderr.strip())[:300] or 'git update-ref failed'
    return ''


def _sync_job_branch_to_source(repo, clone, branch):
    """Copy the job branch tip to the source when it is a fast-forward. Returns an error text, or '' on success."""
    ref = f'refs/heads/{branch}'
    tip = _git(clone, 'rev-parse', '-q', '--verify', ref).stdout.strip()
    if not tip:
        return ''
    source_sha = _git(repo, 'rev-parse', '-q', '--verify', ref).stdout.strip()
    if tip == source_sha:
        return ''
    error = _publish_branch(repo, clone, branch, tip)
    if error:
        return error
    if _git(repo, 'rev-parse', '-q', '--verify', ref).stdout.strip() != tip:
        return 'source branch head mismatch after publish'
    return ''


def _remove_job_clone(repo, home, worktree, branch, force=True):
    """Remove a job's worktree and private repository. Returns an error text, or '' on success.

    Commits on the job branch are copied to the source first, as they did when the worktree shared
    the source refs. If that fails, or heads still differ, nothing is removed.
    """
    clone = home / '.git'
    error = _sync_job_branch_to_source(repo, clone, branch) if branch else ''
    if error:
        return 'job branch not copied to the source: ' + error
    removed = _git(clone, 'worktree', 'remove', *(['--force'] if force else []), str(worktree))
    if removed.returncode:
        return 'git worktree remove failed: ' + security.redact(removed.stderr.strip())[:300]
    try:
        shutil.rmtree(home)
    except OSError as error:
        return f'job clone not removed: {type(error).__name__}'
    return ''


class RepoLock:
    """Non-blocking flock per repo under logs/locks; refuses if another job holds it."""

    def __init__(self, lock_dir, repo):
        lock_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(str(repo).encode()).hexdigest()[:12]
        self.path = lock_dir / f'{slugify(repo.name)}-{digest}.lock'
        self.handle = None

    def __enter__(self):
        self.handle = open(self.path, 'a+')
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            raise Refused(f'repo is locked by another run-job ({self.path.name})')
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(f'{os.getpid()}\n')
        self.handle.flush()
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def repo_settings(policy, repo):
    path = _path(policy, 'repo_config', 'repos.json')
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        raise Refused('repository configuration must be an object')
    settings = data.get(str(repo)) or data.get(repo.name) or {}
    if not isinstance(settings, dict):
        raise Refused('repository settings must be an object')
    return settings


NO_TESTS_REASON = 'no test command configured or detected'
_NPM_PLACEHOLDER = 'no test specified'


def _pytest_configured(is_file, read):
    if is_file('pytest.ini'):
        return True
    for name, marker in (('pyproject.toml', '[tool.pytest'), ('setup.cfg', '[tool:pytest]')):
        try:
            if marker in read(name, errors='replace'):
                return True
        except OSError:
            pass
    return False


def detect_test_cmd(worktree, source_repo=None, *, base=None, env=None):
    """Infer a test command from a checkout or pinned base tree (Python, Node, Swift)."""
    root = Path(worktree)
    venv = Path(source_repo or root) / '.venv' / 'bin' / 'python'
    python = shlex.quote(str(venv) if venv.is_file() else sys.executable)

    def read(name, errors=None):
        if base is None:
            return (root / name).read_text(errors=errors)
        blob = _git(root, 'cat-file', 'blob', f'{base}:{name}', env=env, errors=errors)
        if blob.returncode:
            raise OSError(f'{name} is not a blob at base')
        return blob.stdout

    def kind(name, expected):
        if base is None:
            return (root / name).is_dir() if expected == 'tree' else (root / name).is_file()
        return _git(root, 'cat-file', '-t', f'{base}:{name}', env=env).stdout.strip() == expected

    if _pytest_configured(lambda name: kind(name, 'blob'), read):
        return f'{python} -m pytest'
    if kind('tests', 'tree'):
        prefix = 'PYTHONPATH=src ' if kind('src', 'tree') else ''
        return f'{prefix}{python} -m unittest discover -s tests'
    try:
        script = (json.loads(read('package.json')).get('scripts') or {}).get('test')
    except (OSError, ValueError, AttributeError):
        script = None
    if isinstance(script, str) and script.strip() and _NPM_PLACEHOLDER not in script:
        return 'npm test --silent'
    if kind('Package.swift', 'blob'):
        return 'swift test'
    return None


def run_tests(policy, cwd, command, timeout, log_path, runner=td.run_bounded, *, temp_dir=None):
    if not command:
        return {'status': 'no_tests', 'command': None}
    env, _ = td.worker_environment(policy)
    # Python reads and writes bytecode only under a fresh router-owned prefix, never an in-tree __pycache__
    # (linked or not), so bytecode planted in the worktree or behind a tracked cache link is never executed.
    with tempfile.TemporaryDirectory(prefix='llm-router-pycache-', dir=temp_dir) as pycache:
        env = dict(env, PYTHONPYCACHEPREFIX=pycache)
        result = runner(['/bin/sh', '-c', command], cwd, timeout, policy['run_task']['kill_grace_seconds'],
                        env=env,
                        stall_seconds=policy['run_job'].get('test_stall_seconds'))
    output = security.redact(result['stdout'] + result['stderr'])
    log_path.write_text(f'$ {security.redact(command)}\nexit={result["returncode"]} timed_out={result["timed_out"]} '
                        f'stalled={result.get("stalled")}\n{output}')
    status = ('timeout' if result['timed_out'] else 'passed' if result['returncode'] == 0 else 'failed')
    return gate.tighten_test_result(
        {'status': status, 'command': security.redact(command), 'returncode': result['returncode'],
         'elapsed_seconds': result['elapsed_seconds'], 'log': str(log_path),
         'tail': output[-policy['run_job'].get('test_output_tail_chars', 4000):]})


def _record_check_result(summary, result, label):
    """Reuse the router's captured command evidence, including failed and baseline runs."""
    if not result.get('command'):
        return
    evidence = summary['evidence']
    evidence['commands'].append(result['command'])
    evidence['exit_codes'].append(result.get('returncode'))
    evidence['output_tail'].append(result.get('tail'))
    summary['check_gaps'].append(
        f'{label}: covers the checks exercised by {result["command"]!r} '
        f'({result.get("status")}); does not establish coverage beyond that command.')


def _memory_proposals(value, warnings):
    return structured_outputs.memory_proposals(value, warnings)


def _normalize_memory_proposals(job):
    job['memory_proposals'] = _memory_proposals(
        job.get('memory_proposals', []), job.setdefault('warnings', []))


def _warn_direct_memory_edits(summary, worktree, paths):
    """Inspect both sides of complete diffs so removals and section renames count.

    Context only establishes section boundaries; it never triggers a warning itself.
    Fenced examples outside memory sections do not introduce memory headings.
    """
    def advance(line, state):
        depth, fence = state
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        elif marker:
            fence = marker[1]
        else:
            heading = re.match(r'^(#{1,6})\s+(.+?)\s*#*\s*$', line)
            if heading:
                level, title = len(heading[1]), heading[2].casefold()
                if title in ('decisions', 'open'):
                    depth = min(depth, level) if depth else level
                elif depth and level <= depth:
                    depth = 0
        return depth, fence

    env = _isolated_git_env()
    for path in sorted(paths):
        if Path(path).name != 'AGENTS.md':
            continue
        options = ('--no-renames', '--no-color', '--no-ext-diff', '--no-textconv', '--unified=2147483647')
        diff = _git(worktree, 'diff', *options, summary['base_sha'], '--', path, env=env).stdout
        if not diff:  # An untracked AGENTS.md is absent from the normal diff.
            diff = _git(worktree, 'diff', '--no-index', *options, '--', '/dev/null', path, env=env).stdout
        old, new, in_hunk = (0, None), (0, None), False
        for line in diff.splitlines():
            if line.startswith('@@ '):
                in_hunk = True
                continue
            if not in_hunk or not line or line[0] not in ' +-':
                continue
            prefix, text = line[0], line[1:]
            if prefix in ' -':
                old = advance(text, old)
            if prefix in ' +':
                new = advance(text, new)
            if ((prefix == '-' and old[0])
                    or (prefix == '+' and new[0])):
                warning = (f'{path}: direct Decisions/Open edit; use memory_proposals '
                           'in the job result for shared memory suggestions')
                if warning not in summary['warnings']:
                    summary['warnings'].append(warning)
                break


MERGE_BRIEF_LINES = 4
MERGE_BRIEF_CHARS = 200
SPOT_CHECKS = 3


# Openings of the entries run_job records itself; worker entries open with the worker's name instead.
_ADMIN_DECISIONS = ('Base: ', 'Branch: ', 'Scope: ', 'Publishing: ', 'Cleanup: ', 'Tests: ')
_DELETION_WARNING = 'unintended_deletion: '  # #398 job warnings: large_deletion and recent_revert
_HUNK_HEADER = re.compile(r'@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
_GIT_ESCAPE = re.compile(rb'\\([0-7]{3}|.)')
_GIT_ESCAPES = dict(zip(b'abtnvfr', b'\a\b\t\n\v\f\r'))


def _diff_target(raw):
    """Path named by a `+++ ` header, or None for a deleted file. Decodes git's C-style quoting."""
    target = raw[4:].removesuffix('\t')  # git ends an unquoted name containing spaces with a tab
    if len(target) > 1 and target[0] == target[-1] == '"':
        def decode(match):
            code = match.group(1)
            return bytes([int(code, 8) & 255 if len(code) == 3 else _GIT_ESCAPES.get(code[0], code[0])])
        target = _GIT_ESCAPE.sub(decode, target[1:-1].encode(errors='replace')).decode(errors='replace')
        # A control character in a file name stays escaped: each pointer is one line of the PR body.
        target = ''.join(c if c.isprintable() else c.encode('unicode_escape').decode() for c in target)
    return target[2:] if target.startswith('b/') else None


def _spot_checks(diff_text, limit=SPOT_CHECKS):
    """Up to `limit` `path:line` pointers to added, non-blank lines (#400): the first in each changed
    file, then further lines of those files while slots remain."""
    first, more, seen = [], [], set()
    path, line, old_left, new_left = None, 0, 0, 0
    for raw in (diff_text or '').split('\n'):
        if raw.startswith('diff --git '):  # never hunk content, which always has a one-character prefix
            path, old_left, new_left = None, 0, 0
        elif old_left <= 0 and new_left <= 0:  # headers appear only outside a hunk's counted lines
            hunk = _HUNK_HEADER.match(raw)
            if hunk:
                old_left, line, new_left = int(hunk[1] or 1), int(hunk[2]), int(hunk[3] or 1)
            elif raw.startswith('+++ '):
                path = _diff_target(raw)
        elif raw.startswith('+'):
            if path and raw[1:].strip():
                if path not in seen:
                    seen.add(path)
                    first.append(f'{path}:{line}')
                    if len(first) >= limit:
                        break
                elif len(more) < limit:
                    more.append(f'{path}:{line}')
            line += 1
            new_left -= 1
        elif raw.startswith('-'):
            old_left -= 1
        elif not raw or raw.startswith(' '):  # git may print a blank context line without its space
            line += 1
            old_left -= 1
            new_left -= 1
    return (first + more)[:limit]


def _decisions(job):
    """Worker decisions first: run_job records its administrative entries before any worker runs."""
    items = [d for d in job.get('decisions') or [] if isinstance(d, str)]
    return sorted(items, key=lambda d: d.startswith(_ADMIN_DECISIONS))


def _flagged_deletions(job):
    """The #398 guard's job warnings first, then the deleted paths (or a guard field when present)."""
    flags = [w.removeprefix(_DELETION_WARNING) for w in job.get('warnings') or []
             if isinstance(w, str) and w.startswith(_DELETION_WARNING)]
    guard = job.get('deletion_guard') if isinstance(job.get('deletion_guard'), dict) else {}
    paths = guard.get('flagged') or guard.get('deleted') or job.get('deleted_paths') or []
    return flags + [p for p in paths if isinstance(p, str) and p.strip()]


def merge_brief(job):
    """Short human merge brief from the #397 job-result fields. Shared by the PR body and the live feed."""
    def lines(value):
        items = [security.redact(v.strip())[:MERGE_BRIEF_CHARS] for v in value or [] if isinstance(v, str) and v.strip()]
        return items[:MERGE_BRIEF_LINES] + ([f'… {len(items) - MERGE_BRIEF_LINES} more'] if len(items) > MERGE_BRIEF_LINES else [])
    return {'decisions': lines(_decisions(job)), 'check_gaps': lines(job.get('check_gaps')),
            'deletions': lines(_flagged_deletions(job)),
            'spot_checks': lines(job.get('spot_checks'))[:SPOT_CHECKS]}


_PR_BODY_CLOSING = 'Merging needs a separate merge approval for the head SHA and green required checks.'


def merge_brief_markdown(job):
    """Markdown block for a PR body; wired into ``pr_gate.pr_body`` by ``_install_pr_body_merge_brief``."""
    brief = merge_brief(job)
    out = ['### Merge brief', '']
    for heading, key, empty in (('Decisions', 'decisions', 'none recorded'),
                                ('Gaps the checks do not cover', 'check_gaps', 'none recorded'),
                                ('Deletions flagged', 'deletions', 'none'),
                                ('Spot-check: can you explain this line?', 'spot_checks', 'no added lines')):
        out += [f'**{heading}**', '']
        out += [f'- `{item}`' if key == 'spot_checks' else f'- {item}' for item in brief[key]] or [f'- {empty}']
        out.append('')
    return '\n'.join(out).rstrip() + '\n'


def _append_merge_brief_to_pr_body(body, job):
    """Insert the merge brief before ``pr_gate``'s closing approval reminder (#400)."""
    block = merge_brief_markdown(job)
    stripped = (body or '').rstrip()
    if stripped.endswith(_PR_BODY_CLOSING):
        return stripped[:-len(_PR_BODY_CLOSING)].rstrip() + '\n\n' + block.rstrip() + '\n\n' + _PR_BODY_CLOSING
    return stripped + '\n\n' + block.rstrip() + '\n'


def _install_pr_body_merge_brief():
    """``pr_gate`` is out of scope for #400; extend its body builder once ``job_dispatch`` loads."""
    from . import pr_gate
    original = pr_gate.pr_body
    if getattr(original, '_merge_brief_installed', False):
        return

    @functools.wraps(original)
    def pr_body(job, head, leak, policy):
        return _append_merge_brief_to_pr_body(original(job, head, leak, policy), job)

    pr_body._merge_brief_installed = True
    pr_gate.pr_body = pr_body


_install_pr_body_merge_brief()


def parse_issue_number(task_text):
    """Issue number from a batch task header or closing/related lines in the task body."""
    if not task_text:
        return None
    header = _ISSUE_HEADER.search(task_text)
    if header:
        return int(header.group(1))
    from . import scheduler
    refs = scheduler._ISSUE_REF.findall(task_text)
    return int(refs[0]) if refs else None


def issue_number_from_job(job):
    """Linked issue on a committed job record, if any."""
    if not isinstance(job, dict):
        return None
    raw = job.get('issue_number')
    if type(raw) is int and raw > 0:
        return raw
    return None


def scheduled_unit_kind(task_class=None, role=None):
    """Map run-job / unit inputs to scheduler open-PR cap kinds (#587)."""
    tc = (task_class or '').strip().lower()
    if tc == 'review':
        return 'review'
    if tc == 'revision':
        return 'revision'
    if (role or '').strip().lower() == 'judge':
        return 'review'
    if (role or '').strip().lower() == 'merge':
        return 'merge'
    return 'coding'


def fetch_open_dlr_prs(policy, repo, open_prs=None):
    """Open DLR PR records for admission helpers (injected in tests, else gh pr list)."""
    from . import scheduler
    if open_prs is not None:
        records = open_prs
    else:
        from . import pr_gate
        settings = repo_settings(policy, Path(repo).expanduser().resolve())
        records = pr_gate.list_open_prs(policy, settings, Path(repo).expanduser().resolve())
    return [pr for pr in records if scheduler.is_dlr_pr(pr, policy)]


def open_pr_snapshot(policy, repo, open_prs=None):
    """(open DLR PRs, None) when the opt-in cap is on and PRs can be listed; otherwise (None, warning)."""
    from . import pr_gate, scheduler
    if not scheduler.open_pr_cap_enabled(policy):
        return None, None
    try:
        return fetch_open_dlr_prs(policy, repo, open_prs=open_prs), None
    except (pr_gate.Refused, Refused, config.ConfigError, OSError, subprocess.SubprocessError) as error:
        return None, 'open-PR cap not applied: ' + security.redact(str(error))[:200]


def open_pr_admission(policy, repo, kind, open_prs=None):
    """Admission for one unit kind under the opt-in open-PR cap; never raises (#587)."""
    from . import scheduler
    if not scheduler.open_pr_cap_enabled(policy) or not scheduler.holds_for_open_pr_cap(kind):
        return None
    prs, warning = open_pr_snapshot(policy, repo, open_prs=open_prs)
    if prs is None:
        return {'admitted': True, 'reason': 'open_prs_unavailable', 'unit_kind': kind,
                'cap': scheduler.open_pr_cap(policy), 'warning': warning}
    return scheduler.admit_scheduled_unit(kind, prs, policy)


def ensure_admitted(policy, repo, task_class=None, role=None, open_prs=None):
    """Hold new coding units when open DLR PRs are at or above the cap (#587).

    Raises only this module's Refused (never pr_gate.Refused), so run_job and bot_dispatch report it.
    """
    kind = scheduled_unit_kind(task_class, role)
    result = open_pr_admission(policy, repo, kind, open_prs=open_prs)
    if result is None:
        return None
    if not result['admitted']:
        raise Refused(
            f'open DLR PR cap reached ({result["open_count"]}/{result["cap"]}); '
            'hold new coding work until some PRs close')
    return result


def open_pr_list_snapshot(policy, repo, open_prs=None):
    """(open DLR PR records, warning) for one-PR-per-issue checks; never raises (#587)."""
    from . import pr_gate
    try:
        return fetch_open_dlr_prs(policy, repo, open_prs=open_prs), None
    except (pr_gate.Refused, Refused, config.ConfigError, OSError, subprocess.SubprocessError) as error:
        return None, 'open-PR list not applied: ' + security.redact(str(error))[:200]


def ensure_issue_pr_allowed(policy, repo, issue_number, task_class=None, role=None, open_prs=None):
    """Refuse a second coding PR for an issue; revision/review units may reuse the open branch (#587)."""
    from . import scheduler
    kind = scheduled_unit_kind(task_class, role)
    if not scheduler.holds_for_open_pr_cap(kind):
        return None
    if issue_number is None:
        return None
    if open_prs is not None:
        prs, warning = open_prs, None
    else:
        prs, warning = open_pr_list_snapshot(policy, repo)
    if prs is None:
        return {'allowed': True, 'reason': 'open_prs_unavailable', 'warning': warning}
    refusal = scheduler.refuse_new_pr(issue_number, prs, policy)
    if refusal['allowed']:
        return None
    raise Refused(
        f'issue #{issue_number} already has open DLR PR #{refusal["pr_number"]}; '
        f'push fast-forward revisions onto {refusal.get("branch") or "that branch"} instead of starting '
        'another PR branch')


def revision_target(policy, repo, issue_number, open_prs=None):
    """Open DLR PR branch tip to reuse for a revision run (#587), or None."""
    from . import scheduler
    if issue_number is None:
        return None
    prs = open_prs if open_prs is not None else fetch_open_dlr_prs(policy, repo)
    pr = scheduler.open_dlr_pr_for_issue(issue_number, prs, policy)
    if pr is None:
        return None
    branch = pr.get('head') or pr.get('headRefName')
    if not branch:
        return None
    tip = _git(Path(repo), 'rev-parse', '-q', '--verify', f'refs/heads/{branch}').stdout.strip()
    if not tip:
        return None
    return {'branch': branch, 'tip_sha': tip, 'pr_number': pr.get('number')}


def _validate_job_result(job):
    """An incomplete result cannot claim success, including after a review snapshot merge."""
    _normalize_memory_proposals(job)
    errors = []
    for field in ('decisions', 'check_gaps'):
        value = job.get(field)
        if not (isinstance(value, list) and value
                and all(isinstance(line, str) and line.strip() for line in value)):
            errors.append(f'{field} requires nonempty lines')
    evidence = job.get('evidence')
    if not isinstance(evidence, dict):
        errors.append('evidence requires commands, exit_codes and output_tail')
    else:
        fields = [evidence.get(key) for key in ('commands', 'exit_codes', 'output_tail')]
        if not all(isinstance(value, list) for value in fields):
            errors.append('evidence requires command, exit code and output tail lists')
        else:
            commands, codes, tails = fields
            if (len(commands) != len(codes) or len(commands) != len(tails)
                    or not all(isinstance(command, str) and command.strip() for command in commands)
                    or not all(type(code) is int for code in codes)
                    or not all(isinstance(tail, str) for tail in tails)):
                errors.append('evidence requires matching commands, integer exit codes and output tails')
            if job.get('ok') and job.get('test_command') and not commands:
                errors.append('evidence missing for the test command')
            if isinstance(job.get('check_gaps'), list) and len(job['check_gaps']) < len(commands):
                errors.append('check_gaps requires a line per command')
    if errors:
        job['result_errors'] = errors
        if job.get('ok'):
            job.update(ok=False, status='incomplete_result')
    else:
        job.pop('result_errors', None)
    return job


def _write_job_report(policy, summary):
    """Keep the existing vault report and its scrubber, placing evidence before its summary."""
    _normalize_memory_proposals(summary)
    path = brain.write_job_outcome(policy, summary)
    if path is None:
        return None
    scrub = brain._scrubber(policy)
    evidence = summary.get('evidence') or {}
    lines = ['## Evidence', '']
    for command, code, tail in zip(evidence.get('commands', []), evidence.get('exit_codes', []),
                                   evidence.get('output_tail', [])):
        lines += ['Command:', '', *('    ' + line for line in command.splitlines()), '',
                  f'Exit code: {code}', '', 'Output tail:', '',
                  *('    ' + line for line in tail.splitlines()), '']
    if not evidence.get('commands'):
        lines += ['No check commands ran.', '']
    for heading, field in (('Decisions', 'decisions'), ('Check gaps', 'check_gaps')):
        lines += [f'## {heading}', '']
        lines += [f'- {line}' for line in summary.get(field) or []] or ['- incomplete']
        lines.append('')
    lines += ['## Memory proposals', '']
    for item in summary['memory_proposals']:
        reason = f' (reason: {item["reason"]})' if item.get('reason') else ''
        lines.append(f'- {item["kind"]}: {item["text"]}{reason}')
    if not summary['memory_proposals']:
        lines.append('- None proposed.')
    lines.append('')
    text = path.read_text()
    path.write_text(text.replace('## Summary\n', scrub('\n'.join(lines)) + '\n## Summary\n', 1))
    return path


def _is_bytecode_cache(path):
    """A CPython 3 cache file: .pyc/.pyo directly inside a __pycache__ directory. A .pyc anywhere else can be
    imported as a sourceless module, so it is a real change."""
    parts = path.split('/')
    return len(parts) >= 2 and parts[-2] == '__pycache__' and parts[-1].endswith(('.pyc', '.pyo'))


def remove_bytecode_caches(cwd):
    """Delete every untracked .pyc/.pyo and any symlinked __pycache__ the worker left, including gitignored ones
    (git status does not list those), so tests rebuild caches from the reviewed source and never run planted
    bytecode. The walk holds directory descriptors and never follows links, and each deletion is relative to the
    descriptor, so a path swapped mid-walk (e.g. by a leftover worker process) cannot redirect it outside the tree.
    A link is removed itself, never its target."""
    tracked = set(filter(None, _git(cwd, 'ls-tree', '-r', '--name-only', '-z', 'HEAD').stdout.split('\0')))
    for folder, dirs, files, dir_fd in os.fwalk(str(cwd), follow_symlinks=False):
        rel_dir = os.path.relpath(folder, str(cwd))
        if rel_dir == '.' and '.git' in dirs:
            dirs.remove('.git')
        # A symlinked __pycache__ is never descended into; it may be listed with the dirs or the files.
        # Anything tracked at HEAD is baseline content and is never removed.
        for name in list(dirs):
            rel = name if rel_dir == '.' else f'{rel_dir}/{name}'.replace(os.sep, '/')
            if name == '__pycache__' and stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode):
                dirs.remove(name)
                if rel not in tracked:
                    os.unlink(name, dir_fd=dir_fd)
        for name in files:
            rel = name if rel_dir == '.' else f'{rel_dir}/{name}'.replace(os.sep, '/')
            if rel in tracked:
                continue
            linked = stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode)
            if (name == '__pycache__' and linked) or name.endswith(('.pyc', '.pyo')):
                os.unlink(name, dir_fd=dir_fd)


def changed_paths(cwd):
    """Paths with any change vs HEAD (tracked or untracked), from porcelain -z. Untracked interpreter caches are
    left out (counting them caused spurious out-of-scope failures); tracked ones still count."""
    out = _git(cwd, 'status', '--porcelain', '-z', '--untracked-files=all',
               env=_isolated_git_env()).stdout
    entries, paths, skip = out.split('\0'), set(), False
    for entry in entries:
        if skip:
            skip = False
            paths.add(entry)
            continue
        if len(entry) < 4:
            continue
        if not (entry.startswith('?? ') and _is_bytecode_cache(entry[3:])
                and not os.path.islink(os.path.join(cwd, entry[3:]))):
            paths.add(entry[3:])
        if entry[0] in 'RC':
            skip = True  # next entry is the rename source
    return paths


def _has_changes(cwd):
    return bool(_git(cwd, 'status', '--porcelain', '--untracked-files=all',
                     env=_isolated_git_env()).stdout.strip())


def _report_leak_check(policy, worktree, base_sha):
    # Include even ignored reports, but never follow an unsafe report path.
    try:
        stackwich._safe_path(worktree)
    except ValueError:
        return {'status': 'clean', 'findings': []}  # evidence validation rejects unsafe paths
    return security.leak_check(worktree, base_sha, [stackwich.REPORT_PATH], td.private_terms(policy),
                               **td.leak_options(policy))


def _retry_note(attempt, tests, fence_paths=(), dead_ends=(), task_goal=''):
    if attempt.get('refused'):
        return None
    return retry_feedback.build_retry_prompt(
        tests, attempt=attempt, fence_paths=fence_paths, dead_ends=dead_ends, task_goal=task_goal)


def _commit_message(task_text, job_id, workers, tests, verified=False):
    title = next((line.strip('# ').strip() for line in task_text.splitlines() if line.strip()), 'task')
    title = security.redact(title)[:60]
    return (f'router: {title}\n\nRouter-Job: {job_id}\nWorkers: {", ".join(workers) or "none"}\n'
            f'Tests: {tests.get("status")}\nCommitted by run-job in a worktree branch; not pushed.' +
            ('\n\nStackwich: verified' if verified else ''))


def hops(summary):
    """Every worker run in the job, in order: worker, reason (ok, quota_error, auth_error, timeout, ...)."""
    out = []
    for attempt in summary.get('attempts') or []:
        for run in attempt.get('runs') or []:
            if run.get('worker'):
                out.append({'cycle': attempt.get('attempt'), 'worker': run['worker'],
                            'reason': run.get('reason') or td.hop_reason(run), 'ok': bool(run.get('ok')),
                            'elapsed_seconds': run.get('elapsed_seconds'),
                            'unavailable': bool(run.get('quota_error') or run.get('auth_error'))})
    return out


def reserve_output_stamp(out_dir, stamp, job_id):
    """Claim a unique output stamp (`stamp`, `stamp-2`, ...) for one job in `out_dir`; return it.

    The claim is an exclusively created `<stamp>-job.json` naming the job, so concurrent jobs (threads or
    processes, any repo) never get the same stamp. A stamp that older output files already use is skipped."""
    out_dir = Path(out_dir)
    n = 1
    while True:
        name = stamp if n == 1 else f'{stamp}-{n}'
        n += 1
        if any(out_dir.glob(f'{name}-a*')):
            continue
        try:
            fd = os.open(out_dir / f'{name}-job.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, 'w') as handle:
            json.dump({'job_id': job_id}, handle)
        return name


def default_meter_refresh(select=None, meter=None, worker=None):
    """The refresher run_job uses when none is passed (#324).

    Only a job that lets the router pick workers from its own meters (no injected select or meter and no
    forced worker, as the CLI's plain `run-job` does) refreshes them while it runs. A fake or pinned run
    has nothing to keep fresh and must never reach a live observer, so it gets None."""
    if select is None and meter is None and worker is None:
        from . import quota_service
        return quota_service.refresh_during_run
    return None


class MetersRefreshedDuringRun:
    """Run `refresh(policy, running, sleep=...)` on a daemon thread for the life of one job body (#324).

    `running()` is true until the body ends. `sleep` is the stop event's wait, so the job never waits out
    a refresh period. A refresher failure is a warning, never a job failure. The report lands in
    summary['meter_refresh'] from the job's own thread.

    The join is bounded (#338) by quota_service.during_run_join_timeout: the longest per-observer hard
    timeout plus a grace. A refresher that outlives it is reported as status 'timeout' with a warning,
    and the daemon thread (already told to stop) cannot keep the process alive."""

    def __init__(self, policy, summary, refresh, join_timeout=None):
        self.policy, self.summary, self.refresh = policy, summary, refresh
        self.join_timeout = join_timeout
        self.stop = threading.Event()
        self.thread, self.report, self.error = None, None, None

    def running(self):
        return not self.stop.is_set()

    def _run(self):
        try:
            self.report = self.refresh(self.policy, self.running, sleep=self.stop.wait)
        except Exception as error:  # a meter problem never fails the job
            self.error = f'{type(error).__name__}: {security.redact(str(error))[:200]}'

    def __enter__(self):
        if self.refresh is not None:
            self.thread = threading.Thread(target=self._run, name='meter-refresh-during-run', daemon=True)
            self.thread.start()
        return self

    def __exit__(self, *exc):
        if self.thread is None:
            return False
        self.stop.set()
        bound = self.join_timeout
        if bound is None:
            from . import quota_service
            bound = quota_service.during_run_join_timeout(self.policy)
        self.thread.join(bound)
        if self.thread.is_alive():
            self.summary['meter_refresh'] = {'status': 'timeout', 'cycles': None, 'join_timeout_seconds': bound}
            self.summary['warnings'].append(
                f'meter refresh during run did not stop within {bound:g}s; left its daemon thread '
                f'{self.thread.name!r} signalled to stop')
        elif self.error:
            self.summary['meter_refresh'] = {'status': 'error', 'cycles': None}
            self.summary['warnings'].append(f'meter refresh during run failed: {self.error}')
        else:
            self.summary['meter_refresh'] = {'status': 'ok', 'cycles': (self.report or {}).get('cycles', 0)}
        return False


def run_job(repo, task_file, base=None, branch=None, test_cmd=None, size='full', worker=None,
            keep=None, policy=None, run_task=td.run_task, select=None, now=None, test_runner=td.run_bounded,
            popen=subprocess.Popen, notifier=None, meter=None, task_class=None,
            orchestrator=None, reviewer=None, allowed_paths=None, role=None, orchestrator_decision=None,
            record_decision=None, adapter: Orchestrator | None = None, meter_refresh=None, open_prs=None):
    """keep: True (--keep), False (--prune) or None (keep on success, prune on failure).
    meter(worker) -> percent, quota observation (with reset time), or None (default: the cached meter, never a live read).
    meter_refresh(policy, running, sleep=...) refreshes meters on a background thread while the job body runs
    (#324). None picks default_meter_refresh (quota_service.refresh_during_run on the plain CLI path only);
    False turns it off.
    task_class ranks workers by class_order.<task_class> (see selection.select).
    adapter runs the job phase hooks; the default is NativeOrchestrator.
    reviewer(name, packet, prompt, policy) is the batch-review callable; None uses unit_review.default_reviewer.
    record_decision(orchestrator_decision) logs a deferred orchestrator switch once the repo, task and
    branch checks have passed, so a refused job records none (#212)."""
    policy = policy or config.load_policy()
    if role is not None:
        from . import roles
        roles.role_order(policy, role)  # invalid role -> ConfigError before any worktree
        run_task = functools.partial(run_task, role=role)
    detected_orch = orch_module.resolve(orchestrator, orchestrator_decision)
    if task_class is not None:
        config.worker_order(policy, task_class)  # unknown class -> ConfigError before any worktree
        run_task = functools.partial(run_task, task_class=task_class)
    if worker is not None and config.blocked_worker(policy, worker):
        raise Refused(f'{worker} is in never; remove it from never to use it')
    started = now or td.now_local(policy)
    stamp = started.strftime('%Y%m%d-%H%M%S')
    top = _git(Path(repo).expanduser(), 'rev-parse', '--show-toplevel')
    if top.returncode != 0:
        raise Refused('repo is not a git repository')
    repo = Path(top.stdout.strip()).resolve()
    if _git(repo, 'rev-parse', '--is-bare-repository').stdout.strip() == 'true':
        raise Refused('bare repositories are not supported')
    task_path = Path(task_file).expanduser().resolve()
    task_text = task_path.read_text()
    if allowed_paths is not None:
        try:
            scope = sorted({task_dag._scope_path(p) for p in allowed_paths})
        except task_dag.DagError as error:
            raise Refused(f'invalid allowed path: {error}') from None
    else:
        scope = parse_allowed_paths(task_text)
    settings = repo_settings(policy, repo)
    if test_cmd:
        test_source = 'cli'
    elif settings.get('test_cmd'):
        test_cmd, test_source = settings['test_cmd'], 'config'
    else:
        test_cmd, test_source = None, None
    allow_no_tests = settings.get('allow_no_tests') is True
    test_timeout = settings.get('test_timeout_seconds', policy['run_job']['test_timeout_seconds'])
    base_ref = base or 'HEAD'
    base_sha = resolve_base(repo, base_ref)
    if not base_sha:
        raise Refused(f'base {base_ref!r} is not a commit')
    issue_number = parse_issue_number(task_text)
    revision_mode = (task_class or '').strip().lower() == 'revision'
    reuse_branch = False
    user_branch = branch
    slug = slugify(task_path.stem)
    exists = lambda name: _git(repo, 'rev-parse', '-q', '--verify', f'refs/heads/{name}').returncode == 0
    if branch is not None:
        if _git(repo, 'check-ref-format', '--branch', branch).returncode != 0:
            raise Refused(f'invalid branch name {branch!r}')
        if exists(branch) and not revision_mode:
            raise Refused(f'branch {branch} already exists')
    root = _path(policy, 'worktree_root', 'worktrees')
    prefix = policy['run_job'].get('branch_prefix', 'router/')
    from . import live_jobs_feed
    requested_branch = branch
    if revision_mode and issue_number is None:
        raise Refused('revision class requires an issue number in the task file (for example Related: #593)')
    if revision_mode and issue_number is not None:
        target = revision_target(policy, repo, issue_number, open_prs=open_prs)
        if target is not None:
            requested_branch = target['branch']
            base_sha = target['tip_sha']
            reuse_branch = True
            base_ref = target['branch']
        else:
            raise Refused(f'revision blocked: no open DLR PR found for issue #{issue_number}')
    if revision_mode and user_branch is not None and reuse_branch and user_branch != requested_branch:
        raise Refused(
            f'revision cannot reuse branch {user_branch!r}: open DLR PR for issue #{issue_number} '
            f'is on {requested_branch!r}')
    if revision_mode and user_branch is not None and exists(user_branch) and not reuse_branch:
        raise Refused(
            f'revision cannot reuse branch {user_branch!r}: no open DLR PR on that branch for the linked issue')

    def pick_names():
        """`(worktree, branch)` for the first free job id. A job id is never reused while any output claim
        names it: a start that crashed, or one that has pruned its worktree and not yet saved its result,
        still owns its id (#288)."""
        claimed_ids = {owner for _, owner in live_jobs_feed.read_claims(
            td._router_path(policy, 'output_dir', 'logs/task-output'))}
        n = 1
        while True:  # two jobs started in the same second get a -N suffix
            suffix = '' if n == 1 else f'-{n}'
            path = root / f'{slugify(repo.name)}-{stamp}{suffix}'
            candidate = requested_branch or f'{prefix}{slug}-{stamp}{suffix}'
            branch_taken = (requested_branch is None and exists(candidate)
                            and not (reuse_branch and candidate == requested_branch))
            if not (path.exists() or path.name in claimed_ids
                    or (_path(policy, 'jobs_dir', 'logs/jobs') / f'{path.name}.json').exists()
                    or branch_taken):
                return path, candidate
            n += 1

    worktree, branch = pick_names()
    if _git(repo, 'check-ref-format', '--branch', branch).returncode != 0:
        raise Refused(f'invalid branch name {branch!r}')
    job_id = worktree.name
    if record_decision is not None and orchestrator_decision is not None:
        orchestrator_decision = record_decision(orchestrator_decision)
        detected_orch = orch_module.resolve(orchestrator, orchestrator_decision)
    out_dir = td._router_path(policy, 'output_dir', 'logs/task-output')
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {'job_id': job_id, 'output_stamp': None, 'repo': str(repo), 'task': task_path.name, 'base': base_ref,
               'base_sha': base_sha, 'branch': branch, 'worktree': str(worktree), 'size': size,
               **({'issue_number': issue_number} if issue_number is not None else {}),
               **({'revision_branch': True} if reuse_branch else {}),
               'orchestrator': detected_orch['orchestrator'], 'orchestrator_reason': detected_orch['reason'],
               'started_at': started.isoformat(timespec='seconds'), 'finished_at': None,
               'ok': False, 'status': None, 'commit': None, 'diff_stat': '', 'tests': [],
               'decisions': [
                   f'Base: {base_ref!r} ' + ('explicitly requested.' if base else 'chosen by default.'),
                   'Branch: ' + ('explicitly requested.' if requested_branch else 'router-generated by default.'),
                   'Scope: ' + (f'limited to {scope!r}.' if scope else 'no allowed paths declared; existing scope policy applies.'),
                   'Publishing: push, merge and PR creation are out of scope for run-job.',
                   'Cleanup: ' + ('keep on success and prune on failure by default.' if keep is None
                                  else 'explicitly keep the worktree.' if keep else 'explicitly prune the worktree.'),
               ],
               'check_gaps': [], 'evidence': {'commands': [], 'exit_codes': [], 'output_tail': []},
               'memory_proposals': [],
               'test_command': None, 'test_command_source': None, 'allow_no_tests': allow_no_tests,
               'tests_status': None, 'leak_check': None, 'blocked_by_leak_check': False, 'triage': None,
               'allowed_paths': scope, 'diff_scope': None,
               'risk_tier': 'medium', 'approval_required': True,
               'permission_ladder': tool_gateway.ladder_for(policy), 'worker_permissions': {},
               'attempts': [], 'workers': [], 'worktree_state': None, 'branch_state': None,
               'main_checkout_untouched': None, 'handoffs': [], 'warnings': [],
               'review_required': False, 'review': None, 'task_class': task_class}
    if role is not None:
        summary['role'] = role
    if orchestrator_decision is not None:
        summary['orchestrator_decision'] = orch_module.decision_summary(orchestrator_decision)
    with RepoLock(_path(policy, 'lock_dir', 'logs/locks'), repo), _NoSleep(policy, popen):
        before = main_state(repo)
        # The names were picked before the lock was held. Another start in this repository may have used
        # them and finished in between, so pick again now that no other start here can interleave.
        worktree, branch = pick_names()
        if worktree.name != job_id:
            if requested_branch is not None and exists(requested_branch) and not reuse_branch:
                raise Refused(f'branch {requested_branch} already exists')
            job_id = worktree.name
            summary.update(job_id=job_id, branch=branch, worktree=str(worktree))
        worktree.parent.mkdir(parents=True, exist_ok=True)
        # Worker logs and live events are named by this stamp; jobs started in the same second (any repo) must
        # never share it, or they would write into each other's files and show in each other's live lane.
        # The claim file only reserves the stamp (exclusive create). Which job owns it is recorded under the
        # jobs directory, where the worker does not write. Both are released if the job cannot start, so a
        # refused start never leaves a claim naming a job it does not belong to. Job ids named by a claim are
        # never handed out again (see the id loop above), so one claim names each job id.
        jobs_dir = _path(policy, 'jobs_dir', 'logs/jobs')
        stamp = summary['output_stamp'] = reserve_output_stamp(out_dir, stamp, job_id)
        admitted = True
        try:
            admission = ensure_admitted(policy, repo, task_class=task_class, role=role, open_prs=open_prs)
            if admission and admission.get('warning'):
                summary['warnings'].append(admission['warning'])
            allow = ensure_issue_pr_allowed(policy, repo, issue_number, task_class=task_class, role=role,
                                            open_prs=open_prs)
            if isinstance(allow, dict) and allow.get('warning'):
                summary['warnings'].append(allow['warning'])
            live_jobs_feed.write_stamp_record(jobs_dir, job_id, stamp)
            _create_job_clone(repo, _clone_home(policy, job_id), worktree, branch, base_sha,
                              reuse_branch=reuse_branch)
        except Refused as refusal:
            admitted = False
            summary['status'] = 'refused'
            summary['warnings'].append(str(refusal))
            live_jobs_feed.delete_stamp_record(jobs_dir, job_id)
            try:
                (out_dir / f'{stamp}-job.json').unlink()
            except OSError:
                pass
            summary['finished_at'] = td.now_local(policy).isoformat(timespec='seconds')
            return _store_job(policy, summary, _held_repo_lock=True)
        except BaseException:
            try:
                (out_dir / f'{stamp}-job.json').unlink()
            except OSError:
                pass
            live_jobs_feed.delete_stamp_record(jobs_dir, job_id)
            raise
        try:
            if not test_cmd:  # detected at base, so the worker cannot choose the command that judges it
                test_cmd = detect_test_cmd(worktree, repo)
                test_source = 'auto' if test_cmd else None
            summary['test_command'] = security.redact(test_cmd) if test_cmd else None
            summary['test_command_source'] = test_source
            summary['decisions'].append(
                f'Tests: command from {test_source or "none"}; explicit no-tests opt-in is {allow_no_tests}.')
            if test_cmd or allow_no_tests:
                inner = NativeOrchestrator() if adapter is None else adapter
                phase_runner = inner if isinstance(inner, TracingOrchestrator) else TracingOrchestrator(
                    policy, summary, inner=inner, task_class=task_class)
                refresher = (default_meter_refresh(select, meter, worker) if meter_refresh is None
                             else meter_refresh or None)
                with MetersRefreshedDuringRun(policy, summary, refresher):
                    _job_body(policy, summary, task_path, task_text, worktree, size, worker, test_cmd,
                              test_timeout, stamp, out_dir, run_task, select, test_runner,
                              phase_runner, allow_no_tests,
                              meter or (lambda w: handoff.meter_observation(w, policy=policy)),
                              clock=(lambda: now) if now is not None else (lambda: td.now_local(policy)),
                              reviewer=reviewer, scope=scope, task_class=task_class)
            else:  # fail before spending a worker run on a change nothing would verify
                summary.update(status='no_tests', tests_status='no_tests', reason=NO_TESTS_REASON)
                summary['warnings'].append(NO_TESTS_REASON + ': set test_cmd, pass --test-cmd, or set '
                                           '"allow_no_tests": true in repos.json')
        except Refused as refusal:
            summary['status'] = 'refused'
            summary['warnings'].append(str(refusal))
        except Exception as error:  # report and still clean up
            summary['status'] = 'error'
            summary['warnings'].append(f'{type(error).__name__}: {security.redact(str(error))[:300]}')
        finally:
            _finish(policy, summary, repo, worktree, branch, base_sha, keep)
            after = main_state(repo)
            summary['main_checkout_untouched'] = after == before
            if after != before:
                summary['ok'] = False
                summary['warnings'].append('main checkout state changed during the job: review it')
    for field, label, covers, gap in (
            ('leak_check', 'Leak check', 'configured leak rules on the scanned changes', 'prove absence of every possible secret'),
            ('diff_scope', 'Scope check', 'changed paths against declared allowed paths', 'verify behavior'),
            ('stackwich', 'Stackwich', 'the required worker report and router verification', 'replace independent review'),
            ('fail_first', 'Fail-first', 'the reproducer against base and changed product code', 'cover unrelated regressions')):
        check = summary.get(field) or {}
        if check and check.get('status') not in ('disabled', 'pending'):
            summary['check_gaps'].append(
                f'{label}: covers {covers} ({check.get("status")}); does not {gap}.')
    summary['check_gaps'].append(
        'Main checkout: covers HEAD, branch and worktree status before and after the job; '
        'does not inspect other repositories or external services.')
    if not summary['evidence']['commands']:
        summary['check_gaps'].append('Tests: no check command ran; does not establish tested behavior.')
    _validate_job_result(summary)
    if not summary['ok']:
        cause = td.failure_fields(summary['attempts'])
        for key in ('failure_reason', 'stderr_tail', 'error'):
            if cause.get(key) and not summary.get(key):
                summary[key] = cause[key]
    summary['hops'] = hops(summary)
    learned = lessons.learn_from_fixed_job(policy, summary)
    if learned is not None:
        summary['lesson_learned'] = learned
    summary['finished_at'] = td.now_local(policy).isoformat(timespec='seconds')
    try:  # trace write is best-effort: never lose the job record over it
        root_span = traces.record_span(
            policy, job_id, name=f'job:{job_id}', kind='job', span_id=f'{job_id}-root',
            side_effect='mutating' if summary.get('commit') else 'read_only',
            status='ok' if summary.get('ok') else 'failed',
            worker=(summary.get('workers') or [None])[-1],
            inputs={'task': summary.get('task'), 'base_sha': summary.get('base_sha')},
            outputs={'commit': summary.get('commit'), 'tests_status': summary.get('tests_status')},
            error=None if summary.get('ok') else (summary.get('status') or 'failed'),
            started_at=summary.get('started_at'), finished_at=summary.get('finished_at'),
        )
        summary['trace_id'] = root_span['trace_id']
    except Exception as error:
        summary['warnings'].append(f'trace not recorded: {type(error).__name__}: '
                                   f'{security.redact(str(error))[:200]}')
    if summary.get('commit'):
        try:
            record_approval_wait(
                policy, summary,
                exit_status='pending' if summary.get('approval_required') else 'not_required',
                finished_at=summary.get('finished_at'))
        except Exception as error:
            summary['warnings'].append(f'trace not recorded: {type(error).__name__}: '
                                       f'{security.redact(str(error))[:200]}')
    summary = security.redact_obj(summary)
    try:  # outcome feedback: a scorecard write never fails the job
        feedback.record_job_feedback(policy, summary, task_class)
    except Exception as error:
        summary['warnings'].append(f'scorecard update failed: {type(error).__name__}: '
                                   f'{security.redact(str(error))[:200]}')
    summary = _store_job(policy, summary)
    try:  # the vault note is a by-product: never fail the job over it
        note_path = _write_job_report(policy, summary)
    except OSError as error:
        note_path = None
        summary['warnings'].append(f'vault note not written: {security.redact(str(error))[:200]}')
    summary['vault_note'] = str(note_path) if note_path else None
    summary = _store_job(policy, summary)
    td.append_ledger(td._router_path(policy, 'ledger', 'logs/ledger.csv'),
                     [started.strftime('%Y-%m-%d %H:%M'), 'run-job', f'run-job {job_id} {task_path.name}',
                      '+'.join(summary['workers']) or 'none', '',
                      f'{summary["status"]}; branch={branch}; commit={(summary["commit"] or "none")[:10]}; '
                      f'tests={summary["tests_status"]}; leak={(summary["leak_check"] or {}).get("status")}; '
                      f'worktree={summary["worktree_state"]}'])
    alerts.job_alert(policy, summary, notifier=notifier)
    return summary


RESEARCH_REFUSAL = 'research class is never routed to a worker; the orchestrator handles research directly'


def bot_dispatch(repo, task_file, task_class='feature', size=None, base=None, branch=None,
                 test_cmd=None, worker=None, keep=None, policy=None, run_job_fn=None, **kwargs):
    """Map task_class + size to class_order, call run-job, and return one compact JSON summary
    with action, worker, job_id and reason. Refuses research tasks before touching the repo."""
    policy = policy or config.load_policy()
    normalized_class = (task_class or 'feature').strip().lower()
    resolved_size = size or ('draft' if normalized_class == 'draft' else 'full')
    if normalized_class == 'research':
        return {'ok': False, 'action': 'refused', 'worker': None, 'job_id': None,
                'reason': RESEARCH_REFUSAL, 'refused': RESEARCH_REFUSAL,
                'task_class': normalized_class, 'size': resolved_size}
    if normalized_class not in config.TASK_CLASSES:
        reason = f'unknown task class {task_class!r}: use one of {", ".join(config.TASK_CLASSES)}'
        return {'ok': False, 'action': 'refused', 'worker': None, 'job_id': None,
                'reason': reason, 'refused': reason, 'task_class': task_class, 'size': resolved_size}
    if resolved_size not in ('draft', 'full'):
        reason = f'size must be draft or full (got {resolved_size!r})'
        return {'ok': False, 'action': 'refused', 'worker': None, 'job_id': None,
                'reason': reason, 'refused': reason, 'task_class': normalized_class, 'size': resolved_size}
    order = config.worker_order(policy, normalized_class)
    runner = run_job_fn or run_job
    try:
        job = runner(repo, task_file, base=base, branch=branch, test_cmd=test_cmd,
                     size=resolved_size, worker=worker, keep=keep, policy=policy,
                     task_class=normalized_class, **kwargs)
    except (Refused, config.ConfigError) as refusal:
        reason = str(refusal)
        return {'ok': False, 'action': 'refused', 'worker': None, 'job_id': None,
                'reason': reason, 'refused': reason, 'task_class': normalized_class,
                'size': resolved_size, 'class_order': order}
    status = job.get('status')
    chosen = (job.get('worker')
              or (job['workers'][-1] if job.get('workers') else None)
              or (config.ORCHESTRATOR if status == 'handoff_to_orchestrator' else None))
    if status == 'handoff_to_orchestrator':
        action = 'handoff_to_orchestrator'
    elif status == 'refused':
        action = 'refused'
    elif job.get('ok'):
        action = 'dispatched'
    else:
        action = 'failed'
    reason = (job.get('reason')
              or (job['warnings'][-1] if job.get('warnings') else None)
              or status
              or ('committed' if job.get('ok') else 'failed'))
    return {'ok': bool(job.get('ok')), 'action': action, 'worker': chosen,
            'job_id': job.get('job_id'), 'reason': reason, 'status': status,
            'task_class': normalized_class, 'size': resolved_size, 'class_order': order,
            'branch': job.get('branch'), 'commit': job.get('commit')}


_DEFAULT_CAFFEINATE = Path('/usr/bin/caffeinate')


def resolve_caffeinate_path(policy) -> Path | None:
    """Return the caffeinate binary for this job, or None when sleep prevention is off."""
    run_job = policy.get('run_job', {})
    if not run_job.get('caffeinate', False):
        return None
    override = run_job.get('caffeinate_path')
    candidate = Path(override) if override else _DEFAULT_CAFFEINATE
    return candidate if candidate.is_file() else None


class _NoSleep:
    """`caffeinate -i -w <pid>` for the job only (run_job.caffeinate); exits with us. No window."""

    def __init__(self, policy, popen):
        self.caffeinate = resolve_caffeinate_path(policy)
        self.enabled = self.caffeinate is not None
        self.popen, self.process = popen, None

    def __enter__(self):
        if self.enabled:
            try:
                self.process = self.popen([str(self.caffeinate), '-i', '-w', str(os.getpid())],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL)
            except OSError:
                self.process = None
        return self

    def __exit__(self, *exc):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def _repair_worker_report(policy, summary, worktree, task_path, cycle, worker, run_task, options):
    """One report-only invocation inside the current cycle. Not a product retry."""
    paths = changed_paths(worktree) - {stackwich.REPORT_PATH}
    before = stackwich.fingerprints(worktree, paths)
    if resolve_base(worktree, 'HEAD') != summary['base_sha']:
        return None, 'repair_worktree_changed'
    repair = {key: value for key, value in options.items()
              if key not in ('exclude', 'tried', '_claude_pinned', 'handoff')}
    repair.update(
        worker=worker, allow_dirty=True, stamp=f"{options['stamp']}-report-repair",
        extra_prompt=(options['extra_prompt'] + '\n\n## Worker report format repair\n'
                      'Rewrite only the Stackwich report using schema version 1. '
                      'Keep the same cycle, worktree, and evidence. Do not edit product files or Git metadata.'),
    )
    try:
        result = run_task(task_path, worktree, **repair)
    except Refused:
        return None, 'repair_run_failed'
    if (resolve_base(worktree, 'HEAD') != summary['base_sha']
            or changed_paths(worktree) - {stackwich.REPORT_PATH} != paths
            or stackwich.fingerprints(worktree, paths) != before):
        return None, 'repair_worktree_changed'
    if result.get('blocked_by_leak_check') or (result.get('leak_check') or {}).get('status') != 'clean':
        return None, 'repair_leak_check'
    if (not result.get('ok') or result.get('worker') != worker
            or (result.get('stackwich') or {}).get('status') != 'required'):
        return None, 'repair_run_failed'
    if _report_leak_check(policy, worktree, summary['base_sha'])['status'] != 'clean':
        return None, 'repair_leak_check'
    evidence = stackwich.evidence(worktree, paths, cycle)
    return evidence, evidence.get('output_error')


def _plan_job(policy, summary, worktree, task_text):
    repo_map = agent_map.load_repo_map(worktree)
    repo_lessons = lessons.render_for_prompt(policy, summary.get('repo') or worktree)
    nav_result = None
    nav_cfg = (policy.get('run_job') or {}).get('context_navigator') or {}
    if nav_cfg is True or (isinstance(nav_cfg, dict) and nav_cfg.get('enabled')):
        opts = nav_cfg if isinstance(nav_cfg, dict) else {}
        nav_result = context_navigator.navigate(
            worktree,
            task_text,
            top_folders=opts.get('top_folders', 2),
            top_files=opts.get('top_files', 5),
            top_chunks=opts.get('top_chunks', 5),
            fallback_limit=opts.get('fallback_limit', 2),
        )
        summary['context_navigator'] = {
            'enabled': True,
            'selected_folders': nav_result['selected_folders'],
            'selected_files': nav_result['selected_files'],
            'recovered_files': nav_result['recovered_files'],
            'recall': None,
        }
    nav_block = context_navigator.format_for_prompt(nav_result) if nav_result else ''
    base_instructions = '\n\n'.join(filter(None, [shared_skills.render_worker_rules(),
                                               handoff.WORKER_INSTRUCTIONS, repo_map, repo_lessons, nav_block]))
    return base_instructions, nav_result


class _MeteredProcess:
    """Attach the running worker's own meter to the bounded runner's process poll.

    Stop only the session created by run_bounded, with its existing grace period. The
    caller checkpoints after the process and its output readers have stopped.
    """
    def __init__(self, process, check, grace):
        self.process, self.check, self.grace = process, check, grace

    def __getattr__(self, name):
        return getattr(self.process, name)

    def poll(self):
        code = self.process.poll()
        if code is None and self.check():
            td._kill_group(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=self.grace)
            except subprocess.TimeoutExpired:
                td._kill_group(self.process.pid, signal.SIGKILL)
                self.process.wait()
            return self.process.returncode
        return code


class _HandoffLeak(Exception):
    def __init__(self, scan):
        self.scan = scan


def _job_body(policy, summary, task_path, task_text, worktree, size, worker, test_cmd, test_timeout,
              stamp, out_dir, run_task, select, test_runner, adapter, allow_no_tests=False,
              meter=handoff.meter_percent, reviewer=None, scope=None, task_class=None, clock=None):
    # 'no_tests' passes only on the repo's explicit opt-in; anything else ('skipped', 'not_run') never does.
    clock = clock or (lambda: td.now_local(policy))
    passing = ('passed', 'no_tests') if allow_no_tests else ('passed',)
    base_instructions, nav_result = adapter.plan(_plan_job, policy, summary, worktree, task_text)
    require_fail_first = fail_first.is_bug_task(task_text, task_class=task_class, policy=policy)
    if require_fail_first:
        summary['fail_first'] = {'required': True, 'status': 'pending'}
    extra = base_instructions  # every worker writes a handoff note at checkpoints and on stop
    test_artifacts, worker_paths = set(), set()
    pending = {}
    # The dispatcher owns worker identity. Tag only this invocation's copied policy,
    # then remove the private tag before starting the process (all prompt modes work).
    monitored_policy = deepcopy(policy)
    marker = 'LLM_ROUTER_HANDOFF_WORKER'
    environments = monitored_policy['run_task'].setdefault('env', {})
    for name in td.coding_workers(policy):
        environments.setdefault(name, {}).setdefault('set', {})[marker] = name

    def read_meter(name):
        try:
            return meter(name) if name else None
        except Exception:  # Meter availability must never interrupt the worker.
            return None

    def monitored_runner(argv, cwd, timeout, grace=5, runner=td.run_bounded,
                         popen=subprocess.Popen, replacement_select=None, monotonic=None, **options):
        env = dict(options.get('env') or {})
        name = env.pop(marker, None)
        options['env'] = env
        crossed = []
        # Confirm a replacement before attaching any stopping behavior. Keep this
        # selection for redispatch rather than making a second, potentially different pick.
        replacements = replacement_select(name) if name and replacement_select else {'eligible': []}
        monotonic = monotonic or time.monotonic
        interval = max(0.0, float(policy['run_job'].get('handoff_poll_interval_seconds', 3)))
        last_read = None

        def check():
            nonlocal last_read
            tick = monotonic()
            if last_read is not None and tick - last_read < interval:
                return False
            last_read = tick  # Failed reads are throttled too.
            reading = read_meter(name)
            try:
                percent = handoff.meter_value(reading)
            except Exception:
                return False
            if handoff.threshold_crossed(policy, percent):
                crossed.append((percent, reading))
                return True
            return False

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            return _MeteredProcess(process, check, grace) if replacements['eligible'] else process

        result = runner(argv, cwd, timeout, grace, popen=launch, **options)
        if crossed:
            percent, reading = crossed[0]
            until = cooldown.record(name, now=clock(), reason='meter_threshold',
                                    observation=reading if isinstance(reading, dict) else None)
            pending[name] = {'percent': percent, 'reason': f'meter_threshold {percent:g}%',
                             'cooldown_until': until.isoformat(), 'replacement_selection': replacements}
            # A graceful stop may exit zero; it still has a remainder to dispatch.
            result['returncode'] = result['returncode'] or 75
        return result

    def save_note(worker, reason, worker_note=None, tests=None, test_log=None, triage_info=None, percent=None):
        """Write a handoff note (the worker's if valid, else a router one) into the job's handoffs dir."""
        note, path = handoff.checkpoint(
            policy, summary['job_id'], worktree, summary['base_sha'], worker, reason,
            changed_paths(worktree) - test_artifacts - {handoff.NOTE_FILE}, worker_note=worker_note,
            goal=task_text[:1500], test_status=(tests or {}).get('status'), test_log=test_log,
            meter=percent if percent is not None else handoff.meter_value(read_meter(worker)),
            branch=summary['branch'], now=clock(),
            triage_info=triage_info or summary.get('triage'))
        summary['handoffs'].append({'path': str(path), 'worker': worker, 'source': note.get('source'),
                                    'switch_reason': reason})
        if note.get('source') == 'worker':
            for line in (note.get('sections', {}).get('Decisions') or '').splitlines():
                decision = f'{worker}: {line.strip()}'
                if line.strip() and decision not in summary['decisions']:
                    summary['decisions'].append(decision)
        return note

    def hop(record, next_worker):
        """Called by run_task before it fails over to `next_worker` in this same worktree and branch."""
        name = record.get('worker')
        crossing = pending.get(name)
        if crossing:
            scan = security.leak_check(worktree, summary['base_sha'], None, td.private_terms(policy),
                                       **td.leak_options(policy))
            if scan['status'] != 'clean':
                raise _HandoffLeak(scan)
            record.update(reason=crossing['reason'], proactive_handoff=True,
                          cooldown_until=crossing['cooldown_until'])
            if 'note' not in crossing:
                crossing['note'] = save_note(name, crossing['reason'], handoff.collect_worker_note(worktree),
                                             percent=crossing['percent'])
                summary['warnings'].append(f"{name} meter at {crossing['percent']:g}%: proactive handoff")
            return handoff.render_for_prompt(crossing['note'])
        note = save_note(name, record.get('reason') or td.hop_reason(record),
                         handoff.collect_worker_note(worktree))
        return handoff.render_for_prompt(note)

    def dispatch_monitored(dispatch, options):
        """Resume a forced or protocol-bound worker without spending a correction retry.

        Ordinary failover remains in run_task. Re-enter only when it stopped at the
        interrupted worker; retain the protocol and the distinct-worker budget.
        """
        previous = []
        tried = set(used) | set(options.get('tried', ()))
        excluded = set(options.get('exclude', ()))
        protocol_required = required
        chars = 0 if size == 'draft' else policy['developer']['draft_max_chars'] + 1

        def filter_remaining(picked):
            cooled = cooldown.active(now=clock())
            eligible = [name for name in picked.get('eligible', [])
                        if name not in tried and name not in excluded and name not in cooled
                        and name != td.LAST_RESORT
                        and (not protocol_required or stackwich.status(policy, name) == 'required')]
            return dict(picked, eligible=eligible if len(tried) < td.MAX_WORKERS else [])

        def remaining(chars, **kwargs):
            from . import selection
            if task_class is not None:
                kwargs.setdefault('task_class', task_class)
            picked = (select(chars, **kwargs) if select is not None else
                      selection.select(chars, policy=policy, now=clock(), **kwargs))
            return filter_remaining(picked)

        def replacements(name):
            nonlocal protocol_required
            tried.add(name)
            protocol_required = protocol_required or stackwich.status(policy, name) == 'required'
            return remaining(chars)

        options = dict(options, policy=monitored_policy,
                       runner=functools.partial(monitored_runner, replacement_select=replacements))
        while True:
            result = dispatch(run_task, task_path, worktree, **options)
            runs = result.get('attempts', [])
            for record in runs:
                if record.get('worker') in pending:
                    crossing = pending[record['worker']]
                    record.update(reason=crossing['reason'], proactive_handoff=True,
                                  cooldown_until=crossing['cooldown_until'])
            combined = previous + runs
            result['attempts'] = combined
            selected = result.get('worker')
            if (selected not in pending or result.get('ok') or result.get('blocked_by_leak_check')
                    or (result.get('leak_check') or {}).get('status') != 'clean'):
                return result
            note_text = hop(runs[-1], None)
            tried.update(r['worker'] for r in combined if r.get('worker'))
            replacement_pick = pending[selected]['replacement_selection']

            def resume_select(chars, **kwargs):
                return filter_remaining(replacement_pick)

            if not resume_select(chars)['eligible']:
                result.setdefault('warnings', []).append('proactive handoff: no next eligible worker')
                return result
            options.update(worker=None, allow_dirty=True, select=resume_select, exclude=sorted(tried),
                           tried=sorted(tried), extra_prompt=base_instructions + '\n\n' + note_text,
                           stamp=f"{options['stamp']}-handoff")
            options.pop('_claude_pinned', None)
            previous = combined

    required, pinned, evidence = False, None, None
    retries = policy['run_job'].get('max_retries', 1)
    forget_after = policy['run_job'].get('forget_after_attempts')
    tracker = (forget_restart.CandidateTracker(forget_after=forget_after)
               if forget_after is not None else None)
    summary['forget_restarts'] = []
    attempt_number = 0
    used, failed = set(), set()
    fingerprints, dead_ends = [], []
    summary['failure_fingerprints'] = fingerprints
    summary['dead_ends'] = dead_ends
    while attempt_number <= (1 if required else retries):
        cycle = attempt_number + 1
        kwargs = {'size': size, 'worker': pinned or worker, 'allow_dirty': attempt_number > 0,
                  'policy': policy, 'extra_prompt': extra, 'stamp': f'{stamp}-a{cycle}',
                  'stackwich_cycle': cycle, 'handoff': hop}
        if pinned == 'claude' and worker is None:
            kwargs['_claude_pinned'] = True
        if not (pinned or worker) and used:
            # A failed worker is never retried: the job moves to the next eligible one (max MAX_WORKERS).
            kwargs.update(exclude=sorted(failed), tried=sorted(used))
        if select is not None:
            kwargs['select'] = select
        try:
            dispatch = adapter.fix if attempt_number else adapter.dispatch
            result = dispatch_monitored(dispatch, kwargs)
        except _HandoffLeak as blocked:
            summary.update(status='blocked_by_leak_check', blocked_by_leak_check=True, leak_check=blocked.scan)
            return
        except Refused as refusal:
            summary['attempts'].append({'attempt': cycle, 'refused': str(refusal)})
            if required:
                summary['status'] = 'blocked_by_stackwich'
                summary['stackwich'] = {'status': 'blocked', 'cycle': cycle,
                                         'errors': ['correction invocation refused']}
                return
            if attempt_number == 0:
                raise
            # Earlier hops used up every eligible worker: report it as exhausted, not as a refusal.
            summary['attempts'][-1]['refused'] = 'workers_exhausted: ' + str(refusal)
            summary.update(status='failed', failover='exhausted')
            summary['warnings'].append('failover exhausted: no untried eligible worker left ('
                                       + ', '.join(sorted(used)) + ' tried)')
            return
        from . import allocation_dispatch
        allocation_dispatch.merge_result(summary, result)
        summary['memory_proposals'].extend(_memory_proposals(
            result.get('memory_proposals', []), summary['warnings']))
        summary['warnings'].extend(line for line in result.get('warnings', [])
                                   if line.startswith('memory_proposals '))
        if result.get('status') == 'handoff_to_orchestrator':
            # Every worker is out: the job goes back to the orchestrator, not refused.
            summary.update(status='handoff_to_orchestrator', task_file=result.get('task_file'),
                           reason=result.get('reason'))
            summary['attempts'].append({'attempt': cycle, 'handoff_to_orchestrator': result.get('task_file')})
            return
        runs = result.get('attempts', [])
        parsed_triage = triage.extract_from_runs(runs)
        if parsed_triage is not None:
            summary['triage'] = parsed_triage
        used |= {r['worker'] for r in runs if r.get('worker')}
        failed |= {r['worker'] for r in runs if r.get('worker') and not r.get('ok')}
        claude_quota = any(r.get('worker') == 'claude' and r.get('quota_error') for r in runs)
        claude_refusal = any(r.get('worker') == 'claude' and r.get('success_check') == 'refusal'
                             for r in runs)
        invoked = [r.get('worker') for r in runs
                   if (r.get('stackwich') or {}).get('status') == 'required' and
                   not (r.get('worker') == 'claude' and r.get('quota_error'))]
        selected = result.get('worker')
        if any(r.get('proactive_handoff') for r in runs):
            # A force or protocol pin belongs to the interrupted unit, not its corrections.
            if worker in pending:
                worker = None
            if pinned in pending:
                pinned = selected if selected not in pending else None
        # Collect the worker's note now so it never reaches the diff, tests or commit.
        worker_note = handoff.collect_worker_note(worktree)
        reading = read_meter(selected)
        percent = handoff.meter_value(reading)
        if selected in pending:
            hop(runs[-1], None)
        elif handoff.threshold_crossed(policy, percent):
            # Headroom is low: secure a note before the worker's tokens run out.
            summary['warnings'].append(f'{selected} meter at {percent:g}% '
                                       f'(>= {handoff.threshold(policy)}%): handoff note written')
            save_note(selected, f'meter_threshold {percent:g}%', worker_note, percent=percent)
        elif worker_note is not None:
            save_note(selected, 'checkpoint', worker_note)
        if claude_quota and selected != 'claude':
            # The Stackwich-capable replacement owns subsequent corrections; a required cycle stays required.
            pinned, evidence = selected, None
        active = (bool(invoked) or (result.get('stackwich') or {}).get('status') == 'required' or
                  (selected is not None and stackwich.status(policy, selected) == 'required'))
        if active and not required:
            required, pinned = True, (selected if any(r.get('proactive_handoff') for r in runs) else
                                      invoked[0] if invoked else selected)
        summary['stackwich'] = result.get('stackwich', {'status': 'disabled'})
        summary['leak_check'] = result.get('leak_check')
        summary['blocked_by_leak_check'] = result.get('blocked_by_leak_check', False)
        if summary['blocked_by_leak_check'] or (required and (result.get('leak_check') or {}).get('status') != 'clean'):
            summary['blocked_by_leak_check'] = True
            summary['status'] = 'blocked_by_leak_check'
            summary['attempts'].append({'attempt': cycle, 'worker': selected, 'ok': False,
                                        'leak_check': (result.get('leak_check') or {}).get('status')})
            return
        remove_bytecode_caches(worktree)
        worker_paths = changed_paths(worktree) - test_artifacts
        _warn_direct_memory_edits(summary, worktree, worker_paths)
        if required:
            worker_paths.discard(stackwich.REPORT_PATH)
        if nav_result is not None and 'context_navigator' in summary:
            summary['context_navigator']['recall'] = context_navigator.compute_recall(
                nav_result['selected_files'], worker_paths)
        changed = bool(worker_paths)
        if scope:
            outside = out_of_scope(worker_paths, scope)
            diff_scope = {'status': 'fail' if outside else 'ok', 'allowed': list(scope),
                          'changed': sorted(worker_paths), 'out_of_scope': outside}
            summary['diff_scope'] = diff_scope
            if outside:
                if selected and selected not in summary['workers']:
                    summary['workers'].append(selected)
                summary.update(status='diff_out_of_scope', reason='diff_out_of_scope')
                summary['warnings'].append('diff_out_of_scope: ' + ', '.join(outside))
                summary['attempts'].append({'attempt': cycle, 'worker': selected, 'ok': False,
                                            'changed': changed, 'runs': result.get('attempts'),
                                            'reason': 'diff_out_of_scope', 'diff_scope': diff_scope,
                                            'leak_check': (result.get('leak_check') or {}).get('status'),
                                            'warnings': result.get('warnings')})
                return
        if required:
            scan = _report_leak_check(policy, worktree, summary['base_sha'])
            if scan['status'] != 'clean':
                summary.update(status='blocked_by_leak_check', blocked_by_leak_check=True,
                               leak_check=scan)
                summary['attempts'].append({'attempt': cycle, 'worker': selected,
                                            'ok': False, 'leak_check': scan['status']})
                return
        evidence = stackwich.evidence(worktree, worker_paths, cycle) if required else None
        if (required and evidence.get('output_error') in structured_outputs.FORMAT_ERRORS
                and result.get('ok') and pinned == selected):
            validation = summary.setdefault('output_validation', [])
            validation.append({'status': 'invalid_report', 'cycle': cycle, 'attempt': 1,
                               'reason': evidence['output_error']})
            repaired, error = _repair_worker_report(
                policy, summary, worktree, task_path, cycle, selected, run_task, kwargs)
            validation.append({'status': 'invalid_report' if error else 'report_repaired',
                               'cycle': cycle, 'attempt': 2, 'reason': error})
            if error:
                evidence = repaired if repaired is not None else evidence
                summary.update(status='blocked_by_stackwich', reason='invalid_report', stackwich=evidence)
                summary['attempts'].append({'attempt': cycle, 'worker': selected, 'ok': False,
                                            'runs': runs, 'stackwich': evidence})
                return
            evidence = repaired
        before = stackwich.fingerprints(worktree, worker_paths) if required else None
        tests = {'status': 'not_run'}
        ff_check = None
        if result['ok'] and changed:
            if require_fail_first and test_cmd:
                ff_check = fail_first.verify_fail_first(
                    policy, worktree, summary['base_sha'], worker_paths, test_cmd, test_timeout,
                    out_dir / f'{stamp}-a{cycle}-base-tests.log',
                    lambda pol, cwd, cmd, tout, lpath: adapter.test(
                        run_tests, pol, cwd, cmd, tout, lpath, test_runner),
                    _git,
                )
                if ff_check.get('base_tests'):
                    _record_check_result(summary, ff_check['base_tests'], f'Baseline tests {cycle}')
            tests = adapter.test(run_tests, policy, worktree, test_cmd, test_timeout,
                                 out_dir / f'{stamp}-a{cycle}-tests.log', test_runner)
            _record_check_result(summary, tests, f'Tests {cycle}')
            tests['source'] = summary.get('test_command_source')
            test_artifacts |= changed_paths(worktree) - worker_paths - {stackwich.REPORT_PATH}
            if ff_check is not None:
                ff_check['after_status'] = tests['status']
                if ff_check['ok'] and tests['status'] == 'passed':
                    ff_check['status'] = 'verified'
                summary['fail_first'] = ff_check
                if not ff_check['ok']:
                    tests = dict(tests, status='check_proves_nothing', reason=ff_check.get('reason'))
                    summary['reason'] = ff_check.get('reason')
                    summary['warnings'].append(ff_check.get('reason'))
        if required:
            scan = _report_leak_check(policy, worktree, summary['base_sha'])
            if scan['status'] != 'clean':
                summary.update(status='blocked_by_leak_check', blocked_by_leak_check=True,
                               leak_check=scan)
                summary['attempts'].append({'attempt': cycle, 'worker': selected, 'ok': False,
                                            'tests': tests['status'], 'leak_check': scan['status']})
                return
            final_evidence = stackwich.evidence(worktree, changed_paths(worktree) - test_artifacts -
                                                {stackwich.REPORT_PATH}, cycle)
            errors = list(evidence['errors']) + final_evidence['errors']
            if evidence.get('digest') != final_evidence.get('digest'):
                errors.append('report changed during router tests')
            if before != stackwich.fingerprints(worktree, worker_paths):
                errors.append('product contents changed during router tests')
            if tests['status'] != 'passed':
                errors.append('router tests must pass (a real test command is required)')
            if not result.get('ok'):
                errors.append('worker invocation did not succeed')
            if not pinned or selected != pinned or (result.get('stackwich') or {}).get('status') != 'required':
                errors.append('required invocation metadata missing or worker changed')
            if _git(worktree, 'rev-parse', 'HEAD').stdout.strip() != summary['base_sha']:
                errors.append('worker changed HEAD')
            evidence['errors'] = sorted(set(errors))
            evidence['status'] = 'blocked' if errors else 'verified'
            summary['stackwich'] = evidence
        summary['tests'].append(tests)
        summary['tests_status'] = tests['status']
        if selected:
            summary['worker_permissions'][selected] = tool_gateway.resolve_worker_permission_level(policy, selected)
        last_run_rec = runs[-1] if runs else {}
        passed_attempt = bool(result.get('ok') and changed and tests['status'] in passing)
        failure_info = None if passed_attempt else tool_gateway.classify_failure(last_run_rec, tests)
        summary['attempts'].append({'attempt': cycle, 'worker': selected, 'ok': result.get('ok'),
                                    'changed': changed, 'runs': result.get('attempts'),
                                    'triage': parsed_triage,
                                    'permission_level': (summary['worker_permissions'].get(selected) or {}).get('level'),
                                    'failure_class': failure_info['failure_class'] if failure_info else None,
                                    'recovery': failure_info['recovery'] if failure_info else None,
                                    'tests': tests['status'], 'stackwich': evidence,
                                    'leak_check': (result.get('leak_check') or {}).get('status'),
                                    'warnings': result.get('warnings')})
        if not result.get('ok'):
            cause = td.failure_fields(runs)
            for key in ('failure_reason', 'stderr_tail'):
                if cause.get(key):
                    summary['attempts'][-1][key] = cause[key]
        if selected and selected not in summary['workers']:
            summary['workers'].append(selected)
        if result['ok'] and changed and tests['status'] in passing and (
                not required or evidence['status'] == 'verified'):
            break
        if claude_refusal or (claude_quota and not result.get('ok')):
            summary['status'] = 'blocked_by_stackwich' if required else 'failed'
            return
        if not (pinned or worker or result.get('ok')) and len(used) >= td.MAX_WORKERS:
            summary['warnings'].append(f'failover stopped: {td.MAX_WORKERS} workers already tried')
            summary['status'] = 'failed'
            return
        last_run = runs[-1] if runs else {}
        reason = (last_run.get('reason') or td.hop_reason(last_run) if last_run and not last_run.get('ok')
                  else f'tests {tests["status"]}' if tests['status'] not in passing else 'retry')
        fp = retry_feedback.failure_fingerprint(tests, {'ok': result.get('ok'), 'runs': runs})
        fingerprints.append(fp)
        summary['attempts'][-1]['failure_fingerprint'] = fp['id']
        dead_ends.append(f'attempt {cycle} ({selected or "none"}): {reason} — {fp["error_line"]}')
        retry_feedback.save_retry_state(
            _path(policy, 'handoffs_dir', 'handoffs'), summary['job_id'], fingerprints, dead_ends)
        diff_now = _git(worktree, 'diff', '--no-color', '--no-ext-diff', '--no-textconv',
                        summary['base_sha']).stdout if changed else ''
        if tracker is not None:
            tracker.record(cycle, selected, diff_now, changed_paths=worker_paths, tests=tests)
        if retry_feedback.same_failure_twice(fingerprints) and not (tracker and tracker.should_forget(cycle)):
            summary['warnings'].append(f'same_failure_twice ({fp["id"]}): stopping retries after identical failure')
            summary.update(status='blocked_by_stackwich' if required else 'failed',
                           reason='same_failure_twice', same_failure_twice=True)
            return
        log = out_dir / f'{stamp}-a{cycle}-tests.log'
        note = save_note(selected, reason, worker_note, tests, log if log.exists() else None)
        if tracker is not None and tracker.should_forget(cycle):
            best = tracker.best()
            summary['forget_restarts'].append({
                'after_attempt': cycle,
                'best_attempt': best['attempt'] if best else None,
                'best_score': best['score'] if best else None,
            })
            extra = tracker.build_fresh_seed_prompt(handoff_instructions=base_instructions)
        else:
            extra = '\n\n'.join(filter(None, [
                base_instructions,
                handoff.render_for_prompt(note),
                _retry_note(result, tests, fence_paths=worker_paths, dead_ends=dead_ends, task_goal=task_text[:500]),
            ]))
        if required:
            extra += '\nStackwich errors: ' + '; '.join(evidence['errors'])
        attempt_number += 1
    else:
        summary['status'] = 'blocked_by_stackwich' if required else 'failed'
        return
    last = summary['attempts'][-1]
    if not (last.get('ok') and last.get('changed') and last.get('tests') in passing):
        summary['status'] = 'blocked_by_stackwich' if required else 'failed'
        return
    if required:
        final_evidence = stackwich.evidence(worktree, changed_paths(worktree) - test_artifacts -
                                            {stackwich.REPORT_PATH}, cycle)
        if final_evidence['errors'] or final_evidence.get('digest') != evidence.get('digest') or (
                before != stackwich.fingerprints(worktree, worker_paths)):
            summary['status'] = 'blocked_by_stackwich'
            summary['stackwich'] = dict(final_evidence, status='blocked',
                                         errors=final_evidence['errors'] + ['final commit evidence changed'])
            return
    if _git(worktree, 'rev-parse', 'HEAD').stdout.strip() != summary['base_sha']:
        summary['status'] = 'blocked_by_stackwich' if required else 'failed'
        return
    stage_env = _isolated_git_env()
    _git(worktree, 'add', '-A', '--', *sorted(worker_paths), check=True, env=stage_env)
    if required:
        staged = set(filter(None, _git(worktree, 'diff', '--cached', '--name-only', '--no-renames', '-z',
                                      env=stage_env).stdout.split('\0')))
        if staged != worker_paths:
            _git(worktree, 'reset', '-q', env=stage_env)
            summary['status'] = 'blocked_by_stackwich'
            summary['stackwich']['errors'].append('staged paths differ from validated scope')
            summary['stackwich']['status'] = 'blocked'
            return
    summary['excluded_test_artifacts'] = sorted(test_artifacts)
    final = security.leak_check(worktree, summary['base_sha'], [], td.private_terms(policy), cached=True,
                                **td.leak_options(policy))
    summary['leak_check'] = final
    if final['status'] != 'clean':
        _git(worktree, 'reset', '-q')
        summary['blocked_by_leak_check'] = True
        summary['status'] = 'blocked_by_leak_check'
        return
    identity = policy['run_job']['commit_identity']
    commit = _git(worktree, '-c', f'user.name={identity["name"]}', '-c', f'user.email={identity["email"]}',
                  'commit', '-q', '-m', _commit_message(task_text, summary['job_id'], summary['workers'],
                                                       {'status': summary['tests_status']}, verified=required))
    if commit.returncode != 0:
        summary['status'] = 'commit_failed'
        summary['warnings'].append('git commit failed: ' + security.redact(commit.stderr.strip() or commit.stdout.strip())[:300])
        return
    sha = _git(worktree, 'rev-parse', 'HEAD').stdout.strip()
    if _git(worktree, 'symbolic-ref', '-q', 'HEAD').stdout.strip() != f'refs/heads/{summary["branch"]}':
        raise RuntimeError('worktree is not on the router branch')
    error = _sync_job_branch_to_source(summary['repo'], _clone_home(policy, summary['job_id']) / '.git',
                                       summary['branch'])
    if error:
        summary['status'] = 'commit_failed'
        summary['warnings'].append('commit not copied to the source branch: ' + error)
        return
    summary['commit'] = sha
    summary['diff_stat'] = _git(worktree, 'diff', '--stat', summary['base_sha'], sha).stdout.strip()
    diff_text = _git(worktree, 'diff', '--no-color', '--no-ext-diff', '--no-textconv',
                     summary['base_sha'], sha).stdout
    summary['spot_checks'] = _spot_checks(diff_text)
    deleted = _git(worktree, 'diff', '--name-only', '--diff-filter=D', '--no-renames', '-z', summary['base_sha'], sha)
    summary['deleted_paths'] = sorted(filter(None, deleted.stdout.split('\0'))) if not deleted.returncode else []
    risk = risk_tiers.classify_diff(worker_paths, diff_text=diff_text, policy=policy)
    summary['risk_tier'] = risk['risk_tier']
    summary['approval_required'] = risk['approval_required']
    summary['risk_reasons'] = risk['reasons']
    summary['warnings'].extend(_deletion_guard_flags(worktree, summary['base_sha'], sha))
    summary['ok'] = True
    summary['status'] = 'committed'
    producer = last.get('worker')
    # #337: classify every path that actually entered the commit. A path staged during the
    # test command is outside `worker_paths` but still lands in the commit.
    committed = _git(worktree, 'diff-tree', '--no-commit-id', '--name-only', '-r', '--no-renames',
                     '-z', summary['base_sha'], sha, env=stage_env)
    committed_paths = set(filter(None, committed.stdout.split('\0'))) if not committed.returncode else None
    summary['review_required'] = (
        any(review_required(w) for w in [producer, *summary['workers']] if w)
        and not (committed_paths is not None
                 and _review_artifact_commit(worktree, sha, committed_paths)))
    if summary['review_required']:
        summary['review'] = adapter.judge(_stronger_review, summary, worktree, worker_paths, reviewer, policy)
        if summary['review'].get('verdict') == 'reject':
            summary['ok'] = False
            summary['status'] = 'review_rejected'


def _verdict_recorded(job):
    review = (job or {}).get('review') or {}
    return review.get('status') == 'recorded' and review.get('verdict') in ('approve', 'reject')


def _store_job(policy, job, *, _held_repo_lock=False):
    """Persist a job. A recorded verdict already on disk wins over this snapshot.

    ``--prune`` and worktree cleanup can still hold the pending summary from before the
    verdict was recorded. Writing that snapshot back would restore ``ok`` and drop the verdict.
    """
    jobs_dir = _path(policy, 'jobs_dir', 'logs/jobs')
    jobs_dir.mkdir(parents=True, exist_ok=True)
    path = jobs_dir / f'{job["job_id"]}.json'

    def write():
        current = None
        if path.is_file():
            try:
                current = json.loads(path.read_text())
            except json.JSONDecodeError:
                current = None
        if _verdict_recorded(current):
            job_snapshot = dict(job)
            job_snapshot['review'] = current['review']
            job_snapshot['ok'] = current['ok']
            job_snapshot['status'] = current['status']
        else:
            job_snapshot = job
        _validate_job_result(job_snapshot)
        path.write_text(json.dumps(job_snapshot, indent=2))
        return job_snapshot

    if _held_repo_lock:
        return write()
    with RepoLock(_path(policy, 'lock_dir', 'logs/locks'), Path(job.get('repo') or '.')):
        return write()


def _retain_pending_packet(policy, summary):
    """Copy a pending Grok Bot packet out of the worktree before that worktree is removed.

    Returns False when a pending packet could not be kept, so the caller must not prune.
    Returns None when there is no pending Grok Bot packet to preserve.
    """
    review = summary.get('review') or {}
    if review.get('status') != 'pending' or review.get('reviewer') != DEFAULT_REVIEWER:
        return None
    source = Path(review.get('prompt_file') or '')
    if source.is_symlink() or not source.is_file():
        summary['warnings'].append('pending Grok Bot review packet is missing; worktree left in place')
        return False
    dest_dir = _path(policy, 'jobs_dir', 'logs/jobs')
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f'{summary["job_id"]}-review-prompt.md'
    if source.resolve() != dest.resolve():
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as handle:
            handle.write(source.read_text())
        os.chmod(dest, 0o600)
    review['prompt_file'] = str(dest)
    return True


def _finish(policy, summary, repo, worktree, branch, base_sha, keep):
    if summary['status'] is None:
        summary['status'] = 'failed'
    success = summary['ok']
    leak = summary['blocked_by_leak_check']
    blocked = summary['status'] in ('blocked_by_stackwich', 'no_tests', 'review_rejected')
    prune = keep is False or (keep is None and not success and not leak and not blocked)
    if prune and _retain_pending_packet(policy, summary) is False:
        prune = False
        summary['warnings'].append('pending Grok Bot review: worktree kept so the packet stays reachable')
    if summary['status'] == 'blocked_by_stackwich' and keep is None:
        summary['warnings'].append('Stackwich blocked: worktree kept for review')
    if leak and keep is None:
        summary['warnings'].append('leak check hit: worktree kept for review (nothing deleted)')
    if prune:
        error = _remove_job_clone(repo, _clone_home(policy, summary['job_id']), worktree, branch)
        summary['worktree_state'] = 'prune_failed' if error else 'pruned'
        if error:
            summary['warnings'].append(error)
        branch_sha = _git(repo, 'rev-parse', '-q', '--verify', f'refs/heads/{branch}').stdout.strip()
        if (summary['commit'] is None and branch_sha == base_sha
                and not summary.get('revision_branch')):
            deleted = _git(repo, 'branch', '-D', branch)
            summary['branch_state'] = 'deleted' if deleted.returncode == 0 else 'delete_failed'
        else:
            summary['branch_state'] = 'kept'
    else:
        summary['worktree_state'] = 'kept'
        summary['branch_state'] = 'kept'


# ---- jobs / cleanup ----------------------------------------------------------------

def list_jobs(policy=None, limit=20, job_id=None):
    policy = policy or config.load_policy()
    jobs_dir = _path(policy, 'jobs_dir', 'logs/jobs')
    root = _path(policy, 'worktree_root', 'worktrees')
    records = []
    if job_id is not None and not re.fullmatch(r'[A-Za-z0-9._-]+', job_id):
        raise Refused('invalid job id')
    paths = [jobs_dir / f'{job_id}.json'] if job_id is not None else sorted(
        jobs_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    for path in paths:
        try:
            job = json.loads(path.read_text())
        except (json.JSONDecodeError, FileNotFoundError):
            continue
        records.append({key: job.get(key) for key in ('job_id', 'status', 'ok', 'branch', 'commit', 'workers',
                                                       'tests_status', 'worktree', 'worktree_state',
                                                       'started_at')})
        records[-1]['worktree_exists'] = Path(job.get('worktree') or '/nonexistent').exists()
    known = {r['worktree'] for r in records}
    orphans = [str(p) for p in sorted(root.glob('*')) if p.is_dir() and str(p) not in known] if root.exists() else []
    ledger = td._router_path(policy, 'ledger', 'logs/ledger.csv')
    rows = [line for line in ledger.read_text().splitlines() if ',run-job,' in line][-limit:] if ledger.exists() else []
    return {'jobs': records, 'other_worktrees': orphans, 'ledger_rows': rows}


def parse_age(text):
    match = re.fullmatch(r'(\d+)([mhd])', text.strip())
    if not match:
        raise Refused('use --older-than like 30m, 12h or 7d')
    amount, unit = int(match.group(1)), match.group(2)
    return timedelta(minutes=amount) if unit == 'm' else timedelta(hours=amount) if unit == 'h' else timedelta(days=amount)


def cleanup(older_than, dry_run=False, policy=None, now=None):
    """Remove router worktrees older than the age. Keeps branches with commits; skips dirty trees."""
    policy = policy or config.load_policy()
    age = parse_age(older_than)
    root = _path(policy, 'worktree_root', 'worktrees')
    cutoff = (now or datetime.now()).timestamp() - age.total_seconds()
    jobs = {}
    for path in _path(policy, 'jobs_dir', 'logs/jobs').glob('*.json'):
        try:
            job = json.loads(path.read_text())
            jobs[job.get('worktree')] = job
        except json.JSONDecodeError:
            pass
    report = {'removed': [], 'skipped': [], 'dry_run': dry_run}
    for worktree in sorted(root.glob('*')) if root.exists() else []:
        if not worktree.is_dir() or worktree.stat().st_mtime > cutoff:
            continue
        common = _git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        if common.returncode != 0 or not (worktree / '.git').is_file():
            report['skipped'].append({'worktree': str(worktree), 'why': 'not a git worktree'})
            continue
        home = _clone_home(policy, worktree.name)
        cloned = home.is_dir()  # older jobs are worktrees of the source itself
        try:
            repo = Path((home / 'source').read_text()) if cloned else Path(common.stdout.strip()).parent
        except OSError:
            repo = None
        if repo is None or not repo.is_dir():
            report['skipped'].append({'worktree': str(worktree), 'why': 'source repository missing'})
            continue
        job = jobs.get(str(worktree), {})
        artifacts = set(job.get('excluded_test_artifacts') or [])
        pending = changed_paths(worktree)
        if pending - artifacts:
            report['skipped'].append({'worktree': str(worktree), 'why': 'uncommitted changes'})
            continue
        branch = _git(worktree, 'symbolic-ref', '-q', '--short', 'HEAD').stdout.strip()
        entry = {'worktree': str(worktree), 'branch': branch, 'branch_action': 'kept'}
        if not dry_run:
            # A pending Grok Bot packet lives in the worktree git dir. Keep a copy, and point the
            # job record at it, before the worktree and that git dir go away.
            kept = _retain_pending_packet(policy, job) if job else None
            if kept is False:
                report['skipped'].append({'worktree': str(worktree), 'why': 'pending review packet missing'})
                continue
            if kept is True:
                # Re-read under the repo lock. A verdict recorded after this snapshot was loaded
                # must not be replaced by the pending copy, and ok must not flip back to true.
                _store_job(policy, job)
            # --force only discards the job's own recorded test artifacts and untracked interpreter caches
            # (changed_paths hides those, so git still sees them as dirty); both were checked above.
            force = bool(pending) or _has_changes(worktree)
            if cloned:
                error = _remove_job_clone(repo, home, worktree, branch, force)
                if error:
                    report['skipped'].append({'worktree': str(worktree), 'why': error})
                    continue
            else:
                _git(repo, 'worktree', 'remove', *(['--force'] if force else []), str(worktree), check=True)
            base_sha = job.get('base_sha')
            head = _git(repo, 'rev-parse', '-q', '--verify', f'refs/heads/{branch}').stdout.strip() if branch else ''
            if (branch.startswith(policy['run_job'].get('branch_prefix', 'router/')) and base_sha and head == base_sha
                    and not job.get('revision_branch')):
                _git(repo, 'branch', '-D', branch)
                entry['branch_action'] = 'deleted (no commits)'
        report['removed'].append(entry)
    return report
