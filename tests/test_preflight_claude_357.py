"""Claude installation and account policy regressions; synthetic profiles and probes only."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_preflight as fixtures
from llm_router import claude_account, preflight


class ClaudePreflightPolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name) / 'profile.json'
        default_path = patch.object(claude_account, 'default_path', return_value=self.profile)
        default_path.start()
        self.addCleanup(default_path.stop)
        self.policy = fixtures.claude_policy()

    def sign_in_as(self, email):
        self.profile.write_text(json.dumps({
            'oauthAccount': {'emailAddress': email, 'organizationType': 'claude_pro'},
        }))

    def check(self, runner=None):
        return preflight.check_worker(
            self.policy, 'claude', now=fixtures.NOW,
            runner=runner or (lambda *a, **k: fixtures.FakeProc(0, stdout=fixtures.STATUS_FAR)),
            token_reader=lambda: None,
        )

    def test_missing_claude_reports_installation_before_account_policy(self):
        self.policy['run_task']['commands']['claude'] = ['claude', '-p']
        output = io.StringIO()
        # Bypass only the suite's default-runner shim. Missing binaries cannot launch a probe.
        with patch.object(preflight, 'check_worker', preflight._real_check_worker), \
                patch.object(preflight.shutil, 'which', return_value=None), \
                patch.object(claude_account, 'read_profile', return_value=None) as profile_reader:
            report = preflight.run_command(self.policy, workers=['claude'], output=output)
        self.assertFalse(report['ok'])
        self.assertEqual(report['workers']['claude'], {
            'ok': False, 'reason': 'binary_missing',
            'message': "Claude is not installed (command 'claude' not found)",
        })
        self.assertIn("- fail: Claude is not installed (command 'claude' not found)\n", output.getvalue())
        profile_reader.assert_not_called()

    def test_resolved_cli_checks_account_before_live_probe(self):
        self.policy['run_task']['commands']['claude'] = ['claude', '-p']
        self.sign_in_as('person@company.example')
        calls = []

        def fake_runner(argv, *args, **kwargs):
            calls.append(argv)
            return fixtures.FakeProc(1, stderr='Not logged in')

        with patch.object(preflight, 'check_worker', preflight._real_check_worker), \
                patch.object(preflight.shutil, 'which', return_value='/synthetic/bin/claude'):
            self.assertEqual(self.check(fake_runner)['reason'], 'claude_account_work')
            self.assertEqual(calls, [])
            self.policy['claude_account_check'] = {'preflight': False}
            self.assertEqual(self.check(fake_runner)['reason'], 'sign_in_expired')
            self.assertEqual(calls, [['/synthetic/bin/claude', 'auth', 'status', '--text']])

    def test_default_policy_accepts_personal_domains(self):
        for domain in ('gmail.com', 'proton.me'):
            with self.subTest(domain=domain):
                self.sign_in_as('person@' + domain)
                self.assertTrue(self.check()['ok'])

    def test_custom_domain_fails_then_passes_with_documented_email_line(self):
        self.sign_in_as('me@personal.example')
        self.assertEqual(self.check()['reason'], 'claude_account_work')
        self.policy.update(json.loads(
            '{"claude_account_check": {"personal_emails": ["me@personal.example"]}}'))
        self.assertTrue(self.check()['ok'])

    def test_documented_policy_preserves_sign_in_failure_guidance(self):
        workers = (Path(__file__).resolve().parents[1] / 'docs' / 'workers.md').read_text()
        section = workers.split('## 2. Claude account safety rule and sign-in preflight', 1)[1]
        section = section.split('\n## ', 1)[0]
        self.assertIn('human approver / repository admin', section)
        self.assertNotIn('with the owner', section)
        self.assertIn('claude_account_check.preflight', section)
        self.assertIn('"preflight": false', section)
        self.assertIn(
            '{"claude_account_check": {"personal_emails": ["me@personal.example"]}}', section)

    def test_custom_domain_can_be_allowlisted_by_domain(self):
        self.sign_in_as('me@personal.example')
        self.policy['claude_account_check'] = {'personal_domains': ['personal.example']}
        self.assertTrue(self.check()['ok'])

    def test_account_failures_name_all_policy_remedies(self):
        for email, reason in ((None, 'claude_account_unknown'),
                              ('person@company.example', 'claude_account_work')):
            with self.subTest(reason=reason):
                if email:
                    self.sign_in_as(email)
                result = self.check()
                self.assertFalse(result['ok'])
                self.assertEqual(result['reason'], reason)
                for key in ('claude_account_check.personal_emails',
                            'claude_account_check.personal_domains',
                            'claude_account_check.preflight'):
                    self.assertIn(key, result['message'])

    def test_disabling_preflight_allows_custom_domain_or_missing_profile(self):
        self.policy['claude_account_check'] = {'preflight': False}
        self.assertTrue(self.check()['ok'])
        self.sign_in_as('person@company.example')
        self.assertTrue(self.check()['ok'])

    def test_disabling_account_preflight_keeps_live_sign_in_check(self):
        self.policy['claude_account_check'] = {'preflight': False}
        result = self.check(runner=lambda *a, **k: fixtures.FakeProc(1, stderr='Not logged in'))
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'sign_in_expired')

    def test_preflight_option_does_not_change_job_time_check(self):
        self.sign_in_as('person@company.example')
        self.policy['claude_account_check'] = {
            'preflight': False, 'enabled': True, 'path': str(self.profile),
        }
        self.assertTrue(self.check()['ok'])
        self.assertEqual(claude_account.check(self.policy), 'work')
        self.sign_in_as('person@gmail.com')
        self.assertEqual(claude_account.check(self.policy), 'personal')
        self.policy['claude_account_check']['enabled'] = False
        self.assertIsNone(claude_account.check(self.policy))

    def test_custom_commands_keep_account_policy_by_default(self):
        self.policy['run_task']['commands']['claude'] = ['synthetic-worker']
        self.sign_in_as('person@company.example')
        self.assertEqual(self.check()['reason'], 'claude_account_work')
        self.policy['claude_account_check'] = {'preflight': False}
        result = self.check()
        self.assertTrue(result['ok'])
        self.assertEqual(result['reason'], 'skipped_fake_or_custom')

    def test_only_explicit_false_disables_account_preflight(self):
        self.sign_in_as('person@company.example')
        for option in (True, None, 'false', 0):
            with self.subTest(option=option):
                self.policy['claude_account_check'] = {'preflight': option}
                self.assertEqual(self.check()['reason'], 'claude_account_work')
