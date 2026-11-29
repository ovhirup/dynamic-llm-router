"""Proactive handoff with simulated processes, injected meters and a frozen clock."""
import functools
import signal
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import test_cooldown
import test_job_dispatch
from helpers import load_policy
from llm_router import cooldown, handoff, job_dispatch, selection, task_dispatch


class ProactiveHandoffTests(unittest.TestCase):
    setUp = test_job_dispatch.JobTests.setUp
    tearDown = test_job_dispatch.JobTests.tearDown
    select = test_job_dispatch.JobTests.select
    job = test_job_dispatch.JobTests.job

    def simulate(self, crossing=80, configured=None, forced=None, protocol='disabled',
                 retry=False, exhausted=False):
        self.now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        self.reset = self.now + timedelta(hours=3)
        self.policy['run_job']['handoffs_dir'] = str(self.base / 'handoffs')
        self.policy['run_job']['max_retries'] = 0
        if configured is not None:
            self.policy['run_job']['handoff_threshold_percent'] = configured
        self.started, self.prompts, self.samples = [], [], []
        self.checks = 0
        if retry:
            self.policy['run_job']['max_retries'] = 1
        self.percent = 20
        owner = self

        class Process:
            pid = 123456789
            returncode = None

            def __init__(self, cwd):
                self.cwd = Path(cwd)
                self.worker = owner.started[-1]
                self.polls = 0

            def poll(self):
                self.polls += 1
                if self.worker == 'codex':
                    if self.polls == 1:
                        (self.cwd / 'out.txt').write_text('completed first part\n')
                    elif self.polls == 2:
                        owner.percent = 80
                    elif self.polls == 3 and crossing > 80:
                        owner.percent = crossing
                    else:
                        (self.cwd / 'overran.txt').write_text('must never run\n')
                        self.returncode = 0
                else:
                    note = handoff.read_latest(owner.base / 'handoffs' / owner.job_id)
                    owner.assertIsNotNone(note)
                    owner.assertEqual(handoff.validate_note(note, {'out.txt'}), [])
                    if owner.started.count('grok-build') == 1:
                        owner.assertEqual((self.cwd / 'out.txt').read_text(), 'completed first part\n')
                        with (self.cwd / 'out.txt').open('a') as stream:
                            stream.write('completed remainder\n')
                    self.returncode = 0
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = -15
                return self.returncode

        def bounded(argv, cwd, timeout, grace, popen, **kwargs):
            # Drive the production polling adapter without a real process, clock or sleep.
            process = popen(argv, cwd=cwd)
            for _ in range(5):
                if process.poll() is not None:
                    break
            else:
                self.fail('simulated worker did not stop')
            return {'returncode': process.returncode, 'timed_out': False,
                    'stdout': '', 'stderr': '', 'elapsed_seconds': 0}

        def run_task(task, cwd, **kwargs):
            self.job_id = Path(cwd).name
            supplied = kwargs.pop('runner', None)
            factory = lambda argv, **opts: Process(opts['cwd'])
            runner = (functools.partial(supplied, runner=bounded, popen=factory) if supplied
                      else functools.partial(bounded, popen=factory))
            # The normal task dispatcher still owns selection, prompts, failover and leak checks.
            return task_dispatch.run_task(task, cwd, runner=runner, **kwargs)

        def meter(name):
            self.samples.append(name)
            return test_cooldown.observation(self.reset, self.percent if name == 'codex' else 10)

        original_build = task_dispatch.build_argv

        def build(policy, name, cwd, prompt_file=None, **kwargs):
            self.started.append(name)
            self.prompts.append(Path(prompt_file).read_text() if prompt_file else kwargs.get('prompt', ''))
            return original_build(policy, name, cwd, prompt_file, **kwargs)

        def check(argv, cwd, timeout, grace, **kwargs):
            self.checks += 1
            complete = ((Path(cwd) / 'out.txt').read_text() ==
                        'completed first part\ncompleted remainder\n')
            self.assertFalse((Path(cwd) / 'overran.txt').exists())
            return {'returncode': int(not complete or (retry and self.checks == 1)), 'timed_out': False, 'stdout': '', 'stderr': '', 'elapsed_seconds': 0}

        with mock.patch.object(task_dispatch, 'build_argv', side_effect=build), \
                mock.patch.object(task_dispatch, '_kill_group'), \
                mock.patch.object(task_dispatch.stackwich, 'status', return_value=protocol):
            return self.job(run_task=run_task, meter=meter, now=self.now,
                            worker=forced, test_cmd='synthetic tests', test_runner=check, keep=True,
                            select=(lambda *args, **kwargs: {'eligible': ['codex'],
                                    'meters': {'codex': 10}, 'reason': 'test'}) if exhausted else self.select)

    def test_running_threshold_checkpoints_and_redispatches_only_remainder(self):
        result = self.simulate()
        self.assertEqual(self.started, ['codex', 'grok-build'], result)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['tests_status'], 'passed')
        self.assertEqual(len(result['attempts']), 1)  # handoff consumes no correction retry
        self.assertIn('Handoff: you continue a job started by codex', self.prompts[1])
        self.assertIn('meter_threshold 80%', self.prompts[1])
        self.assertIn('out.txt', self.prompts[1])
        [saved] = result['handoffs']
        note = handoff.parse(Path(saved['path']).read_text())
        self.assertEqual(handoff.validate_note(note, {'out.txt'}), [])
        self.assertEqual(note['created_at'], self.now.isoformat(timespec='seconds'))
        self.assertEqual(note['sections']['Meter'], '80%')
        self.assertEqual(note['sections']['Test status'], 'not_run')
        self.assertFalse((Path(result['worktree']) / handoff.NOTE_FILE).exists())
        self.assertEqual(result['leak_check']['status'], 'clean')

    def test_proactive_cooldown_excludes_original_until_exact_reset(self):
        result = self.simulate()
        self.assertEqual(self.started, ['codex', 'grok-build'], result)
        state = cooldown.load()
        self.assertEqual(state['codex']['until'], self.reset.isoformat())
        self.assertEqual(state['codex']['reason'], 'meter_threshold')
        policy = load_policy()
        policy['worker_order'] = ['codex', 'grok-build']
        policy['unmetered_workers'] = ['codex', 'grok-build']
        before = selection.select(10000, policy=policy, io={}, now=self.reset - timedelta(seconds=1))
        after = selection.select(10000, policy=policy, io={}, now=self.reset)
        self.assertEqual(before['worker'], 'grok-build')
        self.assertEqual(after['worker'], 'codex')

    def test_configured_threshold_overrides_default(self):
        result = self.simulate(crossing=92, configured=92)
        self.assertEqual(self.started, ['codex', 'grok-build'], result)
        self.assertIn('meter_threshold 92%', self.prompts[1])
        self.assertTrue(result['ok'], result)

    def test_forced_worker_hands_remainder_to_next_worker(self):
        result = self.simulate(forced='codex')
        self.assertEqual(self.started, ['codex', 'grok-build'], result)
        self.assertTrue(result['ok'], result)

    def test_forced_worker_stays_cooled_during_correction_retry(self):
        result = self.simulate(forced='codex', retry=True)
        self.assertEqual(self.started, ['codex', 'grok-build', 'grok-build'], result)
        self.assertTrue(result['ok'], result)
        self.assertEqual([attempt['tests'] for attempt in result['attempts']], ['failed', 'passed'])

    def test_no_replacement_preserves_checkpoint_and_fails_safely(self):
        result = self.simulate(exhausted=True)
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.started, ['codex'])
        self.assertTrue(result['handoffs'])
        for saved in result['handoffs']:
            note = handoff.parse(Path(saved['path']).read_text())
            self.assertEqual(handoff.validate_note(note, {'out.txt'}), [])
        self.assertEqual((Path(result['worktree']) / 'out.txt').read_text(), 'completed first part\n')

    def test_default_and_fallback_threshold_are_80(self):
        self.assertEqual(handoff.threshold(load_policy()), 80)
        self.assertEqual(handoff.threshold({}), 80)
        self.assertFalse(handoff.threshold_crossed({}, 79.9))
        self.assertTrue(handoff.threshold_crossed({}, 80))


class ProcessPollingTests(unittest.TestCase):
    def test_completed_process_does_not_trigger_handoff(self):
        process = mock.Mock(returncode=0)
        process.poll.return_value = 0
        check = mock.Mock(return_value=True)
        wrapped = job_dispatch._MeteredProcess(process, check, 5)
        self.assertEqual(wrapped.poll(), 0)
        check.assert_not_called()
        process.wait.assert_not_called()

    def test_running_process_stops_with_bounded_grace(self):
        process = mock.Mock(pid=123456789, returncode=-9)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired('synthetic worker', 5), -9]
        wrapped = job_dispatch._MeteredProcess(process, lambda: True, 5)
        with mock.patch.object(task_dispatch, '_kill_group') as terminate:
            self.assertEqual(wrapped.poll(), -9)
        self.assertEqual(terminate.call_args_list,
                         [mock.call(process.pid, signal.SIGTERM), mock.call(process.pid, signal.SIGKILL)])
        self.assertEqual(process.wait.call_args_list, [mock.call(timeout=5), mock.call()])


if __name__ == '__main__':
    unittest.main()
