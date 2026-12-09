import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import load_policy
from llm_router import cli, selection


class OllamaDoctorTests(unittest.TestCase):
    def run_doctor(self, response=None, *, installed=True, selected=True, model=True):
        with tempfile.TemporaryDirectory() as tmp:
            model_args = ['--model', 'ollama_chat/qwen2.5-coder:14b'] if model else []
            policy = load_policy(
                worker_order=['aider-ollama'] if selected else ['developer'],
                workers={'aider-ollama': {'command': ['aider', *model_args]}},
                unmetered_workers=['aider-ollama'],
            )
            path = Path(tmp) / 'terms.txt'
            path.touch()
            with mock.patch.object(cli, 'paths_report', return_value={'binaries': {}}), \
                    mock.patch.object(cli.config, 'policy_path', return_value=path), \
                    mock.patch.object(cli.shutil, 'which', return_value='/fixture/aider' if installed else None), \
                    mock.patch.dict(os.environ, {'OLLAMA_API_BASE': ''}), \
                    mock.patch.object(selection, '_default_opener', return_value=response) as opener:
                return cli.doctor(policy)['problems'], opener

    def test_missing_aider_has_install_hint_and_does_not_probe(self):
        problems, opener = self.run_doctor(installed=False)
        self.assertTrue(any('uv tool install aider-chat' in p for p in problems))
        opener.assert_not_called()

    def test_unavailable_server_has_selection_reason_and_start_hint(self):
        problems, opener = self.run_doctor((503, b''))
        self.assertIn('aider-ollama: server_unreachable; start Ollama with ollama serve', problems)
        opener.assert_called_once_with('http://127.0.0.1:11434/api/tags', selection.HEALTH_TIMEOUT_SECONDS)

    def test_missing_model_has_exact_pull_hint(self):
        problems, _ = self.run_doctor((200, json.dumps({'models': []}).encode()))
        self.assertIn('aider-ollama: model_not_present; run ollama pull qwen2.5-coder:14b', problems)

    def test_installed_model_has_no_ollama_problem(self):
        payload = {'models': [{'name': 'qwen2.5-coder:14b'}]}
        problems, _ = self.run_doctor((200, json.dumps(payload).encode()))
        self.assertFalse(any(p.startswith('aider-ollama:') for p in problems))

    def test_inactive_or_modelless_worker_is_not_probed(self):
        for options in ({'selected': False}, {'model': False}):
            with self.subTest(options=options):
                _, opener = self.run_doctor(**options)
                opener.assert_not_called()
