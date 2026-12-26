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
        self.assertTrue(any('Apple Silicon' in hint and 'aider-ollama' in hint for hint in warnings))

    def test_macos_nativ_does_not_get_linux_hint(self):
        self.assertFalse(any('Apple Silicon' in hint for hint in self.run_init('Darwin', 'nativ')))

    def test_linux_aider_ollama_does_not_get_nativ_hint(self):
        self.assertFalse(any('Apple Silicon' in hint for hint in self.run_init('Linux', 'aider-ollama')))
