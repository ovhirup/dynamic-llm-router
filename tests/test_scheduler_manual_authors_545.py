"""#545: manual-transfer commits record code workers for independent review."""
import unittest

import helpers  # noqa: F401  selects this checkout's src before llm_router
from llm_router import scheduler

from test_scheduler import NOW, evidence, policy


MANUAL_CODEX = """router: fix scheduler attribution

Router-Manual-Transfer: true
Router-Code-Worker: codex
Router-Job: dlr-day-6-20261227-030616
Workers: codex
Committed by manual transfer; git author is the repository owner.
"""

CONTINUATION_REPORT = """router: lane report

Router-Job: dlr-day-6-20261227-030616
Workers: codex, cursor
"""


class ManualTransferAuthorTests(unittest.TestCase):
    def test_manual_transfer_attributes_codex_from_metadata(self):
        authors = scheduler.commit_code_workers(message=MANUAL_CODEX,
                                                  changed_paths=['src/llm_router/scheduler.py'])
        self.assertEqual(authors, ['codex'])

    def test_report_only_continuation_is_not_code_author(self):
        self.assertTrue(scheduler.report_only_commit(['.lane/report.md']))
        authors = scheduler.commit_code_workers(message=CONTINUATION_REPORT,
                                                  changed_paths=['.lane/report.md'])
        self.assertEqual(authors, [])

    def test_independent_reviewer_allowed_with_unknown_git_author(self):
        commits = [{'message': MANUAL_CODEX, 'changed': ['src/llm_router/scheduler.py']}]
        self.assertEqual(scheduler.branch_code_authors(commits), ['codex'])
        decision = scheduler.independent_review_decision(
            commits=commits, reviewer='claude', eligible_reviewers=['claude', 'codex'],
            git_author_worker=None)
        self.assertTrue(decision['allowed'])
        self.assertEqual(decision['reason'], 'ok')

    def test_reviewer_who_authored_code_is_refused(self):
        commits = [{'message': MANUAL_CODEX, 'changed': ['src/llm_router/scheduler.py']}]
        decision = scheduler.independent_review_decision(
            commits=commits, reviewer='codex', eligible_reviewers=['claude', 'codex'],
            git_author_worker=None)
        self.assertFalse(decision['allowed'])
        self.assertEqual(decision['reason'], 'reviewer_authored_code')

    def test_git_author_worker_cannot_review_own_code(self):
        commits = [{'message': 'plain commit\n', 'changed': ['README.md']}]
        decision = scheduler.independent_review_decision(
            commits=commits, reviewer='codex', eligible_reviewers=['claude', 'codex'],
            git_author_worker='codex')
        self.assertFalse(decision['allowed'])
        self.assertEqual(decision['reason'], 'reviewer_authored_code')
        self.assertIn('codex', decision['code_authors'])

    def test_unknown_git_author_blocks_when_metadata_missing(self):
        decision = scheduler.independent_review_decision(
            commits=[{'message': 'plain commit\n', 'changed': ['README.md']}],
            reviewer='claude', eligible_reviewers=['claude', 'codex'], git_author_worker=None)
        self.assertFalse(decision['allowed'])
        self.assertEqual(decision['reason'], 'unknown_git_author')

    def test_mixed_report_and_code_commit_keeps_single_author(self):
        commits = [
            {'message': MANUAL_CODEX, 'changed': ['src/llm_router/scheduler.py']},
            {'message': CONTINUATION_REPORT, 'changed': ['.lane/report.md']},
        ]
        self.assertEqual(scheduler.branch_code_authors(commits), ['codex'])

    def test_choose_independent_reviewer_skips_scored_code_author(self):
        commits = [{'message': MANUAL_CODEX, 'changed': ['src/llm_router/scheduler.py']}]
        p = policy(['codex', 'claude'])
        evidences = {
            'codex': evidence('codex', 10),
            'claude': evidence('claude', 40),
        }
        self.assertEqual(scheduler.assign(p, 'code', evidences, NOW)['worker'], 'codex')
        pick = scheduler.choose_independent_reviewer(
            p, commits=commits, owners=['codex', 'claude'], evidences=evidences, now=NOW)
        self.assertEqual(pick, 'claude')

    def test_choose_independent_reviewer_returns_none_without_metadata(self):
        p = policy(['codex', 'claude'])
        evidences = {'codex': evidence('codex', 10), 'claude': evidence('claude', 40)}
        self.assertIsNone(scheduler.choose_independent_reviewer(
            p, commits=[{'message': 'plain\n', 'changed': ['README.md']}],
            owners=['codex', 'claude'], evidences=evidences, now=NOW))


if __name__ == '__main__':
    unittest.main()