"""run-job gives each worker a private clone: Git writes in a job never reach the source .git (#402)."""
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import test_job_dispatch as tjd
import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import job_dispatch as jd

EDIT = "open('out.txt','w').write('hi\\n')"
# What a hostile worker can do through its own checkout's Git directory.
TAMPER = '''
import pathlib, subprocess
def git(*args):
    return subprocess.run(['git', *args], check=True, capture_output=True, text=True).stdout.strip()
common = pathlib.Path(git('rev-parse', '--path-format=absolute', '--git-common-dir'))
(common / 'hooks').mkdir(exist_ok=True)
(common / 'hooks' / 'post-checkout').write_text('planted')
blob = git('rev-parse', 'HEAD:README.md')
other = git('hash-object', '-w', '.git')
git('replace', blob, other)
git('config', '--local', 'alias.planted', 'status')
git('update-ref', 'refs/heads/planted', 'HEAD')
open('out.txt', 'w').write('hi')
'''


class JobIsolationTests(unittest.TestCase):
    select = tjd.JobTests.select
    worker = tjd.JobTests.worker
    job = tjd.JobTests.job

    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in list(os.environ):
            if name.startswith('GIT_'):
                os.environ.pop(name)
        tjd.JobTests.setUp(self)
        self.addCleanup(self.tmp.cleanup)
        self.git_dir = self.repo / '.git'

    def git(self, *args, cwd=None):
        done = subprocess.run(['git', '-C', str(cwd or self.repo), *args], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def common(self, worktree):
        return Path(self.git('rev-parse', '--path-format=absolute', '--git-common-dir', cwd=worktree)).resolve()

    def homes(self):
        return list((self.base / 'jobs' / 'clones').glob('*'))

    def test_hooks_and_replace_refs_in_the_job_do_not_change_the_source(self):
        hooks = self.git_dir / 'hooks'
        hooks.mkdir(exist_ok=True)
        before = (sorted(p.name for p in hooks.iterdir()), (self.git_dir / 'config').read_bytes(),
                  self.git('show', 'HEAD:README.md'))
        self.worker(TAMPER)
        result = self.job(test_cmd='test -f out.txt', keep=True)
        self.assertTrue(result['ok'], result)
        common = self.common(result['worktree'])
        # The writes really happened, in the job's own repository.
        self.assertTrue((common / 'hooks' / 'post-checkout').is_file())
        self.assertTrue(self.git('for-each-ref', 'refs/replace', cwd=result['worktree']))
        self.assertEqual((sorted(p.name for p in hooks.iterdir()), (self.git_dir / 'config').read_bytes(),
                          self.git('show', 'HEAD:README.md')), before)
        self.assertEqual(self.git('for-each-ref', 'refs/replace', 'refs/heads/planted'), '')
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])

    def test_kept_job_checkout_commit_moves_the_source_branch(self):
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        head = result['commit']
        self.git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty',
                 '-m', 'after job', cwd=result['worktree'])
        moved = self.git('rev-parse', result['branch'])
        self.assertNotEqual(moved, head)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=result['worktree']), moved)

    def test_jobs_share_no_git_directory_or_object_file(self):
        self.worker(EDIT)
        commons = [self.common(self.job(test_cmd='true')['worktree']) for _ in range(2)]
        self.assertEqual(len({self.git_dir.resolve(), *commons}), 3)
        source = {p.stat().st_ino for p in (self.git_dir / 'objects').rglob('*') if p.is_file()}
        for common in commons:
            self.assertFalse((common / 'objects' / 'info' / 'alternates').exists())
            self.assertFalse(source & {p.stat().st_ino for p in (common / 'objects').rglob('*') if p.is_file()})
            # No mirror remote that would let a plain push rewrite the source refs.
            self.assertEqual(self.git('remote', cwd=common), '')

    def test_prune_removes_the_clone_and_keep_keeps_it(self):
        self.worker(EDIT)
        pruned = self.job(test_cmd='true', keep=False)
        self.assertEqual((pruned['ok'], pruned['worktree_state']), (True, 'pruned'))
        self.assertEqual(self.homes(), [])
        self.assertEqual(self.git('show', pruned['commit'] + ':out.txt'), 'hi')
        kept = self.job(test_cmd='false', keep=True)
        self.assertEqual((kept['ok'], kept['worktree_state']), (False, 'kept'))
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=kept['worktree']), kept['base_sha'])
        self.assertEqual([p.name for p in self.homes()], [kept['job_id']])

    def test_cleanup_removes_the_clone_and_keeps_later_commits(self):
        self.worker(EDIT)
        done = self.job(test_cmd='true')
        self.git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty',
                 '-m', 'follow-up', cwd=done['worktree'])
        tip = self.git('rev-parse', 'HEAD', cwd=done['worktree'])
        self.assertEqual(len(jd.cleanup('0m', policy=self.policy)['removed']), 1)
        self.assertEqual((self.homes(), Path(done['worktree']).exists()), ([], False))
        self.assertEqual(self.git('rev-parse', done['branch']), tip)

    def test_cleanup_still_removes_a_worktree_of_the_source(self):
        old = self.base / 'wt' / 'old-job'
        self.git('worktree', 'add', '-q', '-b', 'router/old', str(old))
        self.assertEqual(len(jd.cleanup('0m', policy=self.policy)['removed']), 1)
        self.assertFalse(old.exists())

    def test_a_history_rewrite_is_not_lost_on_prune(self):
        self.worker("import subprocess as s; s.run(['git','-c','user.name=t','-c','user.email=t@example.invalid',"
                    "'commit','-q','--amend','--allow-empty','-m','rewritten'], check=True)")
        result = self.job(test_cmd='true', keep=False)
        self.assertEqual((result['ok'], result['worktree_state']), (False, 'prune_failed'))
        self.assertTrue(Path(result['worktree']).is_dir())
        self.assertTrue(any('not copied to the source' in w for w in result['warnings']), result['warnings'])

    def test_failed_start_leaves_no_clone_or_branch(self):
        real = jd._git

        def failing(cwd, *args, **kwargs):
            if args[:2] == ('worktree', 'add'):
                raise subprocess.CalledProcessError(1, 'git worktree add')
            return real(cwd, *args, **kwargs)

        refs = self.git('for-each-ref')
        with mock.patch.object(jd, '_git', failing), self.assertRaises(subprocess.CalledProcessError):
            self.job(test_cmd='true')
        self.assertEqual((self.homes(), self.git('for-each-ref')), ([], refs))

    def test_job_runs_from_a_linked_worktree_at_an_unreferenced_base_with_source_hooks_and_excludes(self):
        linked = self.base / 'linked'
        self.git('worktree', 'add', '-q', '--detach', str(linked))
        self.git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty',
                 '-m', 'detached', cwd=linked)
        self.git('config', 'extensions.worktreeConfig', 'true')
        marker = self.base / 'hook-ran'
        (self.git_dir / 'hooks').mkdir(exist_ok=True)
        hook = self.git_dir / 'hooks' / 'pre-commit'
        hook.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
        hook.chmod(0o755)
        (self.git_dir / 'info').mkdir(exist_ok=True)
        (self.git_dir / 'info' / 'exclude').write_text('ignored.txt\n')
        self.worker(EDIT + "; open('ignored.txt','w').write('x')")
        result = jd.run_job(linked, self.task, policy=self.policy, select=self.select, test_cmd='true')
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'the source pre-commit hook did not run')
        self.assertEqual(self.git('diff', '--name-only', result['base_sha'], result['commit']), 'out.txt')

    def test_job_runs_from_a_shallow_source(self):
        self.git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty',
                 '-m', 'second')
        shallow = self.base / 'shallow'
        self.git('clone', '-q', '--depth=1', self.repo.resolve().as_uri(), str(shallow))
        self.worker(EDIT)
        result = jd.run_job(shallow, self.task, policy=self.policy, select=self.select, test_cmd='true')
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git('rev-parse', result['branch'], cwd=shallow), result['commit'])


if __name__ == '__main__':
    unittest.main()