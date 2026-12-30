"""Grok Build is an execution worker only after an explicit boolean opt-in (#468)."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import unittest
from unittest.mock import patch

import helpers  # isolates all config/state access in disposable directories
from llm_router import cli, config, quota_service, roles, scheduler, selection


class GrokBuildGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.evidence = {
            'source_worker': 'grok-build',
            'required_windows': ['weekly'],
            'windows': {'weekly': {
                'percent_used': 10,
                'observed_at': (self.now - timedelta(minutes=1)).isoformat(),
                'expires_at': (self.now + timedelta(minutes=10)).isoformat(),
                'reset_at': (self.now + timedelta(days=2)).isoformat(),
            }},
        }

    def policy(self, **override):
        # Packaged policy, without the shared fixture's intentional execution opt-in.
        policy = config.deep_merge(config.defaults(), {
            'worker_order': ['codex', 'grok-build', 'grok-bot'],
            'quota': {'grok-build': {'enabled': True}},
        })
        return config.validate(config.deep_merge(policy, override))

    def meter_io(self):
        return {'grok-build': {'load': lambda: {'evidence': self.evidence}}}

    def test_default_selection_excludes_grok_build_for_every_job_role(self):
        policy = self.policy()
        for role in (None, 'coder', 'judge', 'planner', 'advisor'):
            with self.subTest(role=role):
                result = selection.select(10000, policy=policy, now=self.now,
                                          io=self.meter_io(), cached_only=True, role=role)
                self.assertEqual(result['worker'], 'grok-bot')
                self.assertNotIn('grok-build', result['eligible'])
                self.assertEqual(result['reasons']['grok-build'], 'grok_build_not_allowed')
                self.assertEqual(result['allocation']['excluded']['grok-build'],
                                 'grok_build_not_allowed')

    def test_opt_in_restores_selection_for_every_job_role(self):
        policy = self.policy(run_job={'allow_grok_build': True})
        for role in ('coder', 'judge', 'planner', 'advisor'):
            with self.subTest(role=role):
                result = selection.select(10000, policy=policy, now=self.now,
                                          io=self.meter_io(), cached_only=True, role=role)
                self.assertEqual(result['worker'], 'grok-build')

    def test_role_picker_enforces_guard_even_with_supplied_eligible_workers(self):
        for allowed, expected in ((False, 'grok-bot'), (True, 'grok-build')):
            policy = self.policy(run_job={'allow_grok_build': allowed})
            for role in ('coder', 'judge', 'planner', 'advisor'):
                with self.subTest(allowed=allowed, role=role):
                    result = roles.select_for_role(role, policy, ['grok-build'], {'grok-build': 10})
                    self.assertEqual(result['worker'], expected)

    def test_scheduler_defaults_to_orchestrator_when_only_grok_build_has_headroom(self):
        result = scheduler.assign(self.policy(), 'code', {'grok-build': self.evidence}, self.now)
        self.assertEqual(result['worker'], 'grok-bot')
        self.assertNotIn('grok-build', result['scores'])

    def test_scheduler_can_assign_grok_build_after_opt_in(self):
        policy = self.policy(run_job={'allow_grok_build': True})
        result = scheduler.assign(policy, 'code', {'grok-build': self.evidence}, self.now)
        self.assertEqual(result['worker'], 'grok-build')

    def test_only_literal_true_unblocks_grok_build_without_validation(self):
        policy = self.policy()
        policy.pop('run_job')
        self.assertTrue(config.blocked_worker(policy, 'grok-build'))
        for value in (False, 'true', 1, None, True):
            with self.subTest(value=value):
                policy['run_job'] = {'allow_grok_build': value}
                self.assertEqual(config.blocked_worker(policy, 'grok-build'), value is not True)

    def test_non_boolean_opt_in_is_rejected(self):
        for value in ('true', 1, None, [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(config.ConfigError, r'run_job\.allow_grok_build.*bool'):
                    self.policy(run_job={'allow_grok_build': value})

    def test_orders_can_retain_grok_build_but_opt_in_does_not_override_bans(self):
        policy = self.policy(class_order={'feature': ['grok-build', 'grok-bot']})
        result = selection.select(10000, policy=policy, now=self.now, io=self.meter_io(),
                                  cached_only=True, task_class='feature')
        self.assertEqual(result['worker'], 'grok-bot')
        policy['run_job']['allow_grok_build'] = True
        policy['never'] = ['grok-build']
        self.assertTrue(config.blocked_worker(policy, 'grok-build'))
        with self.assertRaisesRegex(config.ConfigError, 'never'):
            config.validate(policy)
        policy['never'] = ['grok']
        self.assertTrue(config.blocked_worker(policy, 'grok-build'))

    def test_select_cli_exposes_exclusion_reason(self):
        output = io.StringIO()
        with patch.object(config, 'load_policy', return_value=self.policy()), \
                patch.object(quota_service, 'default_io', return_value=self.meter_io()), \
                contextlib.redirect_stdout(output):
            status = cli.main(['select', '--cached-only', '--role', 'coder'])
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['worker'], 'grok-bot')
        self.assertEqual(result['allocation']['excluded']['grok-build'], 'grok_build_not_allowed')


if __name__ == '__main__':
    unittest.main()
