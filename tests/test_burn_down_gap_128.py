"""Explicit allowance units for the smallest acceptance-1 gap (Related: #128)."""
from pathlib import Path
import stat
import tempfile
import unittest

import helpers
import test_burn_down
from llm_router import burn_down, roles


class BurnDownAllowanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.policy = helpers.load_policy(
            worker_order=['claude', 'codex'],
            quota={
                'claude': {'enabled': True},
                'codex': {'enabled': True},
                'usage_snapshots_file': str(self.base / 'snapshots.jsonl'),
            },
            run_job={'role_usage_file': str(self.base / 'role_usage.jsonl')},
        )
        self.io = {
            'claude': test_burn_down.fake_io('claude', 30.0),
            'codex': {
                'load': lambda: None,
                'observe': lambda policy: self.fail('cached report must not refresh meters'),
                'save': lambda observation: self.fail('cached report must not save meters'),
            },
        }

    def report(self):
        return burn_down.usage_report(
            self.policy, now=test_burn_down.NOW, io=self.io, snapshots=[],
        )

    def test_known_percentage_has_explicit_used_limit_and_unit_in_json_and_table(self):
        report = self.report()
        row = next(row for row in report['workers'] if row['worker'] == 'claude')
        self.assertEqual(
            {name: row.get(name) for name in ('used', 'limit', 'unit')},
            {'used': 30.0, 'limit': 100.0, 'unit': 'percent'},
        )
        self.assertEqual(row['used_percent'], 30.0)
        self.assertEqual(row['remaining_percent'], 70.0)
        table = burn_down.render_usage_table(report)
        self.assertIn('LIMIT', table)
        self.assertIn('UNIT', table)
        cells = next(line.split() for line in table.splitlines() if line.startswith('claude '))
        self.assertEqual(cells[:6], ['claude', '30', '100', 'percent', '30%', '70%'])
        self.assertFalse(roles.role_usage_path(self.policy).exists())

    def test_missing_collector_keeps_allowance_fields_explicitly_unknown(self):
        report = self.report()
        row = next(row for row in report['workers'] if row['worker'] == 'codex')
        for name in ('used', 'limit', 'unit', 'used_percent', 'remaining_percent'):
            self.assertIn(name, row)
            self.assertIsNone(row[name])
        self.assertFalse(row['eligible'])
        table = burn_down.render_usage_table(report)
        cells = next(line.split() for line in table.splitlines() if line.startswith('codex '))
        self.assertEqual(cells[:6], ['codex'] + ['unknown'] * 5)

    def test_role_log_is_unchanged_and_not_treated_as_billing_window_allowance(self):
        roles.log_role_usage(
            self.policy, 'coder', 'claude', tokens=1700, now=test_burn_down.NOW,
        )
        path = roles.role_usage_path(self.policy)
        before = path.read_bytes()
        modified = path.stat().st_mtime_ns
        report = self.report()
        row = next(row for row in report['workers'] if row['worker'] == 'claude')
        self.assertEqual(row.get('used'), 30.0)
        self.assertEqual(row.get('unit'), 'percent')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mtime_ns, modified)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


if __name__ == '__main__':
    unittest.main()
