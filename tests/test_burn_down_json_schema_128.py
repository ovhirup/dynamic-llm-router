"""Pin the existing `llm-router usage` / `burn-down` --json schema (#128).

Characterization only. Readings come from in-process fakes and a frozen clock,
so the test never calls a live meter.
"""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import helpers
from llm_router import burn_down, cli

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)

TOP_LEVEL_FIELDS = (
    'updated_at',
    'next_worker',
    'next_worker_reason',
    'eligible_workers',
    'workers',
)
WORKER_FIELDS = (
    'worker',
    'used',
    'limit',
    'unit',
    'used_percent',
    'remaining_percent',
    'freshness',
    'resets',
    'eligible',
    'burn_rate_percent_per_hour',
    'projected_days_until_empty',
)


def _frozen_clock():
    """datetime subclass so burn_down.datetime.now can be replaced on Python 3.12."""

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            base = NOW if tz is not None else NOW.replace(tzinfo=None)
            return cls.fromtimestamp(base.timestamp(), tz=base.tzinfo)

    return FrozenClock


def _evidence(worker, used, observed, expires, reset):
    return {
        'source_worker': worker,
        'required_windows': ['weekly'],
        'windows': {
            'weekly': {
                'percent_used': used,
                'observed_at': observed.isoformat(),
                'expires_at': expires.isoformat(),
                'reset_at': reset.isoformat(),
            },
        },
    }


class BurnDownJsonSchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.policy = helpers.load_policy(
            timezone='UTC',
            worker_order=['claude', 'codex', 'cursor'],
            quota={
                'claude': {'enabled': True},
                'codex': {'enabled': True},
                'cursor': {'enabled': True},
                'usage_snapshots_file': str(base / 'snapshots.jsonl'),
            },
        )
        burn_down.record_snapshot(
            self.policy,
            [{
                'worker': 'claude',
                'percent_used': 10.0,
                'collected_at': (NOW - timedelta(hours=5)).isoformat(),
            }],
            now=NOW - timedelta(hours=5),
        )
        self.calls = []
        self.io_map = {
            'claude': self._slot({'evidence': _evidence(
                'claude', 20.0, NOW - timedelta(minutes=2),
                NOW + timedelta(hours=1), NOW + timedelta(days=5))}),
            'codex': self._slot(None),
            'cursor': self._slot({'evidence': _evidence(
                'cursor', 40.0, NOW - timedelta(hours=2),
                NOW - timedelta(hours=1), NOW + timedelta(days=3))}),
        }

    def _slot(self, payload):
        def observe(policy):
            self.calls.append('observe')
            raise AssertionError('live meter')

        def save(observation):
            self.calls.append('save')

        return {'load': lambda: payload, 'observe': observe, 'save': save}

    def _json(self, command):
        # CLI calls usage_report(policy) with no clock and no meter injection.
        out = io.StringIO()
        with patch('llm_router.quota_service.default_io', return_value=self.io_map), \
                patch('llm_router.burn_down.datetime', _frozen_clock()), \
                contextlib.redirect_stdout(out):
            code = cli.main([command, '--json'], policy=self.policy)
        self.assertEqual(code, 0, f'{command} --json exits 0')
        self.assertEqual(self.calls, [], 'no live meter')
        return json.loads(out.getvalue())

    def _by_worker(self, report):
        self.assertEqual(list(report), list(TOP_LEVEL_FIELDS), 'top-level fields')
        rows = report['workers']
        self.assertEqual(
            [row['worker'] for row in rows],
            ['claude', 'codex', 'cursor'],
            'configured workers',
        )
        for row in rows:
            self.assertEqual(list(row), list(WORKER_FIELDS), 'per-worker fields')
        return {row['worker']: row for row in rows}

    def test_json_pins_top_level_and_per_worker_fields(self):
        burn_down_report = self._json('burn-down')
        usage_report = self._json('usage')
        self.assertEqual(usage_report, burn_down_report, 'usage and burn-down --json match')
        self.assertEqual(burn_down_report['updated_at'], '2026-11-01T12:00:00+00:00', 'frozen clock')
        self.assertEqual(burn_down_report['next_worker'], 'claude', 'next worker')
        self.assertEqual(
            burn_down_report['next_worker_reason'], 'preferred_eligible_worker', 'next worker reason')
        self.assertEqual(burn_down_report['eligible_workers'], ['claude'], 'eligible workers')

        by_worker = self._by_worker(burn_down_report)
        claude = by_worker['claude']
        self.assertEqual(claude['used'], 20.0, 'allowance used')
        self.assertEqual(claude['limit'], 100.0, 'allowance limit')
        self.assertEqual(claude['unit'], 'percent', 'allowance unit')
        self.assertEqual(claude['used_percent'], 20.0, 'used')
        self.assertEqual(claude['remaining_percent'], 80.0, 'remaining')
        self.assertEqual(claude['used_percent'] + claude['remaining_percent'], 100.0, 'percent window')
        self.assertEqual(claude['resets'], '06 Nov 12:00 UTC', 'reset')
        self.assertEqual(claude['burn_rate_percent_per_hour'], 2.0, 'burn rate')
        self.assertEqual(claude['projected_days_until_empty'], 1.67, 'days until empty')
        self.assertEqual(claude['freshness'], 'fresh (2m)', 'freshness')
        self.assertTrue(claude['eligible'], 'eligible')

    def test_missing_collector_shown_as_unknown_and_stale_fails_soft(self):
        report = self._json('burn-down')
        by_worker = self._by_worker(report)
        missing = by_worker['codex']
        self.assertIsNone(missing['used'], 'missing allowance used')
        self.assertIsNone(missing['limit'], 'missing allowance limit')
        self.assertIsNone(missing['unit'], 'missing allowance unit')
        self.assertIsNone(missing['used_percent'], 'missing used')
        self.assertIsNone(missing['remaining_percent'], 'missing remaining')
        self.assertIsNone(missing['burn_rate_percent_per_hour'], 'missing burn rate')
        self.assertIsNone(missing['projected_days_until_empty'], 'missing projection')
        self.assertEqual(missing['resets'], '-', 'missing reset')
        self.assertEqual(missing['freshness'], 'stale (-)', 'missing freshness')
        self.assertFalse(missing['eligible'], 'missing worker not eligible')

        table = burn_down.render_usage_table(report)
        codex_line = next(line for line in table.splitlines() if line.startswith('codex'))
        self.assertIn('unknown', codex_line, 'missing collector shown as unknown')

        stale = by_worker['cursor']
        self.assertEqual(stale['freshness'], 'stale (120m)', 'stale freshness')
        self.assertEqual(stale['used'], 40.0, 'stale allowance used')
        self.assertEqual(stale['limit'], 100.0, 'stale allowance limit')
        self.assertEqual(stale['unit'], 'percent', 'stale allowance unit')
        self.assertEqual(stale['used_percent'], 40.0, 'stale used')
        self.assertEqual(stale['remaining_percent'], 60.0, 'stale remaining')
        self.assertEqual(stale['resets'], '04 Nov 12:00 UTC', 'stale reset')
        self.assertIsNone(stale['burn_rate_percent_per_hour'], 'stale burn rate')
        self.assertFalse(stale['eligible'], 'stale worker not eligible')
        self.assertEqual(report['next_worker'], 'claude', 'routing continues')


if __name__ == '__main__':
    unittest.main()
