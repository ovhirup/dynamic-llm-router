"""#314: leak scans must not read worktree files through a parent-directory symlink."""

import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import load_policy
from llm_router import cli, job_dispatch, security
from test_task_dispatch import repo


def _load_test_bootstrap():
    name = 'dlr_tests_bootstrap_314'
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


def _quoted_secret_line():
    value = 'Q' * 12
    return '"api_key": "' + value + '"'


class ParentSymlinkLeakScanTests(unittest.TestCase):
    def setUp(self):
        scrub_git_env()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = repo(self.root / 'project')
        self.git(self.repo, 'branch', '-M', 'main')
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        self.secret_outside = _quoted_secret_line() + '\n'

    def git(self, cwd, *args):
        done = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def commit(self, cwd):
        self.git(cwd, 'add', '-A')
        self.git(cwd, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'fixture')

    def _seed_sub_file(self, text='clean index line\n'):
        sub = self.repo / 'sub'
        sub.mkdir(exist_ok=True)
        (sub / 'f.txt').write_text(text)

    def _replace_sub_with_outside_symlink(self):
        sub = self.repo / 'sub'
        backup = self.repo / '_sub_backup'
        if sub.exists() or sub.is_symlink():
            if sub.is_symlink():
                sub.unlink()
            else:
                sub.rename(backup)
        sub.symlink_to(self.outside, target_is_directory=True)

    def _plant_outside_secret_worktree(self):
        (self.outside / 'f.txt').write_text(self.secret_outside)
        self._replace_sub_with_outside_symlink()

    def _worktree_with_tracked_dir(self, ignore):
        """A linked worktree with dir/sub/f.txt committed; `ignore` is the committed .gitignore."""
        target = self.root / 'worktree'
        self.git(self.repo, 'worktree', 'add', '-b', 'feature', str(target))
        (target / '.gitignore').write_text(ignore)
        tracked = target / 'dir' / 'sub'
        tracked.mkdir(parents=True)
        (tracked / 'f.txt').write_text('index line\n')
        self.git(target, 'add', 'dir/sub/f.txt', '.gitignore')
        self.git(target, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'add dir')
        return target

    def _run_check(self, target):
        policy = load_policy()
        policy['run_task']['private_terms_file'] = str(self.root / 'missing-terms.txt')
        settings = {'test_cmd': 'true', 'allow_no_tests': True}
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(cli.config, 'load_policy', return_value=policy),
              mock.patch.object(job_dispatch, 'repo_settings',
                                side_effect=lambda _policy, path: settings if path == self.repo else {}),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            try:
                code = cli.main(['check', '--repo', str(target), '--json'])
            except SystemExit as error:
                code = error.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cached_leak_check_skips_worktree_behind_parent_symlink(self):
        self._seed_sub_file()
        self.commit(self.repo)
        base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        (self.repo / 'sub' / 'f.txt').write_text('staged clean\n')
        self.git(self.repo, 'add', 'sub/f.txt')
        self._plant_outside_secret_worktree()
        result = security.leak_check(self.repo, base, [], None, cached=True)
        self.assertEqual(result, {'status': 'clean', 'findings': [],
                                  'note': 'private terms file missing; secret scan only'})

    def test_scan_tree_skips_worktree_behind_parent_symlink(self):
        self._seed_sub_file()
        self.commit(self.repo)
        self._plant_outside_secret_worktree()
        result = security.scan_tree(self.repo, None)
        self.assertEqual(result['status'], 'clean')
        self.assertEqual(result['findings'], [])

    def test_scan_tree_reports_private_path_behind_parent_symlink(self):
        self._seed_sub_file()
        (self.repo / 'sub' / 'JuniperInternal.txt').write_text('clean index line\n')
        self.commit(self.repo)
        (self.outside / 'JuniperInternal.txt').write_text(self.secret_outside)
        shutil.rmtree(self.repo / 'sub')
        (self.repo / 'sub').symlink_to(self.outside, target_is_directory=True)
        result = security.scan_tree(self.repo, ['JuniperInternal'])
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['findings'], [
            {'file': 'sub/Ju***l.txt (path)', 'kind': 'private_term', 'match': 'Ju***l'},
        ])

    def test_check_staged_loop_skips_secret_behind_in_checkout_parent_symlink(self):
        # The link target is an ignored directory inside the checkout, so the disposable
        # copy succeeds unchanged. The base commit already holds the same line, so the
        # copied worktree adds nothing to the committed or working diffs; only the
        # staged-path re-read through the link can see the planted line.
        (self.repo / '.gitignore').write_text('outside/\n')
        (self.repo / 'dir' / 'sub').mkdir(parents=True)
        (self.repo / 'dir' / 'sub' / 'f.txt').write_text(self.secret_outside)
        self.commit(self.repo)
        target = self.root / 'worktree'
        self.git(self.repo, 'worktree', 'add', '-b', 'feature', str(target))
        (target / 'outside' / 'sub').mkdir(parents=True)
        (target / 'outside' / 'sub' / 'f.txt').write_text(self.secret_outside)
        (target / 'dir' / 'sub' / 'f.txt').write_text('staged clean\n')
        self.git(target, 'add', 'dir/sub/f.txt')
        (target / '.gitignore').write_text('outside/\ndir\n')
        shutil.rmtree(target / 'dir')
        (target / 'dir').symlink_to('outside', target_is_directory=True)
        code, stdout, stderr = self._run_check(target)
        self.assertEqual(code, 0, (stdout, stderr))
        result = json.loads(stdout)
        self.assertTrue(result['ok'])
        self.assertEqual(result['tests']['status'], 'passed')
        self.assertEqual(result['leak_check'], {'status': 'clean', 'findings': [],
                                               'note': 'private terms file missing; secret scan only'})

    def test_check_refuses_tracked_dir_linked_outside_repository(self):
        target = self._worktree_with_tracked_dir('')
        (target / '.gitignore').write_text('dir\n')
        (self.outside / 'sub').mkdir()
        (self.outside / 'sub' / 'f.txt').write_text('outside line\n')
        shutil.rmtree(target / 'dir')
        (target / 'dir').symlink_to(self.outside, target_is_directory=True)
        code, stdout, stderr = self._run_check(target)
        self.assertEqual(code, 2, (stdout, stderr))
        result = json.loads(stdout)
        self.assertFalse(result['ok'])
        self.assertIn('checkout path points outside the repository', result['refused'])

    def test_cached_leak_check_still_scans_staged_blob_through_parent_symlink(self):
        staged_secret = _quoted_secret_line() + '\n'
        self._seed_sub_file('older\n')
        self.commit(self.repo)
        base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        (self.repo / 'sub' / 'f.txt').write_text(staged_secret)
        self.git(self.repo, 'add', 'sub/f.txt')
        (self.outside / 'f.txt').write_text('benign worktree\n')
        self._replace_sub_with_outside_symlink()
        result = security.leak_check(self.repo, base, [], None, cached=True)
        self.assertEqual(result['status'], 'blocked')
        kinds = {item['kind'] for item in result['findings']}
        self.assertIn('quoted_secret', kinds)
        paths = {item['file'].split(':')[0] for item in result['findings']}
        self.assertIn('sub/f.txt', paths)

    def test_cached_leak_check_still_scans_normal_nested_directory(self):
        path = self.repo / 'nested' / 'dir' / 'f.txt'
        path.parent.mkdir(parents=True)
        path.write_text('clean index content\n')
        self.git(self.repo, 'add', 'nested/dir/f.txt')
        base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        path.write_text(_quoted_secret_line() + '\n')
        result = security.leak_check(self.repo, base, [], None, cached=True)
        self.assertEqual(result['status'], 'blocked')
        kinds = {item['kind'] for item in result['findings']}
        self.assertIn('quoted_secret', kinds)


if __name__ == '__main__':
    unittest.main()
