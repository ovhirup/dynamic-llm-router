"""Doc checks for per-collector opt-ins and the burn-down snapshot limit (#128 audit gap 7, Related: #352)."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _read(*parts):
    return (ROOT.joinpath(*parts)).read_text()


class ObserversDocEnablementTests(unittest.TestCase):
    def setUp(self):
        self.observers = _read('docs', 'observers.md')
        self.scheduling = _read('docs', 'scheduling.md')
        self.policy = json.loads(_read('src', 'llm_router', 'default_policy.json'))
        heading = '## Enablement and defaults matrix'
        self.assertIn(heading, self.observers)
        self.matrix = self.observers.split(heading, 1)[1].split('\n## ', 1)[0]

    def test_matrix_lists_every_collector(self):
        for row in ('| `codex` |', '| `grok-build` |', '| `cursor` |', '| `claude` |',
                    '| `workers.<name>.quota` |', '| local / unmetered |', '| `developer` |'):
            self.assertIn(row, self.matrix)

    def test_matrix_matches_default_policy(self):
        quota = self.policy['quota']
        intervals = self.policy['quota_refresh']['interval_seconds']
        for worker in ('codex', 'grok-build', 'cursor', 'claude'):
            row = next(line for line in self.matrix.splitlines() if line.startswith(f'| `{worker}` |'))
            enabled = 'on' if quota[worker]['enabled'] else 'off'
            self.assertIn(f'`enabled: {str(quota[worker]["enabled"]).lower()}` ({enabled})', row, worker)
            self.assertIn(f'`consult: {quota[worker].get("consult", "always")}`', row, worker)
            self.assertIn(f'{quota[worker]["freshness_seconds"]} s', row, worker)
            self.assertIn(f'{intervals.get(worker, 900)} s', row, worker)
        self.assertEqual(self.policy['unmetered_workers'], [])
        self.assertEqual(self.policy['worker_order'], [])
        self.assertIn('`unmetered_workers` is empty by default', self.matrix)
        self.assertIn('never paced', self.matrix)

    def test_configured_command_collector_opt_out_uses_nested_quota(self):
        text = ' '.join(self.matrix.split())
        self.assertIn('For built-in collectors', text)
        self.assertIn('`quota.<worker>.enabled`', text)
        self.assertIn('`workers.<name>.quota.enabled` to false to opt out', text)
        self.assertIn('a top-level `quota.<worker>.enabled` override does not disable', text)
        row = next(line for line in self.matrix.splitlines()
                   if line.startswith('| `workers.<name>.quota` |'))
        self.assertIn('`workers.<name>.quota.enabled`', row)
        self.assertNotIn('To opt a collector in or out, override', text)

    def test_cursor_fallback_only_limits_ordinary_selection(self):
        rows = [line for line in self.observers.splitlines() if line.startswith('| `cursor` |')]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn('ordinary selection', row)
        text = ' '.join(self.matrix.split())
        self.assertIn('`consult_all`', text)
        self.assertIn('`consult_cursor`', text)
        self.assertIn('Scheduled refresh still reads enabled Cursor when due', text)
        self.assertIn('even when an earlier worker is available', text)
        self.assertNotIn('it is read live only when earlier workers are unavailable', self.observers)
        self.assertNotIn('Consulted only when earlier workers are unavailable', self.observers)

    def test_both_docs_say_refresh_is_not_history(self):
        for text in (self.observers, self.scheduling):
            self.assertIn('Quota refresh is not burn-down history', text)
            self.assertIn('`burn_down.record_snapshot`', text)
            self.assertIn('scripts/collect_publish.py', text)

    def test_collect_publish_records_usage_history(self):
        script = (ROOT / 'scripts' / 'collect_publish.py').read_text()
        self.assertIn('def record_usage_readings', script)
        self.assertIn('burn_down.record_snapshot', script)
        self.assertIn('dashboard-collection', script)
        dashboard = _read('docs', 'dashboard.md')
        self.assertIn('burn_down.record_snapshot', dashboard)
        self.assertIn('dashboard-collection', dashboard)


if __name__ == '__main__':
    unittest.main()
