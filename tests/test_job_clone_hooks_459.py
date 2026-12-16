"""The job clone runs the hooks the source repo actually runs (#459, follow-up to #402)."""
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest import mock

import test_job_dispatch as tjd

EDIT = "open('out.txt','w').write('hi\\n')"
COMMIT = ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty']


class JobCloneHooksTests(unittest.TestCase):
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

    def hook(self, folder, name, body, *, mode=0o755):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(mode)
        return path

    def snapshot(self):
        hooks = self.git_dir / 'hooks'
        listing = sorted((p.name, p.read_bytes()) for p in hooks.iterdir()) if hooks.is_dir() else []
        return listing, (self.git_dir / 'config').read_bytes()

    def _dash(self):
        return shutil.which('dash')

    def _run_hook_with_dash(self, hook_path, dash):
        done = subprocess.run([dash, str(hook_path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_failing_pre_commit_in_relative_hooks_path_fails_the_job_commit(self):
        outside = self.base / 'outside-hooks'
        self.hook(outside, 'pre-commit', 'exit 0\n')  # not the configured folder: must not be used
        self.hook(self.repo / 'shared-hooks', 'pre-commit', 'echo blocked >&2\nexit 1\n')
        self.hook(self.git_dir / 'hooks', 'pre-commit', 'exit 0\n')  # ignored by Git once hooksPath is set
        self.git('config', 'core.hooksPath', 'shared-hooks')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertFalse(result['ok'], result)
        self.assertEqual(self.git('rev-parse', result['branch']), result['base_sha'])

    def test_absolute_hooks_path_pre_commit_runs_in_the_job(self):
        marker = self.base / 'pre-commit-ran'
        self.hook(self.base / 'abs-hooks', 'pre-commit', f'touch "{marker}"\n')
        self.git('config', 'core.hooksPath', str(self.base / 'abs-hooks'))
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'the configured pre-commit hook did not run')

    def test_husky_style_nested_hooks_path_fails_the_job_commit(self):
        husky = self.repo / '.husky'
        self.hook(husky, 'pre-commit', 'exit 1\n')
        self.hook(
            husky / '_',
            'pre-commit',
            '"$(dirname "$(dirname "$0")")/pre-commit"\n',
        )
        self.git('config', 'core.hooksPath', '.husky/_')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertFalse(result['ok'], result)
        self.assertEqual(self.git('rev-parse', result['branch']), result['base_sha'])

    def _husky_shim(self, husky, name):
        self.hook(
            husky / '_',
            name,
            f'"$(dirname "$(dirname "$0")")/{name}"\n',
        )

    def _husky_shim_sh(self, husky, name):
        self.hook(
            husky / '_',
            name,
            f'sh "$(dirname "$(dirname "$0")")/{name}"\n',
        )

    def test_husky_pre_commit_success_leaves_marker(self):
        marker = self.base / 'husky-pre-commit-ran'
        husky = self.repo / '.husky'
        self.hook(husky, 'pre-commit', f'touch "{marker}"\n')
        self._husky_shim(husky, 'pre-commit')
        self.git('config', 'core.hooksPath', '.husky/_')
        dash = self._dash()
        if dash:
            self._run_hook_with_dash(husky / '_' / 'pre-commit', dash)
            self.assertTrue(marker.exists(), 'husky shim did not reach parent pre-commit')
            marker.unlink()
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'husky pre-commit did not run in the job clone')

    def test_husky_post_commit_runs_and_branch_still_publishes(self):
        log = self.base / 'husky-post-commit.log'
        husky = self.repo / '.husky'
        self.hook(husky, 'post-commit', f'echo husky-post >> "{log}"\n')
        self._husky_shim(husky, 'post-commit')
        self.git('config', 'core.hooksPath', '.husky/_')
        dash = self._dash()
        if dash:
            self._run_hook_with_dash(husky / '_' / 'post-commit', dash)
            self.assertEqual(log.read_text(), 'husky-post\n')
            log.write_text('')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(log.read_text(), 'husky-post\n')
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])

    def test_source_post_commit_runs_under_its_own_name_and_branch_still_publishes(self):
        log = self.base / 'post-commit.log'
        # Hooks that dispatch on their own name (husky style) must still see "post-commit"; a sibling
        # helper next to the hook must still be found.
        self.hook(self.git_dir / 'hooks', 'helper.sh', f'echo "$(basename "$1")" >> "{log}"\n')
        # dash does not pass arguments to sourced scripts; set the hook's parameters first.
        post_commit = self.hook(
            self.git_dir / 'hooks',
            'post-commit',
            'set -- "$0"\n. "$(dirname "$0")/helper.sh"\n',
        )
        dash = self._dash()
        if dash:
            self._run_hook_with_dash(post_commit, dash)
            self.assertEqual(log.read_text(), 'post-commit\n')
            log.write_text('')
        before = self.snapshot()
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(log.read_text(), 'post-commit\n')
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])
        # A later commit in the kept checkout runs both again.
        self.git(*COMMIT, '-m', 'after job', cwd=result['worktree'])
        self.assertEqual(log.read_text(), 'post-commit\npost-commit\n')
        self.assertEqual(self.git('rev-parse', result['branch']),
                         self.git('rev-parse', 'HEAD', cwd=result['worktree']))
        self.assertEqual(self.snapshot(), before)

    def test_failing_source_post_commit_still_publishes(self):
        self.hook(self.git_dir / 'hooks', 'post-commit', 'exit 7\n')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])

    def test_hook_writes_in_a_job_with_hooks_path_stay_in_the_clone(self):
        shared = self.repo / 'shared-hooks'
        self.hook(shared, 'post-commit', 'exit 0\n')
        self.git('config', 'core.hooksPath', 'shared-hooks')
        listing = sorted(p.name for p in shared.iterdir())
        before = self.snapshot()
        self.worker("import pathlib, subprocess\n"
                    "path = subprocess.run(['git', 'rev-parse', '--path-format=absolute', '--git-path', 'hooks'],"
                    " capture_output=True, text=True, check=True).stdout.strip()\n"
                    "(pathlib.Path(path) / 'pre-push').write_text('planted')\n" + EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        hooks_path = Path(self.git('rev-parse', '--path-format=absolute', '--git-path', 'hooks',
                                   cwd=result['worktree']))
        self.assertTrue((hooks_path / 'pre-push').is_file())
        self.assertEqual(sorted(p.name for p in shared.iterdir()), listing)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])

    # External absolute husky layout and sibling helper folders (RV459G).

    def _external_husky(self):
        husky = self.base / 'outside' / '.husky'
        self.git('config', 'core.hooksPath', str(husky / '_'))
        return husky

    def _tree(self, folder):
        return sorted((str(p.relative_to(folder)), p.read_bytes() if p.is_file() else b'')
                      for p in folder.rglob('*'))

    def test_external_husky_pre_commit_success_leaves_marker(self):
        marker = self.base / 'ext-husky-pre-commit-ran'
        husky = self._external_husky()
        self.hook(husky, 'pre-commit', f'touch "{marker}"\n')
        self._husky_shim(husky, 'pre-commit')
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'external husky pre-commit did not run in the job clone')
        self.assertEqual(self._tree(husky), before)

    def test_external_husky_failing_pre_commit_fails_the_job_commit(self):
        # The marker proves the hook itself blocked, not a missing script under the copied shim.
        marker = self.base / 'ext-husky-pre-commit-blocked'
        husky = self._external_husky()
        self.hook(husky, 'pre-commit', f'touch "{marker}"\necho blocked >&2\nexit 1\n')
        self._husky_shim(husky, 'pre-commit')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertFalse(result['ok'], result)
        self.assertTrue(marker.exists(), 'external husky pre-commit did not run in the job clone')
        self.assertEqual(self.git('rev-parse', result['branch']), result['base_sha'])

    def test_external_husky_post_commit_runs_and_branch_still_publishes(self):
        log = self.base / 'ext-husky-post-commit.log'
        husky = self._external_husky()
        self.hook(husky, 'post-commit', f'echo husky-post >> "{log}"\n')
        self._husky_shim(husky, 'post-commit')
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(log.read_text(), 'husky-post\n')
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])
        self.assertEqual(self._tree(husky), before)

    def _husky_with_lib_helper(self, husky, marker):
        # The sourced helper relies on neither "$0" nor arguments, so it behaves the same under dash.
        self.hook(husky / 'lib', 'mark.sh', f'touch "{marker}"\n')
        self.hook(husky, 'pre-commit', '. "$(dirname "$0")/lib/mark.sh"\n')
        self._husky_shim(husky, 'pre-commit')

    def test_in_worktree_husky_parent_hook_sources_lib_helper(self):
        marker = self.base / 'lib-helper-ran'
        husky = self.repo / '.husky'
        self._husky_with_lib_helper(husky, marker)
        self.git('config', 'core.hooksPath', '.husky/_')
        dash = self._dash()
        if dash:
            self._run_hook_with_dash(husky / '_' / 'pre-commit', dash)
            self.assertTrue(marker.exists(), 'fixture helper did not run under dash')
            marker.unlink()
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'helper under .husky/lib did not run in the job clone')

    def test_external_husky_parent_hook_sources_lib_helper(self):
        marker = self.base / 'ext-lib-helper-ran'
        husky = self._external_husky()
        self._husky_with_lib_helper(husky, marker)
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'external helper under .husky/lib did not run in the job clone')
        self.assertEqual(self._tree(husky), before)

    # Non-executable parent scripts invoked via sh (RV459F).

    def test_external_husky_sh_nonexec_parent_pre_commit_success_leaves_marker(self):
        marker = self.base / 'ext-sh-nonexec-pre-ran'
        husky = self._external_husky()
        self.hook(husky, 'pre-commit', f'touch "{marker}"\n', mode=0o644)
        self._husky_shim_sh(husky, 'pre-commit')
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'sh-invoked non-executable parent pre-commit did not run')
        self.assertEqual(self._tree(husky), before)

    def test_external_husky_sh_nonexec_parent_failing_pre_commit_fails_job(self):
        marker = self.base / 'ext-sh-nonexec-pre-blocked'
        husky = self._external_husky()
        self.hook(husky, 'pre-commit', f'touch "{marker}"\necho blocked >&2\nexit 1\n', mode=0o644)
        self._husky_shim_sh(husky, 'pre-commit')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertFalse(result['ok'], result)
        self.assertTrue(marker.exists())
        self.assertEqual(self.git('rev-parse', result['branch']), result['base_sha'])

    def test_external_husky_sh_nonexec_parent_post_commit_runs_and_publishes(self):
        log = self.base / 'ext-sh-nonexec-post.log'
        husky = self._external_husky()
        self.hook(husky, 'post-commit', f'echo husky-post >> "{log}"\n', mode=0o644)
        self._husky_shim_sh(husky, 'post-commit')
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertEqual(log.read_text(), 'husky-post\n')
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])
        self.assertEqual(self._tree(husky), before)

    def test_husky_source_suffix_collision_does_not_run_unselected_post_commit(self):
        decoy_log = self.base / 'decoy-post-commit.log'
        real_log = self.base / 'real-post-commit.log'
        husky = self.repo / '.husky'
        # Copied as a sibling of hooksPath _; must not chain when _ has no post-commit to preserve.
        self.hook(husky / '_.source', 'post-commit', f'echo decoy >> "{decoy_log}"\n')
        self.hook(husky / '_', 'pre-commit', 'exit 0\n')
        self.git('config', 'core.hooksPath', '.husky/_')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertFalse(decoy_log.exists())
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])
        # When the real post-commit lives in the configured folder, it is still preserved and runs.
        decoy_log.unlink(missing_ok=True)
        self.hook(husky, 'post-commit', f'echo real >> "{real_log}"\n')
        self._husky_shim(husky, 'post-commit')
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertFalse(decoy_log.exists())
        self.assertEqual(real_log.read_text(), 'real\n')
        self.assertEqual(self.git('rev-parse', result['branch']), result['commit'])

    def test_husky_sibling_router_preserved_hooks_helper_survives_job_clone(self):
        marker = self.base / 'preserved-helper-ran'
        husky = self.repo / '.husky'
        self.hook(husky / '_.router-preserved-hooks', 'run.sh', f'touch "{marker}"\n')
        self.hook(
            husky / '_',
            'post-commit',
            '. "$(dirname "$0")/../_.router-preserved-hooks/run.sh"\n',
        )
        self.git('config', 'core.hooksPath', '.husky/_')
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker.exists(), 'post-commit helper under _.router-preserved-hooks did not run')
        self.assertEqual(self._tree(husky), before)

    def test_husky_both_preserved_suffix_helpers_survive_job_clone(self):
        marker_a = self.base / 'preserved-helper-a'
        marker_b = self.base / 'preserved-helper-b'
        husky = self.repo / '.husky'
        self.hook(husky / '_.router-preserved-hooks', 'a.sh', f'touch "{marker_a}"\n')
        self.hook(husky / '_.router-job-preserved-hooks', 'b.sh', f'touch "{marker_b}"\n')
        self.hook(
            husky / '_',
            'post-commit',
            '. "$(dirname "$0")/../_.router-preserved-hooks/a.sh"\n'
            '. "$(dirname "$0")/../_.router-job-preserved-hooks/b.sh"\n',
        )
        self.git('config', 'core.hooksPath', '.husky/_')
        before = self._tree(husky)
        self.worker(EDIT)
        result = self.job(test_cmd='true', keep=True)
        self.assertTrue(result['ok'], result)
        self.assertTrue(marker_a.exists())
        self.assertTrue(marker_b.exists())
        self.assertEqual(self._tree(husky), before)


if __name__ == '__main__':
    unittest.main()