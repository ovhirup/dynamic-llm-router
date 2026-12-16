"""Tests for docs/workers.md per-worker ranking, Claude safety, and local model RAM notes (#32)."""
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

    def test_workers_doc_has_linux_local_models_section_and_nativ_label(self):
        """#483: Linux install commands, small-model option, RAM figures, Nativ macOS label."""
        text = (ROOT / 'docs' / 'workers.md').read_text()
        lines = text.splitlines()
        headings = [i for i, line in enumerate(lines)
                    if line.startswith('#') and 'Local models on Linux' in line]
        self.assertEqual(len(headings), 1, 'expected one "Local models on Linux" heading')
        start = headings[0]
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('## ')), len(lines))
        section = '\n'.join(lines[start:end])
        self.assertIn('curl -fsSL https://ollama.com/install.sh | sh', section)
        self.assertIn('pipx install aider-chat', section)
        self.assertIn('ollama pull qwen2.5-coder:1.5b', section)
        self.assertIn('ollama pull qwen2.5-coder:14b', section)
        self.assertRegex(section, r'qwen2\.5-coder:1\.5b[^\n]*\d+(\.\d+)? GB')
        self.assertRegex(section, r'qwen2\.5-coder:14b[^\n]*~?9 GB')
        nativ_lines = [line for line in lines
                       if line.startswith(('- **`nativ`**', '- [Nativ]('))]
        self.assertEqual(len(nativ_lines), 2)
        for line in nativ_lines:
            self.assertIn('macOS (Apple Silicon) only', line)


if __name__ == '__main__':
    unittest.main()
