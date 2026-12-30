"""Shared repository memory reaches worker context without storing credentials (#219)."""
from pathlib import Path
import re
import tempfile
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import agent_map, security


class AgentsMemoryTests(unittest.TestCase):
    def test_context_includes_decisions_and_open_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'AGENTS.md').write_text(
                '# Shared map\n\n'
                '## Decisions\n\n'
                '- 2026-12-07: Require independent review.\n\n'
                '## Open\n\n'
                '- Waiting for the owner to select a release date.\n'
            )
            context = agent_map.load_repo_map(tmp)
        self.assertIn('## Decisions\n\n- 2026-12-07: Require independent review.', context)
        self.assertIn('## Open\n\n- Waiting for the owner to select a release date.', context)

    def test_init_scaffolds_empty_memory_sections_in_worker_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_map.init_map(tmp)
            text = (Path(tmp) / 'AGENTS.md').read_text()
            context = agent_map.load_repo_map(tmp)
        for heading in ('Decisions', 'Open'):
            with self.subTest(section=heading):
                section = re.search(
                    rf'^## {heading}\n(.*?)(?=^## |\Z)', text, re.MULTILINE | re.DOTALL
                )
                self.assertIsNotNone(section, f'Missing {heading} section')
                self.assertEqual(section.group(1).strip(), '')
                self.assertIn(f'## {heading}\n', context)

    def test_repository_memory_sections_reach_default_worker_context(self):
        repo_root = Path(__file__).resolve().parents[1]
        context = agent_map.load_repo_map(repo_root)
        self.assertIn('## Decisions\n', context)
        self.assertIn('## Open\n', context)
        for rule in (
            'No worker approves its own fix.',
            'Tests must end with plain OK with 0 skipped.',
            'Stop at the 3rd REVISE.',
            'Never stage *.orig or *.rej files.',
        ):
            with self.subTest(rule=rule):
                self.assertRegex(context, rf'(?m)^- \d{{4}}-\d{{2}}-\d{{2}}: {re.escape(rule)}$')

    def test_agents_memory_has_no_secret_shapes_or_environment_assignments(self):
        text = (Path(__file__).resolve().parents[1] / 'AGENTS.md').read_text()
        kinds = sorted({kind for kind, _, _ in security.find_secrets(text)})
        self.assertEqual(kinds, [], 'AGENTS.md contains secret shapes; rule names only')
        self.assertFalse(
            re.search(r'\b[A-Z][A-Z0-9_]*\s*=', text),
            'AGENTS.md contains environment-assignment text',
        )


if __name__ == '__main__':
    unittest.main()
