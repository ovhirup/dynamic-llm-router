"""Detect installed worker CLIs and sign-in state for init (#600). Never prints secrets."""
import shutil
import subprocess

from . import preflight

WORKER_ORDER = (
    'codex', 'grok-build', 'cursor', 'claude', 'aider', 'opencode', 'aider-ollama', 'nativ',
)
CLOUD_WORKERS = frozenset(WORKER_ORDER[:4])
BINARIES = {
    'codex': ('codex',),
    'grok-build': ('grok',),
    'cursor': ('cursor-agent',),
    'claude': ('claude',),
    'aider': ('aider',),
    'opencode': ('opencode',),
    'aider-ollama': ('ollama', 'aider'),
    'nativ': ('nativ',),
}
LABELS = {
    'codex': 'Codex',
    'grok-build': 'Grok Build',
    'cursor': 'Cursor',
    'claude': 'Claude Code',
    'aider': 'Aider',
    'opencode': 'OpenCode',
    'aider-ollama': 'Aider + Ollama',
    'nativ': 'Nativ',
}
AGENT_SETUP_PROMPT = (
    'Set up Dynamic LLM Router (DLR) in this repository. Do not read, edit, or print secrets or '
    'personal config files. After DLR is installed (`pip install -e .` from the DLR checkout), run '
    '`llm-router init --auto` in the project root. If config already exists, leave it unchanged. '
    'Print the init table and the exact next command from the tool output.'
)


def _paths(which, names):
    return {name: which(name) for name in names}


def discover(which=None, runner=None, probe_auth=True, token_reader=None):
    """Return per-worker status: missing, unauthenticated, or ready."""
    which = shutil.which if which is None else which
    runner = subprocess.run if runner is None else runner
    workers = {}
    for name in WORKER_ORDER:
        paths = _paths(which, BINARIES[name])
        if not all(paths.values()):
            workers[name] = {'status': 'missing', 'binaries': paths}
            continue
        executable = paths[BINARIES[name][0]]
        if name in CLOUD_WORKERS and probe_auth:
            check = preflight.check_cli_sign_in(
                name, executable, runner=runner, token_reader=token_reader)
            status = 'ready' if check.get('ok') else 'unauthenticated'
            row = {'status': status, 'binaries': paths, 'reason': check.get('reason')}
            if not check.get('ok'):
                row['hint'] = check.get('message')
            workers[name] = row
        else:
            workers[name] = {'status': 'ready', 'binaries': paths}
    ready = [name for name in WORKER_ORDER if workers[name]['status'] == 'ready']
    return {'workers': workers, 'ready': ready, 'table': format_table(workers)}


def auto_worker_list(discovery):
    """Ready workers for --auto init; Claude is last-resort when no other cloud worker is ready."""
    ready = discovery['ready']
    primary = [name for name in ready if name != 'claude']
    if primary:
        return primary
    return ready


def next_job_command(ready_workers):
    if not ready_workers:
        return None
    return 'llm-router run-task --cwd . --task-file TASK.md --size draft'


def format_table(workers, next_command=None):
    command = next_command if next_command is not None else next_job_command(
        [name for name in WORKER_ORDER if workers[name]['status'] == 'ready'])
    lines = [
        'Worker          Status           CLI',
        '--------------  ---------------  ----------------',
    ]
    for name in WORKER_ORDER:
        row = workers[name]
        label = LABELS[name]
        status = row['status']
        binaries = row.get('binaries') or {}
        cli = next((path for path in binaries.values() if path), '-')
        if len(cli) > 16:
            cli = '...' + cli[-13:]
        lines.append(f'{label:<15} {status:<16} {cli}')
    lines.append('')
    if command:
        lines.append('Next command:')
        lines.append(command)
    else:
        lines.append('Next command: install and sign in to a worker CLI, then re-run llm-router init --auto')
    return '\n'.join(lines)