"""Live worker sign-in preflight (#330) and Claude keychain token injection.

Never logs, prints, or writes token values. Callers must not put a token on argv or disk.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
import subprocess

from . import claude_account, config, doctor_hints


MACOS_ITEM = 'claude-code-oauth-token'
KEYCHAIN_ARGV = ('security', 'find-generic-password', '-s', MACOS_ITEM, '-w')
CHILD_ENV = 'CLAUDE_CODE_OAUTH_TOKEN'
SIGN_IN_WINDOW = timedelta(hours=48)

# Cheap live probes. argv0 is the worker's resolved CLI. Output is parsed; never treated as a token.
_PROBES = {
    'claude': (('auth', 'status', '--text'), ('-p', 'say ok', '--max-turns', '1')),
    'codex': (('login', 'status'),),
    'grok-build': (('-p', 'say ok', '--max-turns', '1'),),  # no status command; cheap prompt must be signed in
    'cursor': (('status',),),
}

_KNOWN_NAMES = {
    'claude': ('claude',),
    'codex': ('codex',),
    'grok-build': ('grok',),
    'cursor': ('cursor-agent', 'cursor'),
}

_SIGN_BETWEEN = (
    r'Sign-in ends:\s*between\s+(\d{4}-\d{2}-\d{2})\s+and\s+(\d{4}-\d{2}-\d{2})'
    r'(?:\s*\(([^)]+)\))?'
)
_SIGN_BETWEEN_RE = re.compile(_SIGN_BETWEEN, re.I)
_SIGN_IMMINENT_RE = re.compile(r'Sign-in ends:\s*(any day now|may have ended)', re.I)
_EXPIRED_RE = re.compile(
    r'(login expired|oauth session expired|not logged in|please run /login|'
    r'failed to authenticate|login reached its time limit|authentication_failed)',
    re.I)


def read_claude_oauth_token(runner=subprocess.run):
    """Return the keychain token, or None if the item is missing or unreadable. Never logs the value."""
    try:
        done = runner(list(KEYCHAIN_ARGV), stdin=subprocess.DEVNULL, capture_output=True,
                      text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(done, 'returncode', 1) != 0:
        return None
    token = (getattr(done, 'stdout', None) or '').strip()
    return token or None


def apply_claude_oauth_token(env, reader=None):
    """Copy env and set CLAUDE_CODE_OAUTH_TOKEN when the keychain item exists.

    Injection happens after prefix-stripping. The token is not returned separately.
    When the item is absent, env is returned unchanged (normal /login).
    """
    token = (reader or read_claude_oauth_token)()
    if not token:
        return env
    updated = dict(env)
    updated[CHILD_ENV] = token
    return updated


def parse_claude_sign_in_ends(text):
    """Parse `claude auth status --text`. Returns a dict or None if no sign-in line is present."""
    if not text:
        return None
    imminent = _SIGN_IMMINENT_RE.search(text)
    if imminent:
        return {'kind': 'imminent', 'label': imminent.group(1).lower()}
    match = _SIGN_BETWEEN_RE.search(text)
    if not match:
        return None
    earlier = datetime.fromisoformat(match.group(1)).replace(tzinfo=timezone.utc)
    later = datetime.fromisoformat(match.group(2)).replace(tzinfo=timezone.utc)
    stamp = match.group(3).strip() if match.group(3) else None
    if stamp:
        try:
            later = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if later.tzinfo is None:
                later = later.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return {'kind': 'window', 'earlier': earlier, 'later': later, 'stamp': stamp}


def claude_sign_in_within_window(parsed, now, window=SIGN_IN_WINDOW):
    """True when the earlier end is already past or falls within `window` of `now`."""
    if not parsed:
        return False
    if parsed['kind'] == 'imminent':
        return True
    now = _aware(now)
    return parsed['earlier'] - now <= window


def _aware(now):
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def configured_executable(policy, worker):
    """First argv entry of the worker command, with {binary} placeholders expanded. None if missing."""
    commands = ((policy or {}).get('run_task') or {}).get('commands') or {}
    argv = list(commands.get(worker) or [])
    if not argv:
        return None
    exe = str(argv[0])
    for name in config.BINARY_DEFAULTS:
        exe = exe.replace('{' + name + '}', config.binary(policy, name))
    return exe


def is_known_cli(worker, executable):
    if not executable:
        return False
    return Path(executable).name in _KNOWN_NAMES.get(worker, ())


def _probe_env(policy, worker, token_reader=None):
    """The same child environment a job would use, including Claude's keychain injection."""
    from . import task_dispatch
    env, _ = task_dispatch.worker_environment(policy, worker, token_reader=token_reader)
    return env


def _run_probe(argv, runner, timeout, env=None):
    try:
        kwargs = dict(stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        if env is not None:
            kwargs['env'] = env
        done = runner(argv, **kwargs)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'reason': 'sign_in_timeout',
                'message': f'{" ".join(argv[:2])} timed out during the sign-in check.'}
    except (OSError, subprocess.SubprocessError) as error:
        return {'ok': False, 'reason': 'sign_in_unreadable',
                'message': f'Could not run {argv[0]} to check the sign-in ({type(error).__name__}).'}
    text = (getattr(done, 'stdout', None) or '') + '\n' + (getattr(done, 'stderr', None) or '')
    code = getattr(done, 'returncode', 1)
    return {'ok': code == 0, 'returncode': code, 'text': text}


def _expired_message(worker, text):
    if _EXPIRED_RE.search(text or ''):
        return (f"{worker}'s sign-in has expired or is missing. Sign in again on this Mac, "
                'then re-run llm-router preflight before an overnight run.')
    return None


def _check_claude_account(policy):
    """Confirm the personal account by default, independently of the job-time enabled flag."""
    options = (policy or {}).get('claude_account_check') or {}
    if options.get('preflight', True) is False:
        return None
    profile = claude_account.read_profile(options.get('path'))
    result = claude_account.classify(profile, options)
    if result == 'personal':
        return None
    remedy = (' For a personal account on a custom domain, configure '
              'claude_account_check.personal_emails or claude_account_check.personal_domains; '
              'to disable only this preflight account rule, set claude_account_check.preflight to false.')
    if result == 'work':
        return {'ok': False, 'reason': 'claude_account_work',
                'message': "Claude's signed-in account is not on the personal allowlist." + remedy}
    return {'ok': False, 'reason': 'claude_account_unknown',
            'message': "Claude's signed-in account could not be confirmed as the personal account. "
                       'Sign in and check that the profile is readable.' + remedy}


def _check_claude(policy, executable, now, runner, timeouts, token_reader=None):
    failed = _check_claude_account(policy)
    if failed:
        return failed
    env = _probe_env(policy, 'claude', token_reader=token_reader)
    auth = _run_probe([executable, 'auth', 'status', '--text'], runner, timeouts.get('auth', 20), env=env)
    if not auth.get('text') and not auth['ok']:
        return {**auth, 'message': auth.get('message') or "Could not read Claude's sign-in status."}
    text = auth.get('text') or ''
    expired = _expired_message('Claude', text)
    if expired:
        return {'ok': False, 'reason': 'sign_in_expired', 'message': expired}
    if not auth['ok']:
        return {'ok': False, 'reason': 'sign_in_failed',
                'message': "Claude's sign-in status check failed. Sign in again, then re-run this check."}
    parsed = parse_claude_sign_in_ends(text)
    if parsed and claude_sign_in_within_window(parsed, now):
        if parsed['kind'] == 'imminent':
            when = parsed['label']
            if env.get(CHILD_ENV):
                message = (f"Claude's sign-in {when}. Renew the long-lived keychain token "
                           'before an overnight run.')
            else:
                message = (f"Claude's sign-in {when}. Renew it with /login, or use the long-lived "
                           'keychain token, before an overnight run.')
        else:
            when = parsed['earlier'].date().isoformat()
            message = (f"Claude's sign-in ends on {when}, which is within 48 hours. "
                       'Please renew it before an overnight run.')
        return {'ok': False, 'reason': 'sign_in_ending_soon', 'message': message,
                'earlier': parsed.get('earlier')}
    cheap = _run_probe([executable, '-p', 'say ok', '--max-turns', '1'], runner, timeouts.get('cheap', 45), env=env)
    cheap_text = cheap.get('text') or ''
    expired = _expired_message('Claude', cheap_text)
    if expired:
        return {'ok': False, 'reason': 'sign_in_expired', 'message': expired}
    if not cheap['ok']:
        return {'ok': False, 'reason': 'sign_in_failed',
                'message': "Claude's cheap sign-in test failed. Sign in again, then re-run this check."}
    return {'ok': True, 'reason': 'ok', 'message': 'Claude is signed in and the sign-in is not ending within 48 hours.'}


def _check_known(policy, worker, executable, now, runner, timeouts, token_reader=None):
    if worker == 'claude':
        raise AssertionError('use _check_claude')
    env = _probe_env(policy, worker, token_reader=token_reader)
    message = {
        'codex': "Codex's sign-in check failed. Sign in with `codex login`, then re-run llm-router preflight.",
        'cursor': "Cursor's sign-in check failed. Sign in with `cursor-agent login`, then re-run llm-router preflight.",
        'grok-build': "Grok Build's CLI could not be checked. Confirm you are signed in with `grok login`, then re-run this check.",
    }
    last = None
    for suffix in _PROBES.get(worker, ()):
        last = _run_probe([executable, *suffix], runner, timeouts.get('auth', 20), env=env)
        text = last.get('text') or ''
        expired = _expired_message(_label(worker), text)
        if expired:
            return {'ok': False, 'reason': 'sign_in_expired', 'message': expired}
        if last['ok']:
            return {'ok': True, 'reason': 'ok',
                    'message': f'{_label(worker)} is signed in (live check passed).'}
    return {'ok': False, 'reason': 'sign_in_failed',
            'message': (last or {}).get('message') or message.get(worker, f"{worker}'s sign-in check failed.")}


def _label(worker):
    return {'claude': 'Claude', 'codex': 'Codex', 'grok-build': 'Grok Build',
            'cursor': 'Cursor', 'grok-bot': 'Grok Bot'}.get(worker, worker)


def check_cli_sign_in(worker, executable, now=None, runner=subprocess.run, timeouts=None,
                      token_reader=None):
    """Sign-in probe for a resolved CLI during init discovery. No personal-account gate."""
    now = _aware(now or datetime.now(timezone.utc))
    timeouts = timeouts or {}
    policy = config.deep_merge(config.defaults(), {
        'claude_account_check': {'preflight': False},
        'run_task': {'commands': {worker: [executable]}},
    })
    if worker == 'claude':
        result = _check_claude(policy, executable, now, runner, timeouts, token_reader=token_reader)
        if not result.get('ok') and result.get('reason') == 'sign_in_ending_soon':
            return {**result, 'ok': True, 'reason': 'ok'}
        return result
    if worker not in _PROBES:
        return {'ok': True, 'reason': 'no_cloud_sign_in'}
    return _check_known(policy, worker, executable, now, runner, timeouts, token_reader=token_reader)


def check_worker(policy, worker, now=None, runner=subprocess.run, timeouts=None, token_reader=None):
    """Live sign-in check for one worker. Returns {ok, reason, message}. Never includes a token.

    Workers whose configured command is not the real CLI (for example a test fake) skip the
    live probe and return ok, except Claude still applies the personal-account check when enabled.
    """
    now = _aware(now or datetime.now(timezone.utc))
    timeouts = timeouts or {}
    executable = configured_executable(policy, worker)
    if not is_known_cli(worker, executable):
        if worker == 'claude':
            failed = _check_claude_account(policy)
            if failed:
                return failed
        if worker in _PROBES:
            return {'ok': True, 'reason': 'skipped_fake_or_custom',
                    'message': f'{_label(worker)} is using a custom command; the live CLI sign-in check was skipped.'}
        return {'ok': True, 'reason': 'no_cloud_sign_in',
                'message': f'{_label(worker)} has no cloud sign-in to check.'}
    if Path(executable).is_file():
        resolved = executable
    else:
        resolved = shutil.which(executable)
    if not resolved:
        if runner is subprocess.run:
            return {'ok': False, 'reason': 'binary_missing',
                    'message': f'{_label(worker)} is not installed (command {executable!r} was not found).'}
        resolved = executable
    if worker == 'claude':
        return _check_claude(policy, resolved, now, runner, timeouts, token_reader=token_reader)
    return _check_known(policy, worker, resolved, now, runner, timeouts, token_reader=token_reader)


def workers_to_check(policy):
    """Configured worker commands, `worker_order` first, skipping internal `_` commands."""
    commands = list(((policy or {}).get('run_task') or {}).get('commands') or {})
    names = [name for name in commands if not str(name).startswith('_')]
    ordered, rest = [], []
    for name in list((policy or {}).get('worker_order') or []):
        if name in names and name not in ordered:
            ordered.append(name)
    for name in names:
        if name not in ordered:
            rest.append(name)
    return ordered + rest


def check_workers(policy, workers=None, now=None, runner=subprocess.run, timeouts=None, token_reader=None):
    now = _aware(now or datetime.now(timezone.utc))
    names = list(workers or workers_to_check(policy))
    results = {}
    for name in names:
        results[name] = check_worker(policy, name, now=now, runner=runner, timeouts=timeouts,
                                     token_reader=token_reader)
    return results


def format_report(results):
    """Plain-words lines for a human. No tokens."""
    lines = []
    failed = [name for name, row in results.items() if not row.get('ok')]
    passed = [name for name, row in results.items() if row.get('ok')]
    if failed:
        lines.append('Sign-in preflight failed for: ' + ', '.join(_label(n) for n in failed) + '.')
        lines.append('Those workers will not be assigned until you fix the sign-in and re-run this check.')
    else:
        lines.append('Sign-in preflight passed for every checked worker.')
    for name, row in results.items():
        mark = 'ok' if row.get('ok') else 'fail'
        lines.append(f"- {mark}: {row.get('message') or _label(name)}")
    if failed and passed:
        lines.append('Still usable: ' + ', '.join(_label(n) for n in passed) + '.')
    return '\n'.join(lines) + '\n'


def public_results(results):
    """JSON-safe view: ok, reason, message only (never env or tokens)."""
    return {name: {'ok': bool(row.get('ok')), 'reason': row.get('reason'),
                   'message': row.get('message')}
            for name, row in results.items()}


def run_command(policy, workers=None, now=None, runner=subprocess.run, as_json=False, output=None):
    """Run the preflight and print plain words (or JSON). Returns the report dict with ok=all passed."""
    import json
    import sys
    hint = doctor_hints.next_step(policy) if not workers else None
    if hint:
        report = {'ok': False, 'workers': {}, 'next_step': hint}
        stream = sys.stdout if output is None else output
        stream.write(json.dumps(report) + '\n' if as_json else hint + '\n')
        return report
    results = check_workers(policy, workers=workers, now=now, runner=runner)
    ok = all(row.get('ok') for row in results.values()) if results else True
    report = {'ok': ok, 'workers': public_results(results)}
    stream = sys.stdout if output is None else output
    if as_json:
        stream.write(json.dumps(report) + '\n')
    else:
        stream.write(format_report(results))
    return report
