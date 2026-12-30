"""Deterministic, reviewable repository memory proposals (#411)."""
import contextlib
from datetime import date
import importlib
import io
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import cli, security


class MemoryCuratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True,
                       capture_output=True, env=security.leak_scan_git_env())
        self.agents = self.root / 'AGENTS.md'
        self.original = ('# Shared map\n\n## Decisions\n\n'
                         '- 2026-12-01: Require independent review.\n\n'
                         '## Open\n\n- 2026-12-02: Pick a release date.\n\n'
                         '## Other\n\nKeep this section unchanged.\n')
        self.agents.write_text(self.original)
        self.proposals = self.root / 'proposals.json'

    def command(self, proposals, apply=False):
        self.proposals.write_text(json.dumps(proposals))
        out, err = io.StringIO(), io.StringIO()
        argv = ['memory', 'curate', '--proposals', str(self.proposals)]
        if apply:
            argv.append('--apply')
        with mock.patch.object(Path, 'cwd', return_value=self.root), \
                mock.patch.object(cli.config, 'load_policy', side_effect=AssertionError('config read')), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def test_cli_prints_diff_without_changing_disk_or_reading_config(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        code, out, err = self.command([{'kind': 'decision', 'text': 'Use local fixtures.'}])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith('--- a/AGENTS.md\n+++ b/AGENTS.md\n'), out)
        self.assertIn(f'+- {date.today().isoformat()}: Use local fixtures.\n', out)
        for name, content in before.items():
            self.assertEqual((self.root / name).read_bytes(), content)
        self.assertEqual({p.name for p in self.root.iterdir()}, {'.git', 'AGENTS.md', 'proposals.json'})

    def curate(self, proposals, text=None):
        curator = importlib.import_module('llm_router.memory_curator')
        return curator.curate(self.original if text is None else text, proposals,
                              today=date(2026, 12, 7))

    def test_apply_writes_only_agents_and_is_idempotent(self):
        proposals = [{'kind': 'decision', 'text': 'Use local fixtures.'},
                     {'kind': 'open', 'text': 'Choose a release owner.'}]
        code, out, err = self.command(proposals, apply=True)
        self.assertEqual(code, 0, err)
        self.assertIn('Use local fixtures.', self.agents.read_text())
        self.assertIn('Choose a release owner.', self.agents.read_text())
        self.assertIn('Keep this section unchanged.', self.agents.read_text())
        before = self.agents.read_bytes()
        code, out, err = self.command(proposals, apply=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, '')
        self.assertEqual(self.agents.read_bytes(), before)

    def test_failed_apply_preserves_original_and_removes_temporary_file(self):
        def fail_replace(source, destination):
            self.assertEqual(Path(source).parent, self.root)
            self.assertNotEqual(Path(source), self.agents)
            self.assertEqual(Path(destination), self.agents)
            self.assertIn(b'Use local fixtures.', Path(source).read_bytes())
            self.assertEqual(self.agents.read_bytes(), self.original.encode())
            raise OSError('synthetic failure')

        for operation in ('replace', 'fsync'):
            self.agents.write_text(self.original)
            failure = (mock.patch.object(Path, 'replace', autospec=True, side_effect=fail_replace)
                       if operation == 'replace' else
                       mock.patch('os.fsync', side_effect=OSError('synthetic failure')))
            with self.subTest(operation=operation), failure:
                code, out, err = self.command(
                    [{'kind': 'decision', 'text': 'Use local fixtures.'}], apply=True)
                self.assertEqual(self.agents.read_bytes(), self.original.encode())
                self.assertEqual({p.name for p in self.root.iterdir()},
                                 {'.git', 'AGENTS.md', 'proposals.json'})
                self.assertEqual(code, 2, err)
                self.assertEqual(out, '')

    def test_apply_replaces_file_and_preserves_mode(self):
        self.agents.chmod(0o640)
        # An existing reader must retain the complete old file after replacement.
        with self.agents.open('rb') as reader:
            code, out, err = self.command(
                [{'kind': 'decision', 'text': 'Use local fixtures.'}], apply=True)
            self.assertEqual(code, 0, err)
            self.assertEqual(reader.read(), self.original.encode())
        expected = self.original.replace(
            '\n\n## Open', f'\n- {date.today().isoformat()}: Use local fixtures.\n\n## Open')
        self.assertEqual(self.agents.read_bytes(), expected.encode())
        self.assertEqual(stat.S_IMODE(self.agents.stat().st_mode), 0o640)
        self.assertEqual({p.name for p in self.root.iterdir()},
                         {'.git', 'AGENTS.md', 'proposals.json'})

    def test_preview_preserves_content_metadata_and_directory_entries(self):
        curator = importlib.import_module('llm_router.memory_curator')
        self.proposals.write_text(json.dumps([
            {'kind': 'decision', 'text': 'Use local fixtures.'}]))
        before = self.agents.stat()
        entries = set(self.root.iterdir())
        result = curator.curate_file(self.root, self.proposals)
        after = self.agents.stat()
        self.assertIn('Use local fixtures.', result['text'])
        self.assertEqual(self.agents.read_bytes(), self.original.encode())
        self.assertEqual((after.st_ino, after.st_mode, after.st_mtime_ns),
                         (before.st_ino, before.st_mode, before.st_mtime_ns))
        self.assertEqual(set(self.root.iterdir()), entries)

    def test_apply_refuses_directory_as_agents(self):
        self.agents.unlink()
        self.agents.mkdir()
        code, out, err = self.command(
            [{'kind': 'decision', 'text': 'Use local fixtures.'}], apply=True)
        self.assertEqual(code, 2, err)
        self.assertEqual(out, '')
        self.assertTrue(self.agents.is_dir())
        self.assertEqual(list(self.agents.iterdir()), [])

    def test_dates_deduplicates_and_collapses_multiline_text(self):
        result = self.curate([
            {'kind': 'decision', 'text': '2020-01-01: REQUIRE independent review.'},
            {'kind': 'decision', 'text': 'Use local\n fixtures.\t'},
            {'kind': 'decision', 'text': 'use LOCAL fixtures.'},
            {'kind': 'open', 'text': '- 2024-01-01: Pick a release date.'},
            {'kind': 'open', 'text': 'Choose\r\n an owner.\u2028Then review.'},
        ])
        self.assertEqual(result['text'].count('Require independent review.'), 1)
        self.assertEqual(result['text'].count('Use local fixtures.'), 1)
        self.assertIn('- 2026-12-07: Use local fixtures.\n', result['text'])
        self.assertIn('- 2026-12-07: Choose an owner. Then review.\n', result['text'])
        self.assertNotIn('2024-01-01', result['text'])
        self.assertNotIn('REQUIRE independent', result['text'])
        self.assertEqual(result, self.curate([
            {'kind': 'decision', 'text': '2020-01-01: REQUIRE independent review.'},
            {'kind': 'decision', 'text': 'Use local\n fixtures.\t'},
            {'kind': 'decision', 'text': 'use LOCAL fixtures.'},
            {'kind': 'open', 'text': '- 2024-01-01: Pick a release date.'},
            {'kind': 'open', 'text': 'Choose\r\n an owner.\u2028Then review.'},
        ]))

    def test_rejects_secret_shapes_in_text_and_reason_without_echoing_them(self):
        samples = ['sk-' + 'a' * 32, 'Bearer ' + 'b' * 24,
                   'API_' + 'TOKEN' + '=' + 'synthetic-value']
        for sample in samples:
            for field in ('text', 'reason'):
                with self.subTest(field=field, shape=sample[:3]):
                    proposal = {'kind': 'decision', 'text': 'Keep fixtures local.'}
                    proposal[field] = sample
                    code, out, err = self.command([proposal], apply=True)
                    self.assertNotEqual(code, 0)
                    self.assertIn('secret-shaped', err)
                    self.assertNotIn(sample, out + err)
                    self.assertEqual(self.agents.read_text(), self.original)

    def test_secret_shapes_created_by_whitespace_normalization_are_rejected(self):
        code, out, err = self.command([
            {'kind': 'open', 'text': 'Bearer\u00a0' + 'c' * 24}], apply=True)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, '')
        self.assertEqual(self.agents.read_text(), self.original)

    def test_decision_edit_remove_or_unknown_fields_need_approval(self):
        attempts = [
            {'kind': 'decision', 'text': 'Allow self review.', 'action': 'edit',
             'target': 'Require independent review.'},
            {'kind': 'decision', 'text': 'Require independent review.', 'action': 'remove'},
            {'kind': 'remove', 'text': 'Require independent review.'},
            {'kind': 'decision', 'text': 'Allow self review.',
             'replaces': 'Require independent review.'},
            {'kind': 'open', 'text': 'Require independent review.', 'action': 'edit'},
        ]
        for proposal in attempts:
            with self.subTest(proposal=proposal):
                code, out, err = self.command([proposal], apply=True)
                self.assertNotEqual(code, 0)
                self.assertIn('needs approval', err)
                self.assertEqual(out, '')
                self.assertEqual(self.agents.read_text(), self.original)

    def test_decision_proposal_moves_matching_open_line(self):
        result = self.curate([{'kind': 'decision', 'text': 'PICK A RELEASE DATE.'}])
        self.assertIn('- 2026-12-07: PICK A RELEASE DATE.\n', result['text'])
        self.assertIn('-- 2026-12-02: Pick a release date.\n', result['diff'])
        self.assertIn('move', ' '.join(result['messages']))
        self.assertIn('Open', ' '.join(result['messages']))
        self.assertIn('Decisions', ' '.join(result['messages']))
        self.assertEqual(result['text'].count('Pick a release date.'), 0)
        self.assertIn('- 2026-12-01: Require independent review.\n', result['text'])

    def test_open_matching_settled_decision_proposes_move_and_keeps_decision(self):
        text = self.original.replace('## Open\n\n',
                                     '## Open\n\n- 2026-12-03: REQUIRE independent review.\n')
        self.agents.write_text(text)
        proposals = [{'kind': 'open', 'text': 'require independent review.'}]
        code, out, err = self.command(proposals)
        self.assertEqual(code, 0, err)
        self.assertIn('-- 2026-12-03: REQUIRE independent review.', out)
        self.assertIn('move', err)
        self.assertEqual(self.agents.read_text(), text)
        code, out, err = self.command(proposals, apply=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.agents.read_text(), self.original)

    def test_existing_settled_open_lines_move_with_empty_or_unrelated_proposals(self):
        settled = self.original.replace(
            '## Decisions\n\n',
            '## Decisions\n\n- 2026-12-01: Use local fixtures.\n')
        text = settled.replace(
            '## Open\n\n',
            '## Open\n\n- 2026-12-03: REQUIRE independent review.\n'
            '- 2026-12-04: use LOCAL fixtures.\n')
        for proposals in ([], [{'kind': 'open', 'text': 'Pick a release date.'}]):
            with self.subTest(proposals=proposals):
                self.agents.write_text(text)
                before = self.agents.read_bytes()
                code, out, err = self.command(proposals)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.agents.read_bytes(), before)
                self.assertIn('-- 2026-12-03: REQUIRE independent review.\n', out)
                self.assertIn('-- 2026-12-04: use LOCAL fixtures.\n', out)
                self.assertIn('move', err)
                self.assertIn('Open', err)
                self.assertIn('Decisions', err)
                code, out, err = self.command(proposals, apply=True)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.agents.read_text(), settled)
                code, out, err = self.command(proposals, apply=True)
                self.assertEqual(code, 0, err)
                self.assertEqual(out, '')
                self.assertEqual(self.agents.read_text(), settled)

    def test_open_cannot_duplicate_decision_even_in_same_batch(self):
        for proposals in (
            [{'kind': 'open', 'text': 'Keep fixtures local.'},
             {'kind': 'decision', 'text': 'KEEP FIXTURES LOCAL.'}],
            [{'kind': 'decision', 'text': 'Keep fixtures local.'},
             {'kind': 'open', 'text': 'KEEP FIXTURES LOCAL.'}],
        ):
            with self.subTest(proposals=proposals):
                result = self.curate(proposals)
                decisions, opened = result['text'].split('## Open')
                self.assertIn('fixtures local.', decisions.lower())
                self.assertNotIn('fixtures local.', opened.lower())

    def test_missing_sections_are_added_and_empty_open_placeholder_is_removed(self):
        result = self.curate([{'kind': 'decision', 'text': 'Keep fixtures local.'}],
                             text='# Shared map\n')
        self.assertIn('## Decisions\n\n- 2026-12-07: Keep fixtures local.\n', result['text'])
        result = self.curate([{'kind': 'open', 'text': 'Choose an owner.'}],
                             text='## Decisions\n\n## Open\n\n- Nothing open.\n')
        self.assertNotIn('Nothing open.', result['text'])
        self.assertIn('- 2026-12-07: Choose an owner.\n', result['text'])

    def test_apply_to_unterminated_final_heading_is_idempotent(self):
        for section, kind in [('Open', 'open'), ('Decisions', 'decision')]:
            for newline in ['\n', '\r\n']:
                with self.subTest(section=section, newline=newline):
                    original = newline.join(['# Shared map', '', f'## {section}'])
                    self.agents.write_bytes(original.encode())
                    proposals = [{'kind': kind, 'text': 'Keep fixtures local.'}]
                    code, preview, err = self.command(proposals)
                    self.assertEqual(code, 0, err)
                    self.assertIn(f'+## {section}{newline}', preview)
                    self.assertEqual(self.agents.read_bytes(), original.encode())
                    code, _, err = self.command(proposals, apply=True)
                    self.assertEqual(code, 0, err)
                    expected = (original + newline
                                + f'- {date.today().isoformat()}: Keep fixtures local.{newline}')
                    self.assertEqual(self.agents.read_bytes(), expected.encode())
                    code, diff, err = self.command(proposals, apply=True)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(diff, '')
                    self.assertEqual(self.agents.read_bytes(), expected.encode())

    def test_preserves_existing_decisions_and_crlf_bytes(self):
        text = self.original.replace('\n', '\r\n')
        self.agents.write_bytes(text.encode())
        code, out, err = self.command([{'kind': 'open', 'text': 'Choose an owner.'}], apply=True)
        self.assertEqual(code, 0, err)
        updated = self.agents.read_bytes()
        self.assertIn(b'- 2026-12-01: Require independent review.\r\n', updated)
        self.assertNotIn(b'\n', updated.replace(b'\r\n', b''))

    def test_invalid_json_and_schema_fail_without_writes_or_payload_echo(self):
        for payload in ('{invalid', '{}', '[null]', '[1]', '["text"]',
                        '[{"kind":"open"}]', '[{"kind":"open","text":1}]',
                        '[{"kind":"open","text":"  "}]',
                        '[{"kind":"open","text":"safe","reason":1}]'):
            with self.subTest(payload=payload):
                self.proposals.write_text(payload)
                with mock.patch.object(Path, 'cwd', return_value=self.root), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    curator = importlib.import_module('llm_router.memory_curator')
                    code = curator.run(type('Args', (), {
                        'proposals': str(self.proposals), 'apply': True})())
                self.assertNotEqual(code, 0)
                self.assertEqual(self.agents.read_text(), self.original)

    def test_missing_files_symlinks_duplicate_sections_and_existing_secrets_fail_closed(self):
        curator = importlib.import_module('llm_router.memory_curator')
        self.proposals.write_text('[]')
        self.agents.unlink()
        with self.assertRaises(ValueError):
            curator.curate_file(self.root, self.proposals, apply=True)
        target = self.root / 'other.md'
        target.write_text(self.original)
        self.agents.symlink_to(target)
        with self.assertRaises(ValueError):
            curator.curate_file(self.root, self.proposals, apply=True)
        self.assertEqual(target.read_text(), self.original)
        self.agents.unlink()
        self.agents.write_text(self.original)
        with self.assertRaises(ValueError):
            curator.curate_file(self.root, self.root / 'missing.json', apply=True)
        for text in (self.original + '\n## Decisions\n',
                     self.original + '\nsk-' + 'd' * 32 + '\n'):
            with self.subTest(text=text[:10]), self.assertRaises(ValueError):
                self.curate([], text=text)

    def test_apply_fsyncs_parent_directory_after_replace(self):
        import os

        events = []
        replace = Path.replace
        parent_status = self.root.stat()

        def record_replace(source, destination):
            result = replace(source, destination)
            events.append('replace')
            return result

        def record_fsync(descriptor):
            status = os.fstat(descriptor)
            if stat.S_ISDIR(status.st_mode):
                self.assertEqual((status.st_dev, status.st_ino),
                                 (parent_status.st_dev, parent_status.st_ino))
                events.append('directory fsync')
            else:
                events.append('file fsync')
            return mock.DEFAULT

        with mock.patch('os.fsync', wraps=os.fsync) as fsync, \
                mock.patch.object(Path, 'replace', autospec=True, side_effect=record_replace):
            fsync.side_effect = record_fsync
            code, out, err = self.command(
                [{'kind': 'decision', 'text': 'Use local fixtures.'}], apply=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(events, ['file fsync', 'replace', 'directory fsync'])
        self.assertIn('Use local fixtures.', self.agents.read_text())

    def test_directory_fsync_failure_keeps_successful_apply(self):
        import os

        directories = []

        def fail_directory_fsync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                self.assertIn('Use local fixtures.', self.agents.read_text())
                directories.append(descriptor)
                raise OSError('synthetic directory fsync failure')
            return mock.DEFAULT

        with mock.patch('os.fsync', wraps=os.fsync) as fsync:
            fsync.side_effect = fail_directory_fsync
            code, out, err = self.command(
                [{'kind': 'decision', 'text': 'Use local fixtures.'}], apply=True)
        self.assertEqual(len(directories), 1)
        self.assertEqual(code, 0, err)
        self.assertIn('Use local fixtures.', self.agents.read_text())
        self.assertEqual({p.name for p in self.root.iterdir()},
                         {'.git', 'AGENTS.md', 'proposals.json'})


if __name__ == '__main__':
    unittest.main()
