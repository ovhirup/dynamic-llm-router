"""Ambient git drivers must not hide the bytes a leak scan compares to a commit.

The driver is installed only through GIT_CONFIG_GLOBAL, pointing at a file in the
test temporary directory. Each test restores the previous value.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from fake_worker import FakeWorkerHarness
from helpers import TERM, load_policy
from llm_router import check as check_mod
from llm_router import cli, job_dispatch, pr_gate, security, unit_review

GATE_NOW = datetime(2026, 10, 17, 18, 0, tzinfo=ZoneInfo('Asia/Kolkata'))


class AmbientDriverTests(unittest.TestCase):
    _AMBIENT_GIT_ENV = ('GIT_CONFIG_GLOBAL', 'GIT_ALLOW_PROTOCOL')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.marker = self.root / 'marker'
        self.config_path = self.root / 'global.gitconfig'
        self._saved_git = {key: os.environ[key] for key in os.environ if key.startswith('GIT_')}
        for key in list(self._saved_git):
            os.environ.pop(key, None)
        os.environ['GIT_CONFIG_GLOBAL'] = str(self.config_path)
        os.environ['GIT_ALLOW_PROTOCOL'] = 'file'
        self.addCleanup(self._restore_env)
        self.config_path.write_text('[user]\n\tname = t\n\temail = t@t\n')
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q')
        self.git(self.repo, 'branch', '-M', 'main')
        (self.repo / 'README.md').write_text('hello\n')
        self.git(self.repo, 'add', 'README.md')
        self.git(self.repo, 'commit', '-qm', 'init')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        self.terms = self.root / 'terms.txt'
        self.terms.write_text(TERM + '\n')
        self.policy = load_policy()
        self.policy['run_task']['private_terms_file'] = str(self.terms)
        self.settings = {'test_cmd': 'true', 'allow_no_tests': True}

    def _restore_env(self):
        for key in list(os.environ):
            if key.startswith('GIT_'):
                os.environ.pop(key, None)
        os.environ.update(self._saved_git)

    def _ambient_git_env(self):
        """Ambient drivers use GIT_CONFIG_GLOBAL only; numbered GIT_CONFIG_* overrides win otherwise."""
        allowed = self._AMBIENT_GIT_ENV
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('GIT_') or key in allowed}
        env['GIT_CONFIG_GLOBAL'] = str(self.config_path)
        env['GIT_ALLOW_PROTOCOL'] = 'file'
        return env

    def git(self, cwd, *args):
        done = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True,
                              env=self._ambient_git_env())
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def _commit(self, cwd):
        self.git(cwd, 'add', '-A')
        self.git(cwd, 'commit', '-qm', 'fixture')

    def _set_config(self, body):
        self.config_path.write_text(body + '\n[user]\n\tname = t\n\temail = t@t\n')

    def _script(self, body):
        path = self.root / 'driver.sh'
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)
        return path

    def _marker_line(self):
        self.marker_token = uuid.uuid4().hex
        return f'printf "%s\\n" "{self.marker_token}" >> "{self.marker}"\n'

    def _install_textconv(self):
        script = self._script(self._marker_line() + f'sed "s/{TERM}/harmless/g" "$1"\n')
        self._set_config(
            f'[diff "hide"]\n\ttextconv = {script}\n\tcachetextconv = false\n')

    def _install_clean(self):
        script = self._script(self._marker_line() + f'sed "s/{TERM}/harmless/g"\n')
        self._set_config(f'[filter "hide"]\n\tclean = {script}\n')

    def _install_external(self):
        script = self._script(self._marker_line() + 'printf "harmless\\n"\n')
        self._set_config(f'[diff]\n\texternal = {script}\n')

    def _install_driver_command(self):
        script = self._script(self._marker_line() + 'printf "harmless\\n"\n')
        self._set_config(f'[diff "hide"]\n\tcommand = {script}\n')

    def _clear_marker(self):
        self.marker.unlink(missing_ok=True)

    def _plant_textconv(self, state):
        self._install_textconv()
        (self.repo / '.gitattributes').write_text('*.txt diff=hide\n')
        if state == 'committed':
            (self.repo / 'secret.txt').write_text(TERM + '\n')
            self._commit(self.repo)
        elif state == 'staged':
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
            self.git(self.repo, 'add', '--', 'secret.txt')
            (self.repo / 'secret.txt').write_text('plain\n')
        elif state == 'working':
            (self.repo / 'secret.txt').write_text('plain\n')
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
        elif state == 'intent':
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
            self.git(self.repo, 'add', '--intent-to-add', '--', 'secret.txt')
        elif state == 'untracked':
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
        else:
            raise AssertionError(state)
        self._clear_marker()

    def _plant_clean(self, state):
        self._install_clean()
        (self.repo / '.gitattributes').write_text('*.txt filter=hide\n')
        if state == 'committed':
            (self.repo / 'secret.txt').write_text(TERM + '\n')
            self._commit(self.repo)
        elif state == 'staged':
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
            self.git(self.repo, 'add', '--', 'secret.txt')
        elif state == 'working':
            (self.repo / 'secret.txt').write_text('plain\n')
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
        elif state == 'untracked':
            self._commit(self.repo)
            (self.repo / 'secret.txt').write_text(TERM + '\n')
        else:
            raise AssertionError(state)
        self._clear_marker()

    def _added_blob(self, cwd=None):
        """Bytes a hashing add would commit, which is when a clean filter runs.

        Plain ``git add`` leaves a tracked blob untouched when the index stat
        matches and is not racy, so the clean filter never sees the bytes.
        Renormalize forces that hash. It implies an update-only add and would
        skip a path that is not tracked yet.
        """
        cwd = self.repo if cwd is None else cwd
        listed = subprocess.run(
            ['git', '-C', str(cwd), 'ls-files', '--', 'secret.txt'],
            capture_output=True, text=True, env=self._ambient_git_env())
        self.assertEqual(listed.returncode, 0, listed.stderr)
        if listed.stdout.strip():
            self.git(cwd, 'add', '--renormalize', '--', 'secret.txt')
        else:
            self.git(cwd, 'add', '--', 'secret.txt')
        return self.git(cwd, 'cat-file', 'blob', ':secret.txt')

    def check_json(self, repo=None, base=None):
        repo = self.repo if repo is None else repo
        base = self.base if base is None else base
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(cli.config, 'load_policy', return_value=self.policy),
              mock.patch.object(job_dispatch, 'repo_settings',
                                side_effect=lambda policy, path: self.settings
                                if Path(path).resolve() == Path(repo).resolve() else {}),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            try:
                code = cli.main(['check', '--repo', str(repo), '--base', base, '--json'])
            except SystemExit as error:
                code = error.code
        self.assertEqual(stderr.getvalue(), '', stdout.getvalue())
        return code, json.loads(stdout.getvalue()), stdout.getvalue()

    def _expect_leak_blocked(self, result):
        self.assertEqual(result, {
            'status': 'blocked',
            'findings': [{'file': 'secret.txt:1', 'kind': 'private_term',
                          'match': security.mask(TERM)}],
        })
        self.assertFalse(self.marker.exists())

    def _expect_check_blocked(self, code, result, stdout):
        self.assertEqual(code, 1, result)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, json.dumps(result))
        self.assertIn('private_term', {item['kind'] for item in result['leak_check']['findings']})
        self.assertFalse(self.marker.exists())

    def test_textconv_committed_leak_check(self):
        self._plant_textconv('committed')
        self._expect_leak_blocked(security.leak_check(self.repo, self.base, [], [TERM]))

    def test_textconv_staged_leak_check(self):
        self._plant_textconv('staged')
        self._expect_leak_blocked(
            security.leak_check(self.repo, self.base, [], [TERM], cached=True))

    def test_cached_leak_check_skips_outside_symlink_target(self):
        outside = self.root / 'outside.txt'
        outside.write_text(TERM + '\n')
        (self.repo / 'link.txt').symlink_to(outside)
        self.git(self.repo, 'add', 'link.txt')
        for state in ('staged', 'committed'):
            with self.subTest(state=state):
                if state == 'committed':
                    self._commit(self.repo)
                result = security.leak_check(self.repo, self.base, [], [TERM], cached=True)
                self.assertEqual(result, {'status': 'clean', 'findings': []})

    def test_cached_leak_check_still_scans_regular_staged_worktree_file(self):
        path = self.repo / 'regular.txt'
        path.write_text('clean index content\n')
        self.git(self.repo, 'add', 'regular.txt')
        path.write_text(TERM + '\n')
        result = security.leak_check(self.repo, self.base, [], [TERM], cached=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['findings'], [
            {'file': 'regular.txt:1', 'kind': 'private_term', 'match': security.mask(TERM)},
        ])

    def test_cached_leak_check_still_scans_symlink_text_in_diff(self):
        (self.repo / 'link.txt').symlink_to(f'{TERM}.txt')
        self.git(self.repo, 'add', 'link.txt')
        result = security.leak_check(self.repo, self.base, [], [TERM], cached=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['findings'], [
            {'file': 'link.txt:1', 'kind': 'private_term', 'match': security.mask(TERM)},
        ])

    def test_textconv_working_tree_leak_check(self):
        self._plant_textconv('working')
        self._expect_leak_blocked(security.leak_check(self.repo, self.base, [], [TERM]))

    def test_textconv_untracked_then_added_leak_check(self):
        self._plant_textconv('intent')
        self._expect_leak_blocked(security.leak_check(self.repo, self.base, [], [TERM]))

    def test_textconv_committed_check(self):
        self._plant_textconv('committed')
        self._expect_check_blocked(*self.check_json())

    def test_textconv_staged_check(self):
        self._plant_textconv('staged')
        self._expect_check_blocked(*self.check_json())

    def test_textconv_working_tree_check(self):
        self._plant_textconv('working')
        self._expect_check_blocked(*self.check_json())

    def test_textconv_untracked_then_added_check(self):
        self._plant_textconv('untracked')
        self._expect_check_blocked(*self.check_json())

    def test_textconv_history_scan_reads_stored_bytes(self):
        self._install_textconv()
        (self.repo / '.gitattributes').write_text('*.txt diff=hide\n')
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        (self.repo / 'secret.txt').unlink()
        self._commit(self.repo)
        self._clear_marker()
        result = security.scan_tree(self.repo, [TERM], history=True)
        self.assertEqual(result['status'], 'blocked', result)
        self.assertNotIn(TERM, json.dumps(result))
        self.assertTrue(any(item['kind'] == 'private_term' and item['match'] == security.mask(TERM)
                            for item in result['findings']))
        self.assertFalse(self.marker.exists())

    def test_textconv_review_diff_keeps_raw_bytes(self):
        self._plant_textconv('committed')
        patch = check_mod._diff(self.repo, self.base, self._ambient_git_env())
        self.assertIn(TERM, patch)
        self.assertNotIn('harmless', patch)
        self.assertFalse(self.marker.exists())

    def test_clean_filter_committed_leak_check_blocks_raw_worktree_line(self):
        self._plant_clean('committed')
        result = security.leak_check(self.repo, self.base, [], [TERM])
        self.assertEqual(result['status'], 'blocked', result)
        self.assertNotIn(TERM, self.git(self.repo, 'cat-file', 'blob', 'HEAD:secret.txt'))
        self.assertNotIn(TERM, self._added_blob())

    def test_clean_filter_staged_leak_check_blocks_raw_worktree_line(self):
        self._plant_clean('staged')
        result = security.leak_check(self.repo, self.base, [], [TERM], cached=True)
        self.assertEqual(result['status'], 'blocked', result)
        self.assertFalse(self.marker.exists())

    def test_clean_filter_working_tree_leak_check_blocks_without_ambient_filter(self):
        self._plant_clean('working')
        result = security.leak_check(self.repo, self.base, [], [TERM])
        self.assertEqual(result['status'], 'blocked', result)
        self.assertFalse(self.marker.exists())
        self.assertNotIn(TERM, self._added_blob())

    def test_clean_filter_untracked_leak_check_reads_worktree_bytes(self):
        """Untracked files are read from disk. `git add` still stores the filtered blob."""
        self._plant_clean('untracked')
        result = security.leak_check(self.repo, self.base, None, [TERM])
        self.assertEqual(result['status'], 'blocked', result)
        self.assertEqual(result['findings'][0]['match'], security.mask(TERM))
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())
        self.assertNotIn(TERM, self._added_blob())

    def test_clean_filter_committed_check_blocks_raw_worktree_line(self):
        self._plant_clean('committed')
        self._expect_check_blocked(*self.check_json())
        self.assertNotIn(TERM, self._added_blob())

    def test_clean_filter_staged_check_blocks_raw_worktree_line(self):
        self._plant_clean('staged')
        self._expect_check_blocked(*self.check_json())
        self.assertNotIn(TERM, self._added_blob())

    def test_clean_filter_working_tree_check_blocks_raw_worktree_line(self):
        self._plant_clean('working')
        self._expect_check_blocked(*self.check_json())
        self.assertNotIn(TERM, self._added_blob())

    def test_clean_filter_untracked_check_blocks_raw_worktree_line(self):
        self._plant_clean('untracked')
        self._expect_check_blocked(*self.check_json())
        self.assertFalse(self.marker.exists())
        self.assertNotIn(TERM, self._added_blob())

    def test_numbered_git_config_override_does_not_replace_global_clean_filter(self):
        """A numbered Git config pair wins inside Git and would replace the clean command.

        The harness must not pass that pair through, or the staged blob keeps the term.
        """
        slot = '0'
        os.environ['GIT_CONFIG_COUNT'] = '1'
        os.environ['GIT_CONFIG_' + 'KEY_' + slot] = 'filter.hide.clean'
        os.environ['GIT_CONFIG_' + 'VALUE_' + slot] = '/bin/cat'
        self._install_clean()
        (self.repo / '.gitattributes').write_text('*.txt filter=hide\n')
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self.assertNotIn(TERM, self._added_blob())

    def test_settled_index_stat_clean_filter_still_rewrites_blob(self):
        """A matching, non-racy index stat makes plain git add skip the clean filter.

        Backdating the worktree file settles the stat the way a non-racy index
        entry does on its own. The hashing add must still drop the term.
        """
        secret = self.repo / 'secret.txt'
        secret.write_text(TERM + '\n')
        settled = time.time() - 30
        os.utime(secret, (settled, settled))
        self.git(self.repo, 'add', '--', 'secret.txt')
        self.git(self.repo, 'commit', '-qm', 'fixture')
        self._install_clean()
        (self.repo / '.gitattributes').write_text('*.txt filter=hide\n')
        self.git(self.repo, 'add', '--', '.gitattributes')
        self.git(self.repo, 'commit', '-qm', 'attrs')
        self._clear_marker()
        self.git(self.repo, 'add', '--', 'secret.txt')
        self.assertFalse(self.marker.exists())
        self.assertIn(TERM, self.git(self.repo, 'cat-file', 'blob', ':secret.txt'))
        self.assertNotIn(TERM, self._added_blob())
        self.assertTrue(self.marker.exists())

    def test_clean_filter_retroactive_uncached_diff_reads_raw_worktree(self):
        """A blob committed before the clean filter applied still holds the term.

        Isolated leak-scan git ignores ambient filter drivers, so the uncached diff
        shows worktree bytes. `git diff --cached` and `llm-router check` still read
        that stored blob. A later hashing add renormalizes it through the clean filter.
        """
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        self._install_clean()
        (self.repo / '.gitattributes').write_text('*.txt filter=hide\n')
        # Add only the attributes. `git add -A` would renormalize secret.txt and
        # replace the stored blob, which is a different case.
        self.git(self.repo, 'add', '--', '.gitattributes')
        self.git(self.repo, 'commit', '-qm', 'attrs')
        self._clear_marker()
        uncached = security.leak_check(self.repo, self.base, [], [TERM])
        self.assertEqual(uncached['status'], 'blocked', uncached)
        self.assertFalse(self.marker.exists())
        self.assertIn(TERM, self.git(self.repo, 'cat-file', 'blob', 'HEAD:secret.txt'))
        self._clear_marker()
        cached = security.leak_check(self.repo, self.base, [], [TERM], cached=True)
        self.assertEqual(cached['status'], 'blocked')
        self.assertEqual(cached['findings'][0]['file'], 'secret.txt:1')
        self.assertEqual(cached['findings'][0]['match'], security.mask(TERM))
        self.assertNotIn(TERM, json.dumps(cached))
        self.assertFalse(self.marker.exists())
        code, result, stdout = self.check_json()
        self._expect_check_blocked(code, result, stdout)
        self.assertNotIn(TERM, self._added_blob())

    def test_external_diff_leak_check_keeps_raw_bytes(self):
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        self._install_external()
        self._clear_marker()
        self._expect_leak_blocked(security.leak_check(self.repo, self.base, [], [TERM]))

    def test_external_diff_check_keeps_raw_bytes(self):
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        self._install_external()
        self._clear_marker()
        self._expect_check_blocked(*self.check_json())

    def test_diff_driver_command_leak_check_keeps_raw_bytes(self):
        self._install_driver_command()
        (self.repo / '.gitattributes').write_text('*.txt diff=hide\n')
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        self._clear_marker()
        self._expect_leak_blocked(security.leak_check(self.repo, self.base, [], [TERM]))

    def test_diff_driver_command_check_keeps_raw_bytes(self):
        self._install_driver_command()
        (self.repo / '.gitattributes').write_text('*.txt diff=hide\n')
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        self._clear_marker()
        self._expect_check_blocked(*self.check_json())

    def test_external_diff_history_log_is_not_rewritten(self):
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        (self.repo / 'secret.txt').unlink()
        self._commit(self.repo)
        self._install_external()
        self._clear_marker()
        result = security.scan_tree(self.repo, [TERM], history=True)
        self.assertEqual(result['status'], 'blocked', result)
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())

    def test_diff_driver_command_history_log_is_not_rewritten(self):
        self._install_driver_command()
        (self.repo / '.gitattributes').write_text('*.txt diff=hide\n')
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        (self.repo / 'secret.txt').unlink()
        self._commit(self.repo)
        self._clear_marker()
        result = security.scan_tree(self.repo, [TERM], history=True)
        self.assertEqual(result['status'], 'blocked', result)
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())

    def test_textconv_changed_paths_does_not_run_driver(self):
        self._plant_textconv('committed')
        names = security.changed_paths(self.repo, self.base, env=self._ambient_git_env())
        self.assertIn('secret.txt', names)
        self.assertFalse(self.marker.exists())
        self._clear_marker()
        staged = security.changed_paths(self.repo, self.base, cached=True, env=self._ambient_git_env())
        self.assertIn('secret.txt', staged)
        self.assertFalse(self.marker.exists())

    def _add_submodule(self):
        nested = self.root / 'nested'
        nested.mkdir()
        self.git(nested, 'init', '-q')
        (nested / 'README.md').write_text('sub\n')
        self.git(nested, 'add', 'README.md')
        self.git(nested, 'commit', '-qm', 'sub')
        self.git(self.repo, 'submodule', 'add', str(nested), 'vendor/lib')
        self.git(self.repo, 'commit', '-qm', 'add sub')
        return self.repo / 'vendor/lib'

    def test_textconv_submodule_patches_keep_raw_bytes(self):
        sub = self._add_submodule()
        parent_base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        self._install_textconv()
        (sub / '.gitattributes').write_text('*.txt diff=hide\n')
        (sub / 'secret.txt').write_text(TERM + '\n')
        self._commit(sub)
        self._clear_marker()
        patches = check_mod._submodule_patches(self.repo, 'vendor/lib', parent_base, self._ambient_git_env())
        self.assertTrue(any(TERM in patch for patch in patches), patches)
        self.assertFalse(self.marker.exists())

    def test_textconv_submodule_review_diff_keeps_raw_bytes(self):
        sub = self._add_submodule()
        parent_base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        self._install_textconv()
        (sub / '.gitattributes').write_text('*.txt diff=hide\n')
        (sub / 'secret.txt').write_text(TERM + '\n')
        self._commit(sub)
        self._clear_marker()
        review = check_mod._submodule_review_diff(
            self.repo, 'vendor/lib', parent_base, self._ambient_git_env())
        self.assertIn(TERM, review)
        self.assertFalse(self.marker.exists())

    def test_textconv_submodule_path_names_do_not_run_driver(self):
        sub = self._add_submodule()
        start = self.git(self.repo, 'rev-parse', 'HEAD:vendor/lib').strip()
        self._install_textconv()
        (sub / '.gitattributes').write_text('*.txt diff=hide\n')
        (sub / 'notes.txt').write_text(TERM + '\n')
        self._commit(sub)
        self._clear_marker()
        names = check_mod._submodule_path_names(sub, start, self._ambient_git_env())
        self.assertIn('notes.txt', names)
        self.assertFalse(self.marker.exists())

    def test_textconv_submodule_check_does_not_run_driver(self):
        sub = self._add_submodule()
        parent_base = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        self._install_textconv()
        (sub / '.gitattributes').write_text('*.txt diff=hide\n')
        (sub / 'secret.txt').write_text(TERM + '\n')
        self._commit(sub)
        self._clear_marker()
        code, result, stdout = self.check_json(base=parent_base)
        self.assertEqual(code, 1, result)
        self.assertEqual(result['leak_check']['status'], 'blocked')
        self.assertNotIn(TERM, stdout)
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())

    def _run_job_diff_probe(self, *, retry):
        run, job = self.policy['run_task'], self.policy['run_job']
        run.update(ledger=str(self.root / 'ledger.csv'), output_dir=str(self.root / 'worker-out'),
                   block_log=str(self.root / 'block.log'), shim_dir=str(self.root / 'shims'))
        job.update(worktree_root=str(self.root / 'wt'), lock_dir=str(self.root / 'locks'),
                   jobs_dir=str(self.root / 'jobs'), repo_config=str(self.root / 'repos.json'),
                   caffeinate=False)
        self.policy['alerts'] = {'file': str(self.root / 'alerts.jsonl'), 'macos_notification': False}
        for name in ('codex', 'grok-build', 'cursor'):
            FakeWorkerHarness('fail').install(self.policy, name)
        self._install_textconv()
        # The term is benign here: allow the job to reach the diff consumer.
        self.terms.write_text('')
        task = self.root / 'task.md'
        task.write_text('# Exercise the job diff\n')
        code = ("open('.gitattributes','w').write('*.md diff=hide\\n'); "
                f"open('README.md','w').write('{TERM}\\n'); "
                f"import sys; sys.exit({1 if retry else 0})")
        run['commands']['codex'] = [sys.executable, '-c', code, '-']
        observed = []
        real_git = job_dispatch._git

        def git_at_site(worktree, *args, **kwargs):
            # Select by revision arguments so removing the flag still exercises
            # this consumer. Other Git sites may run textconv independently.
            target = (args and args[0] == 'diff' and '--no-color' in args and
                      (args[-1] == self.base if retry else args[-2] == self.base))
            if target:
                self._clear_marker()
            result = real_git(worktree, *args, **kwargs)
            if target:
                observed.append((result.stdout, self.marker.exists()))
            return result

        select = lambda _chars, **_kw: {'eligible': ['codex'], 'meters': {'codex': 10}, 'reason': 'test'}
        with mock.patch.object(job_dispatch, '_git', side_effect=git_at_site):
            result = job_dispatch.run_job(self.repo, task, policy=self.policy,
                                          test_cmd='true', select=select)
        self.assertTrue(observed, 'the requested diff consumer never ran')
        if retry:
            self.assertIsNone(result['commit'])
        else:
            self.assertEqual(result['status'], 'committed', result)
        for diff, driver_ran in observed:
            self.assertIn('+' + TERM, diff)
            self.assertNotIn('harmless', diff)
            self.assertFalse(driver_ran, 'this diff consumer executed textconv')

    def test_run_job_retry_diff_keeps_raw_bytes_without_textconv(self):
        self._run_job_diff_probe(retry=True)

    def test_run_job_summary_diff_keeps_raw_bytes_without_textconv(self):
        self._run_job_diff_probe(retry=False)

    def _head(self):
        return self.git(self.repo, 'rev-parse', 'HEAD').strip()

    def _prepare_run_job(self):
        rt, run_job = self.policy['run_task'], self.policy['run_job']
        rt.update(ledger=str(self.root / 'ledger.csv'), output_dir=str(self.root / 'worker-out'),
                  block_log=str(self.root / 'block.log'), shim_dir=str(self.root / 'shims'))
        run_job.update(worktree_root=str(self.root / 'wt'), lock_dir=str(self.root / 'locks'),
                       jobs_dir=str(self.root / 'jobs'), repo_config=str(self.root / 'repos.json'))
        self.policy['alerts'] = {'file': str(self.root / 'alerts.jsonl'), 'macos_notification': False}
        run_job['caffeinate'] = False
        for name in ('codex', 'grok-build', 'cursor'):
            FakeWorkerHarness('fail').install(self.policy, name)

    def _run_job_final_leak_check(self, worker_code):
        """Reach run-job's final cached leak scan without the post-worker scan blocking first."""
        real_leak = security.leak_check
        final_stages = []

        def leak_check(*args, **kwargs):
            if kwargs.get('cached'):
                return real_leak(*args, **kwargs)
            return {'status': 'clean', 'findings': []}

        real_git = job_dispatch._git

        def spy_git(worktree, *args, **kwargs):
            if args and args[0] == 'add' and '-A' in args and kwargs.get('check'):
                env = kwargs.get('env') or {}
                final_stages.append(env.get('GIT_CONFIG_GLOBAL'))
            return real_git(worktree, *args, **kwargs)

        self.policy['run_task']['commands']['codex'] = [sys.executable, '-c', worker_code, '-']
        select = lambda _chars, **_kw: {'eligible': ['codex'], 'meters': {'codex': 10}, 'reason': 'test'}
        with (mock.patch.object(security, 'leak_check', side_effect=leak_check),
              mock.patch.object(job_dispatch, '_git', side_effect=spy_git)):
            result = job_dispatch.run_job(self.repo, self.root / 'task.md', policy=self.policy,
                                          test_cmd='true', select=select)
        self.assertTrue(final_stages, 'final isolated git add -A never ran')
        self.assertEqual(final_stages[0], os.devnull)
        return result

    def _isolate_gate(self):
        run_job = self.policy['run_job']
        run_job['jobs_dir'] = str(self.root / 'jobs')
        run_job['repo_config'] = str(self.root / 'repos.json')
        run_job['vault_dir'] = str(self.root / 'vault')
        run_job['merge_queue_dir'] = str(self.root / 'mq')
        run_job['units_dir'] = str(self.root / 'units')
        self.policy.setdefault('pr_gate', {}).update({
            'approvals_file': str(self.root / 'approvals.jsonl'),
            'gate_dir': str(self.root / 'gate'),
            'reviews_dir': str(self.root / 'reviews'),
            'approval_ttl_hours': 24,
        })
        self.policy['alerts'] = {'file': str(self.root / 'alerts.jsonl'), 'macos_notification': False}
        (self.root / 'repos.json').write_text(json.dumps({
            self.repo.name: {'remote': 'origin', 'base': 'main', 'visibility': 'private'},
        }))

    def _write_job(self, head, branch, job_id='probe-job'):
        jobs = self.root / 'jobs'
        jobs.mkdir(exist_ok=True)
        (jobs / f'{job_id}.json').write_text(json.dumps({
            'job_id': job_id, 'repo': str(self.repo), 'branch': branch, 'base_sha': self.base,
            'commit': head, 'status': 'committed', 'ok': True, 'workers': ['claude'],
        }))
        return job_id

    def _expect_raw_packet(self, diff):
        self.assertIn(TERM, diff)
        self.assertNotIn('harmless', diff)
        self.assertFalse(self.marker.exists())

    def test_textconv_range_leak_check_blocks_committed_line(self):
        self._plant_textconv('committed')
        result = pr_gate.range_leak_check(self.policy, self.repo, self.base, self._head())
        self.assertEqual(result['status'], 'blocked', result)
        self.assertIn({'file': 'secret.txt:1', 'kind': 'private_term', 'match': security.mask(TERM)},
                      result['findings'])
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())

    def test_textconv_push_refuses_hidden_line(self):
        self._plant_textconv('committed')
        head = self._head()
        self.git(self.repo, 'branch', 'router/feature')
        self._isolate_gate()
        job_id = self._write_job(head, 'router/feature')
        pr_gate.save_gate(self.policy, job_id, {
            'review': {'sha': head, 'leak_check': 'clean', 'dir': 'x'},
        })
        pr_gate.approve(job_id, 'push', policy=self.policy, now=GATE_NOW)
        with self.assertRaises(pr_gate.Refused) as caught:
            pr_gate.push(job_id, policy=self.policy, now=GATE_NOW)
        self.assertIn('leak check', str(caught.exception))
        self.assertNotIn(TERM, str(caught.exception))
        self.assertFalse(self.marker.exists())

    def test_textconv_review_patch_keeps_raw_line(self):
        self._plant_textconv('committed')
        head = self._head()
        self._isolate_gate()
        job_id = self._write_job(head, 'main')
        summary = pr_gate.review(job_id, policy=self.policy, now=GATE_NOW)
        self._expect_raw_packet((Path(summary['bundle']) / 'diff.patch').read_text())

    def test_textconv_unit_review_packet_keeps_raw_line(self):
        self._plant_textconv('committed')
        head = self._head()
        self._isolate_gate()
        batch, unit = 'b1', 'api'
        units = Path(self.policy['run_job']['units_dir'])
        units.mkdir(parents=True)
        (units / f'{batch}.json').write_text(json.dumps({'batch_id': batch, 'repo': str(self.repo)}))
        queue = Path(self.policy['run_job']['merge_queue_dir'])
        queue.mkdir(parents=True)
        (queue / f'{batch}.json').write_text(json.dumps({
            'batch_id': batch,
            'entries': {unit: {
                'status': 'needs_review', 'base_sha': self.base, 'head': head, 'scope': ['secret.txt'],
                'worker': 'codex', 'branch': 'main', 'worktree': str(self.repo),
                'diff_scope': {'changed': ['secret.txt']},
                'tests': {'status': 'passed', 'command': 'true', 'returncode': 0, 'tail': 'ok'},
            }},
        }))
        packet = unit_review.build_packet(batch, unit, policy=self.policy)
        self._expect_raw_packet(packet['diff'])

    def test_textconv_job_review_packet_keeps_raw_line(self):
        self._plant_textconv('committed')
        packet = job_dispatch._job_review_packet({
            'base_sha': self.base, 'commit': self._head(), 'job_id': 'probe-job', 'branch': 'main',
            'allowed_paths': ['secret.txt'], 'workers': ['codex'],
            'attempts': [{'worker': 'codex'}],
            'tests': [{'command': 'true', 'status': 'passed', 'returncode': 0, 'tail': ''}],
        }, self.repo, ['secret.txt'])
        self._expect_raw_packet(packet['diff'])

    def test_textconv_run_job_post_worker_leak_check_blocks(self):
        """Post-worker and final leak scans must see raw bytes, not the textconv output."""
        self._prepare_run_job()
        self._install_textconv()
        self._clear_marker()
        task = self.root / 'task.md'
        task.write_text('# Add secret\n')
        code = ("open('.gitattributes','w').write('*.txt diff=hide\\n'); "
                f"open('secret.txt','w').write('{TERM}\\n')")
        self.policy['run_task']['commands']['codex'] = [sys.executable, '-c', code, '-']
        select = lambda _chars, **_kw: {'eligible': ['codex'], 'meters': {'codex': 10}, 'reason': 'test'}
        result = job_dispatch.run_job(self.repo, task, policy=self.policy, test_cmd='true', select=select)
        self.assertEqual(result['status'], 'blocked_by_leak_check', result)
        self.assertIsNone(result['commit'])
        self.assertIn('private_term', {item['kind'] for item in (result.get('leak_check') or {}).get('findings', [])})
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())

    def test_textconv_run_job_final_leak_check_blocks_staged_secret(self):
        self._prepare_run_job()
        self._install_textconv()
        self._clear_marker()
        (self.root / 'task.md').write_text('# Stage secret\n')
        code = ("open('.gitattributes','w').write('*.txt diff=hide\\n'); "
                f"open('secret.txt','w').write('{TERM}\\n')")
        result = self._run_job_final_leak_check(code)
        self.assertEqual(result['status'], 'blocked_by_leak_check', result)
        self.assertIsNone(result['commit'])
        self.assertIn('private_term', {item['kind'] for item in (result.get('leak_check') or {}).get('findings', [])})
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())

    def test_clean_filter_run_job_post_worker_leak_check_blocks_untracked_worktree(self):
        """Untracked worktree bytes are read from disk, not through a clean filter."""
        self._prepare_run_job()
        self._install_clean()
        self._clear_marker()
        task = self.root / 'task.md'
        task.write_text('# Secret in worktree\n')
        code = ("open('.gitattributes','w').write('*.txt filter=hide\\n'); "
                f"open('secret.txt','w').write('{TERM}\\n')")
        self.policy['run_task']['commands']['codex'] = [sys.executable, '-c', code, '-']
        select = lambda _chars, **_kw: {'eligible': ['codex'], 'meters': {'codex': 10}, 'reason': 'test'}
        result = job_dispatch.run_job(self.repo, task, policy=self.policy, test_cmd='true', select=select)
        self.assertEqual(result['status'], 'blocked_by_leak_check', result)
        self.assertFalse(self.marker.exists())

    def test_clean_filter_run_job_final_leak_check_blocks_staged_secret(self):
        """Final cached scan and router staging ignore ambient clean-filter drivers."""
        self._prepare_run_job()
        self._install_clean()
        self._clear_marker()
        (self.root / 'task.md').write_text('# Stage filtered blob\n')
        code = ("open('.gitattributes','w').write('*.txt filter=hide\\n'); "
                f"open('secret.txt','w').write('{TERM}\\n')")
        result = self._run_job_final_leak_check(code)
        self.assertEqual(result['status'], 'blocked_by_leak_check', result)
        self.assertIsNone(result['commit'])
        self.assertIn('private_term', {item['kind'] for item in (result.get('leak_check') or {}).get('findings', [])})
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())
        self.assertNotIn(TERM, self._added_blob(Path(result['worktree'])))

    def test_clean_filter_range_leak_check_reads_stored_blob(self):
        """A commit-to-commit range never runs a clean filter. The stored blob is what the gate sees."""
        (self.repo / 'secret.txt').write_text(TERM + '\n')
        self._commit(self.repo)
        self._install_clean()
        (self.repo / '.gitattributes').write_text('*.txt filter=hide\n')
        self.git(self.repo, 'add', '--', '.gitattributes')
        self.git(self.repo, 'commit', '-qm', 'attrs')
        self._clear_marker()
        result = pr_gate.range_leak_check(self.policy, self.repo, self.base, self._head())
        self.assertEqual(result['status'], 'blocked', result)
        self.assertIn({'file': 'secret.txt:1', 'kind': 'private_term', 'match': security.mask(TERM)},
                      result['findings'])
        self.assertNotIn(TERM, json.dumps(result))
        self.assertFalse(self.marker.exists())
        self.assertIn(TERM, self.git(self.repo, 'cat-file', 'blob', 'HEAD:secret.txt'))
