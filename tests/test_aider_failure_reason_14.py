"""Issue #14: failed local workers retain diagnostics in persisted job records."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import helpers
import test_task_dispatch as dispatch_helpers
from llm_router import job_dispatch


class AiderFailureReasonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = dispatch_helpers.repo(self.base / 'repo')
        self.task = self.base / 'task.md'
        self.task.write_text('Perform the synthetic task.\n')

    def failed_job(self, stderr):
        # A real subprocess exercises capture and persistence without aider or ollama.
        script = f'import sys; sys.stderr.write({stderr!r}); sys.exit(1)'
        policy = helpers.load_policy(
            worker_order=['aider-ollama'],
            workers={'aider-ollama': {'command': [sys.executable, '-c', script]}},
            unmetered_workers=['aider-ollama'],
            run_task={'ledger': str(self.base / 'ledger.csv'),
                      'output_dir': str(self.base / 'out'),
                      'shim_dir': str(self.base / 'shims'),
                      'block_log': str(self.base / 'blocked.log'),
                      'slot_dir': str(self.base / 'slots')},
            run_job={'worktree_root': str(self.base / 'worktrees'),
                     'lock_dir': str(self.base / 'locks'),
                     'jobs_dir': str(self.base / 'jobs'), 'caffeinate': False})
        result = job_dispatch.run_job(
            self.repo, self.task, policy=policy, worker='aider-ollama',
            test_cmd='true', meter_refresh=False,
            select=lambda *args, **kwargs: {'eligible': ['aider-ollama'],
                                          'meters': {}, 'reason': 'synthetic'},
            meter=lambda name: None)
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'failed', result.get('warnings'))
        saved = json.loads((self.base / 'jobs' / f'{result["job_id"]}.json').read_text())
        self.assertTrue(result['attempts'])
        return result, saved

    def test_stderr_tail_is_saved_in_transcript_and_job_json(self):
        stderr = 'synthetic startup diagnostic\nError: synthetic worker failure\n'
        for doc in self.failed_job(stderr):
            self.assertEqual(doc['failure_reason'], 'Error: synthetic worker failure')
            self.assertEqual(doc['stderr_tail'], stderr.rstrip())
            self.assertIn('synthetic worker failure', doc['error'])
            for attempt in doc['attempts']:
                self.assertEqual(attempt['failure_reason'], 'Error: synthetic worker failure')
                self.assertEqual(attempt['stderr_tail'], stderr.rstrip())
                self.assertTrue(attempt['runs'])
                for run in attempt['runs']:
                    self.assertEqual(run['worker'], 'aider-ollama')
                    self.assertEqual(run['returncode'], 1)
                    self.assertEqual(run['stderr_tail'], stderr.rstrip())
                    self.assertIn(stderr, Path(run['output_path']).read_text())

    def test_stderr_is_surfaced_as_the_individual_attempt_error(self):
        for doc in self.failed_job('Error: synthetic worker failure\n'):
            for attempt in doc['attempts']:
                for run in attempt['runs']:
                    self.assertEqual(run.get('error'), 'Error: synthetic worker failure')

    def test_silent_exit_has_an_explicit_reason_in_job_json(self):
        for stderr in ('', ' \n\t\n'):
            with self.subTest(stderr=stderr):
                for doc in self.failed_job(stderr):
                    self.assertIn('no output captured', doc.get('failure_reason') or '')
                    self.assertIn('no output captured', doc.get('error') or '')
                    for attempt in doc['attempts']:
                        self.assertIn('no output captured', attempt.get('failure_reason') or '')
                        for run in attempt['runs']:
                            self.assertEqual(run['returncode'], 1)
                            self.assertIn('no output captured', run.get('failure_reason') or '')
                            self.assertIn('no output captured', run.get('error') or '')


if __name__ == '__main__':
    unittest.main()
