import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import TERM, load_policy
from llm_router import cli, handoff, job_dispatch, security, selection, task_dispatch, unit_review
from test_task_dispatch import repo


def _load_test_bootstrap():
    """Load the shared Git scrub even when discovery does not import tests as a package."""
    name = 'dlr_tests_bootstrap'
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / '__init__.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def scrub_git_env():
    _load_test_bootstrap().scrub_inherited_git_env()


scrub_git_env()


PLANTED_VALUE = 'sk-proj-' + 'A1b2C3d4E5f6G7h8I9j0K1l2'


class CheckTests(unittest.TestCase):
    def setUp(self):
        scrub_git_env()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = repo(self.root / 'project')
        self.git(self.repo, 'branch', '-M', 'main')
        (self.repo / '.gitignore').write_text('build.log\n')
        self.commit(self.repo)
        self.target = self.root / 'plain-worktree'
        self.git(self.repo, 'worktree', 'add', '-b', 'feature', str(self.target))
        self.policy = load_policy()
        terms = self.root / 'terms.txt'
        terms.write_text(TERM + '\n')
        self.policy['run_task']['private_terms_file'] = str(terms)
        self.settings = {'test_cmd': 'true'}

    def git(self, cwd, *args):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True).stdout

    def commit(self, cwd):
        self.git(cwd, 'add', '-A')
        self.git(cwd, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'fixture')

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(cli.config, 'load_policy', return_value=self.policy),
              mock.patch.object(job_dispatch, 'repo_settings',
                                side_effect=lambda policy, path: self.settings if path == self.repo else {}),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            try:
                code = cli.main(['check', '--repo', str(self.target), *args])
            except SystemExit as error:
                code = error.code
        return code, stdout.getvalue(), stderr.getvalue()

    def check_json(self, expected, *args):
        code, stdout, stderr = self.invoke('--json', *args)
        self.assertEqual(code, expected, (stdout, stderr))
        self.assertEqual(stderr, '')
        result = json.loads(stdout)
        self.assertIsInstance(result, dict)
        self.assertEqual(result['ok'], expected == 0)
        return result, stdout

    def test_plain_worktree_runs_configured_tests_on_a_copy_and_stays_offline(self):
        (self.target / 'README.md').write_text('working edit\n')
        self.git(self.target, 'add', 'README.md')
        (self.target / 'untracked.txt').write_text('test input\n')
        (self.target / 'build.log').write_text('existing artifact\n')
        self.settings['test_cmd'] = (
            'test "$(cat README.md)" = "working edit" && test -f untracked.txt && '
            'test -z "$(git remote)" && echo test-noise && '
            'echo changed > README.md && echo artifact > build.log && touch generated.txt'
        )
        before = job_dispatch.main_state(self.target)
        before_tree = task_dispatch.tree_fingerprint(self.target)
        index = Path(self.git(self.target, 'rev-parse', '--git-path', 'index').strip())
        index_bytes = index.read_bytes()
        with (mock.patch.object(selection, 'select', side_effect=AssertionError('selection is offline')),
              mock.patch.object(handoff, 'meter_percent', side_effect=AssertionError('meter is offline')),
              mock.patch.object(unit_review, 'default_reviewer', side_effect=AssertionError('review is opt-in')),
              mock.patch('socket.socket', side_effect=AssertionError('network is offline'))):
            result, stdout = self.check_json(0)
        self.assertEqual(result['tests']['status'], 'passed')
        self.assertNotIn('test-noise', stdout)
        self.assertEqual(job_dispatch.main_state(self.target), before)
        self.assertEqual(task_dispatch.tree_fingerprint(self.target), before_tree)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual((self.target / 'build.log').read_text(), 'existing artifact\n')
        self.assertFalse((self.target / 'generated.txt').exists())
        self.assertEqual(self.git(self.repo, 'worktree', 'list').count('\n'), 2)

    def test_inherited_git_and_temp_environment_stays_out_of_target(self):
        git_dir = self.git(self.target, 'rev-parse', '--absolute-git-dir').strip()
        self.settings['test_cmd'] = (
            'test "$(git rev-parse --show-toplevel)" = "$(pwd -P)" && '
            'touch "$TMPDIR/check-artifact" && git branch scratch-only'
        )
        before = self.git(self.target, 'show-ref')
        with mock.patch.dict(os.environ, {'GIT_DIR': git_dir, 'GIT_WORK_TREE': str(self.target),
                                          'TMPDIR': str(self.target)}):
            self.check_json(0)
        self.assertEqual(self.git(self.target, 'show-ref'), before)
        self.assertFalse((self.target / 'check-artifact').exists())

    def test_test_gate_failure_returns_one(self):
        self.settings['test_cmd'] = 'echo failure; exit 17'
        result, stdout = self.check_json(1)
        self.assertEqual(result['tests']['returncode'], 17)
        self.assertNotIn('echo failure', stdout)

    def test_no_test_command_refuses_unless_configured_to_allow_it(self):
        self.settings = {}
        result, _ = self.check_json(2)
        self.assertEqual(result['tests']['status'], 'no_tests')
        self.settings['allow_no_tests'] = True
        result, _ = self.check_json(0)
        self.assertEqual(result['tests']['status'], 'no_tests')

    def test_auto_detection_uses_base_and_runs_branch_tests(self):
        self.settings = {}
        self.assertEqual(self.git(self.repo, 'branch', '--show-current').strip(), 'main')
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests' / 'test_auto.py').write_text(
            'import unittest\nclass Auto(unittest.TestCase):\n    def test_auto(self):\n'
            '        self.assertTrue(True)\n'
        )
        self.commit(self.repo)
        tests = self.target / 'tests'
        tests.mkdir()
        (tests / 'test_auto.py').write_text(
            'import unittest\nclass Auto(unittest.TestCase):\n    def test_auto(self):\n'
            '        self.fail("branch test ran")\n'
        )
        result, _ = self.check_json(2)
        self.assertEqual(result['tests']['status'], 'no_tests')
        result, _ = self.check_json(1, '--base', 'main')
        self.assertEqual(result['tests']['status'], 'failed')

    def test_committed_key_is_reported_even_if_removed_from_working_tree(self):
        path = self.target / 'fake_key.txt'
        path.write_text('key = ' + PLANTED_VALUE + '\n')
        self.commit(self.target)
        path.unlink()
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('fake_key.txt', stdout)
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_staged_key_is_reported_if_working_file_is_clean(self):
        path = self.target / 'README.md'
        path.write_text('key = ' + PLANTED_VALUE + '\n')
        self.git(self.target, 'add', 'README.md')
        path.write_text('hello\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('README.md', stdout)
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_staged_symlink_to_outside_private_content_keeps_copy_refusal(self):
        outside = self.root / 'outside.txt'
        outside.write_text(TERM + '\n')
        (self.target / 'link.txt').symlink_to(outside)
        self.git(self.target, 'add', 'link.txt')
        for state in ('staged', 'committed'):
            with self.subTest(state=state):
                if state == 'committed':
                    self.commit(self.target)
                result, stdout = self.check_json(2)
                self.assertEqual(result['refused'],
                                 'checkout symlink points outside the disposable copy')
                self.assertIsNone(result['leak_check'])
                self.assertNotIn(TERM, stdout)

    def test_staged_symlink_does_not_scan_existing_inside_private_content(self):
        (self.target / 'existing.txt').write_text(TERM + '\n')
        self.commit(self.target)
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        (self.target / 'link.txt').symlink_to('existing.txt')
        self.git(self.target, 'add', 'link.txt')
        for state in ('staged', 'committed'):
            with self.subTest(state=state):
                if state == 'committed':
                    self.commit(self.target)
                result, stdout = self.check_json(0, '--base', base)
                self.assertEqual(result['leak_check'], {'status': 'clean', 'findings': []})
                self.assertNotIn(TERM, stdout)

    def test_regular_staged_worktree_private_content_still_blocks(self):
        path = self.target / 'regular.txt'
        path.write_text('clean index content\n')
        self.git(self.target, 'add', 'regular.txt')
        path.write_text(TERM + '\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check'], {
            'status': 'blocked',
            'findings': [{'file': 'regular.txt:1', 'kind': 'private_term'}],
        })
        self.assertNotIn(TERM, stdout)

    def test_working_key_in_staged_path_is_scanned_even_if_now_ignored(self):
        path = self.target / 'added.txt'
        path.write_text('clean\n')
        self.git(self.target, 'add', 'added.txt')
        (self.target / '.gitignore').write_text('build.log\nadded.txt\n')
        path.write_text('key = ' + PLANTED_VALUE + '\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('added.txt', stdout)
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_binary_attribute_and_unicode_line_break_cannot_hide_key(self):
        (self.target / '.gitattributes').write_text('*.txt -diff\n')
        (self.target / 'named.txt').write_text('prefix\u2028' + PLANTED_VALUE + '\n')
        (self.target / 'carriage.txt').write_bytes(('prefix\r' + PLANTED_VALUE + '\n').encode())
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('named.txt', stdout)
        self.assertIn('carriage.txt', stdout)
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_committed_binary_private_term_requires_text_diff(self):
        path = self.target / 'README.md'
        path.write_bytes(b'\x00' + TERM.encode() + b'\n')
        self.commit(self.target)
        # Only HEAD retains the term; the index and worktree match the base.
        self.git(self.target, 'restore', '--source=main', '--staged', '--worktree', 'README.md')
        result, stdout = self.check_json(1, '--base', 'main')
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn({'file': 'README.md:1', 'kind': 'private_term'},
                      result['leak_check']['findings'])
        self.assertNotIn(TERM, stdout)

    def test_staged_binary_private_term_requires_text_diff(self):
        path = self.target / 'README.md'
        path.write_bytes(b'\x00' + TERM.encode() + b'\n')
        self.git(self.target, 'add', 'README.md')
        # Only the index retains the term; HEAD and the worktree are clean.
        path.write_text('hello\n')
        result, stdout = self.check_json(1, '--base', 'main')
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn({'file': 'README.md:1', 'kind': 'private_term'},
                      result['leak_check']['findings'])
        self.assertNotIn(TERM, stdout)

    def test_staged_binary_without_term_is_clean(self):
        path = self.target / 'blob.bin'
        path.write_bytes(b'\x00hello\xff\n')
        self.git(self.target, 'add', 'blob.bin')
        result, stdout = self.check_json(0)
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertEqual(result['leak_check']['findings'], [])
        self.assertNotIn(TERM, stdout)

    def test_staged_latin1_without_term_is_clean(self):
        path = self.target / 'latin.txt'
        path.write_bytes(b'\xe9\xfe\xfd\n')
        self.git(self.target, 'add', 'latin.txt')
        result, stdout = self.check_json(0)
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertEqual(result['leak_check']['findings'], [])
        self.assertNotIn(TERM, stdout)

    def test_staged_latin1_with_term_blocks(self):
        path = self.target / 'latin.txt'
        path.write_bytes(b'\xe9' + TERM.encode() + b'\xfe\xfd\n')
        self.git(self.target, 'add', 'latin.txt')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn({'file': 'latin.txt:1', 'kind': 'private_term'},
                      result['leak_check']['findings'])
        self.assertNotIn(TERM, stdout)

    def test_staged_over_max_bytes_is_skipped(self):
        self.policy['leak_check'] = {'max_file_bytes': 64}
        path = self.target / 'huge.bin'
        path.write_bytes(b'x' * 256)
        self.git(self.target, 'add', 'huge.bin')
        result, stdout = self.check_json(0)
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertEqual(result['leak_check']['findings'], [])
        self.assertNotIn(TERM, stdout)

    def test_working_binary_private_term_requires_text_diff(self):
        # A tracked file keeps the term out of any untracked-file scan.
        (self.target / 'README.md').write_bytes(b'\x00' + TERM.encode() + b'\n')
        result, stdout = self.check_json(1, '--base', 'main')
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn({'file': 'README.md:1', 'kind': 'private_term'},
                      result['leak_check']['findings'])
        self.assertNotIn(TERM, stdout)

    def test_path_diagnostic_masks_private_term(self):
        (self.target / f'{TERM}.txt').write_text('key = ' + PLANTED_VALUE + '\n')
        result, stdout = self.check_json(1)
        self.assertIn('private_term', {finding['kind'] for finding in result['leak_check']['findings']})
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_term_named_file_in_parent_masks_location(self):
        name = f'notes/{TERM}.txt'
        (self.target / 'notes').mkdir()
        (self.target / name).write_text(TERM + '\n')
        masked = f'notes/{security.mask(TERM)}.txt'
        expected = [
            {'file': f'{masked} (path)', 'kind': 'private_term'},
            {'file': f'{masked}:1', 'kind': 'private_term'},
        ]
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertEqual(len(result['leak_check']['findings']), len(expected))
        self.assertEqual(result['leak_check']['findings'], expected)
        self.assertNotIn(TERM.lower(), stdout.lower())
        code, human, human_err = self.invoke()
        self.assertEqual(code, 1, human)
        combined = f'{human}\n{human_err}'.lower()
        self.assertNotIn(TERM.lower(), combined)
        printed = [line for line in human.splitlines() if line.endswith('(private_term)')]
        self.assertEqual(len(printed), len(expected))

    def check_empty_addition(self, state, private):
        name = f'notes/{TERM}-empty.txt' if private else 'notes/empty.txt'
        path = self.target / name
        path.parent.mkdir()
        path.touch()
        if state == 'untracked':
            patch = subprocess.run(['git', 'diff', '--no-index', '--', '/dev/null', str(path)],
                                   capture_output=True, text=True).stdout
        else:
            self.git(self.target, 'add', name)
            if state == 'committed':
                self.commit(self.target)
                patch = self.git(self.target, 'diff', 'main', 'HEAD')
            else:
                patch = self.git(self.target, 'diff', '--cached')
            # Prove the committed/index snapshot is scanned even when the file is gone on disk.
            path.unlink()
        self.assertIn('new file mode', patch)
        self.assertNotIn('@@', patch)
        result, stdout = self.check_json(1 if private else 0)
        self.assertEqual(result['leak_check']['status'], 'blocked' if private else 'clean')
        self.assertEqual(result['leak_check']['findings'],
                         [{'file': 'notes/Ze***l-empty.txt (path)', 'kind': 'private_term'}]
                         if private else [])
        self.assertNotIn(TERM, stdout)

    def test_untracked_empty_private_path_is_blocked(self):
        self.check_empty_addition('untracked', private=True)

    def test_staged_empty_private_path_is_blocked(self):
        self.check_empty_addition('staged', private=True)

    def test_committed_empty_private_path_is_blocked(self):
        self.check_empty_addition('committed', private=True)

    def test_untracked_clean_empty_addition_passes(self):
        self.check_empty_addition('untracked', private=False)

    def test_staged_clean_empty_addition_passes(self):
        self.check_empty_addition('staged', private=False)

    def test_committed_clean_empty_addition_passes(self):
        self.check_empty_addition('committed', private=False)

    def _delete_private_named_file(self, commit_deletion):
        name = f'{TERM}.txt'
        (self.repo / name).write_text('public\n')
        self.commit(self.repo)
        self.git(self.target, 'merge', '--ff-only', 'main')
        self.git(self.target, 'rm', '-f', name)
        if commit_deletion:
            self.commit(self.target)
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['findings'],
                         [{'file': f'{security.mask(TERM)}.txt (path)', 'kind': 'private_term'}])
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, json.dumps(result))

    def test_committed_deletion_of_private_path_blocks(self):
        self._delete_private_named_file(commit_deletion=True)

    def test_staged_deletion_of_private_path_blocks(self):
        self._delete_private_named_file(commit_deletion=False)

    def test_mode_only_change_of_private_path_is_scanned(self):
        name = f'{TERM}.txt'
        (self.repo / name).write_text('public\n')
        self.commit(self.repo)
        self.git(self.target, 'merge', '--ff-only', 'main')
        (self.target / name).chmod(0o755)
        self.commit(self.target)
        diff = self.git(self.target, 'diff', 'main', 'HEAD')
        self.assertIn('old mode', diff)
        self.assertNotIn('@@', diff)
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['findings'],
                         [{'file': f'{security.mask(TERM)}.txt (path)', 'kind': 'private_term'}])
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, json.dumps(result))

    def test_rename_only_to_private_path_is_scanned(self):
        original = (self.target / 'README.md').read_text()
        self.git(self.target, 'mv', 'README.md', f'{TERM}.txt')
        self.commit(self.target)
        self.assertEqual((self.target / f'{TERM}.txt').read_text(), original)
        result, stdout = self.check_json(1)
        blob = json.dumps(result['leak_check']['findings'])
        self.assertIn('(path)', blob)
        self.assertIn(security.mask(TERM), blob)
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, blob)

    def test_untracked_private_term_and_unstaged_key_are_scanned(self):
        (self.target / 'notes.txt').write_text(TERM)
        (self.target / 'README.md').write_text('key = ' + PLANTED_VALUE)
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('notes.txt', stdout)
        self.assertIn('README.md', stdout)
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_default_base_is_merge_base_of_local_origin_head(self):
        base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        (self.repo / 'base_only.txt').write_text('default branch advanced\n')
        self.commit(self.repo)
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/trunk', 'HEAD')
        self.git(self.repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/trunk')
        result, _ = self.check_json(0)
        self.assertEqual(result['base'], base)
        result, _ = self.check_json(0, '--base', 'origin/trunk')
        self.assertEqual(result['base'], self.git(self.repo, 'rev-parse', 'HEAD').strip())

    def test_bad_arguments_return_two(self):
        self.check_json(2, '--base', 'unknown')
        self.check_json(2, '--repo', str(self.root / 'missing'))
        for arg in ('--unknown', '--base'):
            code, stdout, _ = self.invoke('--json', arg)
            self.assertEqual(code, 2)
            self.assertFalse(json.loads(stdout)['ok'])

    def test_malformed_repository_settings_refuse(self):
        for value in (['invalid'], {'test_cmd': 12}):
            with self.subTest(value=value):
                self.settings = value
                self.check_json(2)

    def test_symlink_that_leaves_and_reenters_checkout_refuses(self):
        target = self.root / 'checkout'
        self.git(self.repo, 'worktree', 'move', str(self.target), str(target))
        self.target = target
        (target / 'linked.txt').symlink_to('../checkout/README.md')
        result, _ = self.check_json(2)
        self.assertIn('symlink', result['refused'])

    def test_review_refuses_without_done_check_or_meter(self):
        with (mock.patch.object(handoff, 'meter_percent', return_value=None),
              mock.patch.object(unit_review, 'default_reviewer') as reviewer):
            self.check_json(2, '--review')
            (self.target / 'DONE_CHECK.md').write_text('Every branch is checked.\n')
            self.check_json(2, '--review')
        reviewer.assert_not_called()

    def test_review_refusal_names_git_location_and_config_variables_without_values(self):
        numbered = 'GIT_CONFIG_' + 'KEY_0'
        unpaired = 'GIT_CONFIG_' + 'KEY_7'
        missing_global = str(self.root / 'missing-global-config')
        with mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': missing_global}):
            plain, plain_out = self.check_json(0)
        self.assertNotIn('refused', plain)
        self.assertNotIn(missing_global, plain_out)
        with mock.patch.dict(os.environ, {'GIT_CONFIG_COUNT': 'not-a-count'}):
            self.check_json(0)
        cases = [
            {'GIT_DIR': str(self.root / 'missing-repository')},
            {'GIT_WORK_TREE': str(self.root / 'missing-worktree'), 'GIT_INDEX_FILE': 'missing-index'},
            {'GIT_CONFIG_COUNT': 'not-a-count', numbered: 'fixture.reviewDiagnostic',
             'GIT_CONFIG_VALUE_0': 'synthetic-config-value'},
            {'GIT_CONFIG_GLOBAL': missing_global},
            {unpaired: 'fixture.unpaired', 'GIT_CONFIG_VALUE_7': 'unpaired-value'},
        ]
        for variables in cases:
            with self.subTest(names=tuple(sorted(variables))), mock.patch.dict(os.environ, variables):
                result, stdout = self.check_json(2, '--review')
                self.assertIn('GIT_CONFIG_* overrides', result['refused'])
                listed = result['refused'].rsplit('): ', 1)[-1].split(', ')
                self.assertEqual(listed, sorted(variables))
                for value in variables.values():
                    self.assertNotIn(value, stdout)
                    self.assertNotIn(value, result['refused'])
                code, human, stderr = self.invoke('--review')
                self.assertEqual(code, 2, (human, stderr))
                self.assertEqual(human.splitlines()[0].rsplit('): ', 1)[-1].split(', '), sorted(variables))
                for value in variables.values():
                    self.assertNotIn(value, human)
                    self.assertNotIn(value, stderr)

    def test_review_uses_existing_verdict_and_an_isolated_checkout(self):
        (self.target / 'DONE_CHECK.md').write_text('Every branch is checked.\n')
        (self.target / 'README.md').write_text('new behavior\n')
        self.settings['test_cmd'] = 'echo ok > build.log'
        before = task_dispatch.tree_fingerprint(self.target)
        approve = {'status': 'done', 'text': '{"schema_version":1,"verdict":"approve","notes":"ok"}'}
        cases = [
            (0, approve, False),
            (1, approve, True),
            (1, {'status': 'done', 'text': '{"schema_version":1,"verdict":"reject","notes":"defect"}'}, False),
            (1, {'status': 'done', 'text': 'invalid verdict'}, False),
            (2, {'status': 'unavailable'}, False),
        ]
        for expected, reply, modifies_evidence in cases:
            with self.subTest(expected=expected, reply=reply, modifies_evidence=modifies_evidence):
                def review(name, packet, prompt, policy):
                    self.assertEqual(name, 'claude')
                    scratch = Path(packet['worktree'])
                    self.assertNotEqual(scratch, self.target)
                    self.assertIn('Every branch is checked.', prompt)
                    self.assertIn('+new behavior', prompt)
                    self.assertFalse((scratch / 'build.log').exists())
                    if modifies_evidence:
                        (scratch / 'review-artifact').touch()
                    return reply

                with (mock.patch.object(handoff, 'meter_percent', return_value=10),
                      mock.patch.object(unit_review, 'default_reviewer', side_effect=review)):
                    self.check_json(expected, '--review')
        self.assertEqual(task_dispatch.tree_fingerprint(self.target), before)
        self.assertFalse((self.target / 'review-artifact').exists())

    def test_live_reviewer_parses_fake_claude_stream_instead_of_combined_log(self):
        (self.target / 'DONE_CHECK.md').write_text('Every branch is checked.\n')
        (self.target / 'README.md').write_text('new behavior\n')
        verdict = {'schema_version': 1, 'verdict': 'approve', 'notes': 'looks good'}
        event = json.dumps({'type': 'result', 'result': json.dumps(verdict)})
        forged = json.dumps({**verdict, 'verdict': 'reject'})
        fake = f'import sys; sys.stdin.read(); print({event!r}); print({forged!r}, file=sys.stderr)'
        self.policy['never'] = []
        self.policy['run_task']['commands']['claude'] = [sys.executable, '-c', fake]
        with (mock.patch.object(handoff, 'meter_percent', return_value=10),
              mock.patch.object(selection, 'read_meter', return_value={'meters': {'claude': 10}})):
            result, _ = self.check_json(0, '--review')
        self.assertEqual(result['review']['verdict'], 'approve')


if __name__ == '__main__':
    unittest.main()
