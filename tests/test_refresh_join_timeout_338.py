"""#338: run-job's join of the during-run meter refresher is bounded by the observer hard timeout."""
import copy
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import helpers
import test_task_dispatch as task_fixtures
from llm_router import job_dispatch, quota_service

SHORT_BOUND = 0.3
HANG_CAP = 8  # the stubborn refresher gives up on its own after this, so a failing run never hangs forever


class StubbornRefresher:
    """Ignores running() and the stop event; only `release` (or HANG_CAP) ends it."""

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()

    def __call__(self, policy, running, sleep):
        self.started.set()
        self.release.wait(HANG_CAP)
        return {'cycles': 1, 'workers': {}}


def refresh_threads():
    return [t for t in threading.enumerate() if t.name == 'meter-refresh-during-run' and t.is_alive()]


class JoinTimeoutSizingTests(unittest.TestCase):
    def test_bound_is_longest_observer_hard_timeout_plus_grace(self):
        policy = copy.deepcopy(helpers.load_policy(quota={'cursor': {'enabled': True, 'hard_timeout_seconds': 7},
                                                          'codex': {'enabled': True, 'hard_timeout_seconds': 3}}))
        self.assertEqual(quota_service.during_run_join_timeout(policy),
                         7 + quota_service.DURING_RUN_JOIN_GRACE_SECONDS)

    def test_bound_without_policy_uses_default_observer_cap(self):
        self.assertEqual(quota_service.during_run_join_timeout(None),
                         50.0 + quota_service.DURING_RUN_JOIN_GRACE_SECONDS)


class RunJobJoinTimeoutTests(unittest.TestCase):
    """Same offline run-job fixture as #324 (fake workers, disposable repo); a stop-ignoring refresher."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = task_fixtures.repo(base / 'main-repo')
        self.task = base / 'add-feature.md'
        self.task.write_text('# Add out.txt\nCreate out.txt.\n')
        policy = copy.deepcopy(helpers.load_policy(quota={'codex': {'enabled': False},
                                                          'cursor': {'enabled': True}}))
        run, job = policy['run_task'], policy['run_job']
        run.update(ledger=str(base / 'ledger.csv'), output_dir=str(base / 'out'),
                   private_terms_file=str(base / 'terms.txt'), block_log=str(base / 'block.log'),
                   shim_dir=str(base / 'shims'))
        (base / 'terms.txt').write_text(helpers.TERM + '\n')
        job.update(worktree_root=str(base / 'wt'), lock_dir=str(base / 'locks'), jobs_dir=str(base / 'jobs'),
                   repo_config=str(base / 'repos.json'), caffeinate=False)
        policy['quota_refresh'].update(state_file=str(base / 'refresh.json'), lock_file=str(base / 'refresh.lock'))
        policy['alerts'] = {'file': str(base / 'alerts.jsonl'), 'summary': str(base / 'ALERTS.md'),
                            'macos_notification': False}
        for name in ('codex', 'grok-build', 'cursor'):
            helpers.FakeWorkerHarness('fail').install(policy, name)
        command = policy['run_task']['commands']['codex']
        tail = [a for a in command if a in ('-', '{prompt_file}', '{prompt_pointer}')]
        policy['run_task']['commands']['codex'] = [sys.executable, '-c', "open('out.txt','w').write('hi\\n')"] + tail
        self.policy = policy

    def select(self, chars, **kw):
        return {'eligible': ['codex'], 'meters': {'codex': 10}, 'reason': 'test'}

    def test_stop_ignoring_refresher_times_out_and_run_job_returns(self):
        stubborn = StubbornRefresher()

        def release_and_reap():
            stubborn.release.set()
            for thread in refresh_threads():
                thread.join(HANG_CAP)

        self.addCleanup(release_and_reap)
        started = time.monotonic()
        with patch.object(quota_service, 'during_run_join_timeout', return_value=SHORT_BOUND, create=True):
            result = job_dispatch.run_job(self.repo, self.task, policy=self.policy, select=self.select,
                                          meter=lambda worker: 10, test_cmd='test -f out.txt',
                                          meter_refresh=stubborn)
        elapsed = time.monotonic() - started
        self.assertTrue(stubborn.started.is_set())
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['meter_refresh']['status'], 'timeout', result.get('meter_refresh'))
        self.assertTrue(any('meter refresh during run did not stop within' in w for w in result['warnings']),
                        result['warnings'])
        self.assertLess(elapsed, HANG_CAP, 'run_job waited for the hung refresher instead of the bound')
        leftover = refresh_threads()
        self.assertTrue(leftover and all(t.daemon for t in leftover), 'hung refresher must be a daemon thread')
        stubborn.release.set()
        for thread in leftover:
            thread.join(HANG_CAP)
        self.assertEqual(refresh_threads(), [])

    def test_in_flight_cycle_within_bound_is_still_waited_for(self):
        finished = threading.Event()

        def finishing_refresh(policy, running, sleep):
            while running():
                sleep(0.01)
            time.sleep(0.05)  # an in-flight observer finishing after the stop signal
            finished.set()
            return {'cycles': 2, 'workers': {}}

        with patch.object(quota_service, 'during_run_join_timeout', return_value=5, create=True):
            result = job_dispatch.run_job(self.repo, self.task, policy=self.policy, select=self.select,
                                          meter=lambda worker: 10, test_cmd='test -f out.txt',
                                          meter_refresh=finishing_refresh)
        self.assertTrue(finished.is_set())
        self.assertEqual(result['meter_refresh'], {'status': 'ok', 'cycles': 2})
        self.assertEqual(refresh_threads(), [])


if __name__ == '__main__':
    unittest.main()
