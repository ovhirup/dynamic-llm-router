"""Offline overnight completion contracts, including saved run-job result JSON."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import overnight_runner, run_log, security
from test_run_log_341 import FakeGitHub


def completed(**changes):
    result = {
        'started_at': '2026-12-05T23:00:00Z', 'finished_at': '2026-12-05T23:04:00Z',
        'job_id': 'night-339', 'workers': ['claude', 'codex'], 'status': 'committed',
        'ok': True, 'commit': 'abcdef0123456789', 'tests_status': 'passed',
        'tests': [{'status': 'passed', 'returncode': 0, 'tail': 'not for publication'}],
        'reason': '', 'warnings': [], 'attempts': [],
    }
    result.update(changes)
    return result


def record(result, github, **kwargs):
    return overnight_runner.record_job_result(
        result, repository='example/project', title='Overnight 2026-12-05',
        issues=(339, 341), github=github, **kwargs)


class OvernightCompletionTests(unittest.TestCase):
    def test_saved_finished_json_posts_real_run_job_metadata(self):
        github = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'result.json'
            path.write_text(json.dumps(completed()), encoding='utf-8')
            result = json.loads(path.read_text(encoding='utf-8'))
            before = copy.deepcopy(result)
            report = record(result, github)
        self.assertEqual(report, {'status': 'written', 'issue_number': 1})
        self.assertEqual(result, before)
        body = github.issues[0]['body']
        for text in ('2026-12-05T23:00:00Z', '2026-12-05T23:04:00Z',
                     '**Worker:** codex', 'night-339', '#339', '#341',
                     'abcdef0123456789', '**Tests:** passed', '**Outcome:** finished',
                     '**Reason:** committed'):
            self.assertIn(text, body)
        self.assertNotIn('not for publication', body)

    def test_failed_and_blocked_jobs_keep_redacted_reason(self):
        credential = 'ghp_' + 'q7' * 18
        for status, outcome in (('failed', 'failed'), ('blocked', 'blocked'),
                                ('blocked_by_stackwich', 'blocked'), ('no_tests', 'blocked'),
                                ('refused', 'blocked'), ('error', 'failed')):
            with self.subTest(status=status):
                github = FakeGitHub()
                result = completed(status=status, ok=False, commit=None, workers=[],
                                   tests=[], tests_status=None,
                                   reason='Dependency unavailable; ' + credential +
                                   ' /home/synthetic/work; PrivateDevice')
                before = copy.deepcopy(result)
                report = record(result, github, private_terms=('PrivateDevice',))
                self.assertEqual(report['status'], 'written')
                self.assertEqual(result, before)
                body = github.issues[0]['body']
                for text in (f'**Outcome:** {outcome}', 'Dependency unavailable',
                             '**Commit:** none', '**Tests:** not run', '**Worker:** not selected'):
                    self.assertIn(text, body)
                for text in (credential, '/home/synthetic/work', 'PrivateDevice'):
                    self.assertNotIn(text, body)
                self.assertIn('[REDACTED]', body)

    def test_top_level_failure_reason_survives_final_refused_attempt(self):
        github = FakeGitHub()
        credential = 'ghp_' + 'q7' * 18
        result = completed(
            status='failed', ok=False, commit=None,
            failure_reason=' Worker timed out; ' + credential +
                           ' /home/synthetic/work; PrivateDevice ',
            attempts=[{'status': 'failed', 'failure_reason': 'Earlier attempt failed'},
                      {'status': 'refused'}],
            warnings=['Eligible workers exhausted'])
        before = copy.deepcopy(result)
        report = record(result, github, private_terms=('PrivateDevice',))
        self.assertEqual(report['status'], 'written')
        self.assertEqual(result, before)
        body = github.issues[0]['body']
        self.assertIn('**Outcome:** failed', body)
        self.assertIn('**Reason:** Worker timed out; [REDACTED] [REDACTED]; [REDACTED]', body)
        for text in (credential, '/home/synthetic/work', 'PrivateDevice',
                     'Eligible workers exhausted', 'Earlier attempt failed'):
            self.assertNotIn(text, body)

    def test_top_level_reason_precedes_failure_reasons(self):
        github = FakeGitHub()
        record(completed(status='failed', ok=False, reason='Explicit reason',
                         failure_reason='Top-level failure',
                         attempts=[{'failure_reason': 'Attempt failure'}]), github)
        self.assertIn('**Reason:** Explicit reason', github.issues[0]['body'])
        self.assertNotIn('Top-level failure', github.issues[0]['body'])

    def test_missing_top_level_failure_reason_uses_last_attempt_failure(self):
        github = FakeGitHub()
        record(completed(status='failed', ok=False,
                         attempts=[{'failure_reason': 'Earlier failure'},
                                   {'failure_reason': 'Last attempt failure'}],
                         warnings=['Eligible workers exhausted']), github)
        self.assertIn('**Reason:** Last attempt failure', github.issues[0]['body'])

    def test_missing_top_level_reason_uses_run_job_warning(self):
        github = FakeGitHub()
        record(completed(status='refused', ok=False, warnings=['Dependency missing']), github)
        self.assertIn('**Reason:** Dependency missing', github.issues[0]['body'])

    def test_privacy_scan_block_returns_no_finding_or_exception_text(self):
        github = FakeGitHub()
        result = completed(status='failed', ok=False)
        before = copy.deepcopy(result)
        with patch.object(security, 'scan_text', return_value=[(1, 'new_rule', 'synthetic finding')]):
            report = record(result, github)
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(github.calls, [])
        self.assertEqual(result, before)
        self.assertNotIn('synthetic finding', json.dumps(report))
        self.assertNotIn('new_rule', json.dumps(report))
        with patch.object(run_log, 'write_run_log', side_effect=run_log.RunLogBlocked('unsafe detail')):
            report = record(result, github)
        self.assertNotIn('unsafe detail', json.dumps(report))

    def test_real_privacy_scan_blocks_before_transport(self):
        github = FakeGitHub()
        report = record(completed(), github, private_terms=('Run entry',))
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(github.calls, [])

    def test_pending_result_and_explicit_dry_run_never_publish(self):
        def forbidden(*args, **kwargs):
            self.fail('Dry or pending result called GitHub')

        self.assertEqual(record({'pid': 1234}, forbidden)['status'], 'pending')
        self.assertEqual(record(completed(status='running', finished_at=None), forbidden)['status'], 'pending')
        self.assertEqual(record(completed(), forbidden, dry_run=True)['status'], 'dry_run')

    def test_missing_job_identity_is_not_published(self):
        for changes in ({'job_id': ''}, {'started_at': ''}):
            with self.subTest(changes=changes):
                github = FakeGitHub()
                with self.assertRaises(ValueError):
                    record(completed(**changes), github)
                self.assertEqual(github.calls, [])


if __name__ == '__main__':
    unittest.main()
