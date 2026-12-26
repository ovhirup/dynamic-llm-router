"""Worker ranking for dashboard telemetry (Related: #549)."""
from datetime import datetime, timedelta, timezone
import json
import unittest

from llm_router import telemetry_metrics as metrics
from llm_router import worker_ranking

NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)


def coding_row(worker, job_id, *, hours=0, ok=True, tests_status='passed', tests_skipped=0, **extra):
    return dict(
        worker=worker,
        role='coding',
        job_id=job_id,
        finished_at=(NOW + timedelta(hours=hours)).isoformat().replace('+00:00', 'Z'),
        ok=ok,
        tests_status=tests_status,
        tests_skipped=tests_skipped,
        **extra,
    )


def review_row(worker, job_id, verdict, *, hours=0):
    return dict(
        worker=worker,
        role='review',
        job_id=job_id,
        finished_at=(NOW + timedelta(hours=hours)).isoformat().replace('+00:00', 'Z'),
        review_verdict=verdict,
    )


class WorkerRanking549Tests(unittest.TestCase):
    def test_insufficient_evidence_below_sample_floor(self):
        rows = [coding_row('codex', f'j-{i}') for i in range(4)]
        ranking = worker_ranking.build_worker_ranking(rows, (), now=NOW, min_attempts=5)
        overall = ranking['windows'][0]
        self.assertEqual(overall['coding']['ranked'], [])
        low = overall['coding']['insufficient_evidence']
        self.assertEqual(len(low), 1)
        self.assertEqual(low[0]['label'], 'insufficient evidence')
        self.assertIsNone(low[0].get('rank'))

    def test_separate_windows_and_failure_legend(self):
        rows = [coding_row('codex', f'j-{i}', hours=-i) for i in range(6)]
        rows.append(dict(role='coding', failure_kind='no_eligible_worker', finished_at=NOW.isoformat()))
        ranking = worker_ranking.build_worker_ranking(rows, (), now=NOW)
        self.assertEqual(len(ranking['windows']), 2)
        self.assertIn('infrastructure', ranking['failure_legend'])
        self.assertIn('worker_caused', ranking['failure_legend'])
        failures = ranking['windows'][0]['failures']
        self.assertGreaterEqual(failures['infrastructure_count'], 1)

    def test_coding_score_and_proof_bundle(self):
        rows = []
        for i in range(5):
            rows.append(coding_row('cursor', f'ok-{i}', pr_number=100 + i))
        rows.append(coding_row('cursor', 'bad', ok=False, failure_kind='failed_tests', tests_status='failed'))
        ranking = worker_ranking.build_worker_ranking(rows, (), now=NOW)
        ranked = ranking['windows'][0]['coding']['ranked']
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]['worker'], 'cursor')
        self.assertEqual(ranked[0]['rank'], 1)
        self.assertTrue(any(p['job_id'] == 'ok-0' for p in ranked[0]['proof']))

    def test_review_shows_verdict_mix_without_numeric_score(self):
        rows = [review_row('cursor', f'r-{i}', 'approve' if i % 2 == 0 else 'revise') for i in range(6)]
        ranking = worker_ranking.build_worker_ranking(rows, (), now=NOW)
        summary = ranking['windows'][0]['review']['summaries'][0]
        self.assertEqual(summary['verdict_mix'], {'approve': 3, 'revise': 3})
        self.assertNotIn('score', summary)
        self.assertNotIn('rank', summary)

    def test_revise_counts_against_subject_coder_not_reviewer(self):
        rows = [review_row('cursor', f'r-{i}', 'revise', hours=-i) for i in range(6)]
        for row in rows:
            row['subject_worker'] = 'codex'
        rows.extend([coding_row('codex', f'base-{i}', hours=-i) for i in range(6)])
        ranking = worker_ranking.build_worker_ranking(rows, (), now=NOW)
        coding = ranking['windows'][0]['coding']['ranked']
        self.assertEqual(len(coding), 1)
        self.assertEqual(coding[0]['worker'], 'codex')
        self.assertLess(coding[0]['score'], 100.0)
        review = ranking['windows'][0]['review']['summaries'][0]
        self.assertEqual(review['verdict_mix'], {'revise': 6})

    def test_coerce_run_records_rejects_path_string(self):
        self.assertEqual(worker_ranking.coerce_run_records('/tmp/results.json'), ())

    def test_output_has_no_private_paths_or_repo_slugs(self):
        rows = [coding_row('codex', f'safe-{i}') for i in range(6)]
        worker_rows = [dict(id='codex', used_pct=10.0, remaining_pct=90.0, status='ok',
                            burn_rate_pct_per_hour=1.0, seconds_to_reset=3600, reset_at='2026-12-28T00:00:00Z')]
        ranking = worker_ranking.build_worker_ranking(rows, worker_rows, now=NOW)
        blob = json.dumps(ranking)
        self.assertNotIn('/Users/', blob)
        self.assertNotIn('ovhirup/', blob)
        worker_ranking.assert_public_shape(ranking)

    def test_build_metrics_attaches_ranking_when_run_records_supplied(self):
        rows = [coding_row('codex', f'j-{i}', hours=-i) for i in range(6)]
        payload = metrics.build_metrics([], [], [], {}, now=NOW, run_records=rows)
        self.assertIn('worker_ranking', payload)
        self.assertEqual(payload['worker_ranking']['formula_doc'], 'worker-ranking.md')


if __name__ == '__main__':
    unittest.main()