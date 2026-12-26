"""#543: orphaned local commit detector, worker CLI pre-flight and idle runner refresh (temp git repos only)."""
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import helpers  # isolates config/state dirs and puts this checkout's src first
from llm_router import runner_health as rh


def git(cwd, *args, when=None):
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(cwd),
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull}
    if when is not None:
        stamp = when.strftime('%Y-%m-%dT%H:%M:%S+0000')
        for role in ('author', 'committer'):
            env['_'.join(('git', role, 'date')).upper()] = stamp
    return subprocess.run(['git', '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                           *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(cwd, name, text, when=None):
    path = Path(cwd) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(cwd, 'add', name)
    git(cwd, 'commit', '-q', '-m', f'add {name}', when=when)
    return git(cwd, 'rev-parse', 'HEAD')


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.clone = root / 'checkout'
        git(root, 'init', '-q', '-b', 'main', str(self.clone))
        self.base_head = commit(self.clone, 'src/pkg/__init__.py', 'value = 1\n')
        git(self.clone, 'update-ref', 'refs/remotes/origin/main', self.base_head)
        self.remote_head = self.base_head

    def run_git(self, cwd, *args, **kwargs):
        # A synthetic remote ref: no fetch, push, server, or network in tests.
        if args[0] == 'fetch':
            git(cwd, 'update-ref', 'refs/remotes/origin/main', self.remote_head)
            return subprocess.CompletedProcess(args, 0, '', '')
        return rh.default_git(cwd, *args, **kwargs)


class OrphanCommitTests(RepoCase):
    def test_oldest_sha_matches_oldest_timestamp(self):
        now = datetime.now(timezone.utc)
        git(self.clone, 'checkout', '-q', '-b', 'feat/skewed')
        oldest = commit(self.clone, 'first.txt', 'a', when=now - timedelta(minutes=90))
        commit(self.clone, 'second.txt', 'b', when=now - timedelta(minutes=120))
        report = rh.find_orphan_commits(self.clone, now=now)
        row = report['orphans'][0]
        self.assertNotEqual(row['oldest_sha'], oldest[:12])
        self.assertEqual(row['oldest_sha'], git(self.clone, 'rev-parse', 'HEAD')[:12])

    def test_old_unpushed_branch_is_reported_and_fresh_one_is_not(self):
        now = datetime.now(timezone.utc)
        git(self.clone, 'checkout', '-q', '-b', 'feat/old')
        commit(self.clone, 'a.txt', 'a', when=now - timedelta(minutes=90))
        git(self.clone, 'checkout', '-q', 'main')
        git(self.clone, 'checkout', '-q', '-b', 'feat/fresh')
        commit(self.clone, 'b.txt', 'b', when=now - timedelta(minutes=5))
        git(self.clone, 'checkout', '-q', 'main')
        git(self.clone, 'checkout', '-q', '-b', 'feat/pushed')
        commit(self.clone, 'c.txt', 'c', when=now - timedelta(minutes=90))
        git(self.clone, 'update-ref', 'refs/remotes/origin/feat/pushed', git(self.clone, 'rev-parse', 'HEAD'))
        git(self.clone, 'checkout', '-q', 'main')

        report = rh.find_orphan_commits(self.clone, now=now)
        self.assertEqual([o['branch'] for o in report['orphans']], ['feat/old'])
        orphan = report['orphans'][0]
        self.assertEqual(orphan['unpushed'], 1)
        self.assertGreaterEqual(orphan['age_minutes'], 89)
        self.assertFalse(report['auto_publish'])
        self.assertIn('feat/old', rh.orphan_report_text(report))
        self.assertEqual(rh.orphan_report_text({'orphans': []}), 'No orphaned local commits.')

        lower = rh.find_orphan_commits(self.clone, threshold_minutes=1, now=now)
        self.assertEqual(sorted(o['branch'] for o in lower['orphans']), ['feat/fresh', 'feat/old'])

    def test_without_remote_refs_every_branch_is_ignored(self):
        now = datetime.now(timezone.utc)
        bare = Path(self.tmp.name) / 'bare'
        git(self.tmp.name, 'init', '-q', '-b', 'main', str(bare))
        commit(bare, 'a.txt', 'a', when=now - timedelta(minutes=90))
        git(bare, 'checkout', '-q', '-b', 'feat/old')
        commit(bare, 'b.txt', 'b', when=now - timedelta(minutes=90))
        report = rh.find_orphan_commits(bare, now=now)
        self.assertEqual(report['orphans'], [])
        self.assertTrue(report.get('no_remote_refs'))

    def test_preserve_branches_are_not_orphans(self):
        now = datetime.now(timezone.utc)
        git(self.clone, 'checkout', '-q', '-b', 'preserve/u543b-7802111')
        commit(self.clone, 'snap.txt', 'snap', when=now - timedelta(minutes=90))
        git(self.clone, 'checkout', '-q', 'main')
        report = rh.find_orphan_commits(self.clone, now=now)
        self.assertEqual(report['orphans'], [])

    def test_auto_publish_is_opt_in_and_needs_a_publisher(self):
        now = datetime.now(timezone.utc)
        git(self.clone, 'checkout', '-q', '-b', 'feat/old')
        commit(self.clone, 'a.txt', 'a', when=now - timedelta(minutes=90))
        published = []
        report = rh.find_orphan_commits(self.clone, now=now, publish=published.append)
        self.assertEqual(published, [])
        self.assertEqual(report['published'], [])
        with self.assertRaises(ValueError):
            rh.find_orphan_commits(self.clone, now=now, auto_publish=True)
        report = rh.find_orphan_commits(self.clone, now=now, auto_publish=True, publish=published.append)
        self.assertEqual(published, ['feat/old'])
        self.assertEqual(report['published'], ['feat/old'])


class CliHealthTests(unittest.TestCase):
    def test_healthy_version(self):
        calls = []

        def run(argv, timeout):
            calls.append((argv, timeout))
            return {'returncode': 0, 'stdout': 'tool 2.3.4\n', 'stderr': ''}
        row = rh.check_worker_cli('claude', ['claude', '--version'], run=run, min_version='2.0')
        self.assertTrue(row['healthy'])
        self.assertEqual(row['version'], '2.3.4')
        self.assertEqual(calls[0][1], rh.CLI_TIMEOUT)
        self.assertLessEqual(rh.CLI_TIMEOUT, 2.5)

    def test_unhealthy_reasons_are_actionable(self):
        cases = {
            'missing': ({'error': 'FileNotFoundError'}, 'not found'),
            'timeout': ({'error': 'TimeoutExpired'}, 'did not answer'),
            'rc': ({'returncode': 2, 'stdout': '', 'stderr': 'bad'}, 'exited with code 2'),
            'stale': ({'returncode': 0, 'stdout': 'v1.0.0', 'stderr': ''}, 'older than'),
            'noversion': ({'returncode': 0, 'stdout': 'hello', 'stderr': ''}, 'no version'),
        }
        for name, (outcome, words) in cases.items():
            row = rh.check_worker_cli(name, [name, '--version'], run=lambda a, timeout, o=outcome: o,
                                      min_version='1.5')
            self.assertFalse(row['healthy'], name)
            self.assertIn(words, row['reason'], name)

    def test_real_missing_binary_is_unhealthy(self):
        row = rh.check_worker_cli('ghost', ['definitely-not-a-real-cli-543', '--version'])
        self.assertFalse(row['healthy'])
        self.assertIn('not found', row['reason'])

    def test_preflight_workers_splits_healthy_and_unhealthy(self):
        def run(argv, timeout):
            return {'returncode': 0, 'stdout': '3.0.0'} if argv[0] == 'good' else {'error': 'FileNotFoundError'}
        out = rh.preflight_workers({'a': ['good', '--version'], 'b': ['bad', '--version']}, run=run)
        self.assertEqual(out['healthy'], ['a'])
        self.assertEqual(list(out['unhealthy']), ['b'])
        self.assertIn('not found', out['unhealthy']['b'])


class IdleRefreshTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.old_head = git(self.clone, 'rev-parse', 'HEAD')
        (self.clone / 'config.json').write_text('{"local": true}')
        (self.clone / '.trigger').write_text('go')
        self.new_head = commit(self.clone, 'src/pkg/extra.py', 'value = 2\n')
        self.remote_head = self.new_head
        git(self.clone, 'reset', '--hard', self.old_head)

    def _untouched(self):
        self.assertEqual((self.clone / 'config.json').read_text(), '{"local": true}')
        self.assertEqual((self.clone / '.trigger').read_text(), 'go')

    def test_disabled_by_default(self):
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0)
        self.assertEqual(out['status'], 'disabled')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)

    def test_skips_when_jobs_running(self):
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=1, enabled=True, smoke=lambda p: (True, ''))
        self.assertEqual(out['status'], 'skipped_busy')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)

    def test_refresh_with_passing_smoke(self):
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True, smoke=lambda p: (True, ''))
        self.assertEqual(out['status'], 'refreshed')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.new_head)
        self.assertEqual(git(self.clone, 'rev-parse', out['backup_ref']), self.old_head)
        self._untouched()

    def test_default_smoke_compiles_checkout(self):
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True)
        self.assertEqual(out['status'], 'refreshed', out)

    def test_default_smoke_accepts_relative_checkout(self):
        self.assertEqual(rh.default_smoke(os.path.relpath(self.clone)), (True, ''))

    def test_existing_backup_ref_is_not_replaced(self):
        now = datetime(2026, 12, 26, tzinfo=timezone.utc)
        first = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True,
                                 now=now, smoke=lambda p: (True, ''))
        git(self.clone, 'reset', '--hard', self.old_head)
        second = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True,
                                  now=now, smoke=lambda p: (True, ''))
        self.assertEqual(second['status'], 'skipped_backup_failed')
        self.assertEqual(git(self.clone, 'rev-parse', first['backup_ref']), self.old_head)
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)

    def test_rollback_on_failed_smoke(self):
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True,
                              smoke=lambda p: (False, 'import failed in /Users/someone/x'))
        self.assertEqual(out['status'], 'rolled_back')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)
        self.assertNotIn('someone', out['reason'])
        self.assertFalse((self.clone / 'src/pkg/extra.py').exists())
        self._untouched()

    def test_rollback_on_broken_python_with_default_smoke(self):
        self.remote_head = commit(self.clone, 'src/pkg/broken.py', 'def (:\n')
        git(self.clone, 'reset', '--hard', self.old_head)
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True)
        self.assertEqual(out['status'], 'rolled_back')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)
        self._untouched()

    def test_dirty_tracked_tree_is_left_alone(self):
        (self.clone / 'src/pkg/__init__.py').write_text('value = 9\n')
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True, smoke=lambda p: (True, ''))
        self.assertEqual(out['status'], 'skipped_dirty')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)

    def test_up_to_date(self):
        rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True, smoke=lambda p: (True, ''))
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True, smoke=lambda p: (True, ''))
        self.assertEqual(out['status'], 'up_to_date')

    def test_refuses_incoming_local_settings_or_trigger_changes(self):
        for name in ('config.json', 'config.toml', 'profiles/local.json', '.trigger'):
            with self.subTest(name=name):
                self.remote_head = commit(self.clone, name, 'synthetic')
                git(self.clone, 'reset', '--hard', self.old_head)
                smoke = mock.Mock(return_value=(True, ''))
                out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0,
                                      enabled=True, smoke=smoke)
                self.assertEqual(out['status'], 'skipped_protected')
                self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)
                smoke.assert_not_called()

    def test_ignored_local_file_cannot_be_overwritten(self):
        self.remote_head = commit(self.clone, 'src/pkg/local.py', 'value = 3\n')
        git(self.clone, 'reset', '--hard', self.old_head)
        (self.clone / '.git/info/exclude').write_text('src/pkg/local.py\n')
        (self.clone / 'src/pkg/local.py').write_text('local = 4\n')
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True)
        self.assertEqual(out['status'], 'skipped_local_files')
        self.assertEqual((self.clone / 'src/pkg/local.py').read_text(), 'local = 4\n')

    def test_smoke_ignores_untracked_python(self):
        (self.clone / 'src/pkg/local.py').write_text('def (:\n')
        self.assertEqual(rh.default_smoke(self.clone), (True, ''))

    def test_diverged_checkout_is_left_alone(self):
        local = commit(self.clone, 'local.txt', 'local')
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True)
        self.assertEqual(out['status'], 'skipped_diverged')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), local)

    def test_smoke_exception_rolls_back(self):
        out = rh.idle_refresh(self.clone, run_git=self.run_git, running_jobs=0, enabled=True,
                              smoke=mock.Mock(side_effect=RuntimeError('broken')))
        self.assertEqual(out['status'], 'rolled_back')
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), self.old_head)


if __name__ == '__main__':
    unittest.main()
