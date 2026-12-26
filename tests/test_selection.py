"""Selection integration hooks for ranking-driven rebalance (Related: #549)."""
from datetime import timedelta
import unittest

from helpers import load_policy
from llm_router import selection
from test_usage_snapshot import NOW, evidence

WORKERS = ('claude', 'codex', 'cursor')


def observation(worker, used, hours):
    raw = evidence(used, hours)
    raw['source_worker'] = worker
    return {'evidence': raw}


def fake_io(cache):
    return {name: {'load': lambda name=name: cache.get(name),
                   'observe': lambda policy, name=name: None, 'save': lambda row: None}
            for name in WORKERS}


class SelectionRankingIntegrationTests(unittest.TestCase):
    def policy(self):
        policy = load_policy(worker_order=list(WORKERS))
        policy['claude_account_check'] = {'enabled': False}
        for worker in WORKERS:
            policy.setdefault('quota', {}).setdefault(worker, {}).update(enabled=True)
        return policy

    def test_without_run_results_skips_capacity_rebalance_marker(self):
        cache = {'claude': observation('claude', 20, 2), 'codex': observation('codex', 5, 24 * 5),
                 'cursor': observation('cursor', 1, 24 * 20)}
        result = selection.select(10000, policy=self.policy(), now=NOW, io=fake_io(cache), cached_only=True)
        joined = ' '.join(result['allocation']['reasons'].values())
        self.assertNotIn('capacity_rebalance', joined)

    def test_run_results_path_string_does_not_crash_select(self):
        cache = {'claude': observation('claude', 20, 2), 'codex': observation('codex', 5, 24 * 5),
                 'cursor': observation('cursor', 1, 24 * 20)}
        policy = self.policy()
        policy['run_job'] = {'run_results': '/state/metrics/run_records.json'}
        result = selection.select(1000, policy=policy, now=NOW, io=fake_io(cache), cached_only=True)
        self.assertIn(result['worker'], WORKERS)

    def test_small_task_bias_can_promote_codex_when_run_results_configured(self):
        cache = {'claude': observation('claude', 80, 24), 'codex': observation('codex', 12, 12),
                 'cursor': observation('cursor', 70, 48)}
        rows = [dict(worker='codex', role='coding', job_id=f'j-{i}', finished_at=NOW.isoformat(), ok=True)
                for i in range(6)]
        result = selection.select(
            1000, policy=self.policy(), now=NOW, io=fake_io(cache), cached_only=True, run_results=rows,
        )
        self.assertEqual(result['worker'], 'codex')
        self.assertIn('capacity_rebalance', result['allocation']['reasons']['codex'])


if __name__ == '__main__':
    unittest.main()