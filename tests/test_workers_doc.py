"""Tests for docs/workers.md per-worker ranking, Claude safety, and local model RAM notes (#32)."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WorkersDocTests(unittest.TestCase):
    def test_workers_doc_covers_ranking_claude_safety_and_local_ram_notes(self):
        doc = ROOT / 'docs' / 'workers.md'
        self.assertTrue(doc.is_file())
        text = doc.read_text()
        for worker in ('claude', 'codex', 'grok-build', 'cursor', 'nativ', 'aider-ollama', 'grok-bot'):
            self.assertIn(worker, text)
        for cls in ('feature', 'bugfix', 'review', 'mechanical', 'draft'):
            self.assertIn(cls, text)
        self.assertIn('Claude account safety', text)
        self.assertIn('personal', text)
        self.assertIn('16 GB', text)
        self.assertIn('qwen2.5-coder:14b', text)
        self.assertIn('local_busy', text)

    def durable_section(self):
        text = (ROOT / 'docs' / 'workers.md').read_text()
        self.assertIn('### Durable Claude token\n', text)
        section = text.split('### Durable Claude token\n', 1)[1].split('\n## ', 1)[0]
        return ' '.join(section.split())

    def test_keychain_step_is_labelled_macos_only(self):
        self.assertIn('**macOS only:**', self.durable_section())

    def test_linux_note_matches_the_default_child_environment(self):
        section = self.durable_section()
        self.assertIn('**Linux and other Unix:**', section)
        note = section.split('**Linux and other Unix:**', 1)[1]
        self.assertIn('`/login`', note)
        self.assertIn('`CLAUDE_CODE_OAUTH_TOKEN` already exported', note)
        self.assertIn('does reach the Claude worker', note)
        self.assertIn('`env_keep_prefixes.claude`', note)
        # The note is only true while the default policy keeps CLAUDE_ for the claude worker.
        policy = json.loads((ROOT / 'src' / 'llm_router' / 'default_policy.json').read_text())
        self.assertIn('CLAUDE_', policy['run_task']['env_keep_prefixes']['claude'])


if __name__ == '__main__':
    unittest.main()
