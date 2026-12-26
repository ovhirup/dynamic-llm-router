"""Overnight run-log wiring; only fake board, process and GitHub boundaries."""
import json
import tempfile
import unittest
from unittest.mock import patch

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import overnight_runner, security
from test_overnight_runner_340 import FakeRunner, board_item, preflight_json
from test_run_log import completed
from test_run_log_341 import FakeGitHub


class OvernightRunLogTests(unittest.TestCase):
    def wave(self, github, start, dry_run=False):
        runner = FakeRunner(preflight=preflight_json(codex=True),
                            board=[board_item(339, repo='example/project')])
        with tempfile.TemporaryDirectory() as tmp:
            return overnight_runner.run_wave(
                repo_paths={'example/project': '/nonexistent/project'}, tasks_dir=tmp,
                run=runner, start=start, dry_run=dry_run, github=github,
                run_log_title='Overnight 2026-12-05')

    def test_terminal_results_flow_through_writer(self):
        for status, outcome in (('finished', 'finished'), ('failed', 'failed'), ('blocked', 'blocked')):
            with self.subTest(status=status):
                github = FakeGitHub()
                result = completed(status=status, ok=status == 'finished', reason='Gate result')
                plan = self.wave(github, lambda argv: result)
                self.assertEqual(plan['started'], [result])
                self.assertTrue(plan['ok'])
                self.assertEqual(plan['jobs'][0]['run_log'], {'status': 'written', 'issue_number': 1})
                body = github.issues[0]['body']
                for text in (f'**Outcome:** {outcome}', 'Gate result', '#339', 'codex',
                             'night-339', 'abcdef0123456789', 'passed'):
                    self.assertIn(text, body)

    def test_dry_plan_never_calls_github_or_starts_a_job(self):
        def forbidden(*args, **kwargs):
            self.fail('Dry plan reached an external write boundary')

        plan = self.wave(forbidden, forbidden, dry_run=True)
        self.assertTrue(plan['dry_run'])
        self.assertEqual(plan['started'], [])
        self.assertEqual(len(plan['jobs']), 1)

    def test_async_dispatch_records_known_metadata_without_posting(self):
        def forbidden(*args, **kwargs):
            self.fail('Asynchronous dispatch published a terminal entry')

        plan = self.wave(forbidden, lambda argv: {'pid': 1234, 'argv': argv})
        self.assertEqual(plan['started'][0]['pid'], 1234)
        self.assertTrue(plan['jobs'][0]['started_at'])
        self.assertEqual(plan['jobs'][0]['run_log']['status'], 'pending')
        self.assertEqual(plan['run_log_title'], 'Overnight 2026-12-05')

    def test_scan_block_visible_without_changing_job_outcome(self):
        result = completed(status='failed', ok=False, reason='Tests failed')
        github = FakeGitHub()
        with patch.object(security, 'scan_text', return_value=[(1, 'new_rule', 'finding detail')]):
            plan = self.wave(github, lambda argv: result)
        self.assertEqual(plan['started'], [result])
        self.assertEqual(plan['jobs'][0]['run_log']['status'], 'blocked')
        self.assertNotIn('finding detail', json.dumps(plan))
        self.assertEqual(github.calls, [])


if __name__ == '__main__':
    unittest.main()
