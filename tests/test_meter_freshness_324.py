"""Freshness regressions use a frozen clock and in-memory observers only."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import copy
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import helpers
import test_quota_service as quota_fakes
import test_task_dispatch as task_fixtures
from llm_router import alerts, job_dispatch, quota_service, selection
from llm_router import task_dispatch as td
from llm_router.observers import cursor


NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


class MeterFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.policy = helpers.load_policy(worker_order=['cursor', 'claude'], quota={
            'cursor': {'enabled': True}, 'claude': {'enabled': False}})
        self.policy['quota_refresh'].update(state_file=str(base / 'refresh.json'),
                                            lock_file=str(base / 'refresh.lock'))
        self.policy['alerts'] = {'file': str(base / 'alerts.jsonl'),
                                 'summary': str(base / 'summary.md'), 'macos_notification': False}

    def reading(self, age=0, fresh_for=3960):
        observed = NOW - timedelta(seconds=age)
        return {'evidence': quota_fakes.evidence('cursor', {'included': (20, NOW + timedelta(days=3))},
                                                 observed=observed, fresh_for=fresh_for),
                'cli_version': '2026.11.28-abcdef1', 'version_warning': None}

    def fake(self, live=None, cached=None):
        return quota_fakes.FakeIO({'cursor': live}, {'cursor': cached})

    def test_status_refreshes_stale_once_and_shows_new_age(self):
        fake = self.fake(self.reading(), self.reading(age=4000))
        table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
        self.assertIn('fresh (0m)', table)
        self.assertEqual(fake.calls, ['cursor'])
        quota_service.status_table(self.policy, now=NOW, io=fake.io())
        self.assertEqual(fake.calls, ['cursor'])

    def test_status_refreshes_missing_reading(self):
        fake = self.fake(self.reading())
        table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
        self.assertIn('20%', table)
        self.assertIn('fresh (0m)', table)

    def test_fresh_status_and_cache_only_rows_do_not_observe(self):
        fake = self.fake(cached=self.reading(age=1800))
        self.assertIn('fresh (30m)', quota_service.status_table(self.policy, now=NOW, io=fake.io()))
        quota_service.status_rows(self.policy, now=NOW + timedelta(days=1), io=fake.io())
        self.assertEqual(fake.calls, [])

    def test_stale_status_failure_keeps_age_and_logs_cause(self):
        fake = self.fake({'evidence': None, 'reason': 'parse_failed'}, self.reading(age=7200))
        with self.assertLogs('llm_router.quota_service', level='WARNING') as logs:
            table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
        self.assertIn('stale (120m)', table)
        self.assertIn('parse_failed', table)
        self.assertIn('parse_failed', '\n'.join(logs.output))
        self.assertEqual(fake.calls, ['cursor'])
        self.assertEqual(quota_service.load_state(self.policy)['cursor']['last_failure_reason'], 'parse_failed')

    def test_status_lock_contention_is_fail_soft(self):
        fake = self.fake(self.reading(), self.reading(age=4000))
        with quota_service.RefreshLock(Path(self.policy['quota_refresh']['lock_file'])):
            table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
        self.assertIn('stale (66m)', table)
        self.assertIn('already running', table)
        self.assertEqual(fake.calls, [])

    def test_cursor_stale_alert_follows_the_30_minute_max_age(self):
        fresh = self.fake(cached=self.reading(age=1799))
        self.assertEqual(quota_service.evaluate_alerts(self.policy, now=NOW, io=fresh.io()), [])
        stale = self.fake(cached=self.reading(age=31 * 60))
        raised = quota_service.evaluate_alerts(self.policy, now=NOW, io=stale.io())
        self.assertEqual([(r['worker'], r['kind']) for r in raised], [('cursor', 'stale')])

    def test_longer_global_stale_alert_cannot_hide_a_max_age_reading(self):
        self.policy['quota_refresh']['stale_alert_minutes'] = 120
        young = self.fake(cached=self.reading(age=1799))
        self.assertEqual(quota_service.evaluate_alerts(self.policy, now=NOW, io=young.io()), [])
        stale = self.fake(cached=self.reading(age=31 * 60))
        raised = quota_service.evaluate_alerts(self.policy, now=NOW, io=stale.io())
        self.assertEqual([(r['worker'], r['kind']) for r in raised], [('cursor', 'stale')])

    def test_selection_rejects_past_max_age_and_past_expiry(self):
        for age, want in [(1799, 'quota_available'), (31 * 60, 'quota_unknown')]:
            with self.subTest(age=age):
                fake = self.fake(cached=self.reading(age=age))
                result = selection.select(0, policy=self.policy, now=NOW, io=fake.io(), cached_only=True)
                self.assertEqual(result['reasons']['cursor'], want)
                self.assertEqual('cursor' in result['eligible'], want == 'quota_available')
                self.assertEqual(fake.calls, [])
        self.policy['quota']['cursor']['max_age_seconds'] = 8000
        for age, want in [(3959, 'quota_available'), (3960, 'quota_expired'), (3961, 'quota_expired')]:
            with self.subTest(max_age=8000, age=age):
                fake = self.fake(cached=self.reading(age=age))
                result = selection.select(0, policy=self.policy, now=NOW, io=fake.io(), cached_only=True)
                self.assertEqual(result['reasons']['cursor'], want)
                self.assertEqual('cursor' in result['eligible'], age == 3959)
                self.assertEqual(fake.calls, [])
        self.policy['quota']['cursor']['max_age_seconds'] = 1800
        fake = self.fake(self.reading(), self.reading(age=31 * 60))
        result = selection.select(0, policy=self.policy, now=NOW, io=fake.io())
        self.assertIn('cursor', result['eligible'])
        self.assertEqual(fake.calls, ['cursor'])

    def test_active_run_refreshes_on_a_timer_and_respects_backoff(self):
        clock = {'now': NOW}
        sleeps = []

        def tick(seconds):
            sleeps.append(seconds)
            clock['now'] = clock['now'] + timedelta(seconds=seconds)

        def still_running():
            return clock['now'] < NOW + timedelta(seconds=3600)

        live = self.fake(self.reading())
        done = quota_service.refresh_during_run(self.policy, still_running, io=live.io(),
                                                clock=lambda: clock['now'], sleep=tick, max_cycles=4)
        self.assertEqual(live.calls, ['cursor', 'cursor'])
        self.assertEqual(sleeps, [1800, 1800])
        self.assertEqual(done['cycles'], 2)

        quota_service.save_state(self.policy, {})
        clock['now'] = NOW
        sleeps.clear()
        failing = self.fake({'evidence': None, 'reason': 'auth_failed'})

        def inside_backoff():
            return clock['now'] <= NOW + timedelta(seconds=299)

        held = quota_service.refresh_during_run(self.policy, inside_backoff, io=failing.io(),
                                                clock=lambda: clock['now'], sleep=tick, max_cycles=4)
        self.assertEqual(failing.calls, ['cursor'])
        self.assertEqual(held['cycles'], 1)
        self.assertGreaterEqual(sleeps[0], 300)

        # A short max age wakes again while next_due_at is still in the future.
        # Those cycles must not force another observer call through the backoff.
        self.policy['quota']['cursor']['max_age_seconds'] = 10
        quota_service.save_state(self.policy, {})
        clock['now'] = NOW
        sleeps.clear()
        backed_off = self.fake({'evidence': None, 'reason': 'auth_failed'})

        def wakes_inside_backoff():
            return clock['now'] < NOW + timedelta(seconds=40)

        skipped = quota_service.refresh_during_run(self.policy, wakes_inside_backoff, io=backed_off.io(),
                                                   clock=lambda: clock['now'], sleep=tick, max_cycles=8)
        self.assertEqual(backed_off.calls, ['cursor'])
        self.assertGreater(skipped['cycles'], 1)
        self.assertEqual(sleeps, [10, 10, 10, 10])

    def with_read_at(self, age_seconds, observed_age=0):
        observation = self.reading(age=observed_age)
        stamp = (NOW - timedelta(seconds=age_seconds)).isoformat().replace('+00:00', 'Z')
        observation['read_at'] = stamp
        for row in observation['evidence']['windows'].values():
            row['read_at'] = stamp
        return observation

    def test_saved_observation_carries_read_at(self):
        fake = self.fake(self.reading())
        quota_service.refresh(self.policy, worker='cursor', now=NOW, io=fake.io())
        saved = fake.cache['cursor']
        stamp = NOW.isoformat().replace('+00:00', 'Z')
        self.assertEqual(saved['read_at'], stamp)
        self.assertEqual(saved['evidence']['windows']['included']['read_at'], stamp)
        from llm_router import meters
        record = meters.from_evidence(saved['evidence'], worker='cursor', now=NOW)[0]
        self.assertEqual(record.read_at, NOW)

    def test_status_and_select_explain_show_read_at_age_and_stale_reason(self):
        stale = self.with_read_at(31 * 60, observed_age=60)
        failing = self.fake({'evidence': None, 'reason': 'parse_failed'}, stale)
        with self.assertLogs('llm_router.quota_service', level='WARNING'):
            table = quota_service.status_table(self.policy, now=NOW, io=failing.io())
        self.assertIn('stale (31m)', table)
        self.assertIn('read_at', table)
        self.assertIn('exceeds max_age_seconds 1800', table)
        self.assertIn('parse_failed', table)
        cached = self.fake(cached=stale)
        result = selection.select(0, policy=self.policy, now=NOW, io=cached.io(), cached_only=True)
        self.assertEqual(result['reasons']['cursor'], 'quota_unknown')
        self.assertNotIn('cursor', result['eligible'])
        text = result['explain']['cursor']
        self.assertIn('read_at', text)
        self.assertIn('age 31m', text)
        self.assertIn('exceeds max_age_seconds 1800', text)
        self.assertEqual(cached.calls, [])

    def test_claude_status_and_explain_name_unsupported_path_without_observing(self):
        fake = self.fake(cached=self.reading())
        with patch('llm_router.observers.observe_isolated', side_effect=AssertionError('live observer')):
            table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
            result = selection.select(0, policy=self.policy, now=NOW, io=fake.io())
        self.assertIn('claude', table)
        self.assertIn('no supported read path', table)
        self.assertIn('no supported read path', result['reasons']['claude'])
        self.assertNotIn('claude', result['eligible'])
        self.assertEqual(fake.calls, [])

    def test_refresh_failure_causes_are_logged_and_retained(self):
        for cause in ['cli_missing_or_no_version', 'parse_failed', 'auth_failed']:
            with self.subTest(cause=cause):
                fake = self.fake({'evidence': None, 'reason': cause})
                with self.assertLogs('llm_router.quota_service', level='WARNING') as logs:
                    report = quota_service.refresh(self.policy, worker='cursor', now=NOW, io=fake.io())
                self.assertEqual(report['workers']['cursor']['reason'], cause)
                self.assertIn(cause, '\n'.join(logs.output))
                self.assertEqual(quota_service.load_state(self.policy)['cursor']['last_failure_reason'], cause)

    def test_selection_and_forced_meter_log_failures(self):
        for read in [lambda io: selection.select(0, policy=self.policy, now=NOW, io=io),
                     lambda io: quota_service.read_meter(self.policy, 'cursor', now=NOW, io=io)]:
            with self.subTest(read=read):
                fake = self.fake({'evidence': None, 'reason': 'auth_failed'})
                with self.assertLogs('llm_router.quota_service', level='WARNING') as logs:
                    result = read(fake.io())
                self.assertNotIn('cursor', result['eligible'])
                self.assertIn('auth_failed', '\n'.join(logs.output))

    def test_status_exception_is_fail_soft_and_names_cause(self):
        for error, cause in [(FileNotFoundError('private detail'), 'cli_missing'),
                             (PermissionError('private detail'), 'auth_failed')]:
            with self.subTest(error=type(error).__name__):
                fake = self.fake(error, self.reading(age=4000))
                with self.assertLogs('llm_router.quota_service', level='WARNING') as logs:
                    table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
                self.assertIn(cause, table)
                self.assertIn(cause, '\n'.join(logs.output))
                self.assertNotIn('private detail', table + '\n'.join(logs.output))

    def test_cursor_version_mismatch_warns_without_blocking(self):
        self.policy['quota']['cursor']['expected_cli_version'] = '2026.11.01-abcdef0'
        raw = ('Usage • Pro Resets Dec 1 Monthly plan and on-demand usage Category Current Usage '
               'Included 20% used Auto 10% used API 30% used').encode()
        observation = cursor.observe(self.policy, now=NOW, capture=lambda seconds: raw,
                                     version=lambda: '2026.11.28-abcdef1')
        fake = self.fake(cached=observation)
        table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
        result = selection.select(0, policy=self.policy, now=NOW, io=fake.io())
        self.assertIn('version changed', table)
        self.assertIn('cursor', result['eligible'])
        self.assertIn('version changed', result['version_warnings']['cursor'])

    def test_refresh_during_run_stops_between_workers_when_running_false(self):
        policy = helpers.load_policy(worker_order=['cursor', 'codex'], quota={
            'cursor': {'enabled': True}, 'codex': {'enabled': True}, 'claude': {'enabled': False}})
        policy['quota_refresh'].update(state_file=str(Path(self.tmp.name) / 'refresh2.json'),
                                       lock_file=str(Path(self.tmp.name) / 'refresh2.lock'))
        policy['alerts'] = {'file': str(Path(self.tmp.name) / 'alerts2.jsonl'),
                            'summary': str(Path(self.tmp.name) / 'summary2.md'), 'macos_notification': False}
        reading = {'evidence': quota_fakes.evidence('cursor', {'included': (20, NOW + timedelta(days=3))},
                                                    observed=NOW, fresh_for=3960),
                   'cli_version': '1', 'version_warning': None}
        fake = quota_fakes.FakeIO({'cursor': reading, 'codex': reading})
        io = fake.io()
        state = {'on': True}

        def still_running():
            return state['on']

        original_cursor = io['cursor']['observe']

        def observe_cursor(policy):
            state['on'] = False
            return original_cursor(policy)

        io['cursor']['observe'] = observe_cursor
        quota_service.refresh_during_run(policy, still_running, io=io, clock=lambda: NOW, max_cycles=1)
        self.assertEqual(fake.calls, ['cursor'])


class RunJobRefreshesMetersTests(unittest.TestCase):
    """run-job calls refresh_during_run while its body runs (frozen clock, in-memory observers)."""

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

    def test_refresh_during_run_observes_while_the_job_body_runs(self):
        reading = {'evidence': quota_fakes.evidence('cursor', {'included': (20, NOW + timedelta(days=3))},
                                                    observed=NOW, fresh_for=3960),
                   'cli_version': '2026.11.28-abcdef1', 'version_warning': None}
        fake = quota_fakes.FakeIO({'cursor': reading})
        cycled = threading.Event()
        inner_io = fake.io()
        observe = inner_io['cursor']['observe']

        def observe_and_signal(policy):
            try:
                return observe(policy)
            finally:
                cycled.set()

        inner_io['cursor']['observe'] = observe_and_signal
        handed, sleeps, reports = [], [], []

        def refresher(policy, running, sleep):
            handed.append(running)

            def recorded_sleep(seconds):
                sleeps.append(seconds)
                sleep(seconds)

            report = quota_service.refresh_during_run(policy, running, io=inner_io, clock=lambda: NOW,
                                                      sleep=recorded_sleep, max_cycles=3)
            reports.append(report)
            return report

        during = []

        def worker_step(*args, **kwargs):
            self.assertTrue(cycled.wait(10), 'the meter refresher never ran during the job')
            during.append((handed[0](), list(fake.calls)))
            return td.run_task(*args, **kwargs)

        result = job_dispatch.run_job(self.repo, self.task, policy=self.policy, select=self.select,
                                      meter=lambda worker: 10, test_cmd='test -f out.txt',
                                      run_task=worker_step, meter_refresh=refresher)
        self.assertTrue(result['ok'], result)
        self.assertEqual(during[0], (True, ['cursor']))
        self.assertFalse(handed[0]())
        self.assertEqual(fake.calls, ['cursor'])
        self.assertEqual(sleeps, [1800])
        self.assertEqual(reports[0]['cycles'], 1)
        self.assertEqual(reports[0]['workers']['cursor']['action'], 'refreshed')
        self.assertEqual(result['meter_refresh'], {'status': 'ok', 'cycles': 1})
        self.assertIsNotNone(fake.cache['cursor'])

    def test_refresher_failure_is_a_warning_not_a_job_failure(self):
        def broken(policy, running, sleep):
            raise ValueError('synthetic refresher failure')

        result = job_dispatch.run_job(self.repo, self.task, policy=self.policy, select=self.select,
                                      meter=lambda worker: 10, test_cmd='test -f out.txt', meter_refresh=broken)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['meter_refresh'], {'status': 'error', 'cycles': None})
        self.assertTrue(any('meter refresh during run failed: ValueError' in w for w in result['warnings']))

    def test_default_refresher_only_on_the_plain_cli_path(self):
        self.assertIs(job_dispatch.default_meter_refresh(), quota_service.refresh_during_run)
        for injected in [{'select': self.select}, {'meter': lambda worker: 10}, {'worker': 'codex'}]:
            with self.subTest(injected=sorted(injected)):
                self.assertIsNone(job_dispatch.default_meter_refresh(**injected))
        with patch('llm_router.quota_service.refresh_during_run',
                   side_effect=AssertionError('live refresher on a fake run')):
            result = job_dispatch.run_job(self.repo, self.task, policy=self.policy, select=self.select,
                                          test_cmd='test -f out.txt')
        self.assertTrue(result['ok'], result)
        self.assertNotIn('meter_refresh', result)

    def test_run_job_without_injections_starts_meter_refresher(self):
        invoked = threading.Event()

        def refresher(policy, running, sleep):
            invoked.set()
            return {'cycles': 0, 'workers': {}}

        observed = []

        def offline_observer(policy, worker, *args, **kwargs):
            observed.append(worker)
            return {'evidence': None, 'reason': 'parse_failed'}

        with patch.object(job_dispatch, 'default_meter_refresh', return_value=refresher), \
                patch('llm_router.observers.observe_isolated', side_effect=offline_observer):
            job_dispatch.run_job(self.repo, self.task, policy=self.policy, test_cmd='test -f out.txt',
                                 run_task=td.run_task)
        self.assertTrue(invoked.wait(5), 'default meter refresher did not run')
        self.assertIn('cursor', observed)  # selection hit the offline stub, never the real CLI

    def test_refresh_thread_joined_before_run_job_returns(self):
        finished = threading.Event()

        def slow_refresh(policy, running, sleep):
            while running():
                sleep(0.01)
            finished.set()
            return {'cycles': 1, 'workers': {}}

        result = job_dispatch.run_job(self.repo, self.task, policy=self.policy, select=self.select,
                                      meter=lambda worker: 10, test_cmd='test -f out.txt',
                                      meter_refresh=slow_refresh)
        self.assertTrue(result['ok'], result)
        self.assertTrue(finished.is_set())
        alive = [t for t in threading.enumerate() if t.name == 'meter-refresh-during-run' and t.is_alive()]
        self.assertEqual(alive, [])


if __name__ == '__main__':
    unittest.main()
