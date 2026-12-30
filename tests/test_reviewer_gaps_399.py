"""#399: the unit reviewer must name a gap per check that ran and confirm each flagged deletion."""
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import roles
from llm_router import unit_review as ur


def packet(**extra):
    base = {'batch_id': 'b1', 'unit': 'api', 'worker': 'codex', 'head': 'h' * 40, 'base_sha': 'b' * 40,
            'branch': 'unit/api', 'worktree': '/nonexistent', 'scope': ['src/api/'],
            'changed': ['src/api/a.py'], 'diff': '+    return 1\n', 'diff_truncated': False,
            'tests': {'command': 'true', 'status': 'passed', 'returncode': 0, 'tail': 'OK'}}
    base.update(extra)
    return base


class ReviewerGapRuleTests(unittest.TestCase):
    def test_rules_require_a_named_gap_per_check_or_a_deeper_review(self):
        for text in (ur.REVIEW_RULES, roles.JUDGE_INSTRUCTIONS):
            lowered = text.lower()
            self.assertIn('at least one named gap for each check that ran', lowered)
            self.assertIn('deeper review', lowered)
            self.assertIn('instead of approving', lowered)

    def test_rules_require_confirming_each_flagged_deletion(self):
        for text in (ur.REVIEW_RULES, roles.JUDGE_INSTRUCTIONS):
            lowered = text.lower()
            self.assertIn('each deletion the guard flagged', lowered)
            self.assertIn('no deletions were flagged', lowered)

    def test_rules_point_at_raw_evidence_task_file_and_diff_not_summary(self):
        for text in (ur.REVIEW_RULES, roles.JUDGE_INSTRUCTIONS):
            lowered = text.lower()
            self.assertIn('raw evidence and the diff', lowered)
            self.assertIn("not the worker's summary", lowered)
            self.assertIn('original task file', lowered)

    def test_template_has_gap_and_deletion_sections_without_flags(self):
        prompt = ur.review_prompt(packet())
        self.assertIn('## Check gaps', prompt)
        self.assertIn('- `true`', prompt)
        self.assertIn('## Deletions flagged by the guard', prompt)
        self.assertIn('none flagged', prompt.lower())
        self.assertIn('## Original task file', prompt)
        self.assertIn('not recorded', prompt.lower())

    def test_template_lists_each_flagged_deletion_and_task_file(self):
        prompt = ur.review_prompt(packet(flagged_deletions=['src/api/old.py', 'docs/gone.md'],
                                         task_file='/synthetic/task.md'))
        section = prompt.split('## Deletions flagged by the guard', 1)[1].split('##', 1)[0]
        self.assertIn('- src/api/old.py', section)
        self.assertIn('- docs/gone.md', section)
        self.assertNotIn('none flagged', section.lower())
        self.assertIn('/synthetic/task.md', prompt)

    def test_judge_prompt_carries_the_same_rules(self):
        prompt = roles.build_judge_prompt('+x\n', scope=['src/'], test_summary='passed')
        self.assertIn('at least one named gap for each check that ran', prompt.lower())
        self.assertIn('each deletion the guard flagged', prompt.lower())


if __name__ == '__main__':
    unittest.main()
