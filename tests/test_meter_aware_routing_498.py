"""Meter-aware routing for role-less coding selection (#498); synthetic meters only."""
from datetime import timedelta
import unittest

from helpers import load_policy
from llm_router import allocation_dispatch, selection
from test_usage_snapshot import NOW, evidence

WORKERS = ('claude', 'codex', 'cursor')
PACE_WORKERS = ('codex', 'grok-build')


def observation(worker, used, hours):
    raw = evidence(used, hours)
    raw['source_worker'] = worker
    return {'evidence': raw}


def fake_io(cache):
    return {name: {'load': lambda name=name: cache.get(name),
                   'observe': lambda policy, name=name: None, 'save': lambda row: None}
            for name in WORKERS}


def policy_for(order=WORKERS):
    policy = load_policy(worker_order=list(order))
    policy['claude_account_check'] = {'enabled': False}
    for worker in order:
        policy.setdefault('quota', {}).setdefault(worker, {}).update(enabled=True)
    return policy


def pacing_policy(order=PACE_WORKERS):
    policy = policy_for(order=order)
    policy['grok_bot'] = {'billing': {'mode': 'unknown'}}
    return policy


def run(cache, policy=None, **kwargs):
    return selection.select(10000, policy=policy or policy_for(), now=NOW, io=fake_io(cache),
                            cached_only=True, **kwargs)


class MeterAwareRoutingTests(unittest.TestCase):
    def issue_cache(self):
        # claude resets soonest, which the urgency-weighted score on main prefers over usage.
        return {'claude': observation('claude', 16, 2), 'codex': observation('codex', 5, 24 * 5),
                'cursor': observation('cursor', 1, 24 * 20)}

    def test_lowest_used_worker_wins_over_static_order(self):
        result = run(self.issue_cache())
        self.assertEqual(result['worker'], 'cursor')
        self.assertEqual(result['eligible'], ['cursor', 'codex', 'claude'])
        self.assertEqual(result['allocation']['order'], result['eligible'])
        self.assertTrue(result['allocation']['reasons']['cursor'].endswith('final_rank=1'))

    def test_comparable_usage_prefers_soonest_reset_then_static_order(self):
        cache = {'claude': observation('claude', 12, 48), 'codex': observation('codex', 11, 6),
                 'cursor': observation('cursor', 10, 48)}
        self.assertEqual(run(cache)['eligible'], ['codex', 'claude', 'cursor'])
        same = {name: observation(name, 10, 24) for name in WORKERS}
        self.assertEqual(run(same)['eligible'], list(WORKERS))

    def test_unmetered_workers_fall_back_to_static_order_when_no_meters(self):
        policy = policy_for()
        policy['unmetered_workers'] = list(WORKERS)
        for name in WORKERS:
            policy['quota'].pop(name, None)
        result = run({}, policy=policy)
        self.assertEqual(result['eligible'], list(WORKERS))
        routing = result['routing']
        self.assertEqual(routing['mode'], 'worker_order')
        self.assertEqual({c['percent_used'] for c in routing['candidates']}, {'unknown'})
        self.assertEqual({c['reset_at'] for c in routing['candidates']}, {'unknown'})
        self.assertIn('worker_order', routing['why'])

    def test_stale_metered_workers_stay_excluded_without_crash(self):
        stale = self.issue_cache()
        for row in stale.values():
            row['evidence']['windows']['weekly']['expires_at'] = (NOW - timedelta(seconds=1)).isoformat()
        result = run(stale)
        self.assertEqual(result['eligible'], [])
        self.assertIsNone(result['worker'])
        self.assertEqual(result['reason'], 'no_eligible_worker')
        self.assertEqual(result['routing']['candidates'], [])
        self.assertEqual(result['routing']['why'], 'no eligible worker')

    def test_paced_pool_member_does_not_trigger_false_lowest_usage_reason(self):
        cache = {'codex': observation('codex', 20, 24),
                 'grok-build': observation('grok-build', 1, 24)}
        io = {name: {'load': lambda name=name: cache.get(name),
                     'observe': lambda policy, name=name: None, 'save': lambda row: None}
              for name in PACE_WORKERS}
        result = selection.select(10000, policy=pacing_policy(), now=NOW, io=io, cached_only=True)
        self.assertEqual(result['worker'], 'codex')
        self.assertEqual(result['eligible'], ['codex', 'grok-build'])
        why = result['routing']['why']
        self.assertNotIn('lowest_percent_used', why)
        self.assertIn('pacing', why)
        self.assertIn('grok-build (1%)', why)

    def test_hard_cap_cooldown_and_never_exclusions_still_apply(self):
        cache = self.issue_cache()
        cache['cursor'] = observation('cursor', 90, 24)
        self.assertNotIn('cursor', run(cache)['eligible'])
        cache = self.issue_cache()
        result = run(cache, cooldowns={'cursor': {'until': (NOW + timedelta(hours=1)).isoformat()}})
        self.assertNotIn('cursor', result['eligible'])
        self.assertEqual(result['worker'], 'codex')
        policy = policy_for()
        policy['never'] = ['cursor']
        self.assertNotIn('cursor', run(cache, policy=policy)['eligible'])

    def test_non_author_review_exclusion_is_kept(self):
        result = run(self.issue_cache())
        picked = [name for name, _ in allocation_dispatch.choices(
            result, lambda: result, result['eligible'], exclude=('cursor',))]
        self.assertNotIn('cursor', picked)
        self.assertEqual(picked[0], 'codex')

    def test_role_selection_is_not_reordered(self):
        result = run(self.issue_cache(), role='judge')
        self.assertEqual(result['routing']['mode'], 'role_score')
        self.assertNotIn('meter_rank', ' '.join(result['allocation']['reasons'].values()))

    def first_fit_result(self, order, readings):
        policy = policy_for(order=order)
        policy['grok_bot'] = {
            'billing': {'mode': 'separate'},
            'evidence': {'percent_used': 30, 'reset_at': (NOW + timedelta(hours=72)).isoformat()},
        }
        cache = {name: observation(name, used, hours) for name, used, hours in readings}
        io = {name: {'load': lambda name=name: cache.get(name),
                     'observe': lambda policy: None, 'save': lambda row: None} for name in order}
        return selection.select(10000, policy=policy, now=NOW, io=io, cached_only=True)

    def test_first_fit_grok_winner_reports_placement_outside_meter_ranking(self):
        result = self.first_fit_result(
            ('grok-build', 'codex', 'cursor'),
            [('grok-build', 30, 6), ('codex', 5, 120), ('cursor', 1, 480)])
        self.assertEqual(result['grok_bot']['verdict'], 'first_fit')
        self.assertEqual(result['eligible'], ['grok-build', 'cursor', 'codex'])
        self.assertEqual(result['worker'], 'grok-build')
        why = result['routing']['why']
        self.assertNotIn('lowest_percent_used', why)
        self.assertIn('week-curve', why)
        self.assertIn('first_fit', why)
        self.assertIn('outside', why)

    def test_first_fit_lower_usage_pool_member_reports_exclusion_rule(self):
        result = self.first_fit_result(
            ('codex', 'grok-build', 'cursor'),
            [('codex', 20, 1), ('grok-build', 1, 24), ('cursor', 30, 48)])
        self.assertEqual(result['grok_bot']['verdict'], 'first_fit')
        self.assertEqual(result['eligible'], ['codex', 'grok-build', 'cursor'])
        why = result['routing']['why']
        self.assertIn('grok-build (1%)', why)
        self.assertIn('excludes', why)
        self.assertNotIn('keeps', why)
        self.assertNotIn('later despite', why)

    def test_reason_names_soonest_reset_when_winner_has_higher_usage(self):
        cache = {'claude': observation('claude', 12, 48), 'codex': observation('codex', 11, 6),
                 'cursor': observation('cursor', 10, 48)}
        result = run(cache)
        self.assertEqual(result['eligible'], ['codex', 'claude', 'cursor'])
        why = result['routing']['why']
        self.assertNotIn('lowest_percent_used', why)
        self.assertIn('lowest 5-point band', why)
        self.assertIn('soonest reset', why)

    def test_reason_names_worker_order_when_reset_tie_winner_has_higher_usage(self):
        cache = {'claude': observation('claude', 12, 24), 'codex': observation('codex', 11, 24),
                 'cursor': observation('cursor', 10, 24)}
        result = run(cache)
        self.assertEqual(result['eligible'], ['claude', 'codex', 'cursor'])
        why = result['routing']['why']
        self.assertNotIn('lowest_percent_used', why)
        self.assertIn('lowest 5-point band', why)
        self.assertIn('worker_order breaks', why)

    def test_routing_output_lists_candidate_meters_and_reason_for_final_worker(self):
        result = run(self.issue_cache())
        routing = result['routing']
        self.assertEqual(routing['worker'], result['worker'])
        self.assertEqual(routing['mode'], 'meter_aware')
        by_name = {c['worker']: c for c in routing['candidates']}
        self.assertEqual(by_name['cursor']['percent_used'], 1)
        self.assertEqual(by_name['claude']['percent_used'], 16)
        self.assertEqual(by_name['codex']['reset_at'], (NOW + timedelta(hours=24 * 5)).isoformat())
        self.assertIn('lowest_percent_used', routing['why'])
        self.assertIn('cursor', routing['why'])

    def test_routing_output_follows_refill_priority_reordering(self):
        policy = policy_for()
        policy['allocation'] = {'reset_rule': {'name': 'recommend_before_expiry', 'within_hours': 4}}
        result = run(self.issue_cache(), policy=policy)
        self.assertEqual(result['worker'], 'claude')
        self.assertEqual(result['routing']['worker'], 'claude')
        self.assertIn('refill', result['routing']['why'])


if __name__ == '__main__':
    unittest.main()
