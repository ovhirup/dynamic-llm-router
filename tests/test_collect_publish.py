"""Synthetic dashboard collection tests; no real config, processes or network."""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from helpers import load_policy
from llm_router import config, telemetry_metrics

_SPEC = importlib.util.spec_from_file_location(
    'collect_publish', Path(__file__).resolve().parents[1] / 'scripts' / 'collect_publish.py')
collector = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(collector)
NOW = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)


class CollectPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.policy = load_policy()
        self.policy['run_job']['jobs_dir'] = str(self.root / 'jobs')

    def make_repo(self, name, origin=None):
        folder = self.root / name
        folder.mkdir(parents=True)
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        for args in (['init', '-q'], *([['config', '--local', 'remote.origin.url', origin]]
                                     if origin is not None else [])):
            subprocess.run(['git', '-C', str(folder), *args], check=True,
                           capture_output=True, text=True, env=env)
        return folder

    def test_origin_classifies_saved_and_running_u592a_and_caches_per_run(self):
        folder = self.make_repo('build-clones/u592a',
                                'git@github.com:ovhirup/dynamic-llm-router.git')
        jobs = self.root / 'jobs'
        jobs.mkdir()
        for job_id in ('saved', 'live'):
            (jobs / f'{job_id}.json').write_text(json.dumps(dict(
                job_id=job_id, repo=str(folder), worker='codex', status='committed',
                finished_at=NOW.isoformat())))
        live = dict(job_id='live', repo=folder.name, worker='claude', state='running',
                    liveness_verified=True)
        with mock.patch.object(collector.live_jobs_feed, 'build_live_jobs_feed',
                               return_value={'running': [None, live]}), mock.patch.object(
                collector.subprocess, 'run', wraps=subprocess.run) as run:
            for _ in range(2):
                rows = collector.load_job_records(self.policy, NOW)
                self.assertEqual(len(rows), 2)
                active = next(row for row in rows if row['worker'] == 'claude')
                self.assertEqual(active['state'], 'running')
                self.assertIsNone(active['finished_at'])
                self.assertTrue(all((row['repo'], row['visibility']) ==
                                    ('dynamic-llm-router', 'public') for row in rows))
                allocation = telemetry_metrics.compute_repo_allocation(rows)
                self.assertEqual(allocation, [dict(repo='dynamic-llm-router', visibility='public',
                                                   jobs_count=2, share_pct=100.0,
                                                   by_worker={'claude': 50.0, 'codex': 50.0})])
        self.assertEqual(run.call_count, 2)  # Shared by saved/live, fresh on the next run.
        for call in run.call_args_list:
            self.assertEqual(call.args[0], ['git', 'config', '--local', '--no-includes',
                                            '--get', 'remote.origin.url'])
            self.assertEqual(call.kwargs['cwd'], folder.resolve())
            self.assertLessEqual(call.kwargs['timeout'], 2)
            self.assertFalse(call.kwargs.get('shell', False))
            self.assertEqual(call.kwargs['stdin'], subprocess.DEVNULL)
            self.assertFalse(any(key.startswith('GIT_') for key in call.kwargs['env']))

    def test_real_live_feed_classifies_unsaved_job_from_source_repo(self):
        source = self.make_repo('original', 'git@github.com:ovhirup/dynamic-llm-router.git')
        job_id = 'u592a-20261227-055500'
        self.make_repo('wt/' + job_id)  # The worktree has no origin.
        home = self.root / 'jobs' / 'clones' / job_id
        home.mkdir(parents=True)
        (home / 'source').write_text(str(source))
        self.policy['run_job']['worktree_root'] = str(self.root / 'wt')
        self.policy['run_task']['output_dir'] = str(self.root / 'out')
        terms = self.root / 'terms.txt'
        terms.write_text('')
        self.policy['run_task']['private_terms_file'] = str(terms)
        with mock.patch.object(collector.live_jobs_feed, 'authoritative_live_job_ids',
                               return_value={job_id}):
            rows = collector.load_job_records(self.policy, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['repo'], rows[0]['visibility']),
                         ('dynamic-llm-router', 'public'))
        self.assertEqual(rows[0]['state'], 'running')
        self.assertTrue(rows[0]['liveness_verified'])

    def test_source_metadata_is_bounded_absolute_and_readable(self):
        source = self.make_repo('original', 'git@github.com:ovhirup/dynamic-llm-router.git')
        home = self.root / 'jobs' / 'clones' / 'live'
        home.mkdir(parents=True)
        metadata = home / 'source'
        path = str(source).encode('utf-8')
        live = dict(job_id='live', repo='u592a', worker='codex', state='running',
                    liveness_verified=True)
        cases = ((None, 'private'), (b'original', 'private'), (b'', 'private'),
                 (b'\xff', 'private'), (b'/bad\0path', 'private'),
                 (path.ljust(4097), 'private'), (path.ljust(4096), 'public'))
        for content, visibility in cases:
            with self.subTest(case='missing' if content is None else len(content)):
                metadata.unlink(missing_ok=True)
                if content is not None:
                    metadata.write_bytes(content)
                with mock.patch.object(collector.live_jobs_feed, 'build_live_jobs_feed',
                                       return_value={'running': [live]}):
                    rows = collector.load_job_records(self.policy, NOW)
                self.assertEqual(rows[0]['visibility'], visibility)
                self.assertEqual(rows[0]['repo'], 'dynamic-llm-router'
                                 if visibility == 'public' else 'u592a')
        with mock.patch.object(Path, 'open', side_effect=PermissionError()), mock.patch.object(
                collector.live_jobs_feed, 'build_live_jobs_feed', return_value={'running': [live]}):
            rows = collector.load_job_records(self.policy, NOW)
        self.assertEqual((rows[0]['repo'], rows[0]['visibility']), ('u592a', 'private'))

    def test_invalid_job_ids_are_never_joined_to_source_paths(self):
        for job_id in (None, 42, '', '.', '..', '../other', '/absolute',
                       'nested/job', 'nested\\job', 'bad\0job'):
            with self.subTest(job_id=job_id):
                jobs = mock.MagicMock()
                self.assertIsNone(collector._job_source_repo(jobs, job_id))
                jobs.__truediv__.assert_not_called()

    def test_relative_saved_and_running_names_never_use_current_directory(self):
        self.make_repo('u592a', 'git@github.com:ovhirup/dynamic-llm-router.git')
        self.make_repo('nested/dlr-lane-1', 'git@example.invalid:owner/private.git')
        jobs = self.root / 'jobs'
        jobs.mkdir()
        running = []
        for index, repo in enumerate(('u592a', 'nested/dlr-lane-1')):
            (jobs / f'{index}.json').write_text(json.dumps(dict(
                job_id=f'saved-{index}', repo=repo, status='committed', worker='codex')))
            running.append(dict(job_id=f'live-{index}', repo=repo, state='running',
                                worker='claude', liveness_verified=True))
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            with mock.patch.object(collector.live_jobs_feed, 'build_live_jobs_feed',
                                   return_value={'running': running}), mock.patch.object(
                    collector, '_repo_origin') as lookup:
                rows = collector.load_job_records(self.policy, NOW)
            lookup.assert_not_called()
        finally:
            os.chdir(previous)
        self.assertEqual([(row['repo'], row['visibility']) for row in rows],
                         [('u592a', 'private'), ('dynamic-llm-router', 'public')] * 2)

    def test_origin_url_formats_and_exact_identity(self):
        for index, origin in enumerate((
                'git@github.com:ovhirup/dynamic-llm-router',
                'git@github.com:ovhirup/dynamic-llm-router.git',
                'ssh://git@github.com/ovhirup/dynamic-llm-router',
                'ssh://git@github.com/ovhirup/dynamic-llm-router.git',
                'https://github.com/ovhirup/dynamic-llm-router',
                'https://github.com/ovhirup/dynamic-llm-router.git',
                'https://synthetic-user:synthetic-password@github.com/ovhirup/dynamic-llm-router.git',
        )):
            with self.subTest(index=index):
                folder = self.make_repo(f'arbitrary-{index}', origin)
                cache = {}
                self.assertEqual(collector._classify_repo(folder, cache),
                                 ('dynamic-llm-router', 'public'))
                self.assertNotIn(origin, repr(cache))
                self.assertNotIn('synthetic-password', repr(cache))

    def test_other_origins_override_dlr_folder_names(self):
        for index, origin in enumerate((
                'git@github.com:ovhirup/something-else.git',
                'https://github.com/another-owner/dynamic-llm-router',
                'ssh://git@github.com/ovhirup/dynamic-llm-router-private.git',
                'git@example.invalid:ovhirup/dynamic-llm-router.git',
                'https://github.com.example.invalid/ovhirup/dynamic-llm-router',
                'https://github.com/ovhirup/dynamic-llm-router/extra',
                'https://[invalid/ovhirup/dynamic-llm-router',
        )):
            with self.subTest(index=index):
                folder = self.make_repo(f'other-{index}/dlr-day-9', origin)
                self.assertEqual(collector._classify_repo(folder, {}), ('dlr-day-9', 'private'))
        namesake = self.make_repo('other-owner/dynamic-llm-router',
                                  'https://github.com/another-owner/dynamic-llm-router')
        repo, visibility = collector._classify_repo(namesake, {})
        allocation = telemetry_metrics.compute_repo_allocation([
            dict(repo='dynamic-llm-router', visibility='public'),
            dict(repo=repo, visibility=visibility)])
        self.assertEqual(next(row for row in allocation if row['repo'] == 'dynamic-llm-router')
                         ['visibility'], 'public')
        self.assertEqual(visibility, 'private')

    def test_local_origins_follow_three_hops_and_share_lookups(self):
        github = self.make_repo('original', 'git@github.com:ovhirup/dynamic-llm-router.git')
        first = self.make_repo('first', str(github))
        second = self.make_repo('second', '../first')
        third = self.make_repo('third', str(second))
        cache = {}
        with mock.patch.object(collector.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(collector._classify_repo(third, cache),
                             ('dynamic-llm-router', 'public'))
            self.assertEqual(collector._classify_repo(second, cache),
                             ('dynamic-llm-router', 'public'))
        self.assertEqual(run.call_count, 4)
        self.assertEqual(len({call.kwargs['cwd'] for call in run.call_args_list}), 4)

    def test_file_and_dotgit_origins_follow_local_repositories(self):
        source = self.make_repo('source with spaces',
                                'git@github.com:ovhirup/dynamic-llm-router.git')
        uri = source.as_uri()
        for index, origin in enumerate((str(source / '.git'),
                                        '../source with spaces/.git', uri,
                                        uri + '/.git',
                                        uri.replace('file:///', 'file://localhost/'),
                                        uri.replace('file:///', 'file://localhost/') + '/.git')):
            with self.subTest(index=index):
                clone = self.make_repo(f'clone-{index}', origin)
                cache = {}
                self.assertEqual(collector._classify_repo(clone, cache),
                                 ('dynamic-llm-router', 'public'))
                self.assertNotIn(origin, repr(cache))
        remote_file = self.make_repo('remote-file',
                                     uri.replace('file:///', 'file://example.invalid/'))
        self.assertEqual(collector._classify_repo(remote_file, {}), ('remote-file', 'private'))

    def test_local_origin_falls_back_on_last_folder_and_bounds_cycles_and_depth(self):
        terminal = self.make_repo('dlr-lane-1')
        clone = self.make_repo('task', str(terminal))
        self.assertEqual(collector._classify_repo(clone, {}), ('dynamic-llm-router', 'public'))
        private = self.make_repo('private-terminal')
        misleading = self.make_repo('dlr-day-2', str(private))
        self.assertEqual(collector._classify_repo(misleading, {}), ('private-terminal', 'private'))
        missing = self.make_repo('gone-target', str(self.root / 'missing/dlr-lane'))
        self.assertEqual(collector._classify_repo(missing, {}), ('dynamic-llm-router', 'public'))
        a = self.make_repo('cycle-a', '../cycle-b')
        self.make_repo('cycle-b', '../cycle-a')
        with mock.patch.object(collector.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(collector._classify_repo(a, {}), ('cycle-a', 'private'))
        self.assertEqual(run.call_count, 2)
        for index in range(7):
            self.make_repo(f'chain-{index}', f'../chain-{index + 1}')
        with mock.patch.object(collector.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(collector._classify_repo(self.root / 'chain-0', {}),
                             ('chain-4', 'private'))
        self.assertEqual(run.call_count, 4)

    def test_missing_nonrepo_and_originless_folders_use_name_fallback(self):
        parent = self.make_repo('parent', 'git@github.com:ovhirup/dynamic-llm-router.git')
        for name, expected in (('u592a', ('u592a', 'private')),
                               ('dlr-lane', ('dynamic-llm-router', 'public')),
                               ('dlr-lane-1', ('dynamic-llm-router', 'public')),
                               ('dynamic-llm-router-private', ('dynamic-llm-router-private', 'private'))):
            with self.subTest(name=name):
                with mock.patch.object(collector.subprocess, 'run') as run:
                    self.assertEqual(collector._classify_repo(self.root / 'missing' / name, {}),
                                     expected)
                    child = parent / name
                    child.mkdir()
                    self.assertEqual(collector._classify_repo(child, {}), expected)
                run.assert_not_called()
                originless = self.make_repo('originless/' + name)
                self.assertEqual(collector._classify_repo(originless, {}), expected)

    def test_git_errors_and_timeouts_fall_back_and_are_cached(self):
        public = self.make_repo('dlr-lane-1')
        private = self.make_repo('u592a')
        for result in (OSError(), subprocess.TimeoutExpired('git', 2),
                       UnicodeError(), subprocess.CompletedProcess([], 1, '', ''),
                       subprocess.CompletedProcess([], 0, '', '')):
            options = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
            with self.subTest(result=type(result).__name__), mock.patch.object(
                    collector.subprocess, 'run', **options) as run:
                cache = {}
                for _ in range(2):
                    self.assertEqual(collector._classify_repo(public, cache),
                                     ('dynamic-llm-router', 'public'))
                    self.assertEqual(collector._classify_repo(private, cache), ('u592a', 'private'))
                self.assertEqual(run.call_count, 2)

    def test_collects_live_manual_run_with_no_saved_record_or_lane(self):
        job = dict(job_id='manual', worker='codex', state='running',
                   repo='/tmp/private-example', liveness_verified=True)
        with mock.patch.object(collector.live_jobs_feed, 'build_live_jobs_feed',
                               return_value={'running': [job]}) as feed:
            rows = collector.load_job_records(self.policy, NOW)
        feed.assert_called_once_with(self.policy, now=NOW, authoritative_only=True)
        result = telemetry_metrics.build_metrics(job_records=rows, now=NOW)
        self.assertEqual(result['flow']['wip_active_jobs'], 1)
        self.assertEqual(result['workers'][0]['active_jobs'], 1)

    def test_pr_counts_restore_after_full_page_and_ignore_closed_history(self):
        opened = [dict(state='OPEN', statusCheckRollup=[dict(status='QUEUED')])
                  for _ in range(200)]
        opened.append(dict(state='OPEN', statusCheckRollup=[]))
        merged = [dict(state='MERGED', mergedAt=NOW.isoformat()),
                  dict(state='MERGED', mergedAt=(NOW - timedelta(days=8)).isoformat())]
        with mock.patch.object(collector, '_gh_json', side_effect=[opened[:200], opened, merged]) as gh:
            records = collector.load_pr_records('owner/repo', now=NOW)
        flow = telemetry_metrics.compute_flow([], records, now=NOW)
        self.assertEqual(flow['prs_open_waiting_ci'], 200)
        self.assertEqual(flow['prs_open_waiting_review'], 1)
        self.assertEqual(flow['prs_merged_7d'], 1)
        args = [call.args[1] for call in gh.call_args_list]
        self.assertEqual([a[a.index('--limit') + 1] for a in args], ['200', '400', '200'])
        self.assertIn('merged:>=2026-12-20', args[-1])
        self.assertTrue(all('all' not in a for a in args))

    def test_pr_unavailable_partial_or_truncated_sources_stay_unknown(self):
        for responses in ([None], [[], None], [{}], [[{}] * 200]):
            with self.subTest(responses=len(responses)), mock.patch.object(
                    collector, '_gh_json', side_effect=responses), mock.patch.object(
                    collector, '_PR_MAX_LIMIT', 200):
                self.assertIsNone(collector.load_pr_records('owner/repo', now=NOW))
        with mock.patch.object(collector, '_gh_json', side_effect=[[], []]):
            records = collector.load_pr_records('owner/repo', now=NOW)
        self.assertEqual(telemetry_metrics.compute_flow([], records, now=NOW)['prs_merged_7d'], 0)

    def test_gh_failures_remain_unknown_and_disabled_repo_never_runs(self):
        with mock.patch.object(collector.subprocess, 'run') as run:
            self.assertIsNone(collector._gh_json(None, ['pr', 'list']))
            run.assert_not_called()
        for result in (OSError(), subprocess.TimeoutExpired('gh', 1),
                       subprocess.CompletedProcess([], 1, '', ''),
                       subprocess.CompletedProcess([], 0, 'not json', '')):
            options = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
            with mock.patch.object(collector.subprocess, 'run', **options):
                self.assertIsNone(collector._gh_json('owner/repo', ['pr', 'list']))

    def test_history_and_current_observations_supply_burn_and_resets(self):
        state = self.root / 'state'
        state.mkdir()
        reset = NOW + timedelta(hours=3)
        observation = dict(status='ok', read_at=NOW.isoformat(), evidence=dict(windows=dict(
            weekly=dict(percent_used=40, reset_at=reset.isoformat()))))
        (state / 'codex_quota_observation.json').write_text(json.dumps(observation))
        past_reset = (NOW - timedelta(days=1)).isoformat()
        history = [dict(worker='codex', window='weekly', percent_used=20,
                        collected_at=(NOW - timedelta(hours=2)).isoformat(), reset_at=reset.isoformat()),
                   dict(worker='codex', window='weekly', percent_used=70,
                        collected_at=(NOW - timedelta(days=2)).isoformat(), reset_at=past_reset),
                   dict(worker='codex', window='weekly', percent_used=80,
                        collected_at=(NOW - timedelta(days=2) + timedelta(hours=1)).isoformat(),
                        reset_at=past_reset)]
        snapshots = collector.load_quota_snapshots(self.root, ['codex'], usage_history=history)
        result = telemetry_metrics.build_metrics(
            snapshots, reset_history=telemetry_metrics.reset_history_from_usage_history(history, now=NOW),
            now=NOW)
        self.assertEqual(result['workers'][0]['burn_rate_pct_per_hour'], 10)
        self.assertEqual(result['resets']['completed_windows'], 1)
        self.assertEqual(result['resets']['utilized_pct_avg'], 80)

    def test_matching_history_does_not_drop_expired_observation_metadata(self):
        state = self.root / 'state'
        state.mkdir()
        read_at = (NOW - timedelta(minutes=15)).isoformat()
        expires_at = (NOW - timedelta(minutes=4)).isoformat()
        reset_at = (NOW + timedelta(hours=3)).isoformat()
        observation = dict(status='ok', read_at=read_at, evidence=dict(windows=dict(
            weekly=dict(percent_used=35, read_at=read_at, expires_at=expires_at,
                        reset_at=reset_at))))
        (state / 'codex_quota_observation.json').write_text(json.dumps(observation))
        history = [dict(worker='codex', window='weekly', percent_used=35,
                        collected_at=read_at, reset_at=reset_at)]
        snapshots = collector.load_quota_snapshots(self.root, ['codex'], usage_history=history)
        worker = telemetry_metrics.compute_workers(snapshots, [], now=NOW)[0]
        self.assertIsNone(worker['used_pct'])
        self.assertEqual(worker['status'], 'stale')

    def assert_stale_with_recent_history(self):
        earlier = dict(worker='codex', window='weekly', percent_used=20,
                       collected_at=(NOW - timedelta(hours=2)).isoformat(),
                       reset_at=(NOW + timedelta(hours=3)).isoformat())
        for used in (35, 100):
            history = [earlier, dict(earlier, percent_used=used,
                                    collected_at=(NOW - timedelta(minutes=2)).isoformat())]
            snapshots = collector.load_quota_snapshots(self.root, ['codex'], usage_history=history)
            for jobs in ([], [dict(worker='codex', status='running')]):
                with self.subTest(used=used, jobs=jobs):
                    worker = telemetry_metrics.build_metrics(
                        snapshots, job_records=jobs, workers=['codex'], now=NOW)['workers'][0]
                    self.assertEqual(worker['status'], 'stale')
                    for key in ('used_pct', 'remaining_pct', 'burn_rate_pct_per_hour'):
                        self.assertIsNone(worker[key])

    def test_unknown_observation_without_evidence_stays_stale_with_recent_history(self):
        state = self.root / 'state'
        state.mkdir()
        (state / 'codex_quota_observation.json').write_text(json.dumps(dict(
            status='unknown', evidence=None, read_at=NOW.isoformat())))
        self.assert_stale_with_recent_history()

    def test_missing_unreadable_or_malformed_observation_stays_stale_with_recent_history(self):
        state = self.root / 'state'
        state.mkdir()
        path = state / 'codex_quota_observation.json'
        # A directory at the cache path gives a real, portable read error.
        for kind in ('missing', 'unreadable', 'invalid-json', 'invalid-utf8', 'non-object'):
            with self.subTest(kind=kind):
                if kind == 'unreadable':
                    path.mkdir()
                elif kind == 'invalid-json':
                    path.write_text('{')
                elif kind == 'invalid-utf8':
                    path.write_bytes(b'\xff')
                elif kind == 'non-object':
                    path.write_text('[]')
                self.assert_stale_with_recent_history()
                if path.is_dir():
                    path.rmdir()
                elif path.exists():
                    path.unlink()

    def test_newer_history_cannot_revive_expired_or_non_ok_observation(self):
        state = self.root / 'state'
        state.mkdir()
        for kind in ('expired-cache', 'old-reading', 'expired-reset', 'unknown', 'error'):
            with self.subTest(kind=kind):
                window = dict(percent_used=40, reset_at=(NOW + timedelta(hours=3)).isoformat())
                read_at = NOW - timedelta(minutes=15)
                if kind == 'expired-cache':
                    window['expires_at'] = (NOW - timedelta(minutes=4)).isoformat()
                elif kind == 'old-reading':
                    read_at = NOW - timedelta(hours=1)
                elif kind == 'expired-reset':
                    window['reset_at'] = (NOW - timedelta(minutes=5)).isoformat()
                observation = dict(status=kind if kind in ('unknown', 'error') else 'ok',
                                   read_at=read_at.isoformat(),
                                   evidence=dict(windows=dict(weekly=window)))
                (state / 'codex_quota_observation.json').write_text(json.dumps(observation))
                self.assert_stale_with_recent_history()

    def test_fresh_observation_uses_earlier_history_despite_newer_and_extra_windows(self):
        state = self.root / 'state'
        state.mkdir()
        reset_at = (NOW + timedelta(hours=3)).isoformat()
        read_at = NOW - timedelta(minutes=10)
        observation = dict(status='ok', read_at=read_at.isoformat(), evidence=dict(windows=dict(
            weekly=dict(percent_used=40, reset_at=reset_at,
                        expires_at=(NOW + timedelta(minutes=5)).isoformat()))))
        (state / 'codex_quota_observation.json').write_text(json.dumps(observation))
        earlier = dict(worker='codex', window='weekly', percent_used=20,
                       collected_at=(read_at - timedelta(hours=2)).isoformat(), reset_at=reset_at)
        newer = dict(earlier, percent_used=100,
                     collected_at=(NOW - timedelta(minutes=2)).isoformat())
        history_only_window = dict(earlier, window='daily', percent_used=100)
        for history in ([earlier], [earlier, newer], [earlier, history_only_window],
                        [earlier, newer, history_only_window]):
            with self.subTest(history=history):
                snapshots = collector.load_quota_snapshots(self.root, ['codex'], usage_history=history)
                for jobs, status in (([], 'idle'), ([dict(worker='codex', status='running')], 'active')):
                    with self.subTest(status=status):
                        worker = telemetry_metrics.build_metrics(
                            snapshots, job_records=jobs, workers=['codex'], now=NOW)['workers'][0]
                        self.assertEqual(worker['status'], status)
                        self.assertEqual(worker['used_pct'], 40)
                        self.assertEqual(worker['remaining_pct'], 60)
                        self.assertEqual(worker['burn_rate_pct_per_hour'], 10)

    def test_unavailable_sources_publish_unknown_resets_burn_and_pr_counts(self):
        from llm_router.telemetry_publish import sanitize_metrics_for_public
        with mock.patch.object(collector.burn_down, 'load_snapshots', return_value=None), mock.patch.object(
                collector, 'load_job_records', return_value=([], False)), mock.patch.object(
                collector, 'load_quota_snapshots', return_value=[]), mock.patch.object(
                collector, '_gh_json', return_value=None):
            result = sanitize_metrics_for_public(collector.collect_metrics(
                self.policy, now=NOW, github_repo=None))
        self.assertEqual(result['resets'], dict(utilized_pct_avg=None, wasted_pct_avg=None,
                                               completed_windows=None, history=[]))
        self.assertIsNone(result['flow']['prs_merged_7d'])
        self.assertIsNone(result['flow']['wip_active_jobs'])
        self.assertTrue(all(row['active_jobs'] is None for row in result['workers']))
        self.assertTrue(all(row['burn_rate_pct_per_hour'] is None for row in result['workers']))

    def test_record_usage_readings_skips_duplicates_and_scores_without_waste_until_history(self):
        state_root = config.state_dir()
        state = state_root / 'state'
        state.mkdir(parents=True, exist_ok=True)
        read_at = NOW.isoformat()
        reset_at = (NOW + timedelta(hours=3)).isoformat()
        observation = dict(status='ok', read_at=read_at, evidence=dict(windows=dict(
            weekly=dict(percent_used=40, reset_at=reset_at))))
        (state / 'codex_quota_observation.json').write_text(json.dumps(observation))
        history_path = state / 'usage_snapshots.jsonl'
        history_path.unlink(missing_ok=True)
        self.assertEqual(collector.record_usage_readings(self.policy, state_root, ['codex']), 1)
        self.assertTrue(history_path.is_file())
        self.assertEqual(history_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(collector.record_usage_readings(self.policy, state_root, ['codex']), 0)
        saved = json.loads(history_path.read_text().strip())
        self.assertEqual(saved['source'], 'dashboard-collection')
        self.assertEqual(saved['collected_at'], read_at)
        metrics = collector.collect_metrics(self.policy, now=NOW, github_repo=None)
        factors = metrics['optimization_score']['factors']
        self.assertIsNone(factors['waste_avoidance'])
        self.assertEqual(metrics['optimization_score']['score'],
                         round((factors['utilization_balance'] + factors['gate_throughput']) / 2, 2))

    def test_main_publishes_separate_allowlisted_output_without_real_sources(self):
        terms = self.root / 'terms.txt'
        terms.write_text('private-example\n')
        public = self.root / 'snapshot'
        raw = self.root / 'private' / 'raw.json'
        metrics = telemetry_metrics.build_metrics(job_records=[dict(
            worker='codex', repo='private-example', visibility='private')], now=NOW,
            pr_records=None)
        with mock.patch.object(config, 'load_policy', return_value=self.policy), mock.patch.object(
                collector, 'collect_metrics', return_value=metrics):
            self.assertEqual(collector.main(['--raw-output', str(raw), '--output-dir', str(public),
                                             '--private-terms', str(terms), '--github-repo', '']), 0)
        result = json.loads((public / 'metrics.json').read_text())
        self.assertNotIn('private-example', json.dumps(result))
        self.assertIsNone(result['flow']['prs_merged_7d'])
        self.assertEqual(raw.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(public.iterdir()), [public / 'metrics.json'])
        with self.assertRaises(SystemExit):
            collector._reject_raw_metrics_in_public_dir(public / 'raw.json', public)


if __name__ == '__main__':
    unittest.main()
