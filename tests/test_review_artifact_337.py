"""#337: the review-artifact exemption classifies the paths actually in the commit."""
from pathlib import Path
import sys
import tempfile
import unittest

import helpers
import test_task_dispatch
import test_unit_review
from llm_router import job_dispatch


class ReviewArtifactCommitPathsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = test_task_dispatch.repo(self.base / 'repo')
        self.task = self.base / 'task.md'
        self.task.write_text('Write the independent review.\n\n## Allowed paths\n- reviews/unit.md\n')
        self.policy = helpers.load_policy()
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
        helpers.FakeWorkerHarness('ok').install(self.policy, 'cursor')
        script = ('from pathlib import Path\n'
                  "Path('reviews').mkdir(exist_ok=True)\n"
                  "Path('reviews/unit.md').write_text('Verdict — approve\\n[pass] No blockers.\\n')\n")
        self.policy['run_task']['commands']['cursor'] = [sys.executable, '-c', script]

    def run_review_job(self, test_cmd):
        reviewer = test_unit_review.FakeReviewer({'claude': test_unit_review.done('reject')})
        result = job_dispatch.run_job(
            self.repo, self.task, policy=self.policy, worker='cursor', test_cmd=test_cmd,
            select=lambda chars, **options: {'eligible': ['cursor'], 'meters': {'cursor': 10},
                                             'reason': 'test'},
            reviewer=reviewer,
        )
        return result, reviewer

    def committed_paths(self, result):
        names = job_dispatch._git(result['worktree'], 'diff-tree', '--no-commit-id', '--name-only',
                                  '-r', '--no-renames', '-z', result['base_sha'], result['commit'])
        return set(filter(None, names.stdout.split('\0')))

    def test_path_staged_during_suite_still_gets_stronger_review(self):
        result, reviewer = self.run_review_job(
            "printf 'print(1)\\n' > sneak.py && git add sneak.py && test -f reviews/unit.md")
        self.assertTrue(result.get('commit'), result)
        self.assertIn('sneak.py', self.committed_paths(result))
        self.assertTrue(result['review_required'], result)
        self.assertEqual([call['name'] for call in reviewer.calls], ['claude'])
        self.assertEqual(result['status'], 'review_rejected', result)
        self.assertFalse(result['ok'])

    def test_review_artifact_staged_during_suite_still_skips_review(self):
        result, reviewer = self.run_review_job('git add reviews/unit.md && test -f reviews/unit.md')
        self.assertEqual(result['status'], 'committed', result)
        self.assertEqual(self.committed_paths(result), {'reviews/unit.md'})
        self.assertFalse(result['review_required'])
        self.assertEqual(reviewer.calls, [])


if __name__ == '__main__':
    unittest.main()
