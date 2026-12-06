"""Issue #14: failed local workers retain diagnostics in persisted job records."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import helpers
import test_task_dispatch as dispatch_helpers
from llm_router import job_dispatch
from llm_router import task_dispatch as td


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


SCIPY_CRASH = ("Traceback (most recent call last):\n"
               "  File \"aider/repomap.py\", line 1, in get_ranked_tags\n"
               "ImportError: dlopen(scipy/sparse/linalg/_propack/_spropack.so, 0x0002): "
               "symbol not found in flat namespace\n")

# A synthetic stand-in for the aider CLI: like the real one on macOS 27 with scipy 1.15.3, it crashes
# while building the repo map (networkx pagerank imports scipy) unless the map is turned off.
FAKE_AIDER = '''import sys
argv = sys.argv[1:]
map_tokens = None
for i, arg in enumerate(argv):
    if arg == '--map-tokens' and i + 1 < len(argv):
        map_tokens = argv[i + 1]
    elif arg.startswith('--map-tokens='):
        map_tokens = arg.split('=', 1)[1]
if map_tokens != '0':
    sys.stderr.write(CRASH)
    sys.exit(1)
sys.exit(0)
'''


class AiderOllamaRootCauseTests(unittest.TestCase):
    """The aider-ollama exit 1 is aider's repo map importing a broken scipy, not a missing model."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        self.fake = bin_dir / 'aider'
        self.fake.write_text(f'#!{sys.executable}\nCRASH = {SCIPY_CRASH!r}\n' + FAKE_AIDER)
        self.fake.chmod(0o755)
        self.env = {'PATH': str(bin_dir)}

    def argv(self, command):
        policy = helpers.load_policy(workers={'aider-ollama': {'command': command,
                                                               'prompt_delivery': 'file'}})
        return td.build_argv(policy, 'aider-ollama', self.base, prompt_file=self.base / 'p.md',
                             env=dict(self.env))

    def test_scipy_import_crash_is_avoided_by_disabling_the_repo_map(self):
        command = ['aider', '--yes-always', '--no-auto-commits', '--no-gitignore',
                   '--model', 'ollama_chat/qwen2.5-coder:14b', '--message-file', '{prompt_file}']
        argv = self.argv(command)
        self.assertEqual(argv[0], str(self.fake))
        self.assertIn('--map-tokens', argv)
        self.assertEqual(argv[argv.index('--map-tokens') + 1], '0')
        done = subprocess.run(argv, cwd=self.base, env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_explicit_map_tokens_setting_is_respected(self):
        for flags in (['--map-tokens', '512'], ['--map-tokens=512']):
            with self.subTest(flags=flags):
                argv = self.argv(['aider', *flags, '--message-file', '{prompt_file}'])
                self.assertEqual(sum(a.startswith('--map-tokens') for a in argv), 1)
                self.assertNotIn('0', argv)

    def test_other_workers_keep_their_argv(self):
        policy = helpers.load_policy(workers={'aider': {'command': ['aider', '--message-file', '{prompt_file}'],
                                                        'prompt_delivery': 'file'}})
        argv = td.build_argv(policy, 'aider', self.base, prompt_file=self.base / 'p.md', env=dict(self.env))
        self.assertNotIn('--map-tokens', argv)

    def test_failure_cause_names_scipy_import_crash(self):
        self.assertEqual(td.failure_cause('aider-ollama', SCIPY_CRASH), 'scipy_import_crash')

    def test_failure_cause_tells_missing_model_from_bad_arguments(self):
        missing = "litellm.APIConnectionError: OllamaException - model 'synthetic-model:1b' not found, try pulling it first\n"
        args = 'usage: aider [-h]\naider: error: unrecognized arguments: --bogus\n'
        self.assertEqual(td.failure_cause('aider-ollama', missing), 'model_not_present')
        self.assertEqual(td.failure_cause('aider-ollama', args), 'aider_arguments')
        self.assertIsNone(td.failure_cause('aider-ollama', 'Error: synthetic worker failure\n'))
        self.assertIsNone(td.failure_cause('codex', SCIPY_CRASH))

    def test_failed_job_records_the_named_cause_and_keeps_the_stderr_tail(self):
        case = AiderFailureReasonTests('test_stderr_tail_is_saved_in_transcript_and_job_json')
        case.setUp()
        self.addCleanup(case.doCleanups)
        for doc in case.failed_job(SCIPY_CRASH):
            self.assertEqual(doc['stderr_tail'], SCIPY_CRASH.rstrip())
            self.assertTrue(doc['failure_reason'].startswith('ImportError: dlopen('))
            for attempt in doc['attempts']:
                for run in attempt['runs']:
                    self.assertEqual(run['failure_cause'], 'scipy_import_crash')
                    self.assertEqual(run['stderr_tail'], SCIPY_CRASH.rstrip())


if __name__ == '__main__':
    unittest.main()
