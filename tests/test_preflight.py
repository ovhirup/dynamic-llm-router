"""#330 sign-in preflight and Claude keychain token injection. Tests use fakes only."""
import contextlib
import os
import io
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from helpers import FakeWorkerHarness, load_policy, real_read_claude_oauth_token
from llm_router import cli, preflight, task_dispatch as td


FIXTURE = 'test-oauth-token-not-real'
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
STATUS_OK = (
    'Login method: Claude Pro account\n'
    'Organization: Example\n'
    'Email: user@example.com\n'
    'Sign-in ends: between 2026-12-24 and 2026-12-27 (2026-12-27T02:18:14.144Z)\n'
)
STATUS_FAR = (
    'Sign-in ends: between 2027-01-20 and 2027-01-23 (2027-01-23T02:18:14.144Z)\n'
)


class FakeProc:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def claude_policy(**extra):
    policy = load_policy(**extra)
    policy['run_task']['commands']['claude'] = ['/abs/claude', '-p', '{prompt_pointer}']
    return policy


class SignInParseTests(unittest.TestCase):
    def test_parse_between_dates_and_stamp(self):
        parsed = preflight.parse_claude_sign_in_ends(STATUS_OK)
        self.assertEqual(parsed['kind'], 'window')
        self.assertEqual(parsed['earlier'], datetime(2026, 12, 24, tzinfo=timezone.utc))
        self.assertEqual(parsed['later'], datetime(2026, 12, 27, 2, 18, 14, 144000, tzinfo=timezone.utc))

    def test_imminent_labels(self):
        for label in ('any day now', 'may have ended'):
            parsed = preflight.parse_claude_sign_in_ends(f'Sign-in ends: {label}\n')
            self.assertEqual(parsed, {'kind': 'imminent', 'label': label})

    def test_window_includes_exactly_48_hours(self):
        parsed = preflight.parse_claude_sign_in_ends(STATUS_OK)
        at_boundary = datetime(2026, 12, 22, tzinfo=timezone.utc)  # 48h before 24 Dec 00:00 UTC
        self.assertTrue(preflight.claude_sign_in_within_window(parsed, at_boundary))
        just_before = at_boundary - timedelta(minutes=1)
        self.assertFalse(preflight.claude_sign_in_within_window(parsed, just_before))

    def test_past_and_imminent_are_within_window(self):
        parsed = preflight.parse_claude_sign_in_ends(STATUS_OK)
        self.assertTrue(preflight.claude_sign_in_within_window(parsed, datetime(2026, 12, 25, tzinfo=timezone.utc)))
        self.assertTrue(preflight.claude_sign_in_within_window(
            {'kind': 'imminent', 'label': 'any day now'}, NOW))


class KeychainTokenTests(unittest.TestCase):
    def test_reader_uses_exact_argv_and_returns_stripped_token(self):
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            self.assertNotIn('-g', argv)
            return FakeProc(0, stdout=FIXTURE + '\n')

        token = real_read_claude_oauth_token(runner=runner)
        self.assertEqual(token, FIXTURE)
        self.assertEqual(seen, [list(preflight.KEYCHAIN_ARGV)])

    def test_reader_returns_none_when_item_missing_or_error(self):
        self.assertIsNone(real_read_claude_oauth_token(runner=lambda *a, **k: FakeProc(44, stderr='not found')))

        def boom(*a, **k):
            raise subprocess.SubprocessError('fail')

        self.assertIsNone(real_read_claude_oauth_token(runner=boom))

    def test_injects_into_claude_child_env_only_and_strips_when_absent(self):
        policy = claude_policy()
        env, _ = td.worker_environment(policy, 'claude', token_reader=lambda: FIXTURE)
        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], FIXTURE)
        argv = td.build_argv(policy, 'claude', '/tmp', prompt_file='/tmp/prompt.txt', prompt='secret-task',
                             env=env)
        self.assertNotIn(FIXTURE, argv)
        self.assertFalse(any(preflight.CHILD_ENV in str(a) for a in argv))
        env_absent, _ = td.worker_environment(policy, 'claude', token_reader=lambda: None)
        self.assertNotIn(preflight.CHILD_ENV, env_absent)
        env_other, _ = td.worker_environment(policy, 'codex', token_reader=lambda: FIXTURE)
        self.assertNotIn(preflight.CHILD_ENV, env_other)

    def test_token_is_not_written_to_disk_or_logs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            policy = claude_policy()
            policy['run_task']['output_dir'] = str(root / 'out')
            policy['run_task']['shim_dir'] = str(root / 'shims')
            policy['run_task']['block_log'] = str(root / 'blocked.log')
            log = io.StringIO()
            with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                env, _ = td.worker_environment(policy, 'claude', token_reader=lambda: FIXTURE)
                self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], FIXTURE)
            roots = [root, Path(os.environ['LLM_ROUTER_STATE_DIR'])]
            written = []
            for base in roots:
                for path in base.rglob('*'):
                    if path.is_file():
                        written.append(path.read_text(errors='replace'))
            self.assertNotIn(FIXTURE, ' '.join(written))
            self.assertNotIn(FIXTURE, log.getvalue())


class PreflightCheckTests(unittest.TestCase):
    def setUp(self):
        # Preflight always classifies the account; tests stub a generic personal profile.
        self._profile = patch(
            'llm_router.preflight.claude_account.read_profile',
            return_value={'email': 'user@gmail.com', 'org_type': 'claude_pro'},
        )
        self._profile.start()
        self.addCleanup(self._profile.stop)

    def test_claude_ok_when_sign_in_is_far_enough(self):
        def runner(argv, **kwargs):
            if 'auth' in argv:
                return FakeProc(0, stdout=STATUS_FAR)
            return FakeProc(0, stdout='ok\n')

        result = preflight.check_worker(claude_policy(), 'claude', now=NOW, runner=runner)
        self.assertTrue(result['ok'])
        self.assertNotIn(FIXTURE, json.dumps(result))

    def test_claude_fails_when_ending_within_48h(self):
        def runner(argv, **kwargs):
            return FakeProc(0, stdout=STATUS_OK)

        result = preflight.check_worker(claude_policy(), 'claude', now=NOW, runner=runner)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'sign_in_ending_soon')
        self.assertIn('24', result['message'])
        self.assertIn('48 hours', result['message'])

    def test_claude_fails_on_expired_status_or_cheap_call(self):
        def expired(argv, **kwargs):
            return FakeProc(1, stderr='Failed to authenticate: OAuth session expired and could not be refreshed')

        result = preflight.check_worker(claude_policy(), 'claude', now=NOW, runner=expired)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'sign_in_expired')
        self.assertIn('expired', result['message'].lower())

        def status_ok_cheap_expired(argv, **kwargs):
            if 'auth' in argv:
                return FakeProc(0, stdout=STATUS_FAR)
            return FakeProc(1, stderr='Login expired. Please run /login')

        result = preflight.check_worker(claude_policy(), 'claude', now=NOW, runner=status_ok_cheap_expired)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'sign_in_expired')

    def test_claude_work_account_fails_without_live_probe(self):
        policy = claude_policy()
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            return FakeProc(0, stdout=STATUS_FAR)

        with patch('llm_router.preflight.claude_account.read_profile',
                   return_value={'email': 'user@employer.com', 'org_type': 'enterprise'}):
            result = preflight.check_worker(policy, 'claude', now=NOW, runner=runner)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'claude_account_work')
        self.assertFalse(seen)

    def test_personal_account_is_required_even_when_job_check_is_disabled(self):
        policy = claude_policy()
        policy['claude_account_check'] = {'enabled': False}
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            return FakeProc(0, stdout=STATUS_FAR)

        with patch('llm_router.preflight.claude_account.read_profile', return_value=None):
            result = preflight.check_worker(policy, 'claude', now=NOW, runner=runner)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'claude_account_unknown')
        self.assertFalse(seen)

    def test_claude_probes_use_worker_env_with_token_and_stripping(self):
        policy = claude_policy()
        policy['run_task']['strip_env_prefixes'] = ['PARENTPROBE_']
        policy['run_task']['env_keep_prefixes'] = {'claude': []}
        seen_env = []

        def runner(argv, **kwargs):
            seen_env.append(kwargs.get('env'))
            if 'auth' in argv:
                return FakeProc(0, stdout=STATUS_FAR)
            return FakeProc(0, stdout='ok\n')

        marker = 'PARENTPROBE_FLAG'
        previous = os.environ.get(marker)
        os.environ[marker] = '1'
        try:
            result = preflight.check_worker(
                policy, 'claude', now=NOW, runner=runner, token_reader=lambda: FIXTURE)
        finally:
            if previous is None:
                os.environ.pop(marker, None)
            else:
                os.environ[marker] = previous
        self.assertTrue(result['ok'])
        self.assertNotIn(FIXTURE, json.dumps(result))
        self.assertEqual(len(seen_env), 2)
        for env in seen_env:
            self.assertIsNotNone(env)
            self.assertEqual(env[preflight.CHILD_ENV], FIXTURE)
            self.assertNotIn(marker, env)

        def absent(argv, **kwargs):
            self.assertNotIn(preflight.CHILD_ENV, kwargs.get('env') or {})
            if 'auth' in argv:
                return FakeProc(0, stdout=STATUS_FAR)
            return FakeProc(0, stdout='ok\n')

        result = preflight.check_worker(policy, 'claude', now=NOW, runner=absent, token_reader=lambda: None)
        self.assertTrue(result['ok'])

    def test_custom_command_skips_live_probe(self):
        policy = load_policy()
        FakeWorkerHarness().install(policy, 'codex')
        seen = []
        result = preflight.check_worker(policy, 'codex', now=NOW, runner=lambda *a, **k: seen.append(a) or FakeProc(1))
        self.assertTrue(result['ok'])
        self.assertEqual(result['reason'], 'skipped_fake_or_custom')
        self.assertEqual(seen, [])

    def test_codex_cursor_and_grok_use_status_commands(self):
        policy = load_policy()
        policy['run_task']['commands']['codex'] = ['/abs/codex', 'exec']
        policy['run_task']['commands']['cursor'] = ['/abs/cursor-agent', '-p']
        policy['run_task']['commands']['grok-build'] = ['/abs/grok', 'do']
        seen = []

        def runner(argv, **kwargs):
            seen.append(argv)
            return FakeProc(0, stdout='logged in\n')

        self.assertTrue(preflight.check_worker(policy, 'codex', now=NOW, runner=runner)['ok'])
        self.assertTrue(preflight.check_worker(policy, 'cursor', now=NOW, runner=runner)['ok'])
        self.assertTrue(preflight.check_worker(policy, 'grok-build', now=NOW, runner=runner)['ok'])
        self.assertEqual(seen[0], ['/abs/codex', 'login', 'status'])
        self.assertEqual(seen[1], ['/abs/cursor-agent', 'status'])
        self.assertEqual(seen[2], ['/abs/grok', '-p', 'say ok', '--max-turns', '1'])

    def test_grok_fails_when_signed_out(self):
        policy = load_policy()
        policy['run_task']['commands']['grok-build'] = ['/abs/grok', 'do']

        def runner(argv, **kwargs):
            return FakeProc(1, stderr='Not logged in. Run grok login.')

        result = preflight.check_worker(policy, 'grok-build', now=NOW, runner=runner)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'sign_in_expired')
        self.assertIn('expired', result['message'].lower())

    def test_default_runner_is_stubbed_and_does_not_live_probe(self):
        """The suite stub must not invoke the real CLI when run-task uses the default runner."""
        result = preflight.check_worker(claude_policy(), 'claude', now=NOW)
        self.assertTrue(result['ok'])
        self.assertEqual(result['reason'], 'skipped_under_tests')
        # Without the stub this policy's /abs/claude would be binary_missing or a live probe.

    def test_cli_plain_words_nonzero_when_a_worker_fails(self):
        policy = claude_policy()
        policy['worker_order'] = ['claude']
        policy['run_task']['commands'] = {'claude': ['/abs/claude', '-p']}

        def runner(argv, **kwargs):
            return FakeProc(0, stdout=STATUS_OK)

        output = io.StringIO()
        with patch('llm_router.config.load_policy', return_value=policy):
            report = preflight.run_command(policy, workers=['claude'], now=NOW, runner=runner, output=output)
        self.assertFalse(report['ok'])
        self.assertIn('failed', output.getvalue().lower())
        self.assertNotIn(FIXTURE, output.getvalue())
        json_out = io.StringIO()
        preflight.run_command(policy, workers=['claude'], now=NOW, runner=runner, as_json=True, output=json_out)
        data = json.loads(json_out.getvalue())
        self.assertFalse(data['ok'])
        self.assertEqual(data['workers']['claude']['reason'], 'sign_in_ending_soon')

        out = io.StringIO()
        with patch('llm_router.config.load_policy', return_value=policy), contextlib.redirect_stdout(out):
            with patch('llm_router.preflight.check_workers', return_value={
                    'claude': {'ok': False, 'reason': 'sign_in_expired',
                               'message': "Claude's sign-in has expired."}}):
                code = cli.main(['preflight'])
        self.assertEqual(code, 1)
        self.assertIn('expired', out.getvalue().lower())
        self.assertNotIn(FIXTURE, out.getvalue())

    def test_run_task_skips_failed_worker_and_refuses_forced_failure(self):
        policy = load_policy(worker_order=['codex', 'cursor'], unmetered_workers=['codex', 'cursor'])
        # Packaged defaults keep an enabled Codex quota observer. A live meter read
        # succeeds on a machine with the Codex CLI (so this test passed locally) and
        # fails in CI (`app_server_unavailable_or_limit_reached`), which drops Codex
        # from `eligible` before the sign-in check and omits skip_reasons. Unmetered
        # workers must not need a meter.
        for name in ('codex', 'cursor'):
            (policy.get('quota') or {}).pop(name, None)
        FakeWorkerHarness().install(policy, 'codex')
        FakeWorkerHarness().install(policy, 'cursor')
        repo = Path(tempfile.mkdtemp())
        (repo / 'README.md').write_text('x')
        subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
        subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True, capture_output=True)
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-m', 'i'],
                       cwd=repo, check=True, capture_output=True)
        task = repo / 'task.md'
        task.write_text('do nothing')
        checks = []

        def sign_in(policy, name):
            checks.append(name)
            if name == 'codex':
                return {'ok': False, 'reason': 'sign_in_expired',
                        'message': "Codex's sign-in has expired. Sign in again."}
            return {'ok': True, 'reason': 'ok', 'message': 'ok'}

        def runner(*args, **kwargs):
            return {'returncode': 0, 'timed_out': False, 'stdout': 'ok', 'stderr': '', 'elapsed_seconds': 0}

        result = td.run_task(task, repo, policy=policy, runner=runner, sign_in_check=sign_in,
                             output_root=repo / 'out', allow_dirty=True)
        self.assertTrue(result['ok'])
        self.assertEqual(result['worker'], 'cursor')
        self.assertEqual(result['skip_reasons']['codex'], 'sign_in_expired')
        with self.assertRaises(td.Refused):
            td.run_task(task, repo, policy=policy, worker='codex', runner=runner, sign_in_check=sign_in,
                        output_root=repo / 'out2', allow_dirty=True)
