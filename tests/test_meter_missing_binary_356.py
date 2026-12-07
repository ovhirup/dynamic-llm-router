"""A meter whose CLI is not installed reads as a plain reason and raises no persistent stale alert (#356).

Offline: binaries point at paths inside a temporary directory that do not exist.
"""
from datetime import datetime, timezone
from pathlib import Path
import os
import re
import tempfile
import unittest
from unittest.mock import patch

import helpers
import test_quota_service as quota_fakes
from llm_router import alerts, cli, observers, quota_service, selection
from llm_router.observers import claude, codex, common, cursor, grok_build

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
EXCEPTION_NAME = re.compile(r'[A-Z][a-z]+(Error|Exception)\b|capture_failed|cli_missing|app_server_unavailable')


def plain(command):
    return f"not installed (command '{command}' not found)"


class MissingBinaryReasonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        missing = base / 'not-here'
        self.policy = helpers.load_policy(
            worker_order=['cursor', 'claude'],
            quota={'cursor': {'enabled': True}, 'claude': {'enabled': False}},
            binaries={name: str(missing / command) for name, command in
                      (('claude', 'claude'), ('codex', 'codex'), ('grok', 'grok'), ('cursor', 'cursor-agent'))})
        self.policy['quota_refresh'].update(state_file=str(base / 'refresh.json'),
                                            lock_file=str(base / 'refresh.lock'))
        self.policy['alerts'] = {'file': str(base / 'alerts.jsonl'), 'summary': str(base / 'ALERTS.md'),
                                 'macos_notification': False}

    def assert_plain(self, text, command):
        self.assertIn(plain(command), text)
        self.assertIsNone(EXCEPTION_NAME.search(text), text)

    def test_each_observer_names_the_missing_command_plainly(self):
        for observe, command in ((claude.observe, 'claude'), (codex.observe, 'codex'),
                                 (grok_build.observe, 'grok'), (cursor.observe, 'cursor-agent')):
            with self.subTest(command=command):
                result = observe(self.policy, now=NOW)
                self.assertEqual(result['status'], 'unknown')
                self.assertIsNone(result['evidence'])
                self.assertEqual(result['reason'], plain(command))

    def test_capture_file_not_found_is_plain_not_an_exception_name(self):
        def gone(_seconds):
            raise FileNotFoundError('detail')
        result = cursor.observe(self.policy, now=NOW, capture=gone, version=lambda: '2026.12.01-abcdef0')
        self.assertEqual(result['reason'], plain('cursor-agent'))
        result = claude.observe(self.policy, now=NOW, capture=gone)
        self.assertEqual(result['reason'], plain('claude'))

    def test_isolated_observer_keeps_the_plain_reason(self):
        result = observers.observe_isolated(self.policy, 'cursor')
        self.assertEqual(result['reason'], plain('cursor-agent'))

    def fake(self):
        return quota_fakes.FakeIO({'cursor': common.not_installed('cursor-agent')})

    def test_status_select_and_alerts_summary_read_plainly(self):
        fake = self.fake()
        with self.assertLogs('llm_router.quota_service', level='WARNING'):
            table = quota_service.status_table(self.policy, now=NOW, io=fake.io())
        row = next(line for line in table.splitlines() if line.startswith('cursor'))
        self.assert_plain(row, 'cursor-agent')
        self.assertIn('no (not installed)', row)
        self.assert_plain(Path(self.policy['alerts']['summary']).read_text().split('## Open alerts')[0],
                          'cursor-agent')
        with self.assertLogs('llm_router.quota_service', level='WARNING'):
            result = selection.select(0, policy=self.policy, now=NOW, io=self.fake().io())
        self.assertNotIn('cursor', result['eligible'])
        self.assert_plain(result['explain']['cursor'], 'cursor-agent')

    def test_missing_cli_raises_no_stale_alert_and_clears_an_old_one(self):
        alerts.raise_alert(self.policy, 'cursor:stale:never', 'stale',
                           'cursor meter unknown or stale (last good reading never)', worker='cursor',
                           level='warn', now=NOW)
        self.assertEqual(len(alerts.open_alerts(self.policy)), 1)
        for _ in range(2):
            with self.assertLogs('llm_router.quota_service', level='WARNING'):
                quota_service.status_table(self.policy, now=NOW, io=self.fake().io())
        self.assertEqual([a for a in alerts.open_alerts(self.policy) if a['kind'] == 'stale'], [])

    def test_installed_but_failing_meter_still_alerts_stale(self):
        fake = quota_fakes.FakeIO({'cursor': {'evidence': None, 'reason': 'parse_failed'}})
        with self.assertLogs('llm_router.quota_service', level='WARNING'):
            quota_service.status_table(self.policy, now=NOW, io=fake.io())
        stale = [a for a in alerts.open_alerts(self.policy) if a['kind'] == 'stale']
        self.assertEqual([a['worker'] for a in stale], ['cursor'])

    def test_doctor_reports_the_missing_binary_once(self):
        with tempfile.TemporaryDirectory() as state, \
                patch.dict(os.environ, {'LLM_ROUTER_STATE_DIR': state, 'LLM_ROUTER_CONFIG_DIR': state}):
            report = cli.doctor(self.policy)
        mentions = [p for p in report['problems'] if 'cursor-agent' in p]
        self.assertEqual(len(mentions), 1, report['problems'])
        self.assertIn('not found', mentions[0])


if __name__ == '__main__':
    unittest.main()
