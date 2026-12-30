"""#499: cursor belongs in default judge and advisor role orders."""
import unittest

from helpers import load_policy
from llm_router import roles
from llm_router.allocation_policy import allocate as policy_allocate
from test_usage_snapshot import snapshot


class CursorJudgeAdvisorRoleTests(unittest.TestCase):
    def test_default_role_order_includes_cursor_for_judge_and_advisor(self):
        for role in ('judge', 'advisor'):
            with self.subTest(role=role):
                order = roles.DEFAULT_ROLE_ORDER[role]
                self.assertIn('cursor', order)
                self.assertLess(order.index('cursor'), order.index('grok-bot'))
                self.assertGreater(order.index('codex'), order.index('grok-build'))

    def test_select_for_role_can_pick_cursor_for_judge_and_advisor(self):
        policy = load_policy(
            worker_order=['claude', 'grok-build', 'codex', 'cursor'],
            unmetered_workers=['claude', 'grok-build', 'codex', 'cursor'],
        )
        eligible = ['claude', 'grok-build', 'codex', 'cursor', 'grok-bot']
        exhausted_frontier = {'claude': 90, 'grok-build': 90, 'codex': 90, 'cursor': 10}
        for role in ('judge', 'advisor'):
            with self.subTest(role=role):
                pick = roles.select_for_role(role, policy, eligible, exhausted_frontier)
                self.assertEqual(pick['worker'], 'cursor')
                self.assertIn('cursor', pick['candidates'])

    def test_judge_and_advisor_still_never_route_local(self):
        policy = load_policy()
        only_local = ['aider-ollama', 'developer']
        for role in ('judge', 'advisor'):
            with self.subTest(role=role):
                order = roles.role_order(policy, role)
                self.assertNotIn('aider-ollama', order)
                self.assertNotIn('developer', order)
                self.assertEqual(
                    roles.select_for_role(role, policy, only_local, {})['worker'],
                    'grok-bot',
                )

    def test_allocation_does_not_mark_cursor_role_not_allowed_for_judge(self):
        data = snapshot(order=('cursor', 'codex', 'claude'))
        result = policy_allocate(data, 'judge')
        self.assertIn('cursor', result['order'])
        self.assertNotEqual(result['excluded'].get('cursor'), 'role_not_allowed')

    def test_producer_exclusion_is_separate_from_role_eligibility(self):
        """Batch verify passes exclude=(producer,) so a cursor producer never reviews itself."""
        policy = load_policy(
            worker_order=['cursor', 'codex'],
            unmetered_workers=['cursor', 'codex'],
        )
        eligible = ['cursor', 'codex', 'grok-bot']
        meters = {'cursor': 10, 'codex': 10}
        pick = roles.select_for_role('judge', policy, eligible, meters)
        self.assertEqual(pick['worker'], 'codex')
        self.assertIn('cursor', pick['candidates'])
        without_producer = [w for w in pick['candidates'] if w != 'cursor']
        self.assertEqual(without_producer[0], 'codex')


if __name__ == '__main__':
    unittest.main()