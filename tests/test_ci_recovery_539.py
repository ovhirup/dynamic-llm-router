"""Tests for CI concurrency scoping, cancelled-only reruns and the idle PR watchdog (#539)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import tempfile
import unittest

from llm_router import ci_recovery as cr

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ('ci.yml', 'gate-ubuntu.yml', 'hermetic-git-config.yml', 'quickstart.yml', 'wheel-install.yml')
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
SHA = 'a' * 40


def check(name, conclusion, status='completed', runner='GitHub Actions 7', job_id=None, run_id=900):
    return {
        'name': name,
        'status': status,
        'conclusion': conclusion,
        'runner_name': runner,
        'job_id': job_id if job_id is not None else abs(hash(name)) % 100000,
        'run_id': run_id,
    }


def _top_level_block(text, key):
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.rstrip() == f'{key}:':
            block = []
            for nxt in lines[i + 1:]:
                if nxt and not nxt.startswith(' '):
                    break
                block.append(nxt)
            return '\n'.join(block)
    return None


class WorkflowConcurrencyTests(unittest.TestCase):
    def test_every_pr_workflow_has_workflow_and_ref_scoped_group(self):
        for name in WORKFLOWS:
            with self.subTest(workflow=name):
                text = (ROOT / '.github' / 'workflows' / name).read_text()
                self.assertIn('pull_request:', text)
                block = _top_level_block(text, 'concurrency')
                self.assertIsNotNone(block, f'{name} has no top-level concurrency block')
                group = re.search(r'^\s+group:\s*(.+)$', block, re.M)
                self.assertIsNotNone(group)
                self.assertIn('github.workflow', group.group(1))
                self.assertIn('github.ref', group.group(1))
                # Push runs (main) get a per-commit group so a PR run can never cancel or replace them.
                self.assertIn('github.sha', group.group(1))
                cancel = re.search(r'^\s+cancel-in-progress:\s*(.+)$', block, re.M)
                self.assertIsNotNone(cancel)
                self.assertNotEqual(cancel.group(1).strip(), 'true')
                self.assertIn("github.event_name == 'pull_request'", cancel.group(1))

    def test_group_differs_per_pr_and_never_collides_with_main_push(self):
        def group_for(event_name, ref, sha, workflow='CI'):
            # Mirror the expression used in the workflow files.
            tail = 'pr' if event_name == 'pull_request' else sha
            return f'{workflow}-{ref}-{tail}'

        pr_a = group_for('pull_request', 'refs/pull/534/merge', '1' * 40)
        pr_a_new = group_for('pull_request', 'refs/pull/534/merge', '2' * 40)
        pr_b = group_for('pull_request', 'refs/pull/535/merge', '3' * 40)
        main1 = group_for('push', 'refs/heads/main', '4' * 40)
        main2 = group_for('push', 'refs/heads/main', '5' * 40)
        self.assertEqual(pr_a, pr_a_new)  # newer commit on same PR cancels the old run
        self.assertNotEqual(pr_a, pr_b)
        self.assertNotEqual(main1, main2)
        self.assertNotIn(main1, {pr_a, pr_b})
        text = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text()
        self.assertIn(
            "group: ${{ github.workflow }}-${{ github.ref }}-${{ github.event_name == 'pull_request' && 'pr' || github.sha }}",
            text,
        )


class ClassifyTests(unittest.TestCase):
    def test_cancelled_only_head(self):
        result = cr.classify_head([check('test (3.12)', 'success'), check('test (3.11)', 'cancelled')])
        self.assertEqual(result['state'], cr.STATE_CANCELLED_ONLY)
        self.assertEqual([c['name'] for c in result['cancelled']], ['test (3.11)'])
        self.assertEqual(result['failed'], [])

    def test_cancelled_never_counts_as_passing(self):
        result = cr.classify_head([check('a', 'cancelled'), check('b', 'cancelled')])
        self.assertNotEqual(result['state'], cr.STATE_GREEN)
        self.assertEqual(result['passed'], [])
        self.assertFalse(cr.is_green([check('a', 'success'), check('b', 'cancelled')]))
        self.assertTrue(cr.is_green([check('a', 'success'), check('b', 'skipped')]))

    def test_failure_wins_over_cancelled(self):
        result = cr.classify_head([check('a', 'failure'), check('b', 'cancelled')])
        self.assertEqual(result['state'], cr.STATE_FAILED)
        for conclusion in ('timed_out', 'action_required', 'startup_failure'):
            self.assertEqual(cr.classify_head([check('a', conclusion)])['state'], cr.STATE_FAILED)

    def test_pending_and_empty(self):
        self.assertEqual(cr.classify_head([check('a', None, status='in_progress')])['state'], cr.STATE_PENDING)
        self.assertEqual(cr.classify_head([])['state'], cr.STATE_PENDING)

    def test_unassigned_runner_is_infrastructure_cancellation(self):
        infra = check('test (macos-latest, 3.11)', 'cancelled', runner='')
        normal = check('test (ubuntu, 3.12)', 'cancelled')
        self.assertTrue(cr.is_infra_cancellation(infra))
        self.assertTrue(cr.is_infra_cancellation(dict(infra, runner_name=None)))
        self.assertFalse(cr.is_infra_cancellation(normal))
        self.assertFalse(cr.is_infra_cancellation(check('x', 'failure', runner='')))
        result = cr.classify_head([infra, normal])
        self.assertEqual([c['name'] for c in result['infra_cancelled']], ['test (macos-latest, 3.11)'])

    def test_rollup_shape_is_normalised(self):
        rollup = {'__typename': 'CheckRun', 'name': 'gate', 'status': 'COMPLETED', 'conclusion': 'CANCELLED',
                  'detailsUrl': 'https://github.com/o/r/actions/runs/123/job/456'}
        norm = cr.normalise_check(rollup)
        self.assertEqual(norm['conclusion'], 'cancelled')
        self.assertEqual(norm['run_id'], 123)
        self.assertEqual(norm['job_id'], 456)


class PlanRerunTests(unittest.TestCase):
    def test_plans_rerun_of_cancelled_jobs_with_log_record(self):
        state = {}
        checks = [check('ok', 'success'), check('c', 'cancelled', job_id=11)]
        plan = cr.plan_rerun(538, SHA, checks, state, now=NOW)
        self.assertEqual(plan['action'], cr.ACTION_RERUN)
        self.assertEqual([j['job_id'] for j in plan['jobs']], [11])
        self.assertEqual(plan['attempt'], 1)
        self.assertTrue(plan['records'])
        rec = plan['records'][0]
        self.assertEqual(rec['event'], 'ci_rerun_planned')
        self.assertEqual(rec['pr'], 538)
        self.assertEqual(rec['head_sha'], SHA)
        json.dumps(plan['records'])

    def test_failures_are_never_rerun(self):
        state = {}
        plan = cr.plan_rerun(1, SHA, [check('f', 'failure'), check('c', 'cancelled')], state, now=NOW)
        self.assertEqual(plan['action'], cr.ACTION_NONE)
        self.assertEqual(plan['jobs'], [])
        self.assertEqual(state, {})

    def test_rerun_cap_stops_infinite_loop(self):
        state = {}
        checks = [check('c', 'cancelled')]
        actions = []
        t = NOW
        for _ in range(10):
            plan = cr.plan_rerun(1, SHA, checks, state, now=t)
            actions.append(plan['action'])
            if plan['action'] == cr.ACTION_RERUN:
                cr.record_rerun(state, SHA, now=t)
            t += timedelta(hours=1)
        self.assertEqual(actions.count(cr.ACTION_RERUN), cr.DEFAULT_MAX_RERUNS)
        self.assertEqual(cr.DEFAULT_MAX_RERUNS, 2)
        self.assertTrue(all(a == cr.ACTION_ALERT for a in actions[2:]))

    def test_cap_is_per_head_sha(self):
        state = {}
        checks = [check('c', 'cancelled')]
        for _ in range(2):
            cr.record_rerun(state, SHA, now=NOW)
        self.assertEqual(cr.plan_rerun(1, SHA, checks, state, now=NOW)['action'], cr.ACTION_ALERT)
        self.assertEqual(cr.plan_rerun(1, 'b' * 40, checks, state, now=NOW)['action'], cr.ACTION_RERUN)

    def test_infra_cancellation_waits_for_backoff_then_alerts_at_cap(self):
        state = {}
        checks = [check('test (macos-latest, 3.11)', 'cancelled', runner='')]
        first = cr.plan_rerun(538, SHA, checks, state, now=NOW)
        self.assertEqual(first['action'], cr.ACTION_RERUN)
        self.assertTrue(first['infra'])
        self.assertEqual(first['records'][0]['reason'], 'infrastructure_cancellation')
        cr.record_rerun(state, SHA, now=NOW)

        soon = cr.plan_rerun(538, SHA, checks, state, now=NOW + timedelta(seconds=10))
        self.assertEqual(soon['action'], cr.ACTION_WAIT)
        self.assertGreater(soon['delay_seconds'], 0)

        later = NOW + timedelta(seconds=soon['delay_seconds'] + 10)
        second = cr.plan_rerun(538, SHA, checks, state, now=later)
        self.assertEqual(second['action'], cr.ACTION_RERUN)
        cr.record_rerun(state, SHA, now=later)

        capped = cr.plan_rerun(538, SHA, checks, state, now=later + timedelta(days=1))
        self.assertEqual(capped['action'], cr.ACTION_ALERT)
        alert = [r for r in capped['records'] if r['event'] == 'ci_rerun_cap_reached']
        self.assertEqual(len(alert), 1)
        self.assertEqual(alert[0]['level'], 'alert')
        self.assertTrue(alert[0]['infra'])

    def test_backoff_grows(self):
        self.assertLess(cr.backoff_seconds(0), cr.backoff_seconds(1))

    def test_state_round_trip_and_execute_uses_injected_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'reruns.json'
            state = cr.load_state(path)
            self.assertEqual(state, {})
            checks = [check('c', 'cancelled', job_id=77, run_id=555)]
            plan = cr.plan_rerun(9, SHA, checks, state, now=NOW)
            calls = []
            records = cr.execute_rerun(plan, state, now=NOW, runner=lambda argv: calls.append(argv) or 0)
            self.assertEqual(calls, [['gh', 'run', 'rerun', '555', '--job', '77']])
            self.assertEqual(records[-1]['event'], 'ci_rerun_requested')
            cr.save_state(path, state)
            self.assertEqual(cr.load_state(path)[SHA]['count'], 1)
            log = Path(tmp) / 'log.jsonl'
            cr.emit(records, log)
            self.assertEqual(len(log.read_text().splitlines()), len(records))

    def test_execute_refuses_non_rerun_plan(self):
        state = {}
        plan = cr.plan_rerun(1, SHA, [check('f', 'failure')], state, now=NOW)
        calls = []
        self.assertEqual(cr.execute_rerun(plan, state, now=NOW, runner=calls.append), [])
        self.assertEqual(calls, [])


class WatchdogTests(unittest.TestCase):
    green = [check('a', 'success'), check('b', 'success')]

    def test_wakes_review_when_not_started(self):
        event = cr.watchdog_check({'number': 535, 'author': 'claude', 'head_sha': SHA}, self.green, now=NOW)
        self.assertIsNotNone(event)
        self.assertEqual(event['event'], 'pr_watchdog_wake')
        self.assertEqual(event['enqueue'], 'non_author_review')
        self.assertEqual(event['exclude_reviewer'], 'claude')
        self.assertFalse(event['approve'])
        self.assertFalse(event['merge'])
        self.assertFalse(event['bypass_gate'])

    def test_wakes_merge_check_when_idle_over_ten_minutes(self):
        pr = {'number': 535, 'author': 'claude', 'head_sha': SHA, 'review_done': True,
              'gate_last_activity': NOW - timedelta(minutes=11)}
        event = cr.watchdog_check(pr, self.green, now=NOW)
        self.assertEqual(event['enqueue'], 'merge_gate_check')
        self.assertEqual(event['idle_minutes'], 11)

    def test_no_event_when_recently_active(self):
        pr = {'number': 535, 'author': 'claude', 'gate_last_activity': NOW - timedelta(minutes=9)}
        self.assertIsNone(cr.watchdog_check(pr, self.green, now=NOW))

    def test_no_event_when_ci_not_green(self):
        pr = {'number': 535, 'author': 'claude'}
        self.assertIsNone(cr.watchdog_check(pr, [check('a', 'success'), check('b', 'cancelled')], now=NOW))
        self.assertIsNone(cr.watchdog_check(pr, [check('a', 'failure')], now=NOW))
        self.assertIsNone(cr.watchdog_check(dict(pr, state='MERGED'), self.green, now=NOW))


if __name__ == '__main__':
    unittest.main()
