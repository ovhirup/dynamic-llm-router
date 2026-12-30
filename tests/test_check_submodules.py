import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import TERM, load_policy
from llm_router import check as check_mod
from llm_router import cli, handoff, job_dispatch, security, selection, unit_review
import test_check
from test_check import PLANTED_VALUE
from test_task_dispatch import repo


class SubmoduleCheckTests(unittest.TestCase):
    def setUp(self):
        test_check.scrub_git_env()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = repo(self.root / 'project')
        subprocess.run(['git', '-C', str(self.repo), 'branch', '-M', 'main'], check=True)
        self.sub = self._add_submodule('vendor/lib')
        self._assert_parent_gitlink_committed()
        terms = self.root / 'terms.txt'
        terms.write_text(TERM + '\n')
        self.policy = load_policy()
        self.policy['run_task']['private_terms_file'] = str(terms)
        self.settings = {'test_cmd': 'true', 'allow_no_tests': True}
        self.target = self.repo

    def git(self, cwd, *args):
        env = {**os.environ, 'GIT_ALLOW_PROTOCOL': 'file'}
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True,
                              text=True, env=env).stdout

    def commit(self, cwd, message='fixture'):
        self.git(cwd, 'add', '-A')
        if subprocess.run(['git', '-C', str(cwd), 'diff', '--cached', '--quiet']).returncode == 0:
            return
        self.git(cwd, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', message)

    def _assert_parent_gitlink_committed(self):
        row = self.git(self.repo, 'ls-tree', 'HEAD', 'vendor/lib').strip()
        self.assertTrue(row.startswith('160000'), row)
        self.assertIn('.gitmodules', self.git(self.repo, 'ls-tree', '--name-only', 'HEAD').splitlines())
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').strip(), '')

    def _add_submodule(self, path):
        nested = self.root / 'nested-repo'
        repo(nested)
        self.commit(nested, 'sub init')
        self.git(self.repo, 'submodule', 'add', str(nested), path)
        self.commit(self.repo, 'add submodule')
        return self.repo / path

    def _nested_submodule(self, outer, inner_path):
        nested = self.root / 'deep-repo'
        repo(nested)
        self.commit(nested, 'deep init')
        self.git(outer, 'submodule', 'add', str(nested), inner_path)
        self.commit(outer, 'add nested submodule')
        if outer is self.repo:
            self._assert_parent_gitlink_committed()

    def invoke(self, *args):
        stdout = io.StringIO()
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(cli.config, 'load_policy', return_value=self.policy))
        stack.enter_context(mock.patch.object(job_dispatch, 'repo_settings',
                                             side_effect=lambda policy, p: self.settings
                                             if Path(p).resolve() == Path(self.target).resolve() else {}))
        if '--review' not in args:
            stack.enter_context(mock.patch.object(selection, 'select', side_effect=AssertionError('offline')))
            stack.enter_context(mock.patch.object(handoff, 'meter_percent', side_effect=AssertionError('offline')))
            stack.enter_context(mock.patch.object(unit_review, 'default_reviewer', side_effect=AssertionError('offline')))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        with stack:
            try:
                code = cli.main(['check', '--repo', str(self.target), *args])
            except SystemExit as error:
                code = error.code
        return code, stdout.getvalue()

    def check_json(self, expected, *args):
        code, stdout = self.invoke('--json', *args)
        self.assertEqual(code, expected, stdout)
        result = json.loads(stdout)
        self.assertEqual(result['ok'], expected == 0)
        return result, stdout

    def _empty_private_path_in_submodule(self, state):
        name = f'notes/{TERM}-empty.txt'
        (self.sub / 'notes').mkdir()
        (self.sub / name).touch()
        if state == 'staged':
            self.git(self.sub, 'add', name)
        elif state == 'committed':
            self.commit(self.sub, 'empty private path')
        elif state != 'untracked':
            raise AssertionError(state)
        result, stdout = self.check_json(1)
        self.assertEqual(
            result['leak_check']['findings'],
            [{'file': f'vendor/lib/notes/{security.mask(TERM)}-empty.txt (path)', 'kind': 'private_term'}],
        )
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, json.dumps(result))

    def test_untracked_empty_private_path_in_submodule_is_blocked(self):
        self._empty_private_path_in_submodule('untracked')

    def test_staged_empty_private_path_in_submodule_is_blocked(self):
        self._empty_private_path_in_submodule('staged')

    def test_committed_empty_private_path_in_submodule_is_blocked(self):
        self._empty_private_path_in_submodule('committed')

    def test_planted_secret_after_committed_gitlink_blocks_with_empty_parent_diff(self):
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        (self.target / 'vendor' / 'lib' / 'planted.txt').write_text(TERM + '\n')
        result, stdout = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('vendor/lib', json.dumps(result['leak_check']['findings']))
        self.assertNotIn(TERM, stdout)

    def test_secret_in_modified_submodule_file_blocks_check(self):
        (self.target / 'vendor' / 'lib' / 'tracked.txt').write_text('key = ' + PLANTED_VALUE + '\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('vendor/lib', json.dumps(result['leak_check']['findings']))
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_untracked_secret_in_submodule_blocks_check(self):
        (self.target / 'vendor' / 'lib' / 'secret.env').write_text(TERM + '\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(TERM, stdout)

    def test_staged_submodule_secret_blocks_check(self):
        path = self.target / 'vendor' / 'lib' / 'staged.txt'
        path.write_text(TERM + '\n')
        self.git(self.target / 'vendor' / 'lib', 'add', 'staged.txt')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(TERM, stdout)

    def test_nested_submodule_untracked_blocks_after_committed(self):
        self._nested_submodule(self.sub, 'nested/pkg')
        self.commit(self.target, 'bump vendor/lib gitlink for nested')
        (self.target / 'vendor' / 'lib' / 'nested' / 'pkg' / 'leaf.txt').write_text(TERM + '\n')
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        result, _ = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')

    def test_nested_submodule_tracked_blocks_after_committed(self):
        self._nested_submodule(self.sub, 'nested/pkg')
        path = self.target / 'vendor' / 'lib' / 'nested' / 'pkg' / 'tracked.txt'
        path.write_text(TERM + '\n')
        self.commit(self.target / 'vendor' / 'lib' / 'nested' / 'pkg')
        self.commit(self.target, 'bump nested gitlink')
        base = self.git(self.target, 'rev-parse', 'HEAD~1').strip()
        result, _ = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')

    def test_submodule_committed_leak_blocks_vs_parent_base_before_bump(self):
        """Repro D: secret committed inside submodule; parent gitlink bumped."""
        pre_bump = self.git(self.target, 'rev-parse', 'HEAD').strip()
        (self.target / 'vendor' / 'lib' / 'leak.txt').write_text(TERM + '\n')
        self.commit(self.target / 'vendor' / 'lib')
        self.commit(self.target, 'bump submodule gitlink')
        result, stdout = self.check_json(1, '--base', pre_bump)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(TERM, stdout)

    def test_submodule_with_secret_in_history_blocks_on_add(self):
        """Repro E: submodule history already contains a term when added on branch."""
        dirty = self.root / 'dirty-sub'
        repo(dirty)
        (dirty / 'history.txt').write_text(TERM + '\n')
        self.commit(dirty)
        branch = self.root / 'branch-project'
        shutil.copytree(self.repo, branch, symlinks=True)
        subprocess.run(['git', '-C', str(branch), 'checkout', '-qb', 'feature'], check=True)
        env = {**os.environ, 'GIT_ALLOW_PROTOCOL': 'file'}
        subprocess.run(['git', '-C', str(branch), 'submodule', 'add', str(dirty), 'vendor/extra'],
                       check=True, env=env)
        subprocess.run(['git', '-C', str(branch), 'add', '-A'], check=True, env=env)
        subprocess.run(['git', '-C', str(branch), '-c', 'user.name=t', '-c', 'user.email=t@t',
                        'commit', '-qm', 'add dirty submodule'], check=True, env=env)
        pre = subprocess.run(['git', '-C', str(branch), 'rev-parse', 'HEAD~1'],
                             capture_output=True, text=True).stdout.strip()
        self.target = branch
        self.settings = {'test_cmd': 'true', 'allow_no_tests': True}
        result, _ = self.check_json(1, '--base', pre)
        self.assertEqual(result['leak_check']['status'], 'blocked')

    def _binary_secret_payload(self):
        return b'\x00\xff' + b'key = ' + PLANTED_VALUE.encode() + b'\n'

    def test_submodule_working_binary_private_term_requires_text_diff(self):
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        # Modify a tracked file so neither the index nor untracked scans see the term.
        (self.sub / 'README.md').write_bytes(b'\x00' + TERM.encode() + b'\n')
        result, stdout = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn({'file': 'vendor/lib/README.md:1', 'kind': 'private_term'},
                      result['leak_check']['findings'])
        self.assertNotIn(TERM, stdout)

    def test_submodule_staged_binary_private_term_requires_text_diff(self):
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        path = self.sub / 'README.md'
        path.write_bytes(b'\x00' + TERM.encode() + b'\n')
        self.git(self.sub, 'add', 'README.md')
        # The submodule HEAD and worktree are clean; only its index retains the term.
        path.write_text('hello\n')
        result, stdout = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn({'file': 'vendor/lib/README.md:1', 'kind': 'private_term'},
                      result['leak_check']['findings'])
        self.assertNotIn(TERM, stdout)

    def test_submodule_committed_binary_nul_secret_blocks_check(self):
        path = self.target / 'vendor' / 'lib' / 'blob.bin'
        path.write_bytes(self._binary_secret_payload())
        self.commit(self.target / 'vendor' / 'lib')
        base = self.git(self.target, 'rev-parse', 'HEAD~1').strip()
        result, stdout = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('vendor/lib', json.dumps(result['leak_check']['findings']))
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_submodule_staged_binary_nul_secret_blocks_check(self):
        path = self.target / 'vendor' / 'lib' / 'staged.bin'
        path.write_bytes(self._binary_secret_payload())
        self.git(self.target / 'vendor' / 'lib', 'add', 'staged.bin')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(PLANTED_VALUE, stdout)

    def test_submodule_untracked_binary_nul_secret_blocks_check(self):
        path = self.target / 'vendor' / 'lib' / 'secret.bin'
        path.write_bytes(self._binary_secret_payload())
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(PLANTED_VALUE, stdout)

    def _secret_under_submodule_dir(self, dirname, tracked):
        directory = self.sub / dirname
        directory.mkdir()
        (directory / 'x.env').write_text(TERM + '\n')
        if tracked:
            self.commit(self.sub, f'track {dirname}')
        result, stdout = self.check_json(1)
        blob = json.dumps(result['leak_check']['findings'])
        self.assertIn(f'vendor/lib/{dirname}', blob)
        self.assertIn('private_term', blob)
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, blob)

    def test_submodule_tracked_secret_in_build_dir_blocks_check(self):
        self._secret_under_submodule_dir('build', tracked=True)

    def test_submodule_tracked_secret_in_dist_dir_blocks_check(self):
        self._secret_under_submodule_dir('dist', tracked=True)

    def test_submodule_untracked_secret_in_dist_dir_blocks_check(self):
        self._secret_under_submodule_dir('dist', tracked=False)

    def test_submodule_untracked_secret_in_build_dir_blocks_check(self):
        build_dir = self.target / 'vendor' / 'lib' / 'build'
        build_dir.mkdir(parents=True)
        (build_dir / 'x.env').write_text(TERM + '\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('vendor/lib/build', json.dumps(result['leak_check']['findings']))
        self.assertNotIn(TERM, stdout)

    def test_submodule_untracked_over_max_bytes_blocks_only_with_term(self):
        path = self.sub / 'oversized.txt'
        path.write_bytes(b'x' * 1_000_001 + b'\nplain\n')
        self.assertGreater(path.stat().st_size, 1_000_000)
        result, stdout = self.check_json(0)
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertNotIn(TERM, stdout)
        path.write_bytes(b'x' * 1_000_001 + b'\n' + TERM.encode() + b'\n')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        blob = json.dumps(result['leak_check']['findings'])
        self.assertIn('vendor/lib/oversized.txt', blob)
        self.assertIn('private_term', blob)
        self.assertNotIn(TERM, stdout)

    def test_submodule_untracked_symlink_target_term_blocks(self):
        (self.sub / 'alias.txt').symlink_to(f'nested/{TERM}.txt')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        blob = json.dumps(result['leak_check']['findings'])
        self.assertIn('vendor/lib/alias.txt', blob)
        self.assertIn('private_term', blob)
        self.assertNotIn(TERM, stdout)

    def test_submodule_untracked_symlink_path_term_blocks_masked(self):
        (self.sub / f'{TERM}.txt').symlink_to('notes.txt')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        blob = json.dumps(result['leak_check']['findings'])
        self.assertIn('vendor/lib/', blob)
        self.assertIn('(path)', blob)
        self.assertIn(security.mask(TERM), blob)
        self.assertNotIn(TERM, stdout)
        self.assertTrue(any(item['kind'] == 'private_term' for item in result['leak_check']['findings']))

    def test_submodule_untracked_symlink_is_not_read_through(self):
        (self.sub / '.gitignore').write_text('ignored-payload.txt\nsecret-tree/\n')
        (self.sub / 'ignored-payload.txt').write_text(TERM + '\n')
        (self.sub / 'alias.txt').symlink_to('ignored-payload.txt')
        tree = self.sub / 'secret-tree'
        tree.mkdir()
        (tree / 'payload.txt').write_text(TERM + '\n')
        (self.sub / 'linked-tree').symlink_to('secret-tree', target_is_directory=True)
        result, stdout = self.check_json(0)
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertNotIn(TERM, stdout)

    def test_submodule_symlink_outside_checkout_is_not_followed(self):
        outside = self.root / 'outside-secret.txt'
        outside.write_text(TERM + '\n')
        (self.sub / 'escape.txt').symlink_to(outside)
        result, stdout = self.check_json(2)
        self.assertIn('symlink', result['refused'])
        self.assertIsNone(result['leak_check'])
        self.assertNotIn(TERM, stdout)

    def test_populated_submodule_scan_refusal_is_before_tests(self):
        marker = self.root / 'tests-ran'
        self.settings['test_cmd'] = f'touch {marker}'
        (self.target / 'DONE_CHECK.md').write_text('Every branch is checked.\n')
        original = security.leak_check

        def flaky(*args, **kwargs):
            if Path(args[0]).resolve() == Path(self.sub).resolve():
                return {'status': 'error', 'error': 'OSError', 'findings': []}
            return original(*args, **kwargs)

        with mock.patch.object(security, 'leak_check', side_effect=flaky):
            result, stdout = self.check_json(2, '--review')
        self.assertIn('submodule leak scan failed for vendor/lib', result['refused'])
        self.assertIsNone(result['tests'])
        self.assertIsNone(result['review'])
        self.assertFalse(marker.exists())
        self.assertNotIn(TERM, stdout)

    def test_removed_submodule_does_not_need_initialization(self):
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        self.git(self.target, 'rm', '-rf', 'vendor/lib')
        gitmodules = self.target / '.gitmodules'
        if gitmodules.exists():
            gitmodules.unlink()
        self.commit(self.target, 'remove submodule')
        (self.target / 'notes.txt').write_text(TERM + '\n')
        result, stdout = self.check_json(1, '--base', base)
        self.assertNotIn('refused', result)
        self.assertIsNotNone(result['tests'])
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertIn('notes.txt:1', [item['file'] for item in result['leak_check']['findings']])
        self.assertNotIn('not initialized', stdout)
        self.assertNotIn(TERM, stdout)

    def test_uninitialized_head_submodule_still_refuses(self):
        marker = self.root / 'tests-ran'
        self.settings['test_cmd'] = f'touch {marker}'
        shutil.rmtree(self.sub)
        result, stdout = self.check_json(2)
        self.assertIn('not initialized', result['refused'])
        self.assertIn('vendor/lib', result['refused'])
        self.assertIsNone(result['tests'])
        self.assertIsNone(result['review'])
        self.assertFalse(marker.exists())
        self.assertNotIn(TERM, stdout)

    def test_submodule_term_reported_once_with_prefix(self):
        (self.sub / 'planted.txt').write_text(TERM + '\n')
        self.git(self.sub, 'add', 'planted.txt')
        result, stdout = self.check_json(1)
        self.assertEqual(result['leak_check']['findings'],
                         [{'file': 'vendor/lib/planted.txt:1', 'kind': 'private_term'}])
        self.assertNotIn(TERM, stdout)
        code, human = self.invoke()
        self.assertEqual(code, 1, human)
        planted = [line for line in human.splitlines() if 'planted.txt' in line]
        self.assertEqual(planted, ['vendor/lib/planted.txt:1 (private_term)'])
        self.assertNotIn(TERM, human)

    def test_submodule_roots_computed_once(self):
        calls = {'n': 0}
        original = check_mod._submodule_roots_for_evidence

        def counting(*args, **kwargs):
            calls['n'] += 1
            return original(*args, **kwargs)

        with mock.patch.object(check_mod, '_submodule_roots_for_evidence', side_effect=counting):
            self.check_json(0)
        self.assertEqual(calls['n'], 1)

    def test_unrelated_submodule_readded_at_same_path_refuses(self):
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        self.git(self.target, 'rm', '-r', 'vendor/lib')
        modules = self.target / '.git' / 'modules'
        if modules.exists():
            shutil.rmtree(modules)
        other = self.root / 'unrelated'
        other.mkdir()
        self.git(other, 'init', '-q', '-b', 'main')
        (other / 'readme.md').write_text(TERM + '\n')
        self.commit(other, 'unrelated')
        self.git(self.target, 'submodule', 'add', '--force', str(other), 'vendor/lib')
        self.commit(self.target, 're-add submodule')
        result, stdout = self.check_json(2, '--base', base)
        self.assertIn('submodule base commit unavailable for vendor/lib', result['refused'])
        self.assertIsNone(result['tests'])
        self.assertNotIn(TERM, stdout)

    def _gitlink_sha(self, treeish, path):
        row = self.git(self.target, 'ls-tree', treeish, path).strip()
        meta = row.split('\t', 1)[0]
        parts = meta.split()
        self.assertEqual(parts[0], '160000', row)
        return parts[-1]

    def _readd_unrelated_submodule_p5_probe(self, *, remove_git_modules):
        readme = self.sub / 'README.md'
        if readme.exists():
            readme.unlink()
            self.commit(self.sub, 'drop README before p5 re-add')
            self.commit(self.target, 'bump vendor/lib for p5 re-add')
        base = self.git(self.target, 'rev-parse', 'HEAD').strip()
        original_head = self.git(self.sub, 'rev-parse', 'HEAD').strip()
        self.git(self.target, 'rm', '-r', 'vendor/lib')
        if remove_git_modules:
            modules = self.target / '.git' / 'modules'
            if modules.exists():
                shutil.rmtree(modules)
        other = self.root / 'unrelated'
        other.mkdir()
        self.git(other, 'init', '-q', '-b', 'main')
        (other / 'readme.md').write_text(TERM + '\n')
        self.commit(other, 'unrelated')
        other_commit = self.git(other, 'rev-parse', 'HEAD').strip()
        self.git(self.target, 'submodule', 'add', '--force', str(other), 'vendor/lib')
        self.commit(self.target, 're-add submodule')
        return base, original_head, other, other_commit

    def test_p5_readd_base_present_unrelated_readme_checked_out_blocks(self):
        """P5 (#304): recorded base commit in the store blocks when unrelated readme.md is checked out."""
        base, _original_head, other, other_commit = self._readd_unrelated_submodule_p5_probe(
            remove_git_modules=False,
        )
        sub = self.target / 'vendor/lib'
        self.git(sub, 'remote', 'add', 'planted', str(other))
        self.git(sub, 'fetch', 'planted')
        self.git(sub, 'checkout', '--detach', other_commit)
        self.assertEqual(self.git(sub, 'rev-parse', 'HEAD').strip(), other_commit)
        recorded_sha = self._gitlink_sha(base, 'vendor/lib')
        self.assertEqual(
            subprocess.run(['git', '-C', str(sub), 'cat-file', '-e', f'{recorded_sha}^{{commit}}'],
                           env={**os.environ, 'GIT_ALLOW_PROTOCOL': 'file'}).returncode,
            0,
        )
        self.assertIn(TERM, (sub / 'readme.md').read_text())
        result, stdout = self.check_json(1, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertEqual(
            result['leak_check']['findings'],
            [{'file': 'vendor/lib/readme.md:1', 'kind': 'private_term'}],
        )
        self.assertNotIn(TERM, stdout)

    def test_p5_readd_force_reuses_stored_module_repo_keeps_original_head(self):
        """P5 (#304): force re-add reuses `.git/modules`; checkout stays on the original submodule HEAD."""
        base, original_head, _other, other_commit = self._readd_unrelated_submodule_p5_probe(
            remove_git_modules=False,
        )
        sub = self.target / 'vendor/lib'
        self.assertNotEqual(original_head, other_commit)
        self.assertEqual(self.git(sub, 'rev-parse', 'HEAD').strip(), original_head)
        result, stdout = self.check_json(0, '--base', base)
        self.assertEqual(result['leak_check']['status'], 'clean')
        self.assertEqual(result['leak_check']['findings'], [])
        self.assertNotIn(TERM, stdout)

    def test_submodule_change_reaches_review_packet(self):
        (self.target / 'DONE_CHECK.md').write_text('Every branch is checked.\n')
        (self.sub / 'README.md').write_text('sub change\n')
        self.git(self.sub, 'add', 'README.md')
        stored = {}

        def review(name, packet, prompt, policy):
            stored['prompt'] = prompt
            return {'status': 'done', 'text': '{"schema_version":1,"verdict":"approve","notes":"ok"}'}

        with (mock.patch.object(handoff, 'meter_percent', return_value=10),
              mock.patch.object(unit_review, 'default_reviewer', side_effect=review)):
            self.check_json(0, '--review')
        self.assertIn('# Submodule vendor/lib', stored['prompt'])
        self.assertIn('+sub change', stored['prompt'])

    def _streams(self, *args):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code, stdout = self.invoke(*args)
        return code, stdout, stderr.getvalue()

    def _assert_term_absent(self, *chunks):
        combined = '\n'.join(chunks).lower()
        self.assertNotIn(TERM.lower(), combined)

    def _assert_masked_block(self, expected):
        code, stdout, stderr = self._streams('--json')
        self.assertEqual(code, 1, stdout)
        result = json.loads(stdout)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertEqual(len(result['leak_check']['findings']), len(expected))
        self.assertEqual(result['leak_check']['findings'], expected)
        self._assert_term_absent(stdout, stderr)
        code, human, human_err = self._streams()
        self.assertEqual(code, 1, human)
        self._assert_term_absent(human, human_err)
        printed = [line for line in human.splitlines() if line.endswith('(private_term)')]
        self.assertEqual(len(printed), len(expected))

    def test_term_named_file_in_submodule_masks_location(self):
        name = f'notes/{TERM}.txt'
        (self.sub / 'notes').mkdir()
        (self.sub / name).write_text(TERM + '\n')
        masked = f'vendor/lib/notes/{security.mask(TERM)}.txt'
        self._assert_masked_block([
            {'file': f'{masked} (path)', 'kind': 'private_term'},
            {'file': f'{masked}:1', 'kind': 'private_term'},
        ])

    def test_submodule_mounted_at_term_path_masks_location(self):
        path = f'vendor/{TERM}'
        nested = self.root / 'mounted-repo'
        repo(nested)
        self.git(self.repo, 'submodule', 'add', str(nested), path)
        self.commit(self.repo, 'add mounted submodule')
        (self.repo / path / 'k.txt').write_text(TERM + '\n')
        self._assert_masked_block([
            {'file': f'vendor/{security.mask(TERM)}/k.txt:1', 'kind': 'private_term'},
        ])

    def test_submodule_leak_check_error_refuses(self):
        original = security.leak_check

        def flaky(*args, **kwargs):
            if Path(args[0]).resolve() == Path(self.sub).resolve():
                return {'status': 'error', 'error': 'OSError', 'findings': []}
            return original(*args, **kwargs)

        with mock.patch.object(security, 'leak_check', side_effect=flaky):
            result, _ = self.check_json(2)
        self.assertIn('refused', result)
        self.assertIn('submodule leak scan failed', result['refused'])


class SubmoduleProbeTests(SubmoduleCheckTests):
    """Eight-scenario reviewer probe; extends SubmoduleCheckTests."""

    def test_top_level_modified(self):
        self.test_secret_in_modified_submodule_file_blocks_check()

    def test_top_level_untracked(self):
        self.test_untracked_secret_in_submodule_blocks_check()

    def test_top_level_staged(self):
        self.test_staged_submodule_secret_blocks_check()

    def test_nested_untracked(self):
        self.test_nested_submodule_untracked_blocks_after_committed()

    def test_nested_tracked(self):
        self.test_nested_submodule_tracked_blocks_after_committed()

    def test_repro_d(self):
        self.test_submodule_committed_leak_blocks_vs_parent_base_before_bump()

    def test_repro_e(self):
        self.test_submodule_with_secret_in_history_blocks_on_add()


if __name__ == '__main__':
    unittest.main()
