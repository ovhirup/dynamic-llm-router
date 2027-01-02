"""Offline Linux local-model onboarding and doctor regressions (Related: #360)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
from llm_router import cli, job_dispatch, selection


class LocalLinuxTests(unittest.TestCase):
    def policy(self, workers=None):
        workers = workers or {'aider-ollama': {
            'command': ['aider', '--model', 'ollama_chat/qwen2.5-coder:1.5b']}}
        return helpers.load_policy(worker_order=list(workers), workers=workers,
                                   unmetered_workers=list(workers))

    def doctor(self, policy, opener, which=lambda name: '/fixture/' + name):
        with mock.patch.object(selection, '_default_opener', side_effect=opener) as http, \
                mock.patch.object(cli.shutil, 'which', side_effect=which), \
                mock.patch.object(cli, 'paths_report', return_value={'binaries': {}}), \
                mock.patch('llm_router.quota_service.status_rows', return_value=[]), \
                mock.patch('llm_router.doctor_hints.review_warnings', return_value=[]):
            return cli.doctor(policy), http

    def test_doctor_missing_local_binaries_have_install_hints(self):
        policy = self.policy({
            'aider-ollama': {'command': ['aider', '--model', 'ollama_chat/qwen2.5-coder:1.5b']},
            'nativ': {'command': ['aider'], 'base_url': 'http://127.0.0.1:8080', 'model': 'small'},
            'local': {'command': ['custom-local']}})
        report, _ = self.doctor(policy, lambda *args: (200, b'{"models": [], "data": []}'),
                                which=lambda name: None)
        for worker in policy['worker_order']:
            with self.subTest(worker=worker):
                problem = next(p for p in report['problems'] if p.startswith(worker + ': binary'))
                self.assertIn('Install', problem)
        self.assertIn('uv tool install aider-chat', ' '.join(report['problems']))

    def test_doctor_ollama_endpoint_down_reuses_selection_reason(self):
        policy = self.policy()
        def down(url, timeout):
            raise OSError('synthetic offline server')
        report, http = self.doctor(policy, down)
        self.assertTrue(any('aider-ollama: server_not_running' in p for p in report['problems']))
        self.assertIn('ollama serve', ' '.join(report['problems']))
        http.assert_called_once_with('http://127.0.0.1:11434/api/tags', selection.HEALTH_TIMEOUT_SECONDS)
        self.assertEqual(selection.check_local_worker(policy, 'aider-ollama', down),
                         (False, 'server_not_running'))

    def test_doctor_ollama_missing_and_present_model(self):
        for model, missing in [('other:latest', True), ('qwen2.5-coder:1.5b', False)]:
            with self.subTest(model=model):
                payload = json.dumps({'models': [{'name': model}]}).encode()
                report, http = self.doctor(self.policy(), lambda *args: (200, payload))
                self.assertEqual(any('model_not_present' in p for p in report['problems']), missing)
                self.assertFalse(any('server_not_running' in p for p in report['problems']))
                http.assert_called_once()
                if missing:
                    self.assertIn('ollama pull qwen2.5-coder:1.5b', ' '.join(report['problems']))

    def test_doctor_honors_configured_endpoint_and_model(self):
        policy = self.policy({'aider-ollama': {
            'command': ['aider', '--model', 'ollama_chat/qwen2.5-coder:14b'],
            'base_url': 'http://127.0.0.1:12345', 'model': 'qwen2.5-coder:1.5b'}})
        report, http = self.doctor(policy, lambda *args: (200, b'{"models": [{"name": "qwen2.5-coder:1.5b"}]}'))
        http.assert_called_once_with('http://127.0.0.1:12345/api/tags', selection.HEALTH_TIMEOUT_SECONDS)
        self.assertFalse(any('model_not_present' in p for p in report['problems']))

    def test_doctor_bad_http_or_json_is_server_not_running(self):
        for response in [(503, b'{}'), (200, b'not json'), (200, b'[]')]:
            with self.subTest(response=response):
                report, _ = self.doctor(self.policy(), lambda *args: response)
                self.assertTrue(any('server_not_running' in p for p in report['problems']))

    def test_doctor_nativ_uses_existing_probe(self):
        policy = self.policy({'nativ': {'command': ['aider'],
                                      'base_url': 'http://127.0.0.1:8080', 'model': 'small'}})
        report, http = self.doctor(policy, lambda *args: (200, b'{"data": []}'))
        http.assert_called_once_with('http://127.0.0.1:8080/v1/models', selection.HEALTH_TIMEOUT_SECONDS)
        self.assertTrue(any('nativ: model_not_present' in p for p in report['problems']))

    def test_doctor_does_not_probe_nonlocal_workers(self):
        report, http = self.doctor(self.policy({'sample': {'command': ['fake-worker']}}),
                                   lambda *args: self.fail('unexpected HTTP'))
        http.assert_not_called()

    def test_doctor_does_not_probe_model_less_local_fixture(self):
        policy = self.policy({'aider-ollama': {'command': [sys.executable]}})
        report, http = self.doctor(policy, lambda *args: self.fail('unexpected HTTP'))
        http.assert_not_called()

    def test_init_nativ_linux_warning_uses_injected_platform(self):
        for platform_name in ('Linux', 'Darwin'):
            with self.subTest(platform_name=platform_name):
                platform_fn = mock.Mock(return_value=platform_name)
                report = cli.init_config(workers='nativ', non_interactive=True, dry_run=True,
                                         which=lambda name: None, platform_fn=platform_fn)
                platform_fn.assert_called_once_with()
                warnings = ' '.join(report['warnings'])
                self.assertEqual('macOS (Apple Silicon) only' in warnings, platform_name == 'Linux')
                self.assertEqual(report['written'], [])

    def test_linux_interactive_detection_labels_nativ(self):
        output = []
        report = cli.init_config(dry_run=True, is_tty=True, platform_fn=lambda: 'Linux',
                                 which=lambda name: '/fixture/nativ' if name == 'nativ' else None,
                                 input_fn=lambda prompt: '', output_fn=output.append)
        self.assertIn('macOS (Apple Silicon) only', ' '.join(output))
        self.assertIn('aider-ollama', ' '.join(report['warnings']))

    def linux_section(self):
        text = (Path(__file__).resolve().parents[1] / 'docs/workers.md').read_text()
        return text.split('## Local models on Linux', 1)[1].split('\n## ', 1)[0]

    def test_linux_documentation_has_models_presets_and_review(self):
        section = self.linux_section()
        for expected in ('https://ollama.com/install.sh', 'uv tool install aider-chat',
                         'ollama pull qwen2.5-coder:1.5b', 'ollama pull qwen2.5-coder:14b',
                         'ollama_chat/qwen2.5-coder:1.5b', 'aider-ollama.json', '8 GB',
                         'tasks/negate.md', 'run-job', 'reviewing-without-claude', 'pending'):
            self.assertIn(expected, section)
        for issue in (14, 16, 17, 18):
            self.assertIn(f'https://github.com/ovhirup/dynamic-llm-router/issues/{issue}', section)

    def test_documented_demo_keeps_aider_history_out_of_the_job_commit(self):
        # Runs the documented exclude command on a disposable repo, then checks a linked job worktree.
        block = next(b for b in self.linux_section().split('```') if 'examples/demo/setup.sh' in b)
        lines = block.splitlines()
        exclude = next(line for line in lines if '.git/info/exclude' in line)
        self.assertLess(lines.index(exclude),
                        next(i for i, line in enumerate(lines) if line.startswith('llm-router run-job')))
        env = job_dispatch._isolated_git_env()
        with tempfile.TemporaryDirectory() as tmp:
            repo, worktree = Path(tmp, 'sample'), Path(tmp, 'job')

            def git(*args):
                subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture',
                                '-c', 'user.email=fixture@localhost', *args],
                               check=True, capture_output=True, env=env)

            repo.mkdir()
            git('init', '-q')
            git('commit', '-q', '--allow-empty', '-m', 'base')
            git('worktree', 'add', '-q', '-b', 'router/fixture', str(worktree))
            for name in ('.aider.chat.history.md', '.aider.input.history', 'calc.py'):
                (worktree / name).write_text('synthetic\n')
            self.assertIn('.aider.chat.history.md', job_dispatch.changed_paths(worktree))
            command = exclude.replace('/tmp/dlr-linux-demo/sample', '"$1"')
            self.assertNotIn('/tmp/', command)
            subprocess.run(['sh', '-c', command, 'sh', str(repo)], check=True, env=env)
            self.assertEqual(job_dispatch.changed_paths(worktree), {'calc.py'})


if __name__ == '__main__':
    unittest.main()
