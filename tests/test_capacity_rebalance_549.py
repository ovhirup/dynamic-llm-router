"""Capacity rebalancing preferences (#549)."""
from datetime import timedelta
import unittest

from helpers import load_policy
from llm_router import capacity_rebalance, selection
from test_usage_snapshot import NOW, evidence, snapshot

WORKERS = ('claude', 'codex', 'cursor')


def observation(worker, used, hours):
    raw = evidence(used, hours)
    raw['source_worker'] = worker
    return {'evidence': raw}


def fake_io(cache):
    return {name: {'load': lambda name=name: cache.get(name),
                   'observe': lambda policy, name=name: None, 'save': lambda row: None}
            for name in WORKERS}


def review_rows(worker, count, verdict='approve'):
    rows = []
    for i in range(count):
        rows.append(dict(
            worker=worker,
            role='review',
            job_id=f'rev-{worker}-{i}',
            finished_at=NOW.isoformat(),
            review_verdict=verdict,
        ))
    return rows


class CapacityRebalance549Tests(unittest.TestCase):
    def test_runway_helper_requires_reset_evidence(self):
        self.assertIsNone(capacity_rebalance.capacity_runway(50.0, None))
        self.assertAlmostEqual(capacity_rebalance.capacity_runway(50.0, 3600), 50.0)

    def test_reviewer_with_headroom_favoured_when_not_author(self):
        cache = {
            'cursor': observation('cursor', 5, 6),
            'codex': observation('codex', 40, 24),
            'claude': observation('claude', 80, 24),
        }
        policy = load_policy(worker_order=list(WORKERS))
        policy['claude_account_check'] = {'enabled': False}
        for worker in WORKERS:
            policy.setdefault('quota', {}).setdefault(worker, {}).update(enabled=True)
        run_results = review_rows('cursor', 6) + review_rows('codex', 6, verdict='revise')
        result = selection.select(
            1000, policy=policy, now=NOW, io=fake_io(cache), cached_only=True,
            role='judge', run_results=run_results, author_worker='codex',
        )
        self.assertEqual(result['worker'], 'cursor')
        self.assertIn('capacity_rebalance', result['allocation']['reasons']['cursor'])

    def test_review_verdict_mix_does_not_promote_frequent_approvers(self):
        cache = {
            'cursor': observation('cursor', 50, 24),
            'codex': observation('codex', 50, 24),
        }
        policy = load_policy(worker_order=['cursor', 'codex'])
        policy['claude_account_check'] = {'enabled': False}
        for worker in ('cursor', 'codex'):
            policy.setdefault('quota', {}).setdefault(worker, {}).update(enabled=True)
        approvals = review_rows('cursor', 6, verdict='approve')
        revises = review_rows('codex', 6, verdict='revise')
        biased = selection.select(
            1000, policy=policy, now=NOW, io=fake_io(cache), cached_only=True,
            role='judge', run_results=approvals + revises,
        )
        neutral = selection.select(
            1000, policy=policy, now=NOW, io=fake_io(cache), cached_only=True, role='judge',
        )
        self.assertEqual(biased['eligible'], neutral['eligible'])

    def test_grok_bot_and_grok_build_not_eligible_for_dlr_coding(self):
        policy = load_policy(worker_order=['grok-build', 'grok-bot', 'codex', 'cursor'])
        policy['claude_account_check'] = {'enabled': False}
        policy['run_job'] = {'allow_grok_build': False}
        for worker in ('codex', 'cursor'):
            policy.setdefault('quota', {}).setdefault(worker, {}).update(enabled=True)
        cache = {'codex': observation('codex', 10, 24), 'cursor': observation('cursor', 12, 24)}
        io = {name: {'load': lambda name=name: cache.get(name),
                     'observe': lambda policy, name=name: None, 'save': lambda row: None}
              for name in ('codex', 'cursor', 'grok-build', 'grok-bot')}
        rows = [dict(worker='codex', role='coding', job_id=f'c-{i}', finished_at=NOW.isoformat(), ok=True)
                for i in range(6)]
        result = selection.select(1000, policy=policy, now=NOW, io=io, cached_only=True, run_results=rows)
        self.assertNotIn('grok-build', result['eligible'])
        self.assertEqual(result['worker'], 'codex')

    def test_missing_meters_leaves_meter_aware_order_when_results_present(self):
        policy = load_policy(worker_order=list(WORKERS))
        policy['unmetered_workers'] = list(WORKERS)
        for worker in WORKERS:
            policy['quota'].pop(worker, None)
        without = selection.select(1000, policy=policy, now=NOW, cached_only=True)
        with_rows = selection.select(
            1000, policy=policy, now=NOW, cached_only=True,
            run_results=[dict(worker='codex', role='coding', job_id='j', finished_at=NOW.isoformat(), ok=True)] * 6,
        )
        self.assertEqual(without['eligible'], with_rows['eligible'])

    def test_on_demand_spending_not_enabled_by_rebalance(self):
        data = snapshot(order=('codex',))
        provider = data['providers']['codex']
        provider['on_demand'] = {'enabled': False, 'cap': 10, 'used': 0}
        allocation = {'order': ['codex'], 'reasons': {'codex': 'score=1; final_rank=1'}}
        capacity_rebalance.apply(allocation, data, role='coder', ranking=None)
        self.assertEqual(allocation['order'], ['codex'])


if __name__ == '__main__':
    unittest.main()