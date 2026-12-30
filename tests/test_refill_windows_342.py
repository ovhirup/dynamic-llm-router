"""Refill priority must not bypass freshness, capability or early handoff (Related: #342)."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

import helpers
import test_job_dispatch
import test_proactive_handoff_9
from llm_router import handoff, scheduler, selection

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def evidence(worker, window='primary', used=84, hours=4.5):
    reading = {
        'percent_used': used,
        'observed_at': (NOW - timedelta(minutes=1)).isoformat(),
        'expires_at': (NOW + timedelta(minutes=10)).isoformat(),
    }
    if hours is not None:
        reading['reset_at'] = (NOW + timedelta(hours=hours)).isoformat()
    return {'source_worker': worker, 'required_windows': [window],
            'windows': {window: reading}}


def policy():
    result = helpers.load_policy(worker_order=['codex', 'claude'])
    result['claude_account_check'] = {'enabled': False}
    for worker in result['worker_order']:
        result['quota'][worker].update(enabled=True, usage_threshold_percent=85)
    result['allocation'] = {
        'reset_rule': {'name': 'recommend_before_expiry', 'within_hours': 6},
    }
    result['scheduler'] = {'capabilities': {'codex': {'code': 1}, 'claude': {'code': 1}}}
    return result


class RefillWindowTests(unittest.TestCase):
    def select(self, configured, readings, **kwargs):
        def forbidden(*args):
            self.fail('selection must use only supplied cached evidence')
        io = {worker: {'load': lambda worker=worker: {'evidence': readings.get(worker)},
                       'observe': forbidden, 'save': forbidden}
              for worker in configured['worker_order']}
        return selection.select(10000, policy=configured, cached_only=True, now=NOW,
                                io=io, cooldowns={}, **kwargs)

    def readings(self, window='primary'):
        return {'codex': evidence('codex', used=0, hours=None),
                'claude': evidence('claude', window=window)}

    def test_selection_prefers_each_expiring_allowance_over_headroom_and_role_fit(self):
        # Removing refill priority lets the higher headroom / role score win.
        for window in ('primary', 'session', 'weekly', 'monthly', 'included'):
            for role in (None, 'coder'):
                with self.subTest(window=window, role=role):
                    configured, readings = policy(), self.readings(window)
                    before = deepcopy((configured, readings))
                    result = self.select(configured, readings, role=role)
                    self.assertEqual(result['worker'], 'claude')
                    self.assertEqual(result['eligible'], ['claude', 'codex'])
                    self.assertEqual(result['allocation']['order'], result['eligible'])
                    self.assertEqual(result['allocation']['worker'], 'claude')
                    self.assertEqual((configured, readings), before)

    def test_scheduler_prefers_each_expiring_allowance_over_ordinary_score(self):
        for window in ('primary', 'weekly', 'monthly'):
            with self.subTest(window=window):
                result = scheduler.assign(policy(), 'code', self.readings(window), NOW)
                self.assertGreater(result['scores']['codex']['score'],
                                   result['scores']['claude']['score'])
                self.assertEqual(result['worker'], 'claude')

    def test_disabled_rule_and_non_expiring_windows_keep_existing_order(self):
        for rule, hours in ((None, 4.5), (0, 4.5), (6, None), (6, 7)):
            with self.subTest(rule=rule, hours=hours):
                configured, readings = policy(), self.readings()
                configured['allocation']['reset_rule'] = (
                    None if rule is None else
                    {'name': 'recommend_before_expiry', 'within_hours': rule})
                readings['claude'] = evidence('claude', hours=hours)
                self.assertEqual(self.select(configured, readings)['worker'], 'codex')
                self.assertEqual(scheduler.assign(configured, 'code', readings, NOW)['worker'], 'codex')

    def test_expiring_window_does_not_bypass_unknown_stale_threshold_or_reset_gates(self):
        for invalid in ('missing', 'stale', 'old', 'future', 'threshold', 'dry', 'reset'):
            with self.subTest(invalid=invalid):
                readings = self.readings()
                row = readings['claude']['windows']['primary']
                if invalid == 'missing':
                    readings['claude']['required_windows'].append('weekly')
                elif invalid == 'stale':
                    row['expires_at'] = (NOW - timedelta(seconds=1)).isoformat()
                elif invalid == 'old':
                    row['observed_at'] = (NOW - timedelta(hours=1)).isoformat()
                elif invalid == 'future':
                    row['observed_at'] = (NOW + timedelta(seconds=1)).isoformat()
                elif invalid == 'threshold':
                    row['percent_used'] = 85
                elif invalid == 'dry':
                    row['percent_used'] = 100
                else:
                    row['reset_at'] = NOW.isoformat()
                selected = self.select(policy(), readings)
                self.assertEqual(selected['worker'], 'codex')
                self.assertNotIn('claude', selected['eligible'])
                assigned = scheduler.assign(policy(), 'code', readings, NOW)
                self.assertEqual(assigned['worker'], 'codex')
                self.assertEqual(assigned['scores']['claude']['headroom'], 0)
                if invalid in ('missing', 'stale', 'old', 'future'):
                    self.assertIsNone(selected['meters']['claude'])

    def test_scheduler_cannot_promote_worker_incapable_of_unit(self):
        configured = policy()
        configured['scheduler']['capabilities']['claude'] = {'docs': 1}
        self.assertEqual(scheduler.assign(configured, 'code', self.readings(), NOW)['worker'], 'codex')

    def test_selection_cannot_promote_role_excluded_worker_or_spend_reserve(self):
        for excluded in ('role', 'reserve', 'never', 'unmetered'):
            with self.subTest(excluded=excluded):
                configured = policy()
                if excluded == 'role':
                    configured['role_order'] = {'coder': ['codex']}
                elif excluded == 'reserve':
                    configured['allocation']['providers'] = {'claude': {'reserve_percent': 20}}
                elif excluded == 'never':
                    configured['never'] = ['claude']
                else:
                    configured['unmetered_workers'] = ['claude']
                self.assertEqual(self.select(configured, self.readings(), role='coder')['worker'], 'codex')

    def test_unknown_window_kind_or_missing_reset_does_not_get_refill_priority(self):
        for window, hours in (('other', 4.5), ('monthly', None)):
            with self.subTest(window=window, hours=hours):
                readings = self.readings(window)
                readings['claude'] = evidence('claude', window=window, hours=hours)
                self.assertEqual(self.select(policy(), readings, role='coder')['worker'], 'codex')
                self.assertEqual(scheduler.assign(policy(), 'code', readings, NOW)['worker'], 'codex')


class EarlySwitchTests(unittest.TestCase):
    # Reuse the disposable-repository harness without importing another TestCase.
    setUp = test_job_dispatch.JobTests.setUp
    tearDown = test_job_dispatch.JobTests.tearDown
    select = test_job_dispatch.JobTests.select
    worker = test_job_dispatch.job_worker
    job = test_job_dispatch.JobTests.job
    simulate = test_proactive_handoff_9.ProactiveHandoffTests.simulate

    def test_mid_run_configured_threshold_switches_before_dry(self):
        result = self.simulate(crossing=92, configured=92)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.started, ['codex', 'grok-build'])
        self.assertLess(self.percent, 100)
        [saved] = result['handoffs']
        note = handoff.parse(Path(saved['path']).read_text())
        self.assertEqual(note['switch_reason'], 'meter_threshold 92%')
        self.assertEqual(note['sections']['Meter'], '92%')
        self.assertFalse((Path(result['worktree']) / 'overran.txt').exists())
        self.assertEqual((Path(result['worktree']) / 'out.txt').read_text(),
                         'completed first part\ncompleted remainder\n')
