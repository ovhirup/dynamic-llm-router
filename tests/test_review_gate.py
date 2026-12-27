"""review_gate: unresolved rejections, revision rounds per issue, persistent holds (#580)."""
import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from helpers import load_policy
from llm_router import pr_gate as pg
from llm_router import review_gate as rg

IST = ZoneInfo('Asia/Kolkata')
NOW = datetime(2026, 12, 27, 10, 0, tzinfo=IST)
HEAD = 'a' * 40
HEAD2 = 'b' * 40
JOB = 'proj-20261227-100000'
JOB2 = 'proj-20261227-110000'


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        policy = copy.deepcopy(load_policy(timezone='Asia/Kolkata'))
        policy['review_gate'] = {'ledger_file': str(base / 'ledger.jsonl'),
                                 'holds_file': str(base / 'holds.json')}
        policy['scheduler'] = {'revision_round_limit': 2}
        self.policy = policy
        self.job = {'job_id': JOB, 'issue': 580}
        self.gate = {'issue': 580}

    def tearDown(self):
        self.tmp.cleanup()

    def test_issues_from_task_text(self):
        text = '# Issue #580: title\n\nBody.\n\nRelated: #580\nCloses #581\n'
        self.assertEqual(rg.issues_from_task_text(text), [580, 581])

    def test_safe_flat_and_batch_unit_ledger_keys(self):
        for job_id in (JOB, 'job_1.v2', 'b1/api', 'batch-1/unit_2'):
            with self.subTest(job_id=job_id):
                recorded = rg.record(self.policy, job_id, HEAD, 'claude', 'reject', now=NOW)
                self.assertEqual(recorded['job'], job_id)
                self.assertEqual(rg.unresolved_rejections(self.policy, job_id, HEAD), [recorded])

    def test_unsafe_job_ids_are_refused_without_writing_ledger(self):
        for job_id in ('', None, '.', '..', '../unit', 'batch/..', './unit', 'batch/.',
                       'batch/../unit', '/unit', 'batch/', 'batch//unit', 'batch/unit/extra',
                       'batch unit', 'batch/ unit', 'batch/uni\tt', 'batch/unit\n',
                       'batch\\unit', 'batch:%2funit', 'batch/$unit', 'batch/uni\x00t',
                       'batch/unité'):
            with self.subTest(job_id=job_id):
                with self.assertRaisesRegex(rg.Refused, 'invalid job id'):
                    rg.record(self.policy, job_id, HEAD, 'claude', 'approve', now=NOW)
        self.assertFalse(Path(self.policy['review_gate']['ledger_file']).exists())

    def test_unresolved_rejection_blocks_even_after_another_approves(self):
        rg.record(self.policy, JOB, HEAD, 'claude', 'reject', issues=[580], now=NOW)
        rg.record(self.policy, JOB, HEAD, 'cursor', 'approve', issues=[580], now=NOW)
        status = rg.head_status(self.policy, self.job, HEAD, gate=self.gate)
        self.assertFalse(status['ok'])
        self.assertIn('unresolved rejection', status['why'])
        with self.assertRaisesRegex(rg.Refused, 'unresolved rejection'):
            rg.require_head_clear(self.policy, self.job, HEAD, gate=self.gate)

    def test_same_reviewer_approve_resolves_their_rejection(self):
        rg.record(self.policy, JOB, HEAD, 'claude', 'reject', issues=[580], now=NOW)
        rg.record(self.policy, JOB, HEAD, 'claude', 'approve', issues=[580], now=NOW)
        self.assertEqual(rg.unresolved_rejections(self.policy, JOB, HEAD), [])
        self.assertTrue(rg.head_status(self.policy, self.job, HEAD, gate=self.gate)['ok'])

    def test_revision_rounds_accumulate_across_replacement_jobs(self):
        rg.record(self.policy, JOB, HEAD, 'claude', 'reject', issues=[580], now=NOW)
        rg.record(self.policy, JOB2, HEAD2, 'cursor', 'reject', issues=[580], now=NOW)
        self.assertEqual(rg.revision_rounds(self.policy, 580), 2)
        other = {'job_id': JOB2, 'issue': 580}
        status = rg.head_status(self.policy, other, HEAD2, gate={'issue': 580})
        self.assertFalse(status['ok'])
        self.assertIn('revision limit', status['why'])

    def test_persistent_hold_blocks_head(self):
        rg.set_persistent_hold(self.policy, 580, reason='notify human', now=NOW)
        status = rg.head_status(self.policy, self.job, HEAD, gate=self.gate)
        self.assertFalse(status['ok'])
        self.assertIn('persistent hold', status['why'])
        rg.clear_persistent_hold(self.policy, 580)
        self.assertTrue(rg.head_status(self.policy, self.job, HEAD, gate=self.gate)['ok'])

    def test_different_head_is_not_blocked_by_old_rejection(self):
        rg.record(self.policy, JOB, HEAD, 'claude', 'reject', issues=[580], now=NOW)
        # First job head still blocked; replacement head on a new job with only one reject is ok for limit
        other = {'job_id': JOB2, 'issue': 580}
        status = rg.head_status(self.policy, other, HEAD2, gate={'issue': 580})
        self.assertTrue(status['ok'])


if __name__ == '__main__':
    unittest.main()
