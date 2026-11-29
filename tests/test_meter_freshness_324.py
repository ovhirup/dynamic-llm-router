"""Freshness regressions use a frozen clock and in-memory observers only."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import helpers
import test_quota_service as quota_fakes
from llm_router import alerts, quota_service, selection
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


if __name__ == '__main__':
    unittest.main()
