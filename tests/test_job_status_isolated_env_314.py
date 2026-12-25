"""#314 follow-up: job_dispatch `git status` reads ignore ambient (global) Git config.

`git status` can run a clean filter on stat-dirty tracked files. A filter defined only in
the file named by GIT_CONFIG_GLOBAL must not run from `_has_changes` or `main_state`.
"""
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import job_dispatch


def _setup_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    return env


def _git(repo, *args, env=None):
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Synthetic', '-c', 'user.email=synthetic@example.invalid',
                           '-c', 'commit.gpgsign=false', *args], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, check=True, env=env or _setup_env())


class JobStatusIsolatedEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.marker = self.tmp / 'filter-ran'
        script = self.tmp / 'clean-filter.sh'
        script.write_text(f'#!/bin/sh\n: > "{self.marker}"\nexec cat\n')
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        self.global_config = self.tmp / 'global.gitconfig'
        self.global_config.write_text(f'[filter "hook"]\n\tclean = {script}\n')

    def _repo(self, name):
        repo = self.tmp / name
        repo.mkdir()
        _git(repo, 'init', '-q', '-b', 'main')
        (repo / '.gitattributes').write_text('* filter=hook\n')
        (repo / 'data.txt').write_text('synthetic content\n')
        _git(repo, 'add', '.')
        _git(repo, 'commit', '-q', '-m', 'init')
        return repo

    def _stat_dirty(self, repo):
        """Same content, newer mtime: git must re-hash the file, which runs the clean filter."""
        path = repo / 'data.txt'
        path.write_text('synthetic content\n')
        future = time.time() + 120
        os.utime(path, (future, future))

    def _ambient(self):
        return mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(self.global_config)})

    def test_control_plain_git_status_runs_ambient_filter(self):
        repo = self._repo('control')
        self._stat_dirty(repo)
        with self._ambient():
            env = dict(os.environ)
            env.pop('GIT_CONFIG_NOSYSTEM', None)
            subprocess.run(['git', '-C', str(repo), 'status', '--porcelain', '--untracked-files=all'],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, env=env)
        self.assertTrue(self.marker.exists(), 'control: the ambient clean filter should run under plain git status')

    def test_has_changes_does_not_run_ambient_filter(self):
        repo = self._repo('has-changes')
        self._stat_dirty(repo)
        with self._ambient():
            job_dispatch._has_changes(repo)
        self.assertFalse(self.marker.exists())

    def test_main_state_does_not_run_ambient_filter(self):
        repo = self._repo('main-state')
        self._stat_dirty(repo)
        with self._ambient():
            job_dispatch.main_state(repo)
        self.assertFalse(self.marker.exists())

    def test_has_changes_return_values(self):
        repo = self._repo('values')
        with self._ambient():
            self.assertFalse(job_dispatch._has_changes(repo))
            (repo / 'data.txt').write_text('changed synthetic content\n')
            self.assertTrue(job_dispatch._has_changes(repo))
        clean = self._repo('values-untracked')
        with self._ambient():
            (clean / 'new.txt').write_text('untracked\n')
            self.assertTrue(job_dispatch._has_changes(clean))

    def test_main_state_keys_and_values(self):
        repo = self._repo('state')
        head = _git(repo, 'rev-parse', 'HEAD').stdout.strip()
        with self._ambient():
            state = job_dispatch.main_state(repo)
        self.assertEqual(set(state), {'head', 'branch', 'status'})
        self.assertEqual(state['head'], head)
        self.assertEqual(state['branch'], 'refs/heads/main')
        self.assertEqual(state['status'], '')
        (repo / 'new.txt').write_text('untracked\n')
        with self._ambient():
            self.assertEqual(job_dispatch.main_state(repo)['status'], '?? new.txt\n')


if __name__ == '__main__':
    unittest.main()
