"""Task-file template includes Definition of verified and optional Expected outcome."""
import tempfile
import unittest
from pathlib import Path

from llm_router import job_dispatch as jd

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'src' / 'llm_router' / 'templates' / 'task_file.md'


class TaskTemplateTests(unittest.TestCase):
    def test_template_has_required_verified_and_optional_outcome(self):
        text = TEMPLATE.read_text(encoding='utf-8')
        self.assertEqual(text, jd.task_file_template())
        verified_at = text.index('## Definition of verified')
        outcome_at = text.index('## Expected outcome')
        self.assertLess(verified_at, outcome_at)
        verified = text[verified_at:outcome_at]
        outcome = text[outcome_at:]
        self.assertIn('Required', verified)
        self.assertNotIn('Optional', verified)
        self.assertIn('Optional', outcome)
        self.assertEqual(jd.REQUIRED_TASK_SECTION, 'Definition of verified')
        self.assertEqual(jd.OPTIONAL_TASK_SECTION, 'Expected outcome')

    def test_new_task_file_uses_the_template(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'new-task.md'
            jd.write_task_file(
                path,
                title='Add a note',
                body='Write the note in the declared file.',
                definition_of_verified='The note file exists and the focused test passes.',
                expected_outcome='The note file contains one sentence.',
                allowed_paths=['note.txt'],
            )
            written = path.read_text(encoding='utf-8')
        self.assertIn('# Add a note', written)
        self.assertIn('Write the note in the declared file.', written)
        self.assertIn('## Definition of verified', written)
        self.assertIn('The note file exists and the focused test passes.', written)
        self.assertIn('## Expected outcome', written)
        self.assertIn('The note file contains one sentence.', written)
        self.assertIn('- note.txt', written)
        self.assertTrue(written.endswith('\n'))

    def test_expected_outcome_may_be_omitted(self):
        text = jd.render_task_file(
            title='Add a note',
            body='Write the note.',
            definition_of_verified='The note file exists.',
        )
        self.assertIn('## Definition of verified', text)
        self.assertIn('The note file exists.', text)
        self.assertIn('## Expected outcome', text)
        outcome = text.split('## Expected outcome', 1)[1]
        self.assertIn('Optional', outcome)
        self.assertNotIn('The note file contains', text)

    def test_blank_definition_of_verified_is_refused(self):
        with self.assertRaises(jd.Refused):
            jd.render_task_file(
                title='Add a note',
                body='Write the note.',
                definition_of_verified='   ',
            )

    def test_placeholder_text_in_a_field_is_copied_not_expanded(self):
        text = jd.render_task_file(
            title='Explain __BODY__',
            body='Mentions __TITLE__ and __EXPECTED_OUTCOME__.',
            definition_of_verified='The note file exists.',
        )
        self.assertIn('# Explain __BODY__\n', text)
        self.assertIn('Mentions __TITLE__ and __EXPECTED_OUTCOME__.', text)

    def test_failed_write_leaves_no_partial_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'new-task.md'
            with self.assertRaises(UnicodeEncodeError):
                jd.write_task_file(path, title='Add a note', body='bad \ud800 text',
                                   definition_of_verified='The note file exists.')
            self.assertFalse(path.exists())

    def test_existing_tasks_are_not_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / 'old.md'
            original = '# Old task\nDo the old thing.\n'
            existing.write_text(original, encoding='utf-8')
            sibling = root / 'sibling.md'
            sibling_text = '# Sibling\nLeave this task alone.\n'
            sibling.write_text(sibling_text, encoding='utf-8')
            with self.assertRaises(jd.Refused):
                jd.write_task_file(
                    existing,
                    title='Add a note',
                    body='Write the note.',
                    definition_of_verified='The note file exists.',
                )
            created = root / 'fresh.md'
            jd.write_task_file(
                created,
                title='Add a note',
                body='Write the note.',
                definition_of_verified='The note file exists.',
            )
            self.assertEqual(existing.read_text(encoding='utf-8'), original)
            self.assertEqual(sibling.read_text(encoding='utf-8'), sibling_text)
            self.assertIn('## Definition of verified', created.read_text(encoding='utf-8'))
