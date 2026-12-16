"""Doctor install hints for missing local-worker binaries (Related: #482)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
from llm_router import cli


class DoctorLocalHintsTests(unittest.TestCase):
    def run_doctor(self, *, workers, worker_order, which):
        policy = helpers.load_policy(
            worker_order=worker_order,
            workers=workers,
            unmetered_workers=list(workers),
        )
        with tempfile.TemporaryDirectory() as tmp:
            terms = Path(tmp) / 'private_terms.txt'
            terms.write_text('fixture\n')
            with mock.patch.object(cli, 'paths_report', return_value={'binaries': {}}), \
                    mock.patch.object(cli.config, 'policy_path', return_value=terms), \
                    mock.patch.object(cli.shutil, 'which', side_effect=which), \
                    mock.patch.dict(os.environ, {'LLM_ROUTER_STATE_DIR': tmp, 'LLM_ROUTER_CONFIG_DIR': tmp}):
                return cli.doctor(policy)

    @staticmethod
    def _which_missing_aider(name):
        if name == 'aider':
            return None
        return f'/fixture/{name}'

    @staticmethod
    def _which_missing_ollama(name):
        if name == 'ollama':
            return None
        return f'/fixture/{name}'

    def test_missing_aider_hints_for_aider_ollama_and_nativ(self):
        preset = {
            'aider-ollama': {'command': ['aider', '--model', 'ollama_chat/qwen2.5-coder:14b']},
            'nativ': {'command': ['aider', '--openai-api-base', 'http://127.0.0.1:8080/v1']},
        }
        for worker in ('aider-ollama', 'nativ'):
            with self.subTest(worker=worker):
                report = self.run_doctor(
                    workers={worker: preset[worker]},
                    worker_order=[worker],
                    which=self._which_missing_aider,
                )
                related = [p for p in report['problems'] if p.startswith(f'{worker}:')]
                self.assertEqual(len(related), 1, report['problems'])
                self.assertTrue(any('uv tool install' in p and 'aider-chat' in p for p in related))

    def test_missing_ollama_is_named_with_install_hint_not_serve(self):
        report = self.run_doctor(
            workers={'aider-ollama': {'command': ['aider', '--model', 'ollama_chat/qwen2.5-coder:14b']}},
            worker_order=['aider-ollama'],
            which=self._which_missing_ollama,
        )
        ollama_lines = [p for p in report['problems'] if "'ollama'" in p or "binary 'ollama'" in p]
        self.assertEqual(len(ollama_lines), 1, report['problems'])
        self.assertIn('not found on PATH', ollama_lines[0])
        self.assertRegex(ollama_lines[0], r'install', ollama_lines[0])
        joined = '\n'.join(report['problems'])
        self.assertNotIn('ollama serve', joined)


if __name__ == '__main__':
    unittest.main()