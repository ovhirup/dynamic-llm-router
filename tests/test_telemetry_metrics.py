"""Offline contract and arithmetic tests for telemetry metrics (Related: #527)."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import unittest

from llm_router import telemetry_metrics as metrics


NOW = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)


def stamp(hours=0):
    return (NOW + timedelta(hours=hours)).isoformat()


def meter(worker='codex', used=40, hours=0, reset=4, window='daily', **extra):
    return dict(worker=worker, percent_used=used, read_at=stamp(hours),
                reset_at=stamp(reset), window=window, **extra)


class TelemetryMetricsTests(unittest.TestCase):
    def test_repo_name_fallback_includes_dlr_lanes(self):
        for name in ('dynamic-llm-router', 'dlr-day-9', 'dlr-lane', 'dlr-lane-1'):
            with self.subTest(name=name):
                self.assertEqual(metrics.classify_repo_path('/missing/' + name),
                                 ('dynamic-llm-router', 'public'))
        for name in ('u592a', 'dlr-lanes', 'dlr-lane-', 'dlr-laneprivate',
                     'dynamic-llm-router-private'):
            with self.subTest(name=name):
                self.assertEqual(metrics.classify_repo_path('/missing/' + name),
                                 (name, 'private'))
        self.assertEqual(metrics.classify_repo_path(None), ('unknown', 'private'))

    def test_relative_repo_names_use_the_same_name_only_fallback(self):
        for repo, expected in (('u592a', ('u592a', 'private')),
                               ('nested/u592a', ('u592a', 'private')),
                               ('dlr-lane-1', ('dynamic-llm-router', 'public')),
                               ('nested/dlr-lane-1', ('dynamic-llm-router', 'public'))):
            with self.subTest(repo=repo):
                self.assertEqual(metrics.classify_repo_path(repo), expected)

    def test_normal_multi_worker_contract_and_input_purity(self):
        snapshots = [meter(used=20, hours=-1), meter(), meter('claude', 80)]
        jobs = [dict(worker='codex', repo='alpha', visibility='public', status='running'),
                dict(worker='claude', repo='beta', status='done', finished_at=stamp(-1),
                     tests_status='passed', tests_skipped=0)]
        prs = [dict(state='merged', merged_at=stamp(-24)),
               dict(state='open', waiting='ci'), dict(state='open', waiting='review')]
        inputs = deepcopy((snapshots, jobs, prs))
        result = metrics.build_metrics(snapshots, jobs, [],
                                       {'ready_issues_count': 10, 'ideas_backlog_count': 20},
                                       now=NOW, pr_records=prs)
        self.assertEqual(set(result), {'schema_version', 'generated_at',
                         'refresh_interval_seconds', 'optimization_score', 'workers',
                         'resets', 'repo_allocation', 'flow', 'backlog'})
        self.assertEqual(result['schema_version'], '1.0')
        self.assertEqual(result['generated_at'], '2026-12-12T12:00:00Z')
        self.assertEqual(result['refresh_interval_seconds'], 300)
        codex = next(w for w in result['workers'] if w['id'] == 'codex')
        claude = next(w for w in result['workers'] if w['id'] == 'claude')
        self.assertEqual(codex, dict(id='codex', label='codex', used_pct=40.0,
                         remaining_pct=60.0, burn_rate_pct_per_hour=20.0,
                         reset_at='2026-12-12T16:00:00Z', seconds_to_reset=14400,
                         status='active', active_jobs=1))
        self.assertEqual(claude['status'], 'idle')
        self.assertEqual(result['flow'], dict(prs_merged_7d=1, prs_open_waiting_ci=1,
                         prs_open_waiting_review=1, zero_skip_pass_rate_pct=100.0,
                         wip_active_jobs=1))
        self.assertEqual(result['backlog']['estimated_runway_days'], 70.0)
        self.assertEqual((snapshots, jobs, prs), inputs)
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_stale_missing_and_invalid_meters_fail_closed(self):
        invalid = [meter(used=90, hours=-1), meter(used=None), meter(used=True),
                   meter(used=float('nan')), meter(used=float('inf')), meter(used=-1),
                   meter(used=101), meter(hours=1), meter(reset=0),
                   meter(status='unknown')]
        for snapshot in invalid:
            with self.subTest(snapshot=snapshot):
                result = metrics.build_metrics([snapshot], [], [], {}, now=NOW,
                                               workers=['codex', 'cursor'])
                for worker in result['workers']:
                    self.assertEqual(worker['status'], 'stale')
                    for key in ('used_pct', 'remaining_pct', 'burn_rate_pct_per_hour'):
                        self.assertIsNone(worker[key])
        for read_at in (None, 'bad', '2026-12-12T12:00:00'):
            snapshot = meter()
            snapshot['read_at'] = read_at
            self.assertEqual(metrics.compute_workers([snapshot], [], now=NOW)[0]['status'],
                             'stale')

    def test_active_missing_meter_and_exhausted_status(self):
        jobs = [dict(worker='cursor', status='testing'),
                dict(worker='codex', status='running')]
        workers = metrics.compute_workers([meter(used=100)], jobs, now=NOW)
        by_id = {w['id']: w for w in workers}
        self.assertEqual(by_id['codex']['status'], 'exhausted')
        self.assertEqual(by_id['cursor']['status'], 'stale')
        self.assertEqual(by_id['cursor']['active_jobs'], 1)

    def test_burn_rate_uses_same_window_and_reset_without_inventing_zero(self):
        cases = [([meter()], None),
                 ([meter(used=60, hours=-1), meter(used=40)], None),
                 ([meter(used=20, hours=-1, reset=-0.5), meter()], None),
                 ([meter(used=20, hours=-1, window='weekly'), meter()], None),
                 ([meter(used=40, hours=-1), meter()], 0.0),
                 ([meter(used=20, hours=-1), meter()], 20.0)]
        for snapshots, expected in cases:
            with self.subTest(snapshots=snapshots):
                worker = metrics.compute_workers(snapshots, [], now=NOW)[0]
                self.assertEqual(worker['burn_rate_pct_per_hour'], expected)

    def test_multi_window_fails_closed_and_selects_most_used(self):
        snapshots = [meter(used=40), meter(used=80, window='weekly')]
        self.assertEqual(metrics.compute_workers(snapshots, [], now=NOW)[0]['used_pct'], 80)
        snapshots.append(meter(used=90, hours=-1, window='monthly'))
        self.assertEqual(metrics.compute_workers(snapshots, [], now=NOW)[0]['status'], 'stale')
        # A newer invalid observation supersedes older valid evidence.
        self.assertEqual(metrics.compute_workers([meter(used=20, hours=-0.1),
                                                 meter(used=None)], [], now=NOW)[0]['status'],
                         'stale')

    def test_reset_utilized_and_wasted_are_complements(self):
        history = [dict(worker='codex', window_end=stamp(-24), utilized_pct=80),
                   dict(worker='claude', window_end=stamp(-1), utilized_pct=50),
                   dict(worker='codex', window_end=stamp(1), utilized_pct=90),
                   dict(worker='cursor', window_end='bad', utilized_pct=20),
                   dict(worker='cursor', window_end=stamp(-2), utilized_pct=None)]
        result = metrics.compute_resets(history, now=NOW)
        self.assertEqual(result['completed_windows'], 2)
        self.assertEqual(result['utilized_pct_avg'], 65.0)
        self.assertEqual(result['wasted_pct_avg'], 35.0)
        for row in result['history']:
            self.assertEqual(row['utilized_pct'] + row['wasted_pct'], 100.0)
        self.assertEqual(metrics.compute_resets([], now=NOW), dict(
            utilized_pct_avg=0.0, wasted_pct_avg=0.0, completed_windows=0, history=[]))

    def test_repo_worker_percentages_normalize_and_missing_visibility_is_private(self):
        jobs = [dict(worker='codex', repo='alpha', visibility='public'),
                dict(worker='claude', repo='alpha', visibility='public'),
                dict(worker='codex', repo='beta'),
                dict(repo='beta')]
        rows = metrics.compute_repo_allocation(jobs)
        self.assertAlmostEqual(sum(r['share_pct'] for r in rows), 100)
        self.assertEqual(sum(r['jobs_count'] for r in rows), len(jobs))
        for row in rows:
            self.assertAlmostEqual(sum(row['by_worker'].values()), 100)
        self.assertEqual(rows[0]['by_worker'], {'claude': 50.0, 'codex': 50.0})
        self.assertEqual(rows[1]['visibility'], 'private')
        # Conflicting visibility cannot accidentally promote a private repo.
        jobs.append(dict(worker='codex', repo='alpha', visibility='private'))
        self.assertEqual(metrics.compute_repo_allocation(jobs)[0]['visibility'], 'private')
        self.assertEqual(metrics.compute_repo_allocation([]), [])

    def test_backlog_thresholds_and_zero_throughput(self):
        for ready, expected in ((0, 'critical'), (1, 'critical'), (2, 'low'),
                                (6, 'low'), (7, 'healthy'), (10, 'healthy')):
            with self.subTest(ready=ready):
                result = metrics.compute_backlog({'ready_issues_count': ready,
                                                  'ideas_backlog_count': 500},
                                                 completed_issues_7d=7)
                self.assertEqual(result['estimated_runway_days'], float(ready))
                self.assertEqual(result['health'], expected)
        for ready, health in ((0, 'critical'), (1, 'healthy')):
            result = metrics.compute_backlog({'ready_issues_count': ready},
                                             completed_issues_7d=0)
            self.assertIsNone(result['estimated_runway_days'])
            self.assertEqual(result['health'], health)

    def test_flow_seven_day_window_and_zero_skip_evidence(self):
        prs = [dict(state='merged', merged_at=stamp(-168)),
               dict(state='merged', merged_at=stamp(-169)),
               dict(state='merged', merged_at=stamp(1)),
               dict(state='open', waiting='ci'), dict(state='closed', waiting='review')]
        jobs = [dict(finished_at=stamp(-1), tests_status='passed', tests_skipped=0),
                dict(finished_at=stamp(-1), tests_status='passed', tests_skipped=1),
                dict(finished_at=stamp(-1), tests_status='failed', tests_skipped=0),
                dict(finished_at=stamp(-1), tests_status='passed'),
                dict(finished_at=stamp(-200), tests_status='passed', tests_skipped=0),
                dict(status='running', tests_status='passed', tests_skipped=0)]
        flow = metrics.compute_flow(jobs, prs, now=NOW)
        self.assertEqual(flow['prs_merged_7d'], 1)
        self.assertEqual(flow['prs_open_waiting_ci'], 1)
        self.assertEqual(flow['prs_open_waiting_review'], 0)
        self.assertEqual(flow['zero_skip_pass_rate_pct'], 25.0)
        self.assertEqual(flow['wip_active_jobs'], 1)

    def test_correct_optimization_score_omits_waste_without_completed_history(self):
        base = metrics.build_metrics(
            [dict(worker='codex', window='weekly', percent_used=50, read_at=stamp(0),
                  reset_at=stamp(3600))],
            now=NOW, workers=['codex'])
        corrected = metrics.correct_optimization_score(base)
        factors = corrected['optimization_score']['factors']
        self.assertIsNone(factors['waste_avoidance'])
        self.assertEqual(corrected['optimization_score']['score'],
                         round((factors['utilization_balance'] + factors['gate_throughput']) / 2, 2))
        with_history = dict(base, resets=dict(utilized_pct_avg=0.0, wasted_pct_avg=None,
                                              completed_windows=1, history=[dict(
                                                  window_end=stamp(-1), worker='codex',
                                                  utilized_pct=0.0, wasted_pct=0.0)]))
        all_three = metrics.correct_optimization_score(with_history)
        self.assertEqual(all_three['optimization_score']['factors']['waste_avoidance'], 0.0)

    def test_optimization_formula_bounds_determinism_and_absent_evidence(self):
        workers = [dict(used_pct=20), dict(used_pct=80)]
        resets = dict(completed_windows=2, utilized_pct_avg=75.0)
        flow = dict(zero_skip_pass_rate_pct=50.0)
        result = metrics.compute_optimization_score(workers, resets, flow)
        self.assertEqual(result['factors'], dict(utilization_balance=40.0,
                                               waste_avoidance=75.0, gate_throughput=50.0))
        self.assertEqual(result['score'], 55.0)
        self.assertEqual(result['grade'], 'D')
        self.assertEqual(metrics.compute_optimization_score(workers, resets, flow), result)
        empty = metrics.build_metrics(now=NOW)
        self.assertEqual(empty['optimization_score']['score'], 0.0)
        self.assertIsNone(empty['flow']['zero_skip_pass_rate_pct'])
        for value in (-500, 0, 60, 70, 80, 90, 100, 500, float('nan'), None):
            score = metrics.compute_optimization_score(
                [dict(used_pct=value)], dict(completed_windows=1, utilized_pct_avg=value),
                dict(zero_skip_pass_rate_pct=value))
            self.assertTrue(0 <= score['score'] <= 100)
            self.assertIn(score['grade'], ('A', 'B', 'C', 'D'))
            json.dumps(score, allow_nan=False)

    def test_explicit_clock_must_be_aware(self):
        for now in (None, 'invalid', datetime(2026, 12, 12)):
            with self.subTest(now=now), self.assertRaises(ValueError):
                metrics.build_metrics(now=now)

    def test_missing_pr_and_issue_sources_stay_unknown(self):
        result = metrics.build_metrics(now=NOW, issue_counts=None, pr_records=None)
        self.assertIsNone(result['flow']['prs_merged_7d'])
        self.assertIsNone(result['backlog']['ready_issues_count'])
        self.assertIsNone(result['backlog']['ideas_backlog_count'])

    def test_merge_job_records_prefers_scheduler_running_rows(self):
        saved = [dict(job_id='a', worker='codex', repo='alpha', status='committed',
                      finished_at=stamp(-1), tests_status='passed', tests_skipped=0)]
        running = [dict(job_id='a', worker='cursor', repo='alpha', state='running',
                        status='running', finished_at=None)]
        rows = metrics.merge_job_records(saved, running)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['worker'], 'cursor')
        self.assertEqual(rows[0]['status'], 'running')

    def test_metrics_merge_ignores_orphan_worktrees_and_stale_saved_running(self):
        saved = [
            dict(job_id='saved-run', worker='codex', repo='alpha', status='running',
                 visibility='public'),
            *[dict(job_id=f'stale-{index}', worker='cursor', repo='beta', status='running')
              for index in range(50)],
        ]
        running = [dict(job_id='orphan-worktree', worker='claude', repo='gamma', state='running')]
        rows = metrics.merge_job_records_for_metrics(saved, running)
        flow = metrics.compute_flow(rows, [], now=NOW)
        self.assertEqual(flow['wip_active_jobs'], 0)
        workers = metrics.compute_workers([], rows, now=NOW, workers=['codex', 'cursor', 'claude'])
        self.assertTrue(all(worker['active_jobs'] == 0 for worker in workers))

    def test_metrics_merge_counts_scheduler_running_with_saved_record(self):
        saved = [dict(job_id='live', worker='codex', repo='alpha', status='running')]
        running = [dict(job_id='live', worker='cursor', repo='alpha', state='running')]
        rows = metrics.merge_job_records_for_metrics(saved, running)
        self.assertEqual(metrics.compute_flow(rows, [], now=NOW)['wip_active_jobs'], 1)

    def test_verified_manual_and_lane_runs_need_no_finished_record(self):
        running = [dict(job_id=name, worker=worker, state='running', liveness_verified=True)
                   for name, worker in [('manual', 'codex'), ('lane', 'claude')]]
        rows = metrics.merge_job_records_for_metrics([], running)
        self.assertEqual(metrics.compute_flow(rows, [], now=NOW)['wip_active_jobs'], 2)
        self.assertEqual({row['id']: row['active_jobs']
                          for row in metrics.compute_workers([], rows, now=NOW)},
                         {'claude': 1, 'codex': 1})

    def test_observation_freshness_expiry_is_not_a_quota_reset(self):
        rows = metrics.quota_snapshots_from_observation('codex', dict(
            status='ok', read_at=stamp(), evidence=dict(windows=dict(daily=dict(
                percent_used=20, expires_at=stamp(1))))))
        self.assertIsNone(rows[0]['reset_at'])
        worker = metrics.compute_workers(rows, [], now=NOW)[0]
        self.assertIsNone(worker['seconds_to_reset'])
        self.assertIsNone(worker['burn_rate_pct_per_hour'])

    def test_expired_observation_expires_at_not_published_as_current(self):
        read_at = (NOW - timedelta(minutes=15)).isoformat()
        expires_at = (NOW - timedelta(minutes=4)).isoformat()
        rows = metrics.quota_snapshots_from_observation('codex', dict(
            status='ok', read_at=read_at, evidence=dict(windows=dict(weekly=dict(
                percent_used=35, read_at=read_at, observed_at=read_at,
                expires_at=expires_at, reset_at=stamp(24))))))
        jobs = [dict(worker='codex', repo='alpha', status='running')]
        worker = metrics.compute_workers(rows, jobs, now=NOW)[0]
        self.assertIsNone(worker['used_pct'])
        self.assertEqual(worker['status'], 'stale')
        self.assertEqual(worker['active_jobs'], 1)

    def test_usage_history_does_not_override_observation_freshness(self):
        read_at = (NOW - timedelta(minutes=15)).isoformat()
        expires_at = (NOW - timedelta(minutes=4)).isoformat()
        reset_at = stamp(24)
        observation = metrics.quota_snapshots_from_observation('codex', dict(
            status='ok', read_at=read_at, evidence=dict(windows=dict(weekly=dict(
                percent_used=35, read_at=read_at, expires_at=expires_at, reset_at=reset_at)))))
        history = [dict(worker='codex', window='weekly', percent_used=35,
                        collected_at=read_at, reset_at=reset_at)]
        merged = observation + metrics.quota_snapshots_from_usage_history(history)
        self.assertEqual(merged[0].get('expires_at'), expires_at)
        worker = metrics.compute_workers(merged, [], now=NOW)[0]
        self.assertIsNone(worker['used_pct'])
        self.assertEqual(worker['status'], 'stale')

    def test_usage_history_alone_never_supplies_current_state(self):
        for used in (0, 35, 100):
            with self.subTest(used=used):
                history = [dict(worker='codex', window='weekly', percent_used=used,
                                collected_at=stamp(-0.1), reset_at=stamp(24))]
                original = deepcopy(history)
                rows = metrics.quota_snapshots_from_usage_history(history)
                self.assertTrue(rows[0]['_history'])
                worker = metrics.compute_workers(rows, [], now=NOW)[0]
                self.assertEqual(worker['status'], 'stale')
                for key in ('used_pct', 'remaining_pct', 'burn_rate_pct_per_hour'):
                    self.assertIsNone(worker[key])
                self.assertEqual(history, original)

    def test_reset_history_counts_each_expired_window_once_without_next_reading(self):
        def point(hours, reset, used):
            return dict(worker='codex', window='daily', collected_at=stamp(hours),
                        reset_at=stamp(reset), percent_used=used)
        history = [point(-4, -2, 40), point(-3, -2, 80), point(-3, -2, 80),
                   point(-1, 4, 10), point(1, 4, 20), point(-1, -2, 99)]
        result = metrics.reset_history_from_usage_history(history, now=NOW)
        self.assertEqual(result, [dict(worker='codex', window_end=stamp(-2).replace('+00:00', 'Z'),
                                       utilized_pct=80.0)])
        self.assertEqual(metrics.reset_history_from_usage_history(history[:3], now=NOW), result)

    def test_reset_history_ignores_sliding_reset_at_and_refresh_dips(self):
        def point(hours, reset_hours, used):
            read = NOW + timedelta(hours=hours)
            return dict(worker='codex', window='weekly', percent_used=used,
                        collected_at=read.isoformat(),
                        reset_at=(read + timedelta(hours=reset_hours)).isoformat())
        sliding = [point(-48 + index * (5 / 60), 5, 40 + (index % 3))
                   for index in range(200)]
        self.assertEqual(metrics.reset_history_from_usage_history(sliding, now=NOW), [])
        refresh = [
            dict(worker='codex', window='weekly', percent_used=60,
                 collected_at=stamp(-2), reset_at=stamp(-1)),
            dict(worker='codex', window='weekly', percent_used=55,
                 collected_at=stamp(-1), reset_at=stamp(4)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(refresh, now=NOW), [])
        dipped = [
            dict(worker='codex', window='weekly', percent_used=50,
                 collected_at=stamp(-4), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=48,
                 collected_at=stamp(-3), reset_at=stamp(-2)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(dipped, now=NOW), [
            dict(worker='codex', window_end=stamp(-2).replace('+00:00', 'Z'), utilized_pct=48.0),
        ])
        sliding_gap = [
            dict(worker='codex', window='5h', percent_used=0,
                 collected_at=stamp(-10), reset_at=stamp(-5)),
            dict(worker='codex', window='5h', percent_used=0,
                 collected_at=stamp(-1), reset_at=stamp(4)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(sliding_gap, now=NOW), [])
        early_refresh = [
            dict(worker='codex', window='weekly', percent_used=60,
                 collected_at=stamp(-5), reset_at=stamp(-1)),
            dict(worker='codex', window='weekly', percent_used=65,
                 collected_at=stamp(-4), reset_at=stamp(-1)),
            dict(worker='codex', window='weekly', percent_used=10,
                 collected_at=stamp(-3), reset_at=stamp(2)),
            dict(worker='codex', window='weekly', percent_used=12,
                 collected_at=stamp(-2), reset_at=stamp(2)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(early_refresh, now=NOW), [])
        real = [
            dict(worker='codex', window='weekly', percent_used=70,
                 collected_at=stamp(-6), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=71,
                 collected_at=stamp(-5), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=5,
                 collected_at=stamp(-1), reset_at=stamp(4)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(real, now=NOW), [
            dict(worker='codex', window_end=stamp(-2).replace('+00:00', 'Z'), utilized_pct=71.0),
        ])

    def test_reset_history_distinct_collected_at_for_stable_window(self):
        end = stamp(-2).replace('+00:00', 'Z')
        history = [
            dict(worker='codex', window='weekly', percent_used=40,
                 collected_at=stamp(-4), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=90,
                 collected_at=stamp(-4), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=80,
                 collected_at=stamp(-3), reset_at=stamp(-2)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(history, now=NOW), [
            dict(worker='codex', window_end=end, utilized_pct=80.0),
        ])

    def test_reset_history_ignores_duplicate_rows_same_collected_at(self):
        row = dict(worker='codex', window='weekly', percent_used=40,
                   collected_at=stamp(-4), reset_at=stamp(-2))
        duplicate_only = [row, dict(row)]
        self.assertEqual(
            metrics.reset_history_from_usage_history(duplicate_only, now=NOW), [])
        with_later_rollover = duplicate_only + [
            dict(worker='codex', window='weekly', percent_used=5,
                 collected_at=stamp(-1), reset_at=stamp(4)),
        ]
        self.assertEqual(
            metrics.reset_history_from_usage_history(with_later_rollover, now=NOW), [])

    def test_reset_history_dedupes_completed_windows_per_quota_window(self):
        end = stamp(-2).replace('+00:00', 'Z')
        history = [
            dict(worker='codex', window='5h', percent_used=30,
                 collected_at=stamp(-4), reset_at=stamp(-2)),
            dict(worker='codex', window='5h', percent_used=35,
                 collected_at=stamp(-3), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=50,
                 collected_at=stamp(-4), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=55,
                 collected_at=stamp(-3), reset_at=stamp(-2)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(history, now=NOW), [
            dict(worker='codex', window_end=end, utilized_pct=35.0),
            dict(worker='codex', window_end=end, utilized_pct=55.0),
        ])

    def test_reset_history_utilization_is_last_reading_in_window(self):
        history = [
            dict(worker='codex', window='weekly', percent_used=90,
                 collected_at=stamp(-4), reset_at=stamp(-2)),
            dict(worker='codex', window='weekly', percent_used=40,
                 collected_at=stamp(-3), reset_at=stamp(-2)),
        ]
        self.assertEqual(metrics.reset_history_from_usage_history(history, now=NOW), [
            dict(worker='codex', window_end=stamp(-2).replace('+00:00', 'Z'), utilized_pct=40.0),
        ])

    def test_status_context_queued_counts_as_waiting_for_ci(self):
        item = dict(state='OPEN', mergedAt=None, statusCheckRollup=[
            dict(__typename='StatusContext', status='QUEUED'),
            dict(__typename='CheckRun', state='SUCCESS'),
        ])
        row = metrics.pr_record_from_github_item(item)
        self.assertEqual(row['waiting'], 'ci')

    def test_tests_skipped_from_job_record(self):
        job = dict(tests_status='passed', tests=[dict(
            returncode=0, tail='Ran 3 tests in 0.01s\n\nOK')])
        self.assertEqual(metrics.tests_skipped_from_job(job), 0)
        job['tests_skipped'] = 2
        self.assertEqual(metrics.tests_skipped_from_job(job), 2)

    def test_private_repo_weighted_shares_after_allocation(self):
        jobs = [dict(worker='claude', repo='a', visibility='private'),
                dict(worker='codex', repo='b', visibility='private'),
                dict(worker='cursor', repo='c', visibility='private')]
        rows = metrics.compute_repo_allocation(jobs)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertAlmostEqual(sum(row['by_worker'].values()), 100)

    def test_quota_history_enables_burn_rate(self):
        snapshots = metrics.quota_snapshots_from_usage_history([dict(
            worker='codex', window='daily', percent_used=20,
            collected_at=stamp(-2), reset_at=stamp(4))]) + [meter(used=40)]
        self.assertEqual(metrics.compute_workers(snapshots, [], now=NOW)[0]['burn_rate_pct_per_hour'],
                         10.0)

    def test_generators_match_list_inputs_in_helpers_and_aggregate(self):
        snapshots = [meter()]
        jobs = [dict(worker='codex', repo='alpha', status='running'),
                dict(worker='cursor', repo='beta', finished_at=stamp(-1),
                     tests_status='passed', tests_skipped=0)]
        prs = [dict(state='merged', merged_at=stamp(-1)),
               dict(state='open', waiting='ci'), dict(state='open', waiting='review')]
        self.assertEqual(metrics.compute_workers(iter(snapshots), iter(jobs), now=NOW),
                         metrics.compute_workers(snapshots, jobs, now=NOW))
        self.assertEqual(metrics.compute_flow(iter(jobs), iter(prs), now=NOW),
                         metrics.compute_flow(jobs, prs, now=NOW))
        self.assertEqual(metrics.build_metrics(iter(snapshots), iter(jobs), now=NOW,
                                               pr_records=iter(prs)),
                         metrics.build_metrics(snapshots, jobs, now=NOW, pr_records=prs))


if __name__ == '__main__':
    unittest.main()
