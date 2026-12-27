"""Regression coverage for run-job's role propagation (#208)."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import test_unit_review
from helpers import FakeWorkerHarness, load_policy
from llm_router import cli, config, job_dispatch
from test_task_dispatch import repo


class JobRoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = repo(self.base / 'repo')
        self.task = self.base / 'task.md'
        self.task.write_text('Create out.txt.\n')
        self.policy = load_policy()
        self.policy['role_order'] = {'judge': ['grok-build', 'codex']}
        self.policy['run_task'].update(
            ledger=str(self.base / 'ledger.csv'), output_dir=str(self.base / 'out'),
            private_terms_file=str(self.base / 'terms.txt'), block_log=str(self.base / 'block.log'),
            shim_dir=str(self.base / 'shims'))
        self.policy['run_job'].update(
            worktree_root=str(self.base / 'worktrees'), lock_dir=str(self.base / 'locks'),
            jobs_dir=str(self.base / 'jobs'), repo_config=str(self.base / 'fake-repos.json'),
            caffeinate=False)
        self.policy['alerts'] = {'file': str(self.base / 'alerts.jsonl'),
                                 'summary': str(self.base / 'alerts.md'), 'macos_notification': False}
        (self.base / 'terms.txt').write_text('')
        for worker in ('codex', 'grok-build', 'cursor'):
            FakeWorkerHarness('ok').install(self.policy, worker)
        # Role selection applies configuration gates; grok-build must be meter-enabled to match the fakes.
        self.policy['quota']['grok-build']['enabled'] = True

    def select(self, chars, **kwargs):
        return {'eligible': ['codex', 'grok-build'],
                'meters': {'codex': 10, 'grok-build': 10}, 'reason': 'test'}

    def job(self, **kwargs):
        return job_dispatch.run_job(self.repo, self.task, policy=self.policy,
                                    select=self.select, test_cmd='test -f out.txt', **kwargs)

    def test_cli_forwards_run_job_role(self):
        out = io.StringIO()
        with mock.patch('llm_router.job_dispatch.run_job', return_value={'ok': True}) as run_job:
            with contextlib.redirect_stdout(out):
                code = cli.main(['run-job', '--repo', str(self.repo), '--task-file', str(self.task),
                                 '--role', 'judge'])
        self.assertEqual(code, 0)
        self.assertEqual(run_job.call_args.kwargs['role'], 'judge')
        self.assertTrue(json.loads(out.getvalue())['ok'])

    def test_run_job_role_changes_actual_worker_and_is_recorded(self):
        result = self.job(role='judge')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['workers'], ['grok-build'])
        self.assertEqual(result['role'], 'judge')

    def test_invalid_role_refused_before_worktree_creation(self):
        with self.assertRaisesRegex(config.ConfigError, 'unknown role'):
            self.job(role='invalid')
        self.assertFalse((self.base / 'worktrees').exists())

    def test_explicit_worker_is_not_overridden_by_role(self):
        result = self.job(role='judge', worker='codex')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['workers'], ['codex'])
        self.assertEqual(result['role'], 'judge')

    def test_role_does_not_add_an_unselected_orchestrator(self):
        self.policy['role_order']['judge'] = ['claude']
        result = self.job(role='judge')
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(result['workers'], [])
        self.assertTrue(any('no eligible worker' in warning for warning in result['warnings']))

    def review_artifact_job(self, text='Verdict — approve\n[pass] No blocking findings.\n',
                            extra_files=None, **kwargs):
        self.task.write_text('Write the independent review.\n\n## Allowed paths\n- reviews/unit.md\n')
        files = {'reviews/unit.md': text, **(extra_files or {})}
        script = ('from pathlib import Path\n'
                  f'files = {files!r}\n'
                  'for name, content in files.items():\n'
                  '    path = Path(name)\n'
                  '    path.parent.mkdir(parents=True, exist_ok=True)\n'
                  '    path.write_text(content)\n')
        self.policy['run_task']['commands']['cursor'] = [sys.executable, '-c', script]
        reviewer = test_unit_review.FakeReviewer({'claude': test_unit_review.done('reject')})
        kwargs.setdefault('test_cmd', 'test -f reviews/unit.md')
        result = job_dispatch.run_job(
            self.repo, self.task, policy=self.policy, worker='cursor',
            select=lambda chars, **options: {'eligible': ['cursor'], 'meters': {'cursor': 10},
                                             'reason': 'test'},
            reviewer=reviewer, **kwargs,
        )
        return result, reviewer

    def test_cursor_approve_review_artifact_is_not_meta_review_rejected(self):
        result, reviewer = self.review_artifact_job()
        self.assertEqual(result['status'], 'committed', result)
        self.assertTrue(result['ok'])
        self.assertFalse(result['review_required'])
        self.assertEqual(reviewer.calls, [])
        self.assertEqual(result['tests_status'], 'passed')
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertEqual(result['diff_scope']['status'], 'ok')
        self.assertTrue(result['commit'])
        artifact = job_dispatch._git(result['worktree'], 'show',
                                     f'{result["commit"]}:reviews/unit.md')
        self.assertEqual(artifact.returncode, 0)
        self.assertTrue(artifact.stdout.startswith('Verdict — approve\n'))
        saved = json.loads((self.base / 'jobs' / f'{result["job_id"]}.json').read_text())
        self.assertEqual(saved['status'], 'committed')
        self.assertFalse(saved['review_required'])

    def test_multiple_review_artifacts_are_not_meta_reviewed(self):
        result, reviewer = self.review_artifact_job(
            extra_files={'reviews/second.md': 'Verdict — approve\n[pass] No blockers.\n'},
            allowed_paths=['reviews/'],
        )
        self.assertEqual(result['status'], 'committed', result)
        self.assertFalse(result['review_required'])
        self.assertEqual(reviewer.calls, [])

    def test_revise_and_reject_review_artifacts_are_completed_reviews(self):
        for verdict in ('revise', 'reject'):
            with self.subTest(verdict=verdict):
                result, reviewer = self.review_artifact_job(
                    text=f'Verdict — {verdict}\n[fail] change.py:1 has a blocking defect.\n')
                self.assertEqual(result['status'], 'committed', result)
                self.assertFalse(result['review_required'])
                self.assertEqual(reviewer.calls, [])

    def test_review_with_code_changes_still_gets_stronger_review(self):
        result, reviewer = self.review_artifact_job(
            extra_files={'change.py': 'print("changed")\n'},
            allowed_paths=['reviews/unit.md', 'change.py'], task_class='review', role='judge',
        )
        self.assertEqual(result['status'], 'review_rejected', result)
        self.assertFalse(result['ok'])
        self.assertTrue(result['review_required'])
        self.assertEqual([call['name'] for call in reviewer.calls], ['claude'])
        self.assertEqual(reviewer.calls[0]['packet']['changed'], ['change.py', 'reviews/unit.md'])

    def test_review_without_valid_verdict_still_gets_stronger_review(self):
        for text in ('', 'Review notes only.\n', 'Verdict — approve everything\n',
                     'Verdict — approve\n\0'):
            with self.subTest(text=text):
                result, reviewer = self.review_artifact_job(text=text)
                self.assertEqual(result['status'], 'review_rejected', result)
                self.assertTrue(result['review_required'])
                self.assertEqual([call['name'] for call in reviewer.calls], ['claude'])

    def test_valid_header_outside_reviews_still_gets_stronger_review(self):
        result, reviewer = self.review_artifact_job(
            extra_files={'notes.md': 'Verdict — approve\n'},
            allowed_paths=['reviews/', 'notes.md'],
        )
        self.assertEqual(result['status'], 'review_rejected', result)
        self.assertTrue(result['review_required'])
        self.assertEqual([call['name'] for call in reviewer.calls], ['claude'])

    def test_review_symlink_is_not_a_review_artifact(self):
        result, reviewer = self.review_artifact_job(
            test_cmd="rm reviews/unit.md && ln -s 'Verdict — approve' reviews/unit.md",
        )
        self.assertEqual(result['status'], 'review_rejected', result)
        self.assertTrue(result['review_required'])
        self.assertEqual([call['name'] for call in reviewer.calls], ['claude'])

    def test_review_artifact_does_not_bypass_scope_check(self):
        result, reviewer = self.review_artifact_job(extra_files={'change.py': 'print("changed")\n'})
        self.assertEqual(result['status'], 'diff_out_of_scope', result)
        self.assertEqual(result['diff_scope']['out_of_scope'], ['change.py'])
        self.assertIsNone(result['commit'])
        self.assertEqual(reviewer.calls, [])

    def test_review_artifact_does_not_bypass_failing_suite(self):
        self.policy['run_job']['max_retries'] = 0
        result, reviewer = self.review_artifact_job(test_cmd='false')
        self.assertEqual(result['status'], 'failed', result)
        self.assertEqual(result['tests_status'], 'failed')
        self.assertIsNone(result['commit'])
        self.assertEqual(reviewer.calls, [])
