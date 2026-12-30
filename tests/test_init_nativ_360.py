"""The init CLI explains the Nativ platform without changing worker policy."""
import contextlib
import io
import json
import unittest
from unittest import mock

import helpers  # noqa: F401  (isolates DLR config and state)
from llm_router import cli


class InitNativPlatformTests(unittest.TestCase):
    def run_init(self, platform, worker):
        out = io.StringIO()
        with mock.patch('platform.system', return_value=platform), contextlib.redirect_stdout(out):
            status = cli.main(['init', '--workers', worker, '--non-interactive', '--dry-run'])
        self.assertEqual(status, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data['config']['worker_order'], [worker])
        self.assertEqual(data['written'], [])
        return data['warnings']

    def test_linux_nativ_has_platform_hint_and_alternative(self):
        warnings = self.run_init('Linux', 'nativ')
        linux_hints = [hint for hint in warnings if 'Apple Silicon' in hint and 'aider-ollama' in hint]
        self.assertEqual(len(linux_hints), 1)
        hint = linux_hints[0]
        self.assertIn('qwen2.5-coder:14b', hint)
        self.assertRegex(hint, r'qwen2\.5-coder:14b[^\n]*9 GB')
        self.assertIn('ollama pull qwen2.5-coder:14b', hint)
        self.assertIn('qwen2.5-coder:1.5b', hint)
        self.assertRegex(hint, r'qwen2\.5-coder:1\.5b[^\n]*2 GB')
        self.assertIn('ollama pull qwen2.5-coder:1.5b', hint)
        self.assertIn('ollama_chat/qwen2.5-coder:1.5b', hint)
        self.assertIn('docs/workers.md', hint)
        self.assertIn('Local models on Linux', hint)

    def test_macos_nativ_does_not_get_linux_hint(self):
        self.assertFalse(any('Apple Silicon' in hint for hint in self.run_init('Darwin', 'nativ')))

    def test_linux_aider_ollama_does_not_get_nativ_hint(self):
        self.assertFalse(any('Apple Silicon' in hint for hint in self.run_init('Linux', 'aider-ollama')))
