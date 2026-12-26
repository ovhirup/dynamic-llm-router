"""Regression tests for CI recovery wiring and rerun accounting (#554)."""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

from llm_router import ci_recovery as cr

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
SHA = 'a' * 40


def cancelled_job(name='gate', run_id=555, job_id=77):
    return {
        'name': name,
        'status': 'completed',
        'conclusion': 'cancelled',
        'run_id': run_id,
        'job_id': job_id,
        'runner_name': 'GitHub Actions 7',
    }


class ExecuteRerunAccountingTests(unittest.TestCase):
    def test_no_history_when_every_rerun_fails(self):
        state = {}
        plan = cr.plan_rerun(9, SHA, [cancelled_job()], state, now=NOW)
        records = cr.execute_rerun(plan, state, now=NOW, runner=lambda argv: 1)
        self.assertNotIn('ci_rerun_requested', [r['event'] for r in records])
        self.assertEqual(state, {})

    def test_no_history_when_jobs_are_not_rerunnable(self):
        state = {}
        plan = cr.plan_rerun(9, SHA, [{'name': 'x', 'status': 'completed', 'conclusion': 'cancelled'}], state, now=NOW)
        records = cr.execute_rerun(plan, state, now=NOW, runner=lambda argv: 0)
        self.assertNotIn('ci_rerun_requested', [r['event'] for r in records])
        self.assertEqual(state, {})

    def test_counts_only_accepted_reruns(self):
        state = {}
        checks = [cancelled_job('a', 10, 1), cancelled_job('b', 11, 2)]
        plan = cr.plan_rerun(3, SHA, checks, state, now=NOW)

        def runner(argv):
            return 0 if argv[-1] == '1' else 1

        records = cr.execute_rerun(plan, state, now=NOW, runner=runner)
        self.assertEqual([r['event'] for r in records if r['event'] == 'ci_rerun_requested'], ['ci_rerun_requested'])
        self.assertEqual(state[SHA]['count'], 1)


class TickRecoveryTests(unittest.TestCase):
    def test_tick_runs_watchdog_when_meta_present(self):
        green = [
            {'name': 'a', 'status': 'completed', 'conclusion': 'success'},
            {'name': 'b', 'status': 'completed', 'conclusion': 'success'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'log.jsonl'
            outcome = cr.tick_recovery(
                7, SHA, green, {}, now=NOW, log_path=log,
                pr_meta={'author': 'coder', 'review_done': False, 'gate_last_activity': None},
            )
            self.assertEqual(outcome['wake']['event'], 'pr_watchdog_wake')
            self.assertIn('pr_watchdog_wake', log.read_text())


if __name__ == '__main__':
    unittest.main()