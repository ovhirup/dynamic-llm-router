"""Real-task dispatch: pick a worker by policy and run it headless in a git checkout.

Never commits or pushes in the target repo. Workers come from run_task.commands (codex, grok-build,
cursor, optional claude) plus the optional `developer` HTTP draft worker. Workers listed in `never`
are refused and shadowed on PATH by a refusing shim.
"""
import contextvars
import csv
import fcntl
import fnmatch
import functools
import hashlib
import shutil
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
import urllib.request

from . import claude_handoff, config, cooldown, security, stackwich, worker_events
from . import handoff as handoff_note
from .adapters import structured_outputs

# Set by run_task around a worker invocation: run_bounded passes every output line to it as it arrives
# (#288 live events). A context variable, so injected runners keep their signatures.
LINE_SINK: contextvars.ContextVar = contextvars.ContextVar('llm_router_line_sink', default=None)
MAX_WORKERS = 3  # distinct workers one job may hop across before it stops and reports
LAST_RESORT = 'grok-bot'  # out-of-band last resort (ROUTING_STRATEGY.md section 3): never a failover hop
# A worker that cannot sign in is unavailable (cooled down), not a task failure; the job fails over.
AUTH_ERROR = re.compile(r'(?i)(oauth session expired|failed to authenticate|not logged in|please (log|sign) ?in|'
                        r'authentication (failed|required|error)|invalid api key|session expired|\b401\b|unauthori[sz]ed)')



def failure_reason(stderr, stdout='', limit=300):
    """Last meaningful error line from a failed worker's output (redacted, trimmed), or None.

    Prefers a line that looks like an exception/error (e.g. 'ImportError: ...'), else the last non-empty line.
    """
    for text in (stderr or '', stdout or ''):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            continue
        errors = [line for line in lines if re.match(r'^[A-Za-z_.]*(Error|Exception)\b', line) or line.lower().startswith('error')]
        line = security.redact_lines(errors[-1] if errors else lines[-1])
        return line if len(line) <= limit else line[:limit - 1] + '\u2026'
    return None


def grok_build_error(stdout, private_terms=()):
    """Last top-level Grok error; failed tool calls can be recovered within the same run."""
    fatal_lines = []
    for line in (stdout or '').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get('type') == 'error':
            fatal_lines.append(line)
    return worker_events.last_error('grok-build', '\n'.join(fatal_lines), private_terms)


def stderr_tail(stderr, stdout='', limit=2000):
    """Redacted last `limit` chars of a failed worker's stderr (stdout tail when stderr is empty), or None.

    Redacts the whole text before taking the tail, so the cut never halves a secret."""
    for text in (stderr or '', stdout or ''):
        if text.strip():
            return security.redact_lines(text.rstrip())[-limit:]
    return None


def is_aider_ollama(worker):
    return isinstance(worker, str) and worker.startswith('aider-ollama')


# Issue #14 root cause: aider-ollama's exit 1 was neither a missing model nor bad flags. aider's repo
# map ranks files with networkx pagerank, which imports scipy.sparse; on macOS 27 scipy 1.15.3 fails to
# dlopen _spropack, so every run died before talking to Ollama. The router turns the repo map off for
# aider-ollama (a local mechanical/draft worker) unless the command sets --map-tokens itself.
AIDER_CAUSES = (
    ('scipy_import_crash', re.compile(r'(?is)\b(ImportError|ModuleNotFoundError|OSError)\b[^\n]*\bscipy\b')),
    ('model_not_present', re.compile(r'(?i)(model [\'"]?[\w.:/-]+[\'"]? not found|try pulling it first|'
                                     r'pull model manifest|OllamaException[^\n]*not found)')),
    ('aider_arguments', re.compile(r'(?i)(aider: error:|unrecognized arguments:|expected one argument)')),
)


def failure_cause(worker, stderr, stdout=''):
    """Named root cause of a failed aider-ollama run, or None when unknown or another worker."""
    if not is_aider_ollama(worker):
        return None
    text = f'{stderr or ""}\n{stdout or ""}'
    return next((name for name, pattern in AIDER_CAUSES if pattern.search(text)), None)


def aider_safe_template(worker, template):
    """aider-ollama argv with the repo map off (--map-tokens 0) unless the command already sets it."""
    if not is_aider_ollama(worker) or not template or Path(str(template[0])).name != 'aider':
        return template
    if any(arg == '--map-tokens' or str(arg).startswith('--map-tokens=') for arg in template):
        return template
    return [template[0], '--map-tokens', '0', *template[1:]]


def failure_fields(attempts):
    """failure_reason/stderr_tail/error (and failure_cause when named) of the last failed attempt, or {}."""
    for record in reversed(attempts or []):
        if record.get('ok') or not (record.get('failure_reason') or record.get('stderr_tail')):
            continue
        reason = record.get('failure_reason')
        tail = record.get('stderr_tail')
        error = reason or tail.strip().splitlines()[-1]
        worker = record.get('worker')
        fields = {'failure_reason': reason, 'stderr_tail': tail,
                  'error': f'{worker}: {error}' if worker else error}
        if record.get('failure_cause'):
            fields['failure_cause'] = record['failure_cause']
        return fields
    return {}

def coding_workers(policy):
    return tuple(k for k in policy['run_task']['commands'] if not k.startswith('_'))


def forceable(policy):
    never = set(policy.get('never') or [])
    return tuple(w for w in coding_workers(policy) + ('developer',) if not config.blocked_worker(policy, w))


def meter_name(policy, worker):
    quota = config.quota_cfg(policy, worker) or {}
    return quota.get('meter') or ('local-draft' if worker == 'developer' else f'{worker}-unmetered')


class Refused(Exception):
    """A pre-flight refusal: nothing was run."""


def now_local(policy=None):
    return config.now_local(policy)


def _git(cwd, *args):
    return subprocess.run(['git', '-C', str(cwd), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=30)


def check_repo(cwd, allow_dirty=False):
    """Return HEAD (or None for an unborn branch); refuse non-repos and dirty trees."""
    if not Path(cwd).is_dir():
        raise Refused('cwd is not a directory')
    inside = _git(cwd, 'rev-parse', '--is-inside-work-tree')
    if inside.returncode != 0 or inside.stdout.strip() != 'true':
        raise Refused('cwd is not a git repository')
    status = _git(cwd, 'status', '--porcelain')
    if status.returncode != 0:
        raise Refused('git status failed')
    if status.stdout.strip() and not allow_dirty:
        raise Refused('working tree has uncommitted changes (use --allow-dirty to override)')
    head = _git(cwd, 'rev-parse', '--verify', '-q', 'HEAD')
    return head.stdout.strip() or None


def diff_summary(cwd):
    stat = _git(cwd, 'diff', '--stat').stdout.strip()
    untracked = [line[3:] for line in _git(cwd, 'status', '--porcelain').stdout.splitlines()
                 if line.startswith('?? ')]
    return {'diff_stat': stat, 'untracked': untracked}


def run_bounded(argv, cwd, timeout, grace=5, popen=subprocess.Popen, input_text=None, env=None,
                stall_seconds=None):
    """Run in a new session; kill the whole group on overall timeout or on an output stall.

    input_text (the prompt, for stdin delivery) never touches argv. stall_seconds: kill when
    neither stdout nor stderr produced anything for that long (separate from timeout)."""
    started = time.monotonic()
    process = popen(argv, cwd=str(cwd), stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                    env=env)
    chunks = {'stdout': [], 'stderr': []}
    last = [time.monotonic()]
    sink = LINE_SINK.get()  # read here: the reader threads below do not inherit context variables

    def pump(name, stream):
        try:
            for line in iter(stream.readline, ''):
                chunks[name].append(line)
                last[0] = time.monotonic()
                if sink is not None:
                    try:
                        sink(name, line)
                    except Exception:  # live capture must never break the run
                        pass
        except (ValueError, OSError):
            pass

    readers = [threading.Thread(target=pump, args=(name, getattr(process, name)), daemon=True)
               for name in ('stdout', 'stderr')]
    for reader in readers:
        reader.start()
    if input_text is not None:
        def feed():
            try:
                process.stdin.write(input_text)
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    timed_out = stalled = False
    try:
        while process.poll() is None:
            now = time.monotonic()
            if now - started >= timeout:
                timed_out = True
            elif stall_seconds and now - last[0] >= stall_seconds:
                stalled = True
            if timed_out or stalled:
                _kill_group(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    _kill_group(process.pid, signal.SIGKILL)
                    process.wait()
                break
            time.sleep(0.05)
    finally:
        # Workers may leave helpers in their session; the group is ours alone.
        _kill_group(process.pid, signal.SIGKILL)
        for reader in readers:
            reader.join(timeout=2)
        for stream in (process.stdout, process.stderr, process.stdin):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
    return {'returncode': process.returncode, 'timed_out': timed_out or stalled, 'stalled': stalled,
            'stdout': ''.join(chunks['stdout']), 'stderr': ''.join(chunks['stderr']),
            'elapsed_seconds': round(time.monotonic() - started, 1)}


def _kill_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def handoff_snapshot(cwd, name='HANDOFF.md'):
    """Record a protected cwd-root file (e.g. HANDOFF.md written by a CLI's session hook) before a run."""
    path = Path(cwd) / name
    if not path.exists() and not path.is_symlink():
        return {'state': 'absent', 'bytes': None, 'name': name}
    if path.is_symlink() or not path.is_file():
        return {'state': 'not_a_regular_file', 'bytes': None, 'name': name}
    tracked = _git(cwd, 'ls-files', '--error-unmatch', '--', name).returncode == 0
    return {'state': 'tracked' if tracked else 'untracked', 'bytes': path.read_bytes(), 'name': name}


def handoff_restore(cwd, snapshot):
    """Undo any change to the protected file at the cwd root; returns the action taken."""
    path = Path(cwd) / snapshot.get('name', 'HANDOFF.md')
    state = snapshot['state']
    if state == 'not_a_regular_file':
        return {'before': state, 'action': 'left_alone'}
    if state == 'absent':
        if path.is_symlink() or path.is_file():
            path.unlink()
            return {'before': state, 'action': 'deleted_new'}
        if path.exists():
            return {'before': state, 'action': 'left_alone_not_a_file'}
        return {'before': state, 'action': 'none'}
    if path.is_file() and not path.is_symlink() and path.read_bytes() == snapshot['bytes']:
        return {'before': state, 'action': 'unchanged'}
    if path.is_symlink():
        path.unlink()
    path.write_bytes(snapshot['bytes'])
    return {'before': state, 'action': 'restored'}


def build_argv(policy, worker, cwd, prompt_file=None, prompt=None, repo=None, env=None, size='full',
               claude_version=None, warnings=None):
    """Expand a linted template; task text enters argv only for explicit arg delivery."""
    template = aider_safe_template(worker, list(policy['run_task']['commands'][worker]))
    if worker == 'claude':
        if policy['run_task'].get('claude_guard_mod'):
            from . import claude_guard
            ver_text = claude_version if claude_version is not None else \
                claude_guard.probe_claude_version(config.binary(policy, 'claude'))
            if claude_guard.version_supported(ver_text):
                mod_path = str(policy['run_task'].get('claude_guard_plugin_dir') or claude_guard.plugin_dir())
                if '--plugin-dir' not in template and not any(a.startswith('--plugin-dir=') for a in template):
                    if '--' in template:
                        idx = template.index('--')
                        template = template[:idx] + ['--plugin-dir', mod_path] + template[idx:]
                    else:
                        template = template + ['--plugin-dir', mod_path]
                if env is not None:  # the guard checks containment against the job root, never a later cwd
                    env['DLR_WORKTREE'] = str(repo or cwd)
            elif warnings is not None:
                warnings.append(f'claude guard mod skipped: claude version {ver_text or "unknown"!r} < 2.1.287')
        chosen_effort = claude_handoff.effort(size, template,
            policy['run_task'].get('claude_allow_raised_effort') is True)
        normalized = []
        index, found = 0, False
        while index < len(template):
            arg = template[index]
            if arg == '--':
                if not found:
                    normalized.extend(['--effort', '{claude_effort}'])
                normalized.extend(template[index:])
                found = True
                break
            if arg == '--effort':
                normalized.extend([arg, '{claude_effort}'])
                index += 2
                found = True
            elif arg.startswith('--effort='):
                normalized.append('--effort={claude_effort}')
                index += 1
                found = True
            else:
                normalized.append(arg)
                index += 1
        if not found:
            normalized.extend(['--effort', '{claude_effort}'])
        template = normalized
    values = {'{cwd}': str(cwd), '{repo}': str(repo or cwd)}
    if prompt_file is not None:
        values['{prompt_file}'] = str(prompt_file)
        values['{prompt_pointer}'] = (f'Your full task is in the file {prompt_file}. Read that file and follow '
                                      'it exactly; do not copy it into the repository.')
    values.update({'{' + name + '}': config.binary(policy, name) for name in config.BINARY_DEFAULTS
                   if '{' + name + '}' in template})
    if worker == 'claude':
        values['{claude_effort}'] = chosen_effort
    local = (policy['run_task'].get('local_models') or {}).get(worker) or {}
    for field in ('base_url', 'model'):
        if any('{' + field + '}' in arg for arg in template):
            if not local.get(field):
                raise Refused(f'{worker}: template uses {{{field}}} but no {field} is configured')
            values['{' + field + '}'] = str(local[field]).rstrip('/') if field == 'base_url' else str(local[field])
    argv = []
    for arg in template:
        for key, value in values.items():
            arg = arg.replace(key, value)
        if delivery(policy, worker) == 'arg':
            arg = arg.replace('{prompt}', prompt or '')  # last, so task text is never re-expanded
        argv.append(arg)
    if not Path(argv[0]).is_absolute():
        argv[0] = (shutil.which(argv[0], path=env.get('PATH')) if env is not None else shutil.which(argv[0])) or argv[0]
    if worker == 'claude' and delivery(policy, worker) == 'pointer' and not any('{prompt_pointer}' in a for a in template):
        if prompt_file is None:
            raise Refused(f'{worker}: template needs a prompt file')
        argv.append(values['{prompt_pointer}'])
    if any(arg in ('{prompt_file}', '{prompt_pointer}') for arg in argv):
        raise Refused(f'{worker}: template needs a prompt file')
    return argv


def delivery(policy, worker):
    mode = policy['run_task'].get('prompt_delivery', {}).get(worker, 'stdin')
    if mode not in ('stdin', 'file', 'pointer', 'arg'):
        raise Refused(f'{worker}: unknown prompt delivery {mode}')
    return mode


def _prompt_name(stamp, worker):
    """Fresh basename for one prompt write. Callers keep the `{stamp}-{worker}` prefix and `.md` suffix."""
    return f'{stamp}-{worker}-{secrets.token_hex(8)}.md'


def _refuse_directory(directory):
    try:
        info = os.lstat(directory)
    except OSError:
        return 'prompt path is a symlink or not a directory'
    if stat.S_ISLNK(info.st_mode):
        return 'prompt path is a symlink'
    if not stat.S_ISDIR(info.st_mode):
        return 'prompt path is not a directory'
    return 'prompt path is a symlink or not a directory'


def _classify_prompt(dir_fd, name):
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return 'prompt path is a symlink, hard link, or not a regular file'
    if stat.S_ISLNK(info.st_mode):
        return 'prompt path is a symlink'
    if not stat.S_ISREG(info.st_mode):
        return 'prompt path is not a regular file'
    if info.st_nlink != 1:
        return 'prompt path is a hard link'
    return 'prompt path is a symlink, hard link, or not a regular file'


def _write_all(fd, payload):
    view = memoryview(payload)
    while view:
        view = view[os.write(fd, view):]


def _open_directory_nofollow(directory):
    """Directory fd for `directory`. A final-component symlink is refused. Caller closes the fd."""
    try:
        return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise Refused(_refuse_directory(directory)) from error


def _open_prompt_directory(directory):
    """Create `router-prompts` at 0700, refuse a symlink, and return a directory fd. Caller closes it."""
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise Refused(_refuse_directory(directory)) from error
    try:
        os.fchmod(descriptor, 0o700)
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise Refused('prompt path is not a directory')
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _create_prompt(dir_fd, name, text):
    """Create a new 0600 regular file (one link) under `dir_fd`. An existing name is refused."""
    try:
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                             dir_fd=dir_fd)
    except OSError as error:
        raise Refused(_classify_prompt(dir_fd, name)) from error
    try:
        os.fchmod(descriptor, 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Refused('prompt path is a hard link or not a regular file')
        _write_all(descriptor, text.encode())
    except BaseException:
        os.close(descriptor)
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    os.close(descriptor)


def _replace_prompt(dir_fd, name, text):
    """Rewrite `name` under `dir_fd` only when it is a regular file with one link."""
    try:
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    except OSError as error:
        raise Refused(_classify_prompt(dir_fd, name)) from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise Refused('prompt path is not a regular file')
        if info.st_nlink != 1:
            raise Refused('prompt path is a hard link')
        os.ftruncate(descriptor, 0)
        _write_all(descriptor, text.encode())
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def write_replaced_prompt(directory, name, text):
    """Write `name` inside `directory` without following a symlink or a hard link."""
    directory = Path(directory)
    dir_fd = _open_directory_nofollow(directory)
    try:
        _replace_prompt(dir_fd, name, text)
    finally:
        os.close(dir_fd)
    return directory / name


def write_prompt_file(cwd, stamp, worker, prompt):
    """0600 prompt file inside the checkout's git dir: never in the diff or untracked list.

    Each write uses a fresh name. A symlinked prompts directory, or a symlink or hard link at
    that name, is refused before any byte is written.
    """
    git_dir = _git(cwd, 'rev-parse', '--absolute-git-dir').stdout.strip()
    directory = Path(git_dir) / 'router-prompts'
    name = _prompt_name(stamp, worker)
    dir_fd = _open_prompt_directory(directory)
    try:
        _create_prompt(dir_fd, name, prompt)
    finally:
        os.close(dir_fd)
    return directory / name


def developer_draft(policy, prompt, opener=None):
    """POST to an OpenAI-compatible chat endpoint; the key comes only from the env var named in config."""
    options = policy['developer']
    if not options.get('enabled') or not options.get('endpoint'):
        raise RuntimeError('developer worker is disabled (developer.enabled / developer.endpoint)')
    headers = {'Content-Type': 'application/json'}
    if options.get('api_key_env'):
        key = os.environ.get(options['api_key_env'])
        if key:
            headers['Authorization'] = 'Bearer ' + key  # stays in this process; never logged
    request = urllib.request.Request(options['endpoint'], data=json.dumps({
        'model': options['model'], 'messages': [{'role': 'user', 'content': prompt}],
        'max_tokens': options['max_tokens']}).encode(), headers=headers, method='POST')

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=policy['run_task']['timeouts_seconds'].get('developer', 180)) as response:
        return json.load(response)['choices'][0]['message']['content']


def append_ledger(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', newline='') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)  # serialise concurrent jobs; released on close
        new = os.fstat(handle.fileno()).st_size == 0
        writer = csv.writer(handle)
        if new:
            writer.writerow(['date', 'runner', 'task', 'meter', 'used_percent', 'note'])
        writer.writerow(row)


def pacing(policy, meters, worker, size):
    """Return (refuse_reason or None, warning or None) for the chosen worker's meter."""
    used = meters.get(worker) if worker != 'developer' else None
    limits = policy['run_task']['pacing']
    if used is None:
        return None, None
    if size == 'full' and used >= limits['refuse_full_percent']:
        return f'{worker} meter at {used}% >= {limits["refuse_full_percent"]}%: refusing new full-size work', None
    if used >= limits['warn_percent']:
        return None, f'{worker} meter at {used}% (warn at {limits["warn_percent"]}%)'
    return None, None


def concurrency_cap(policy, worker):
    """Max simultaneous runs of worker across all router processes, or None for uncapped."""
    return (policy['run_task'].get('concurrency') or {}).get(worker)


# Workers that load a large model into this machine's RAM. 16 GB cannot hold two >=14B models,
# so at most one of them runs at a time across all router processes (the shared local_model.lock).
LOCAL_MODEL_WORKERS = ('developer', 'aider-ollama', 'nativ', 'local')
LOCAL_MODEL_LOCK = 'local_model.lock'


def is_local_model_worker(worker):
    return worker in LOCAL_MODEL_WORKERS or worker.startswith(('aider-ollama', 'nativ'))


class _SlotHandles:
    """Several flock handles released together; close() frees every one."""

    def __init__(self, handles):
        self.handles = list(handles)

    def close(self):
        while self.handles:
            self.handles.pop().close()


def _try_lock(path):
    handle = path.open('a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held until close or process exit
    except BlockingIOError:
        handle.close()
        return None
    return handle


def acquire_slot(policy, worker):
    """('uncapped', None), ('held', handle), ('full', None) or ('local_busy', None).

    Closing handle frees the slot. A local model worker also takes the shared local_model.lock;
    if another local model job holds it the result is ('local_busy', None)."""
    cap = concurrency_cap(policy, worker)
    local = is_local_model_worker(worker)
    if cap is None and not local:
        return 'uncapped', None
    slot_dir = config.policy_path(policy, 'run_task', 'slot_dir', 'state/slots')
    slot_dir.mkdir(parents=True, exist_ok=True)
    held = None
    if cap is not None:
        for index in range(cap):
            held = _try_lock(slot_dir / f'{worker}.{index}.lock')
            if held:
                break
        else:
            return 'full', None
    if not local:
        return 'held', held
    local_handle = _try_lock(slot_dir / LOCAL_MODEL_LOCK)
    if local_handle is None:
        if held:
            held.close()
        return 'local_busy', None
    return 'held', _SlotHandles([h for h in (held, local_handle) if h])


def check_prompt_size(policy, prompt):
    limit = policy['run_task'].get('max_prompt_chars', 100000)
    if type(limit) is not int or limit < 0:
        raise Refused('run_task.max_prompt_chars must be a non-negative integer')
    if len(prompt) > limit:
        raise Refused(f'assembled prompt has {len(prompt)} characters, exceeding '
                      f'run_task.max_prompt_chars={limit}; refusing worker launch')


def _release(slots):
    while slots:
        slots.pop().close()


def hop_reason(record):
    """Why a run ended: 'ok', or the failure that moves the job to the next worker."""
    if record.get('ok'):
        return 'ok'
    if record.get('quota_error'):
        return 'quota_error'
    if record.get('auth_error'):
        return 'auth_error'
    if record.get('stalled'):
        return 'stalled'
    if record.get('timed_out'):
        return 'timeout'
    return record.get('success_check') or record.get('error') or 'failed'


def orchestrator_handoff(policy, summary, task_path, why, selection=None):
    """grok-bot is never run: the job goes back to the orchestrator with the task file path."""
    summary.update(worker=LAST_RESORT, status='handoff_to_orchestrator', reason=why,
                   task_file=str(task_path), ok=False,
                   finished_at=now_local(policy).isoformat(timespec='seconds'))
    if selection is not None:
        from . import allocation_dispatch
        allocation_dispatch.remember(summary, selection.get('allocation'))
        summary['selection_reasons'] = selection.get('reasons', {})
    return summary


def run_task(*args, **kwargs):
    slots = []
    try:
        return _run_task(*args, _slots=slots, **kwargs)
    finally:
        _release(slots)  # a worker slot never outlives its run, even when the run raises


def _run_task(task_file, cwd, size='full', worker=None, allow_dirty=False, select=None,
              runner=run_bounded, draft=developer_draft, policy=None, output_root=None,
              extra_prompt=None, stamp=None, meter=None, stackwich_cycle=1, _claude_pinned=False,
              exclude=(), tried=(), _slots=None, handoff=None, task_class=None, role=None,
              sign_in_check=None):
    """exclude: workers that already failed in this job (never re-run); tried: workers this job has
    already used, counted against MAX_WORKERS. handoff(record, next_worker) runs before every
    failover hop and returns the handoff text the next worker gets in its prompt.
    task_class ranks workers by class_order.<task_class>; when only grok-bot is left the run returns
    status handoff_to_orchestrator with the task file path instead of being refused."""
    from . import allocation_dispatch, selection as selection_module
    _slots = [] if _slots is None else _slots
    policy = policy or config.load_policy()
    if role is not None:
        from . import roles
        roles.role_order(policy, role)
    injected_select = select is not None
    select = select or (lambda chars, **kw: selection_module.select(chars, policy=policy, **kw))
    if role is not None:
        select = functools.partial(select, role=role)
    if task_class is not None:
        config.worker_order(policy, task_class)  # unknown class -> ConfigError before any work
        select = functools.partial(select, task_class=task_class)
    coding = coding_workers(policy)
    metered = set(config.metered_workers(policy))
    forced_quota = config.quota_cfg(policy, worker)
    if worker is not None and forced_quota and forced_quota.get('enabled', True):
        metered.add(worker)
    cwd = Path(cwd).expanduser().resolve()
    task_path = Path(task_file).expanduser().resolve()
    task = task_path.read_text()
    started = now_local(policy)
    summary = {'task': task_path.name, 'cwd': str(cwd), 'size': size, 'worker': None,
               'reason': None, 'started_at': started.isoformat(timespec='seconds'),
               'finished_at': None, 'ok': False, 'attempts': [], 'warnings': [],
               'diff_stat': '', 'untracked': [], 'output_path': None,
               'handoff_cleanup': 'not_applicable', 'leak_check': None,
               'blocked_by_leak_check': False, 'blocked_worker_attempts': 0}
    if role is not None:
        summary['role'] = role
    if worker is not None and config.blocked_worker(policy, worker):
        raise Refused(f'{worker} is in never; remove it from never to use it')
    if worker is not None and worker not in forceable(policy):
        raise Refused('worker must be one of ' + ', '.join(forceable(policy)) + ' (workers in `never` are refused)')
    if size not in ('draft', 'full'):
        raise Refused('size must be draft or full')
    if worker == 'developer' and size != 'draft':
        raise Refused('developer only produces draft text (use --size draft)')
    head_before = check_repo(cwd, allow_dirty)
    cwd = Path(_git(cwd, 'rev-parse', '--show-toplevel').stdout.strip()).resolve()
    summary['cwd'] = str(cwd)
    chars = 0 if size == 'draft' else policy['developer']['draft_max_chars'] + 1
    # A forced cursor still gets its own meter read (it is otherwise consulted only as a fallback).
    if worker is not None and not _claude_pinned and (meter is not None or not injected_select):
        # A forced worker reads only its own meter (fresh refresher cache, else one live read).
        selection = (meter or (lambda name: selection_module.read_meter(policy, name)))(worker)
    else:
        selection = select(chars, consult_cursor=True) if worker == 'cursor' else select(chars)
    meters = dict(selection.get('meters', {}))
    if role is not None and 'allocation' not in selection:
        role_pick = roles.select_for_role(role, policy, selection.get('eligible', []), meters)
        selected = set(selection.get('eligible', []))
        candidates = [name for name in role_pick['candidates'] if name in selected]
        selection = dict(selection, eligible=candidates,
                         worker=candidates[0] if candidates else None, role_pick=role_pick)
    hops = [name for name in selection.get('eligible', [])
            if name not in (worker, LAST_RESORT) and name not in exclude]
    if worker == 'claude' and _claude_pinned:
        order = [worker] + hops
        summary['reason'] = 'stackwich_pinned'
    elif worker is not None:
        order, summary['reason'] = [worker], 'forced'
    else:
        order, summary['reason'] = hops, selection.get('reason')
    already_checked = {}
    def _sign_in_ok(name):
        from . import preflight
        if name in already_checked:
            return already_checked[name]
        result = (sign_in_check or preflight.check_worker)(policy, name)
        if result is None or result.get('ok', True):
            already_checked[name] = True
            return True
        summary.setdefault('skip_reasons', {})[name] = result.get('reason') or 'sign_in_failed'
        message = result.get('message') or f'{name} sign-in check failed'
        if message not in summary['warnings']:
            summary['warnings'].append(message)
        already_checked[name] = False
        return False
    if worker is not None:
        if not _sign_in_ok(worker):
            raise Refused(summary['warnings'][-1] if summary['warnings'] else f'{worker} sign-in check failed')
    else:
        order = [name for name in order if _sign_in_ok(name)]
    if not order and worker is None and (task_class is not None or role is not None) and LAST_RESORT in selection.get('eligible', []):
        return orchestrator_handoff(policy, summary, task_path, 'no_eligible_worker', selection)
    if not order:
        raise Refused('no eligible worker: ' + str(selection.get('reason')))
    unmetered = set(policy.get('unmetered_workers') or [])
    if worker in coding and worker in unmetered:
        summary['warnings'].append(f'{worker} is unmetered: run not paced')
    elif worker in coding and meters.get(worker) is None:
        if size == 'full':
            raise Refused(f'{worker} meter unknown or stale: forced full-size work must be paced (use --size draft)')
        summary['warnings'].append(f'{worker} meter unknown; draft-size run not paced')
    refuse, warning = pacing(policy, meters, order[0], size)
    if refuse:
        raise Refused(refuse)
    if warning:
        summary['warnings'].append(warning)
    out_dir = Path(output_root or config.policy_path(policy, 'run_task', 'output_dir', 'logs/task-output'))
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = stamp or started.strftime('%Y%m%d-%H%M%S')
    prompt = policy['run_task']['prompt_prefix'] + '\n\n' + task
    if extra_prompt:
        prompt += '\n\n' + extra_prompt
    quota_error = re.compile(policy['run_task']['quota_error_pattern'])
    _, block_log = worker_environment(policy)
    blocks_before = security.count_lines(block_log)
    used = set(tried)
    dispatches = allocation_dispatch.choices(
        selection, lambda: select(chars), order, forced=worker, pinned=_claude_pinned,
        exclude=exclude, allowed=forceable(policy), as_of=started.isoformat(),
        on_plan=lambda plan: allocation_dispatch.remember(summary, plan))
    for attempt, (name, current_selection) in enumerate(dispatches):
        meters.update(current_selection.get('meters') or {})
        if name not in used and len(used) >= MAX_WORKERS:
            summary['warnings'].append(f'failover stopped: {MAX_WORKERS} workers already tried')
            break
        _release(_slots)  # the previous attempt's slot
        state, handle = acquire_slot(policy, name)
        _slots += [handle] if handle else []
        if state == 'full':
            summary['warnings'].append(f'{name} at its concurrency cap ({concurrency_cap(policy, name)}): skipped')
            continue
        if state == 'local_busy':
            summary['warnings'].append(f'{name} skipped: local_busy (another local model job is running)')
            summary.setdefault('skip_reasons', {})[name] = 'local_busy'
            continue
        if not _sign_in_ok(name):
            continue
        # A failover from a Stackwich-required attempt keeps the requirement: only a Stackwich-capable worker.
        if (summary['attempts'] and summary['attempts'][-1]['stackwich']['status'] == 'required' and
                stackwich.status(policy, name) != 'required'):
            summary['warnings'].append(f'failover skipped: {name} cannot run Stackwich')
            break
        if attempt and name in coding:
            refuse, warning = pacing(policy, meters, name, size)
            if refuse:
                summary['warnings'].append('failover skipped: ' + refuse)
                break
            if warning:
                summary['warnings'].append(warning)
        if name in coding and name in unmetered:
            warning = f'{name} is unmetered: run not paced'
            if warning not in summary['warnings']:
                summary['warnings'].append(warning)
        hop_note = ''
        if handoff is not None and summary['attempts']:  # a note is written before every failover hop
            hop_note = handoff(summary['attempts'][-1], name) or ''
        hop_extra = '\n\n'.join(text for text in (extra_prompt, hop_note) if text)
        env, _ = worker_environment(policy, name)
        protocol = stackwich.status(policy, name)
        record = {'worker': name, 'stackwich': {'status': protocol, 'cycle': stackwich_cycle}}
        if current_selection.get('allocation') is not None:
            record['allocation'] = current_selection['allocation']
        invocation_prompt = prompt + ('\n\n' + hop_note if hop_note else '')
        claude_tail = ''
        if name == 'claude':
            claude_tail = stackwich.prompt(stackwich_cycle) if protocol == 'required' else ''
            chosen_effort = claude_handoff.effort(size, policy['run_task']['commands'][name],
                policy['run_task'].get('claude_allow_raised_effort') is True)
            invocation_prompt = claude_handoff.build_prompt(
                task, chosen_effort, policy['run_task']['timeouts_seconds'][name],
                prefix=policy['run_task']['prompt_prefix'], extra=hop_extra, tail=claude_tail)
        if protocol == 'unsupported':
            summary['warnings'].append(f'{name}: Stackwich unsupported; ordinary execution')
        if protocol == 'required' and name != 'claude':
            invocation_prompt += '\n\n' + stackwich.prompt(stackwich_cycle)
        check_prompt_size(policy, invocation_prompt)
        if protocol == 'required':
            try:
                stackwich.prepare(cwd, _git(cwd, 'ls-files', '--error-unmatch', '--',
                                            stackwich.REPORT_PATH).returncode == 0)
            except ValueError as error:
                used.add(name)
                record.update(ok=False, error=str(error), reason='stackwich_prepare_failed')
                summary['attempts'].append(record)
                summary.update(worker=name, ok=False, stackwich=record['stackwich'])
                summary['warnings'].append(str(error))
                break
        if summary.get('allocation') is not None:
            summary['allocation_path'] = allocation_dispatch.write_sidecar(out_dir, stamp, summary)
        used.add(name)
        if name == 'developer':
            path = out_dir / f'{stamp}-developer.md'
            try:
                path.write_text(security.redact(draft(policy, invocation_prompt)))
                record.update(ok=True)
            except Exception:
                record.update(ok=False, error='developer draft failed')
        else:
            path = out_dir / f'{stamp}-{name}.log'
            protected = (policy['run_task'].get('protect_paths') or {}).get(name) or []
            snapshots = [handoff_snapshot(cwd, item) for item in protected]
            mode = delivery(policy, name)
            prompt_file = None
            run_cwd = (cwd / policy['run_task'].get('cwd', {}).get(name, '.')).resolve()
            if not run_cwd.is_relative_to(cwd) or not run_cwd.is_dir():
                raise Refused(f'{name}: cwd must stay inside the checkout and be a directory')
            before_tree = tree_fingerprint(cwd)
            if mode == 'arg':
                summary['warnings'].append('prompt passed in argv: visible to other local users in the process list')
            events = None
            if out_dir.resolve().is_relative_to(cwd.resolve()):
                summary['warnings'].append(f'{name}: live events off (output_dir is inside the checkout)')
            else:
                try:
                    events = worker_events.EventLog(out_dir / f'{stamp}-{name}.events.jsonl', name, cwd=run_cwd,
                                                    private_terms=private_terms(policy))
                except OSError:
                    summary['warnings'].append(f'{name}: live events unavailable (events file not writable)')
            prompt_error = None
            try:
                timeout = policy['run_task']['timeouts_seconds'][name]
                elapsed = 0
                logs = []
                continuation = 0
                while True:
                    check_prompt_size(policy, invocation_prompt)
                    if mode in ('file', 'pointer'):
                        try:
                            new_prompt = write_prompt_file(cwd, stamp, name, invocation_prompt)
                        except (Refused, OSError) as error:
                            prompt_error = error
                            break
                        if prompt_file is not None:
                            prompt_file.unlink(missing_ok=True)
                        prompt_file = new_prompt
                    sink_token = LINE_SINK.set(events.feed if events is not None else None)
                    try:
                        result = runner(build_argv(policy, name, run_cwd, prompt_file,
                                        prompt=invocation_prompt, repo=cwd, env=env, size=size), run_cwd,
                                        max(0, timeout - elapsed),
                                        policy['run_task']['kill_grace_seconds'],
                                        input_text=invocation_prompt if mode == 'stdin' else None, env=env,
                                        stall_seconds=policy['run_task'].get('stall_seconds', {}).get(name))
                    finally:
                        LINE_SINK.reset(sink_token)
                    logs.append(result.copy())
                    elapsed += result['elapsed_seconds']
                    if name != 'claude':
                        break
                    final = claude_handoff.inspect(result['stdout'], result['stderr'], result['returncode'])
                    # Router decisions for this call, saved in the run log next to its output.
                    call_notes = logs[-1]['router_notes'] = []
                    if final['open_items']:
                        # Stays on this attempt when a later continuation closes the list.
                        record['checklist_open'] = True
                        marker = f'{name}: checklist_open'
                        call_notes.append(marker)
                        if marker not in summary['warnings']:
                            summary['warnings'].append(marker)
                    # A configured failure signal ends the attempt here; a continuation must not hide it.
                    fail_regex = policy['run_task'].get('success', {}).get(name, {}).get('fail_regex')
                    limit = claude_handoff.continuation_limit(policy['run_task'])
                    # Name a repair only when this call's note fails validation for Switch reason.
                    repair = handoff_note.note_missing_switch_reason(handoff_note.peek_worker_note(cwd))
                    if (result['timed_out'] or result['returncode'] != 0 or final['failure'] or
                            (fail_regex and re.search(fail_regex, result['stdout'] + result['stderr'])) or
                            not final['open_items'] or elapsed >= timeout or
                            continuation >= limit):
                        break
                    continuation += 1
                    detail = f'{name}: continuing ({continuation} of {limit})'
                    if repair:
                        detail += '; repair missing ## Switch reason'
                    call_notes.append(detail)
                    summary['warnings'].append(detail)
                    invocation_prompt = claude_handoff.build_prompt(
                        task, chosen_effort, timeout, elapsed=round(elapsed, 1),
                        prefix=policy['run_task']['prompt_prefix'], extra=hop_extra,
                        tail=claude_tail, open_items=final['open_items'],
                        repair_switch_reason=repair)
                if prompt_error is None:
                    if name == 'claude':
                        record['continuations'] = continuation
                        result['elapsed_seconds'] = elapsed
                    from . import eval_corpus
                    extracted_tokens = eval_corpus.extract_tokens_from_text(
                        '\n'.join(item.get('stdout', '') for item in logs))
                    if extracted_tokens is not None:
                        record['tokens'] = extracted_tokens
            finally:
                if events is not None:
                    events.close()
                if prompt_file is not None:
                    prompt_file.unlink(missing_ok=True)
                if snapshots:
                    actions = [handoff_restore(cwd, snap) for snap in snapshots]
                    summary['handoff_cleanup'] = (actions[0] if len(actions) == 1 else
                                                  {snap['name']: act for snap, act in zip(snapshots, actions)})
            if prompt_error is not None:
                message = str(prompt_error)
                record.update(ok=False, error=message, failure_reason=message, prompt_delivery=mode,
                              stderr_tail=message)
                record['reason'] = hop_reason(record)
                record['output_path'] = str(path)
                path.write_text(security.redact(message))
                summary['attempts'].append(record)
                summary.update(worker=name, ok=False, output_path=str(path), stackwich=record['stackwich'])
                summary['warnings'].append(message)
                break
            record['prompt_delivery'] = mode
            path.write_text(security.redact_lines('\n'.join(
                '$ exit=%s timed_out=%s elapsed=%ss\n--- stdout\n%s\n--- stderr\n%s\n%s' % (
                    item['returncode'], item['timed_out'], item['elapsed_seconds'],
                    item['stdout'], item['stderr'],
                    '--- router\n%s\n' % '\n'.join(item['router_notes']) if item.get('router_notes') else '')
                for item in logs)))
            # A timeout is not a quota error even if the transcript happens to contain quota words.
            quota = (bool(quota_error.search(result['stderr'] + result['stdout'][-4000:])) and
                     result['returncode'] != 0 and not result['timed_out'])
            success_check = check_success(policy, name, result, before_tree != tree_fingerprint(cwd))
            if name == 'claude':
                quota = final['failure'] == 'quota'
                success_check = final['failure'] or success_check or ('checklist_open' if final['open_items'] else None)
            record.update(ok=success_check is None and not result['timed_out'],
                          success_check=success_check,
                          timed_out=result['timed_out'], returncode=result['returncode'],
                          quota_error=quota, elapsed_seconds=result['elapsed_seconds'],
                          stalled=result.get('stalled', False))
            if not record['ok']:
                # Structured worker errors arrive on stdout. Grok tool failures are recoverable.
                reason = ((worker_events.last_error(name, result.get('stdout', ''), private_terms(policy))
                           if name == 'codex' else None) or
                          (grok_build_error(result.get('stdout', ''), private_terms(policy))
                           if name == 'grok-build' else None) or
                          failure_reason(result.get('stderr', ''), result.get('stdout', '')) or
                          'no output captured')
                record.update(failure_reason=reason, error=reason)
                cause = failure_cause(name, result.get('stderr', ''), result.get('stdout', ''))
                if cause:
                    record['failure_cause'] = cause
                tail = stderr_tail(result.get('stderr', ''), result.get('stdout', ''))
                if tail:
                    record['stderr_tail'] = tail
            auth = (not record['ok'] and not quota and record.get('success_check') != 'refusal' and
                    not result['timed_out'] and
                    bool(AUTH_ERROR.search(result.get('stderr', '') + result.get('stdout', '')[-4000:])))
            record['auth_error'] = auth
            if quota:
                until = cooldown.record(name, text=result.get('stderr', '') + result.get('stdout', '')[-4000:],
                                        zone=config.tz(policy))
                record['cooldown_until'] = until.isoformat()
                summary['warnings'].append(f'{name} quota error: cooling down until {until.isoformat()}')
            elif auth:
                until = cooldown.record(name, reason='auth_error')
                record['cooldown_until'] = until.isoformat()
                record['unavailable'] = True
                summary['warnings'].append(f'{name} auth error: unavailable until {until.isoformat()} '
                                           f'(sign the CLI in again)')
        record['reason'] = hop_reason(record)
        record['output_path'] = str(path)
        summary['attempts'].append(record)
        summary.update(worker=name, ok=record['ok'], output_path=str(path), stackwich=record['stackwich'])
        if (record['ok'] or record.get('success_check') == 'refusal' or
                (protocol == 'required' and not (name == 'claude' and record.get('quota_error')))):
            break
    _release(_slots)
    if not summary['attempts'] and 'local_busy' in summary.get('skip_reasons', {}).values():
        summary['reason'] = 'local_busy'
        raise Refused('local_busy: another local model job is already running; ' + '; '.join(summary['warnings']))
    if not summary['attempts']:
        raise Refused('every eligible worker is at its concurrency cap: ' + '; '.join(summary['warnings']))
    head_after = _git(cwd, 'rev-parse', '--verify', '-q', 'HEAD').stdout.strip() or None
    if head_after != head_before:
        summary['warnings'].append('target HEAD changed during the run; review it (router never commits)')
    summary.update(diff_summary(cwd))
    summary['leak_check'] = security.leak_check(cwd, head_before, None, private_terms(policy),
                                                **leak_options(policy))
    if summary['leak_check']['status'] != 'clean':
        summary['blocked_by_leak_check'] = True
        summary['ok'] = False
        summary['warnings'].append('leak check %s: %d finding(s); nothing was deleted, review before sharing'
                                   % (summary['leak_check']['status'], len(summary['leak_check']['findings'])))
    if (summary.get('stackwich') or {}).get('status') == 'required':
        # The worker writes optional memory_proposals into its structured report.
        # Read after the leak scan, and validate before whole-result redaction can
        # turn secret-shaped text into an apparently acceptable suggestion.
        try:
            report, _ = stackwich.load(cwd)
        except (OSError, ValueError, RecursionError):
            pass  # The job's existing report gate owns missing/invalid evidence.
        else:
            summary['memory_proposals'] = structured_outputs.memory_proposals(
                report.get('memory_proposals', []), summary['warnings'])
    summary['blocked_worker_attempts'] = security.count_lines(block_log) - blocks_before
    if summary['blocked_worker_attempts']:
        summary['warnings'].append('a worker tried to start a denylisted CLI; the shim refused it')
    if not summary.get('ok'):
        summary.update(failure_fields(summary['attempts']))
    summary['finished_at'] = now_local(policy).isoformat(timespec='seconds')
    for record in summary['attempts']:
        used = meters.get(record['worker'], '') if record['worker'] in metered else ''
        note = 'leak-blocked' if summary['blocked_by_leak_check'] and record['ok'] else 'ok' if record['ok'] else ('stalled' if record.get('stalled') else 'timeout' if record.get('timed_out') else
                                          'quota error' if record.get('quota_error') else 'failed')
        row = [started.strftime('%Y-%m-%d %H:%M'), record['worker'], f'run-task {task_path.name} ({size})',
               meter_name(policy, record['worker']), '' if used is None else used,
               f'{note}; cwd={cwd.name}; diff={summary["diff_stat"].splitlines()[-1].strip() if summary["diff_stat"] else "none"}; untracked={len(summary["untracked"])}']
        row = [security.redact(str(cell)) for cell in row]
        append_ledger(config.policy_path(policy, 'run_task', 'ledger', 'logs/ledger.csv'), row)
        for extra in policy['run_task'].get('extra_ledgers') or []:
            extra = config.resolve(extra)
            if extra.parent.exists():  # mirror only into a ledger dir the user created
                append_ledger(extra, row)
    return security.redact_obj(summary)


def _router_path(policy, key, default):
    return config.policy_path(policy, 'run_task', key, default)


def private_terms(policy):
    return security.load_terms(_router_path(policy, 'private_terms_file', 'private_terms.txt'))


def leak_options(policy):
    options = policy.get('leak_check') or {}
    return {'allow': security.compile_allow(options.get('allow_regexes')),
            'skip_dirs': tuple(options.get('skip_untracked_dirs') or security.DEFAULT_SKIP_DIRS),
            'max_bytes': options.get('max_file_bytes', 1_000_000)}


def tree_fingerprint(cwd):
    """Content snapshot, including dirty and untracked files, for per-attempt change detection."""
    names = _git(cwd, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').stdout.split('\0')
    digest = hashlib.sha256()
    for name in sorted(set(n for n in names if n)):
        path = Path(cwd) / name
        digest.update(name.encode())
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
            digest.update(str(path.stat().st_mode).encode())
        else:
            digest.update(b'missing')
    return digest.digest()


def check_success(policy, worker, result, changed):
    opts = policy['run_task'].get('success', {}).get(worker, {})
    text = result['stdout'] + result['stderr']
    if result['returncode'] not in opts.get('exit_codes', [0]):
        return 'exit_code'
    if opts.get('fail_regex') and re.search(opts['fail_regex'], text):
        return 'fail_regex'
    if opts.get('require_regex') and not re.search(opts['require_regex'], text):
        return 'require_regex_missing'
    if opts.get('require_changes') and not changed:
        return 'no_changes'
    return None


def worker_environment(policy, worker=None, token_reader=None):
    """(env, block_log): PATH shims for every `never` CLI, configured env prefixes stripped.

    For Claude, a keychain item `claude-code-oauth-token` is injected into the child env as
    CLAUDE_CODE_OAUTH_TOKEN after prefix stripping. It is never logged, never placed on argv,
    and never written to disk. Missing item: leave env unchanged (normal /login).
    """
    block_log = _router_path(policy, 'block_log', 'logs/blocked-workers.log')
    shim_dir = security.ensure_block_shims(_router_path(policy, 'shim_dir', 'state/shims'), block_log,
                                           policy.get('never') or [])
    run = policy['run_task']
    keep = tuple(run.get('env_keep_prefixes', {}).get(worker, []))
    prefixes = [p for p in run.get('strip_env_prefixes', security.STRIP_PREFIXES) if p not in keep]
    opts = run.get('env', {}).get(worker, {})
    base = dict(os.environ)
    if 'allow' in opts:
        essentials = ('PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'LC_*', 'TERM', 'TMPDIR')
        patterns = list(essentials) + opts['allow']
        base = {k: v for k, v in base.items() if any(fnmatch.fnmatchcase(k, p) for p in patterns)}
    base.update(opts.get('set', {}))
    env = security.worker_env(shim_dir, base=base, strip_prefixes=prefixes)
    if worker == 'claude':
        from . import preflight
        env = preflight.apply_claude_oauth_token(env, reader=token_reader)
    return env, block_log
