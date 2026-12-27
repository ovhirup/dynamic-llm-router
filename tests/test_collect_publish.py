"""Synthetic dashboard collection tests; no real config, processes or network."""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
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
        history = [dict(worker='codex', window='weekly', percent_used=20,
                        collected_at=(NOW - timedelta(hours=2)).isoformat(), reset_at=reset.isoformat()),
                   dict(worker='codex', window='weekly', percent_used=80,
                        collected_at=(NOW - timedelta(days=2)).isoformat(),
                        reset_at=(NOW - timedelta(days=1)).isoformat())]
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
