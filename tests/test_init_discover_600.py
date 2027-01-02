"""Init auto-detects worker CLIs and sign-in for #600 (fakes only)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from llm_router import cli, config, worker_discovery


class FakeProc:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def fake_which(installed):
    return lambda name, **kwargs: f'/fake/{name}' if name in installed else None


class WorkerDiscoveryTests(unittest.TestCase):
    def test_missing_unauthenticated_and_ready(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[0].endswith('codex') and argv[1:3] == ['login', 'status']:
                return FakeProc(0, stdout='logged in\n')
            if argv[0].endswith('claude') and argv[1:3] == ['auth', 'status']:
                return FakeProc(1, stderr='not logged in\n')
            return FakeProc(1)

        discovery = worker_discovery.discover(
            which=fake_which(('codex', 'claude')), runner=runner)
        self.assertEqual(discovery['workers']['codex']['status'], 'ready')
        self.assertEqual(discovery['workers']['claude']['status'], 'unauthenticated')
        self.assertEqual(discovery['workers']['cursor']['status'], 'missing')
        self.assertIn('Next command:', discovery['table'])
        self.assertTrue(calls)

    def test_auto_list_prefers_non_claude_cloud_workers(self):
        discovery = {
            'workers': {
                'codex': {'status': 'ready'},
                'claude': {'status': 'ready'},
            },
            'ready': ['codex', 'claude'],
        }
        self.assertEqual(worker_discovery.auto_worker_list(discovery), ['codex'])
        only_claude = {
            'workers': {'claude': {'status': 'ready'}},
            'ready': ['claude'],
        }
        self.assertEqual(worker_discovery.auto_worker_list(only_claude), ['claude'])


class InitAutoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / 'cfg'
        self.env = patch.dict(os.environ, {'LLM_ROUTER_CONFIG_DIR': str(self.target)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def fake_runner(self):
        def runner(argv, **kwargs):
            if argv[0].endswith('codex') and argv[1:3] == ['login', 'status']:
                return FakeProc(0, stdout='ok\n')
            return FakeProc(1, stderr='signed out\n')
        return runner

    def test_auto_writes_minimal_config_for_ready_worker(self):
        report = cli.init_config(
            auto=True, which=fake_which(('codex',)), runner=self.fake_runner())
        self.assertEqual(report['config']['worker_order'], ['codex'])
        self.assertEqual(report['next_command'],
                         'llm-router run-task --cwd . --task-file TASK.md --size draft')
        self.assertTrue((self.target / 'config.json').is_file())

    def test_existing_config_is_preserved_without_force(self):
        cli.init_config(auto=True, which=fake_which(('codex',)), runner=self.fake_runner())
        old = (self.target / 'config.json').read_text()
        report = cli.init_config(auto=True, which=fake_which(('cursor-agent',)), runner=self.fake_runner(),
                                  probe_auth=False)
        self.assertTrue(report.get('preserved'))
        self.assertEqual((self.target / 'config.json').read_text(), old)

    def test_auto_without_ready_worker_refuses(self):
        with self.assertRaisesRegex(config.ConfigError, 'no ready workers'):
            cli.init_config(auto=True, which=fake_which(()), probe_auth=False)

    def test_noninteractive_still_requires_workers_without_auto(self):
        with self.assertRaisesRegex(config.ConfigError, '--workers is required'):
            cli.init_config(non_interactive=True, which=fake_which(('codex',)), probe_auth=False)


class InitCliTableTests(unittest.TestCase):
    def test_init_json_includes_discovery_and_agent_prompt(self):
        def runner(argv, **kwargs):
            if argv[0].endswith('codex') and argv[1:3] == ['login', 'status']:
                return FakeProc(0, stdout='ok\n')
            return FakeProc(1)

        report = cli.init_config(
            auto=True, dry_run=True, which=fake_which(('codex',)), runner=runner)
        self.assertEqual(report['discovery']['codex']['status'], 'ready')
        self.assertIn('llm-router init --auto', report['agent_prompt'])
        self.assertIn('Codex', report['table'])


if __name__ == '__main__':
    unittest.main()