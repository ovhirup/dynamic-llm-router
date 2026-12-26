"""Runner health (#543): orphaned local commits, worker CLI pre-flight, and idle runner refresh.

- `find_orphan_commits` reports local branches whose unpushed commits are older than a
  threshold (default 30 min). Publishing stays opt-in: nothing is pushed unless the caller
  passes `auto_publish=True` and its own `publish(branch)` callable.
- `check_worker_cli` / `preflight_workers` run a fast (~2 s) `--version` check per worker and
  mark missing, hung, failing or stale CLIs unhealthy with an actionable reason.
- `idle_refresh` (opt-in, `enabled=False` by default) fast-forwards a runner checkout to
  origin/main only when zero jobs are running, after saving a backup ref, then runs a Python
  compile/import smoke check and rolls back to the backup if it fails. It refuses a dirty
  tracked tree and only fast-forwards, so untracked and ignored files (local config, setup
  profiles, secrets, trigger files) are never touched.

Standard library only; git and CLI calls are injectable for tests.
"""
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import handoff_events

DEFAULT_ORPHAN_MINUTES = 30
CLI_TIMEOUT = 2.0
DEFAULT_BASE_BRANCHES = ('main', 'master')
DEFAULT_LOCAL_BASE_PREFIXES = ('preserve/',)
DEFAULT_VERSION_ARGV = {
    'claude': ['claude', '--version'],
    'codex': ['codex', '--version'],
    'cursor': ['cursor-agent', '--version'],
    'grok-build': ['grok', '--version'],
}
BACKUP_PREFIX = 'refs/llm-router/backup/'
_VERSION = re.compile(r'(\d+)\.(\d+)(?:\.(\d+))?')


def default_git(repo, *args, timeout=60):
    """Run git in `repo`; returns CompletedProcess (never raises on non-zero exit)."""
    try:
        return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=str(repo),
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(['git', *args], 127, '', type(error).__name__)


# --- orphaned local commits -------------------------------------------------------------------

def _skip_orphan_branch(branch, base_branches=DEFAULT_BASE_BRANCHES,
                        local_base_prefixes=DEFAULT_LOCAL_BASE_PREFIXES):
    if branch in base_branches:
        return True
    return any(branch.startswith(prefix) for prefix in local_base_prefixes)


def _remote_has_refs(repo, remote, run_git):
    refs = run_git(repo, 'for-each-ref', '--format=%(refname)', f'refs/remotes/{remote}')
    return refs.returncode == 0 and bool(refs.stdout.strip())


def find_orphan_commits(repo, threshold_minutes=DEFAULT_ORPHAN_MINUTES, now=None, remote='origin',
                        base_branches=DEFAULT_BASE_BRANCHES, local_base_prefixes=DEFAULT_LOCAL_BASE_PREFIXES,
                        auto_publish=False, publish=None, run_git=default_git):
    """Report local branches with commits on no `remote` ref whose oldest unpushed commit is at
    least `threshold_minutes` old. Base branches are skipped. Returns
    {orphans: [{branch, unpushed, oldest_sha, age_minutes}], threshold_minutes, auto_publish, published}.
    """
    if auto_publish and publish is None:
        raise ValueError('auto_publish needs an explicit publish(branch) callable')
    if threshold_minutes < 0:
        raise ValueError('threshold_minutes must be non-negative')
    now = now or datetime.now(timezone.utc)
    if not _remote_has_refs(repo, remote, run_git):
        return {'orphans': [], 'threshold_minutes': threshold_minutes, 'auto_publish': bool(auto_publish),
                'published': [], 'no_remote_refs': True}
    refs = run_git(repo, 'for-each-ref', '--format=%(refname:short)', 'refs/heads')
    if refs.returncode != 0:
        return {'orphans': [], 'threshold_minutes': threshold_minutes, 'auto_publish': bool(auto_publish),
                'published': [], 'error': 'cannot list local feature branches'}
    orphans = []
    errors = []
    for branch in sorted(refs.stdout.split()):
        if _skip_orphan_branch(branch, base_branches, local_base_prefixes):
            continue
        log = run_git(repo, 'rev-list', '--format=%H %ct', '--no-commit-header', branch,
                      '--not', f'--remotes={remote}')
        if log.returncode != 0:
            errors.append(handoff_events.sanitize_reason(f'cannot inspect branch {branch}'))
            continue
        rows = [line.split() for line in log.stdout.splitlines() if len(line.split()) == 2]
        if not rows:
            continue
        oldest_sha, oldest_ts = min(rows, key=lambda row: int(row[1]))
        age = (now.timestamp() - int(oldest_ts)) / 60.0
        if age >= threshold_minutes:
            orphans.append({'branch': branch, 'unpushed': len(rows), 'oldest_sha': oldest_sha[:12],
                            'age_minutes': int(age)})
    published = []
    if auto_publish:
        for orphan in orphans:
            if _skip_orphan_branch(orphan['branch'], base_branches, local_base_prefixes):
                continue
            publish(orphan['branch'])
            published.append(orphan['branch'])
    report = {'orphans': orphans, 'threshold_minutes': threshold_minutes,
              'auto_publish': bool(auto_publish), 'published': published}
    if errors:
        report['errors'] = errors
    return report


def orphan_report_text(report):
    """Human summary of find_orphan_commits output."""
    orphans = report.get('orphans') or []
    if report.get('error') or report.get('errors'):
        return handoff_events.sanitize_reason(report.get('error') or '; '.join(report['errors']))
    if not orphans:
        return 'No orphaned local commits.'
    lines = [f"Orphaned local commits (older than {report.get('threshold_minutes', DEFAULT_ORPHAN_MINUTES)} min, "
             'not on the remote; push or open a PR manually):']
    for o in orphans:
        lines.append(f"- {handoff_events.sanitize_reason(o['branch'])}: {o['unpushed']} unpushed commit(s), oldest {o['oldest_sha']} "
                     f"is {o['age_minutes']} min old")
    return '\n'.join(lines)


# --- worker CLI pre-flight --------------------------------------------------------------------

def default_cli_run(argv, timeout=CLI_TIMEOUT):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return {'error': 'FileNotFoundError'}
    except subprocess.TimeoutExpired:
        return {'error': 'TimeoutExpired'}
    except OSError as error:
        return {'error': type(error).__name__}
    return {'returncode': proc.returncode, 'stdout': proc.stdout or '', 'stderr': proc.stderr or ''}


def _version_tuple(text):
    match = _VERSION.search(text or '')
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def check_worker_cli(worker, argv, run=default_cli_run, timeout=CLI_TIMEOUT, min_version=None):
    """{worker, healthy, version, reason}: one fast version check with an actionable reason."""
    row = {'worker': worker, 'healthy': False, 'version': None, 'reason': ''}
    program = handoff_events.sanitize_reason((argv or ['?'])[0])
    try:
        outcome = run(list(argv), timeout=timeout) or {}
    except Exception as error:  # a broken checker must not stop pre-flight
        outcome = {'error': type(error).__name__}
    error = outcome.get('error')
    if error == 'FileNotFoundError':
        row['reason'] = f'{program} not found on PATH: install the CLI or fix PATH for the runner'
    elif error == 'TimeoutExpired':
        row['reason'] = f'{program} did not answer --version within {timeout:g}s: CLI is hung or stale; restart or reinstall it'
    elif error:
        row['reason'] = f'{program} could not start ({error}): check permissions and PATH'
    elif outcome.get('returncode') != 0:
        row['reason'] = (f"{program} exited with code {outcome.get('returncode')}: "
                         f"{handoff_events.sanitize_reason(outcome.get('stderr') or '', 160) or 'run it by hand to see why'}")
    else:
        text = f"{outcome.get('stdout') or ''} {outcome.get('stderr') or ''}"
        version = _version_tuple(text)
        if version is None:
            row['reason'] = f'{program} printed no version: reinstall or update the CLI'
        else:
            row['version'] = '.'.join(str(v) for v in version)
            minimum = _version_tuple(min_version) if min_version else None
            if minimum and version < minimum:
                row['reason'] = f"{program} {row['version']} is older than {min_version}: update the CLI"
            else:
                row['healthy'] = True
    return row


def preflight_workers(workers, run=default_cli_run, timeout=CLI_TIMEOUT, min_versions=None):
    """Check each {worker: argv} (argv None -> DEFAULT_VERSION_ARGV). Returns
    {healthy: [names], unhealthy: {name: reason}, results: {name: row}}."""
    min_versions = min_versions or {}
    results, healthy, unhealthy = {}, [], {}
    for name, argv in workers.items():
        argv = argv or DEFAULT_VERSION_ARGV.get(name) or [name, '--version']
        row = check_worker_cli(name, argv, run=run, timeout=timeout, min_version=min_versions.get(name))
        results[name] = row
        if row['healthy']:
            healthy.append(name)
        else:
            unhealthy[name] = row['reason']
    return {'healthy': healthy, 'unhealthy': unhealthy, 'results': results}


# --- idle runner refresh ----------------------------------------------------------------------

def default_smoke(checkout, timeout=30):
    """Compile tracked Python in memory and import tracked src packages in an isolated interpreter.

    No directory-wide traversal, local settings reads, or bytecode writes into the checkout.
    """
    root = Path(checkout).resolve()
    src = root / 'src' if (root / 'src').is_dir() else root
    tracked = default_git(root, 'ls-files', '-z', '--', '*.py')
    if tracked.returncode != 0:
        return False, 'smoke check cannot list tracked Python files'
    files = [name for name in tracked.stdout.split('\0')
             if name and not _protected_path(name) and (src == root or name.startswith('src/'))]
    packages = sorted({Path(name).parts[1] for name in files
                       if len(Path(name).parts) == 3 and name.startswith('src/')
                       and name.endswith('/__init__.py')})
    script = ('import importlib, pathlib, sys\n'
              'sys.path.insert(0, sys.argv[1])\n'
              'files = sys.stdin.read().splitlines()\n'
              'for name in files:\n'
              '    path = pathlib.Path(name)\n'
              '    if any(part.is_symlink() for part in (path, *path.parents)):\n'
              '        raise RuntimeError("smoke refuses Python symlinks")\n'
              '    compile(path.read_bytes(), name, "exec")\n'
              'for name in sys.argv[2:]:\n'
              '    importlib.import_module(name)\n')
    try:
        proc = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(src), *packages],
                              cwd=str(root), capture_output=True, text=True, timeout=timeout,
                              input='\n'.join(files))
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f'smoke check could not run: {type(error).__name__}'
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or '').strip().splitlines()[-1:] or ['smoke check failed']
        return False, handoff_events.sanitize_reason(tail[0])
    return True, ''


def _protected_path(name):
    """Local settings, profiles, secrets and triggers are outside refresh's authority."""
    parts = Path(name).parts
    directories = {'config', '.config', 'profiles', 'setup_profiles', 'setup-profiles',
                   'secrets', '.secrets', 'triggers', '.triggers', '.codex', '.aws', '.ssh', '.lane'}
    leaf = parts[-1].lower() if parts else ''
    return (any(part.lower() in directories for part in parts)
            or leaf in {'config.json', 'repos.json', '.trigger', 'trigger', 'setup-profile.json'}
            or leaf.startswith('.env') or 'trigger' in leaf
            or Path(leaf).suffix in {'.pem', '.key', '.p12', '.pfx', '.keystore'}
            or ((any(word in leaf for word in ('config', 'profile', 'secret', 'credential')))
                and Path(leaf).suffix in {'.json', '.toml', '.yaml', '.yml', '.ini', '.cfg'}))


def idle_refresh(checkout, running_jobs, enabled=False, remote='origin', branch='main', smoke=None,
                 run_git=default_git, now=None):
    """Opt-in fast-forward of an idle runner checkout to `<remote>/<branch>` with automatic rollback.

    Returns {status, ...}; status is one of disabled, skipped_busy, skipped_dirty, fetch_failed,
    up_to_date, skipped_diverged, refreshed, rolled_back, rollback_failed.
    """
    if not enabled:
        return {'status': 'disabled'}
    if type(running_jobs) is not int or running_jobs != 0:
        return {'status': 'skipped_busy', 'running_jobs': running_jobs}
    dirty = run_git(checkout, 'status', '--porcelain', '--untracked-files=no')
    if dirty.returncode != 0 or dirty.stdout.strip():
        return {'status': 'skipped_dirty', 'reason': 'tracked changes present; refresh skipped'}
    remote_ref = f'refs/remotes/{remote}/{branch}'
    fetch = run_git(checkout, 'fetch', '--quiet', '--no-tags', remote,
                    f'refs/heads/{branch}:{remote_ref}')
    if fetch.returncode != 0:
        return {'status': 'fetch_failed', 'reason': handoff_events.sanitize_reason(fetch.stderr, 200)}
    old = run_git(checkout, 'rev-parse', '--verify', 'HEAD^{commit}')
    new = run_git(checkout, 'rev-parse', '--verify', f'{remote_ref}^{{commit}}')
    head, target = old.stdout.strip(), new.stdout.strip()
    if old.returncode != 0 or new.returncode != 0 or not head or not target:
        return {'status': 'fetch_failed', 'reason': f'{remote}/{branch} not found after fetch'}
    if head == target:
        return {'status': 'up_to_date', 'head': head}
    if run_git(checkout, 'merge-base', '--is-ancestor', head, target).returncode != 0:
        return {'status': 'skipped_diverged', 'head': head, 'target': target,
                'reason': 'checkout has commits not on the remote branch; refresh skipped'}
    changed = run_git(checkout, 'diff', '--name-only', '-z', head, target)
    if changed.returncode != 0:
        return {'status': 'skipped_inspection_failed', 'reason': 'cannot inspect incoming changes'}
    paths = set(filter(None, changed.stdout.split('\0')))
    if any(_protected_path(name) for name in paths):
        return {'status': 'skipped_protected', 'reason': 'incoming changes touch local settings, profiles or triggers'}
    local = run_git(checkout, 'ls-files', '--others', '-z')
    if local.returncode != 0:
        return {'status': 'skipped_inspection_failed', 'reason': 'cannot inspect local file collisions'}
    # ls-files --others without exclusions includes ignored files, which git merge can overwrite.
    local_paths = set(filter(None, local.stdout.split('\0')))
    if any(a == b or a.startswith(b + '/') or b.startswith(a + '/') for a in paths for b in local_paths):
        return {'status': 'skipped_local_files', 'reason': 'incoming changes would replace local files'}
    stamp = (now or datetime.now(timezone.utc)).strftime('%Y%m%dT%H%M%S%fZ')
    backup_ref = f'{BACKUP_PREFIX}{stamp}'
    if run_git(checkout, 'update-ref', backup_ref, head, '').returncode != 0:
        return {'status': 'skipped_backup_failed', 'reason': 'could not save backup ref'}
    result = {'backup_ref': backup_ref, 'from': head, 'to': target}
    merge = run_git(checkout, 'merge', '--ff-only', '--quiet', target)
    if merge.returncode != 0:
        return {**result, 'status': 'skipped_diverged',
                'reason': handoff_events.sanitize_reason(merge.stderr, 200) or 'fast-forward refused'}
    try:
        ok, reason = (smoke or default_smoke)(checkout)
    except Exception as error:
        ok, reason = False, f'smoke check raised {type(error).__name__}'
    if ok:
        return {**result, 'status': 'refreshed'}
    back = run_git(checkout, 'reset', '--keep', '--quiet', head)
    status = 'rolled_back' if back.returncode == 0 else 'rollback_failed'
    return {**result, 'status': status,
            'reason': handoff_events.sanitize_reason(reason or 'smoke check failed', 300)}
