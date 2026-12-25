"""The README's minimal config loads and behaves as documented on a machine with no worker CLI (#356).

Offline: PATH points at an empty temporary directory, so every real observer finds its CLI missing.
"""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import alerts, cli, config, quota_service, selection

ROOT = Path(__file__).resolve().parents[1]


def readme():
    return (ROOT / 'README.md').read_text()


def minimal_config():
    match = re.search(r'Minimal `config\.json`:\s*```json\n(.*?)\n```', readme(), re.S)
    if match is None:
        raise AssertionError('README minimal config block not found')
    return json.loads(match.group(1))


class ReadmeMinimalConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        for name in ('config', 'state', 'empty-bin'):
            (base / name).mkdir()
        path = base / 'config' / 'config.json'
        path.write_text(json.dumps(minimal_config()))
        environment = patch.dict(os.environ, {'PATH': str(base / 'empty-bin'),
                                              'LLM_ROUTER_CONFIG_DIR': str(base / 'config'),
                                              'LLM_ROUTER_STATE_DIR': str(base / 'state')})
        environment.start()
        self.addCleanup(environment.stop)
        self.policy = config.load_policy(path)

    def test_documented_meters_and_unmetered_claude(self):
        self.assertEqual(config.defaults()['worker_order'], [])  # no default order
        self.assertEqual(config.metered_workers(self.policy), ['codex', 'grok-build', 'cursor'])
        self.assertEqual(self.policy['unmetered_workers'], ['claude'])
        self.assertFalse(config.quota_cfg(self.policy, 'claude').get('enabled', True))

    def test_without_cli_installs_status_select_and_alerts_match_readme(self):
        with self.assertLogs('llm_router.quota_service', level='WARNING'):
            table = quota_service.status_table(self.policy)
        rows = {line.split()[0]: line for line in table.splitlines()[1:] if line.strip()}
        for worker, command in (('codex', 'codex'), ('grok-build', 'grok'), ('cursor', 'cursor-agent')):
            with self.subTest(worker=worker):
                self.assertIn(f"not installed (command '{command}' not found)", rows[worker])
                self.assertIn('no (not installed)', rows[worker])
                self.assertNotRegex(rows[worker], r'Error|capture_failed|cli_missing|app_server_unavailable')
        self.assertIn('yes (unmetered)', rows['claude'])
        self.assertEqual([a for a in alerts.open_alerts(self.policy) if a['kind'] == 'stale'], [])
        result = selection.select(0, policy=self.policy)
        self.assertEqual(result['worker'], 'claude')
        self.assertEqual(result['reasons']['claude'], 'unmetered')

    def test_doctor_reports_each_missing_binary_once(self):
        problems = cli.doctor(self.policy)['problems']
        for command in ('codex', 'grok', 'cursor-agent', 'claude'):
            with self.subTest(command=command):
                self.assertEqual(len([p for p in problems if f"'{command}' not found" in p]), 1, problems)

    def test_docs_agree_on_claude_meter_and_order(self):
        text = readme()
        setup = (ROOT / 'docs' / 'setup.md').read_text()
        workers = (ROOT / 'docs' / 'workers.md').read_text()
        for name, doc in (('README.md', text), ('docs/setup.md', setup), ('docs/workers.md', workers)):
            with self.subTest(doc=name):
                self.assertIn('Claude has no supported meter today', doc)
                self.assertIn('no default order' if name != 'docs/setup.md' else 'no built-in default order', doc)
                self.assertNotIn('Default fallback order', doc)
        self.assertIn('**`unmetered_workers`**', text)
        self.assertIn('Use it for a worker\nthat has no reliable meter', text)


if __name__ == '__main__':
    unittest.main()
