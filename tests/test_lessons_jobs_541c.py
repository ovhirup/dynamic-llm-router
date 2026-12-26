"""Lessons to ledger jobs (#541): offline synthetic fixtures only."""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401
from llm_router import ledger_intake as li
from llm_router import lessons_jobs as lj
from llm_router import scheduler

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
SIGNING = b'synthetic-test-signing-material'
APPROVERS = ('owner-a',)


def job(issue, revision='r1', **kw):
    record = {'type': 'job', 'issue': issue, 'revision': revision}
    record.update(kw)
    record['approval'] = {'owner': 'owner-a', 'revision': revision,
                          'sig': li.sign(SIGNING, record, 'owner-a')}
    return record


class Harness:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = li.Ledger(self.root / 'ledger.jsonl')
        self.claims = li.ClaimStore(self.root / 'claims.json')
        self.started = []

    def start(self, record, owner, token):
        self.started.append((record['issue'], owner, token, record.get('reviewer')))
        return f'job-{record["issue"]}-{token}'

    def policy(self, lessons_enabled=True):
        cfg = {'enabled': True, 'path': str(self.root / 'ledger.jsonl'),
               'claims': str(self.root / 'claims.json'), 'approvers': list(APPROVERS),
               'lessons': {'enabled': lessons_enabled}}
        return {'scheduler': {'ledger': cfg}, 'worker_order': ['bot-1', 'bot-2', 'grok-bot'],
                'unmetered_workers': ['bot-1', 'bot-2'],
                'run_task': {'commands': {'bot-1': ['true'], 'bot-2': ['true'], 'grok-bot': ['true']}}}

    def tick(self, policy=None, now=NOW, owners=('bot-1', 'bot-2'), evidences=None, **kw):
        policy = policy or self.policy()
        return scheduler.ledger_tick(policy, now, key=SIGNING, start=self.start, owners=list(owners),
                                     evidences=evidences or {}, **kw)


class LessonIngestTests(unittest.TestCase):
    def test_new_safe_lesson_creates_job_and_dispatches_with_reviewer(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: add guard in parser',
                         'layer': 'loop', 'code_change': True})
        result = h.tick()
        jobs = [r for r in h.ledger.read() if r.get('type') == 'job']
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].get('lesson_ref'), 'L1')
        self.assertEqual(result['dispatched'], [jobs[0]['issue']])
        self.assertEqual(len(h.started), 1)
        worker, reviewer = h.started[0][1], h.started[0][3]
        self.assertIsNotNone(worker)
        self.assertIsNotNone(reviewer)
        self.assertNotEqual(worker, reviewer)
        starts = [e for e in h.ledger.events() if e.get('kind') == 'start']
        self.assertEqual(starts[0]['worker'], worker)
        self.assertEqual(starts[0].get('reviewer'), reviewer)
        notifies = [e for e in h.ledger.events() if e.get('kind') == 'notify']
        self.assertEqual([n.get('phase') for n in notifies], ['started'])

    def test_duplicate_lesson_does_not_create_second_job(self):
        h = Harness(self)
        rule = 'demo-repo: tighten scope check'
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': rule, 'code_change': True})
        h.tick()
        h.ledger.append({'type': 'lesson', 'id': 'L2', 'rule': rule, 'code_change': True})
        h.tick()
        jobs = [r for r in h.ledger.read() if r.get('type') == 'job' and r.get('lesson_ref')]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(h.started), 1)

    def test_lesson_without_code_change_creates_no_job(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: prefer smaller diffs',
                         'code_change': False})
        h.tick()
        self.assertEqual([r for r in h.ledger.read() if r.get('type') == 'job'], [])
        self.assertEqual(h.started, [])

    def test_sensitive_lesson_job_waits_for_human_approval(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: rotate credential handling',
                         'code_change': True, 'sensitive': True})
        h.tick()
        jobs = [r for r in h.ledger.read() if r.get('type') == 'job']
        self.assertEqual(len(jobs), 1)
        self.assertNotIn('approval', jobs[0])
        self.assertEqual(h.started, [])

    def test_held_lesson_job_is_not_dispatched(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: fix billing flag',
                         'code_change': True, 'held': True})
        h.tick()
        self.assertEqual(h.started, [])
        self.assertTrue(any(r.get('held') for r in h.ledger.read() if r.get('type') == 'job'))

    def test_no_available_worker_reports_blocked_after_timeout(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: add retry cap',
                         'code_change': True})
        blocked_policy = h.policy()
        blocked_policy['worker_order'] = ['bot-1', 'bot-2']
        blocked_policy['ineligible'] = {'bot-1': True, 'bot-2': True}
        result = h.tick(policy=blocked_policy)
        self.assertEqual(result.get('dispatched', []), [])
        later = NOW + timedelta(minutes=31)
        result2 = h.tick(policy=blocked_policy, now=later)
        self.assertIn('blocked', result2)
        blocked = [e for e in h.ledger.events() if e.get('kind') == 'blocker']
        self.assertEqual(len(blocked), 1)
        notifies = [e for e in h.ledger.events() if e.get('kind') == 'notify' and e.get('phase') == 'blocked']
        self.assertEqual(len(notifies), 1)

    def test_lessons_disabled_by_default(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'x', 'code_change': True})
        policy = h.policy(lessons_enabled=False)
        h.tick(policy=policy)
        self.assertEqual([r for r in h.ledger.read() if r.get('type') == 'job'], [])

    def test_finished_job_emits_one_finish_notification(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: normalize paths',
                         'code_change': True})
        h.tick()
        issue = next(r['issue'] for r in h.ledger.read() if r.get('type') == 'job')
        scheduler.ledger_result(h.policy(), issue, 'r1', 'completion',
                                {'branch': 'b', 'commit': 'c', 'pr': 1, 'tests': 'OK'}, NOW)
        phases = [e.get('phase') for e in h.ledger.events() if e.get('kind') == 'notify']
        self.assertEqual(phases.count('started'), 1)
        self.assertEqual(phases.count('finished'), 1)

    def test_no_eligible_reviewer_does_not_start_job(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: tighten intake',
                         'code_change': True})
        policy = h.policy()
        policy['ineligible'] = {'bot-2': True}
        h.tick(policy=policy)
        self.assertEqual(h.started, [])
        blockers = [e for e in h.ledger.events() if e.get('kind') == 'blocker']
        self.assertTrue(any(e.get('reason') == 'no_eligible_reviewer' for e in blockers))
        notifies = [e for e in h.ledger.events() if e.get('kind') == 'notify' and e.get('phase') == 'blocked']
        self.assertEqual(len(notifies), 1)
        self.assertEqual(notifies[0].get('reason'), 'no_eligible_reviewer')

    def test_lesson_job_depends_on_holds_dispatch(self):
        h = Harness(self)
        h.ledger.append(job('hold-me'))
        h.ledger.append({'type': 'hold', 'issue': 'hold-me'})
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: wait on parent',
                         'code_change': True, 'depends_on': ['hold-me']})
        h.tick()
        jobs = [r for r in h.ledger.read() if r.get('type') == 'job' and r.get('lesson_ref')]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].get('depends_on'), ['hold-me'])
        self.assertEqual(h.started, [])

    def test_dedup_uses_rule_fp_not_truncated_redacted_rule(self):
        h = Harness(self)
        long_rule = 'demo-repo: ' + ('scope ' * 80)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': long_rule, 'code_change': True})
        h.tick()
        jobs = [r for r in h.ledger.read() if r.get('type') == 'job' and r.get('lesson_ref')]
        self.assertEqual(jobs[0].get('rule_fp'), lj.fingerprint(long_rule))
        self.assertNotEqual(jobs[0].get('rule'), long_rule)
        h.ledger.append({'type': 'lesson', 'id': 'L2', 'rule': long_rule, 'code_change': True})
        h.tick()
        lesson_jobs = [r for r in h.ledger.read() if r.get('type') == 'job' and r.get('lesson_ref')]
        self.assertEqual(len(lesson_jobs), 1)

    def test_notify_names_recipient_and_routes_deferred(self):
        h = Harness(self)
        h.ledger.append({'type': 'lesson', 'id': 'L1', 'rule': 'demo-repo: path notify',
                         'code_change': True})
        h.tick()
        started = next(e for e in h.ledger.events() if e.get('kind') == 'notify' and e.get('phase') == 'started')
        self.assertEqual(started.get('to'), h.started[0][1])
        bots = {started['to']: {'instant': False}}
        self.assertEqual(li.route(started, bots), {'wake': [], 'deferred': [started['to']]})


class LessonHelperTests(unittest.TestCase):
    def test_fingerprint_is_stable(self):
        a = lj.fingerprint('Demo: Same rule')
        b = lj.fingerprint('demo: same   rule')
        self.assertEqual(a, b)

    def test_sensitive_heuristic(self):
        self.assertTrue(lj.is_sensitive('update spending limit'))
        self.assertFalse(lj.is_sensitive('narrow test scope'))


if __name__ == '__main__':
    unittest.main()