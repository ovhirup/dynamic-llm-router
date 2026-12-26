"""#545: unit lane skips empty worker pools without consuming start slots or intervals."""
from datetime import datetime, timedelta, timezone
import unittest

from helpers import load_policy
from llm_router import job_dispatch as jd
from llm_router import scheduler
from test_scheduler import NOW, evidence, policy

UNITS = [
    {'id': 'blocked', 'workers': ['codex'], 'role': 'coder'},
    {'id': 'ok', 'workers': ['claude'], 'role': 'coder'},
]


class UnitLaneEmptyPoolTests(unittest.TestCase):
    def lane_policy(self):
        return policy(['codex', 'claude'], scheduler={'lane': {'start_slots': 1, 'start_interval_seconds': 60}},
                      ineligible={'codex': 'paused'})

    def test_all_excluded_unit_stays_parked_without_start_or_interval(self):
        p = self.lane_policy()
        blocked_only = [UNITS[0]]
        state = scheduler.unit_lane_state(blocked_only)
        launches = []

        def start(unit, worker):
            launches.append((unit['id'], worker))
            return f'job-{unit["id"]}'

        tick = scheduler.unit_lane_tick(p, blocked_only, state, NOW, start, evidences={})
        self.assertEqual(launches, [])
        self.assertEqual(tick['parked'], ['blocked'])
        self.assertNotIn('interval_anchor', state)
        self.assertEqual(state.get('launches', 0), 0)

        # Same tick again: still no launch and interval still unset.
        scheduler.unit_lane_tick(p, blocked_only, state, NOW + timedelta(seconds=5), start, evidences={})
        self.assertEqual(launches, [])
        self.assertNotIn('interval_anchor', state)

    def test_unit_with_one_allowed_worker_starts_and_consumes_lane(self):
        p = self.lane_policy()
        ev = {'claude': evidence('claude', 10)}
        state = scheduler.unit_lane_state([UNITS[1]])
        seen = []
        tick = scheduler.unit_lane_tick(
            p, [UNITS[1]], state, NOW, lambda unit, worker: seen.append(worker) or 'job-ok', evidences=ev)
        self.assertEqual(seen, ['claude'])
        self.assertEqual(tick['started'][0]['worker'], 'claude')
        self.assertIn('interval_anchor', state)
        self.assertEqual(state['launches'], 1)

    def test_no_duplicate_launch_for_running_unit(self):
        p = policy(['codex'], scheduler={'lane': {'start_slots': 2, 'start_interval_seconds': 0}})
        unit = {'id': 'u1', 'role': 'coder'}
        ev = {'codex': evidence('codex', 10)}
        state = scheduler.unit_lane_state([unit])
        state['running']['u1'] = {'worker': 'codex', 'job_id': 'job-1'}
        calls = []
        scheduler.unit_lane_tick(p, [unit], state, NOW, lambda *a: calls.append(a) or 'job-2', evidences=ev)
        self.assertEqual(calls, [])

    def test_dispatch_wrapper_delegates_to_scheduler(self):
        p = self.lane_policy()
        state = scheduler.unit_lane_state(UNITS)
        result = jd.dispatch_unit_lane_tick(p, UNITS, state, NOW, lambda *a: 'x', evidences={})
        self.assertIn('parked', result)


if __name__ == '__main__':
    unittest.main()