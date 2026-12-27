"""Focused tests for workflow cleanup #593 (PR admission, CI split, reviewer evidence, pre-push guard)."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class WorkflowCleanupTests(unittest.TestCase):
    def test_ci_pr_workflow_is_slim_and_nightly_carries_matrix(self):
        pr_ci = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text()
        nightly = (ROOT / '.github' / 'workflows' / 'ci-nightly.yml').read_text()
        self.assertIn('pull_request:', pr_ci)
        self.assertNotIn('matrix:', pr_ci)
        self.assertIn('python -m unittest discover -t . -s . -v', pr_ci)
        self.assertIn('leak-scan', pr_ci)
        self.assertIn('dlr-check', pr_ci)
        self.assertIn('matrix:', nightly)
        self.assertIn('macos-latest', nightly)

    def test_staged_pre_push_guard_allows_ff_and_blocks_non_ff(self):
        staged = ROOT / 'scripts' / 'pre-push-guard.staged'
        self.assertTrue(staged.is_file())
        text = staged.read_text()
        self.assertIn('merge-base --is-ancestor', text)
        self.assertIn('refusing non-fast-forward', text)
        self.assertFalse((ROOT / 'reuse-evidence').exists(),
                         'reuse-evidence/ must not ship in the published tree')
        self.assertNotIn('refusing update of existing remote ref (no force/update)', text)

    def test_prepare_reviewer_evidence_allows_passed_test_with_no_output(self):
        from llm_router import unit_review as ur
        packet = {'worktree': str(ROOT), 'unit': 'u1', 'head': 'a' * 40,
                  'tests': {'status': 'passed', 'command': 'true', 'tail': ''}}
        prepared = ur.prepare_reviewer_evidence(packet, {})
        self.assertEqual(prepared['tests']['tail'], '')

    def test_prepare_reviewer_evidence_blocks_failed_tests(self):
        from llm_router import unit_review as ur
        from llm_router.job_dispatch import Refused
        packet = {'worktree': str(ROOT), 'unit': 'u1', 'head': 'a' * 40,
                  'tests': {'status': 'failed', 'command': 'false', 'tail': 'boom'}}
        with self.assertRaisesRegex(Refused, 'missing passing test evidence'):
            ur.prepare_reviewer_evidence(packet, {})

    def test_prepare_reviewer_evidence_blocks_missing_prior_evidence(self):
        from llm_router import unit_review as ur
        from llm_router.job_dispatch import Refused
        packet = {'worktree': str(ROOT), 'unit': 'u1', 'head': 'a' * 40,
                  'tests': {'status': 'passed', 'command': 'true', 'tail': 'ok'},
                  'prior_evidence_paths': ['missing-evidence.txt']}
        with self.assertRaisesRegex(Refused, 'missing prior evidence'):
            ur.prepare_reviewer_evidence(packet, {})

    def test_pr_gate_refuses_duplicate_issue_pr(self):
        from llm_router import pr_gate as pg
        from unittest import mock
        policy = {'run_job': {'branch_prefix': 'router/'}, 'pr_gate': {}}
        settings = {'remote': 'origin'}
        job = {'repo': str(ROOT), 'branch': 'router/new', 'issue_number': 587}
        prs = [{'number': 41, 'state': 'open', 'head': 'router/old', 'body': 'Related: #587'}]
        with mock.patch.object(pg, 'list_open_prs', return_value=prs):
            msg = pg._refuse_duplicate_issue_pr(policy, job, settings)
        self.assertIn('PR #41', msg)


if __name__ == '__main__':
    unittest.main()