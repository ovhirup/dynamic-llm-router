"""Automatic waves use allocation at assignment and again immediately before launch."""
from copy import deepcopy
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import allocation_dispatch, unit_worktrees, wave_runner
from llm_router import selection
import test_allocation_selection
import test_usage_snapshot
import test_session_preferences
from test_allocation_dispatch import selected
import test_wave_runner


class AllocationWaveTests(unittest.TestCase):
    setUp = test_wave_runner.WaveRunnerTests.setUp
    tearDown = test_wave_runner.WaveRunnerTests.tearDown

    def test_role_changes_actual_allocation_with_identical_budget(self):
        policy = test_allocation_selection.AllocationSelectionTests.policy(self)
        cache = {name: test_allocation_selection.observation(name) for name in ('codex', 'claude')}
        actual_select = selection.select

        def select(chars, **kwargs):
            return actual_select(chars, now=test_usage_snapshot.NOW,
                                 io=test_allocation_selection.fake_io(cache, []), **kwargs)

        with mock.patch.object(selection, 'select', side_effect=select):
            coder = allocation_dispatch.plan_unit(test_wave_runner.UNITS[0], policy)
            judge = allocation_dispatch.plan_unit(dict(test_wave_runner.UNITS[0], role='judge'), policy)
        self.assertEqual((coder['worker'], coder['role']), ('codex', 'coder'))
        self.assertEqual((judge['worker'], judge['role']), ('claude', 'judge'))

    def test_mixed_unit_roles_survive_replanning_and_metadata(self):
        units = [dict(test_wave_runner.UNITS[0], role='judge'), test_wave_runner.UNITS[1]]
        roles, entries = [], []

        def select(chars, **kwargs):
            roles.append(kwargs['role'])
            worker = 'claude' if kwargs['role'] == 'judge' else 'codex'
            return selected([worker], role=kwargs['role'])

        def runner(entry, prompt, policy):
            entries.append((entry['id'], entry['role'], entry['worker']))
            return test_wave_runner.FakeRunner()(entry, prompt, policy)

        with mock.patch.object(selection, 'select', side_effect=select):
            result = wave_runner.run_batch(self.repo, units, policy=self.policy,
                                          batch_id='roles', unit_runner=runner,
                                          acquire_slot=lambda p, w: ('uncapped', None))
        self.assertTrue(result['ok'], result)
        self.assertEqual(roles, ['judge', 'coder', 'judge', 'coder'])
        self.assertEqual(entries, [('api', 'judge', 'claude'), ('ui', 'coder', 'codex')])
        manifest = unit_worktrees.load_manifest('roles', self.policy)
        self.assertEqual([(entry['role'], entry['allocation']['role']) for entry in manifest['units']],
                         [('judge', 'judge'), ('coder', 'coder')])

    def test_invalid_role_refused_before_allocation_or_worktrees(self):
        with mock.patch.object(allocation_dispatch, 'plan_unit') as plan, \
                mock.patch.object(unit_worktrees, 'create_batch') as create:
            for kwargs in ({}, {'role': 'judge'}):
                with self.assertRaisesRegex(wave_runner.Refused, 'role'):
                    wave_runner.run_batch(self.repo, [dict(test_wave_runner.UNITS[0], role='invalid')],
                                          policy=self.policy, **kwargs)
            with self.assertRaisesRegex(wave_runner.Refused, 'role'):
                self.run_batch(role='invalid')
        plan.assert_not_called()
        create.assert_not_called()

    def test_saved_worker_pin_uses_effective_role_during_replanning(self):
        configured = test_session_preferences.policy(
            workers=('codex', 'claude'), worker_overrides={
                'default': None,
                'roles': {'coder': {'worker': 'codex', 'reason': 'coding worker'},
                          'judge': {'worker': 'claude', 'reason': 'review worker'}}})
        self.policy['setup'] = configured['setup']
        runner = test_wave_runner.FakeRunner()
        with mock.patch.object(selection, 'select', return_value=selected(['codex', 'claude'])) as select, \
                mock.patch('llm_router.session_preferences.audit_event') as audit:
            result = self.run_batch(role='judge', unit_runner=runner)
        self.assertTrue(result['ok'], result)
        self.assertEqual([call.kwargs['role'] for call in select.call_args_list], ['judge', 'judge'])
        self.assertEqual([call[1] for call in runner.calls], ['claude'])
        audit.assert_called_once()
        self.assertEqual(audit.call_args.args[1]['role'], 'judge')
        entry = unit_worktrees.load_manifest('allocation-wave', self.policy)['units'][0]
        self.assertEqual((entry['role'], entry['worker']), ('judge', 'claude'))

    def run_batch(self, **kwargs):
        kwargs.setdefault('unit_runner', test_wave_runner.FakeRunner())
        kwargs.setdefault('acquire_slot', lambda policy, worker: ('uncapped', None))
        return wave_runner.run_batch(self.repo, test_wave_runner.UNITS[:1],
                                      policy=self.policy, batch_id='allocation-wave', **kwargs)

    def test_unit_plan_filters_parallel_pool_restrictions_and_capability(self):
        unit = dict(test_wave_runner.UNITS[0], workers=['codex', 'grok-bot'])
        choice = selected(['claude', 'codex', 'grok-bot'])
        with mock.patch('llm_router.selection.select', return_value=choice) as select:
            plan = allocation_dispatch.plan_unit(unit, self.policy)
        self.assertEqual(plan['order'], ['codex'])
        self.assertIn('unit_worker_restriction', plan['excluded']['claude'])
        self.assertIn('parallel', plan['excluded']['grok-bot'])
        self.assertEqual(select.call_args.kwargs['role'], 'coder')
        self.policy['scheduler'] = {'capabilities': {'codex': {'code': 0}}}
        with mock.patch('llm_router.selection.select', return_value=choice):
            plan = allocation_dispatch.plan_unit(unit, self.policy)
        self.assertIsNone(plan['worker'])
        self.assertEqual(plan['excluded']['codex'], 'unit_capability')

    def test_default_assignment_rechecks_and_persists_actual_worker_before_slot(self):
        runner, slots = test_wave_runner.FakeRunner(), []
        def acquire(policy, worker):
            manifest = unit_worktrees.load_manifest('allocation-wave', policy)
            self.assertEqual(manifest['units'][0]['worker'], worker)
            slots.append(worker)
            return 'uncapped', None
        with mock.patch('llm_router.selection.select', side_effect=[
                selected(['codex']), selected(['cursor'])]) as select:
            result = self.run_batch(unit_runner=runner, acquire_slot=acquire)
        self.assertEqual(select.call_count, 2)
        self.assertEqual([call[1] for call in runner.calls], ['cursor'])
        self.assertEqual(slots, ['cursor'])
        entry = unit_worktrees.load_manifest('allocation-wave', self.policy)['units'][0]
        self.assertEqual(entry['worker'], 'cursor')
        self.assertIn('codex', entry['branch'])  # existing worktree/branch retained
        self.assertEqual(entry['allocation']['worker'], 'cursor')
        self.assertEqual(result['waves'][0][0]['allocation']['worker'], 'cursor')
        self.assertEqual(result['allocations']['api']['worker'], 'cursor')

    def test_new_exhaustion_defers_without_invoking_worker_or_slot(self):
        runner, acquire = test_wave_runner.FakeRunner(), mock.Mock()
        with mock.patch('llm_router.selection.select', side_effect=[selected(['codex']), selected([])]):
            result = self.run_batch(unit_runner=runner, acquire_slot=acquire)
        self.assertEqual(runner.calls, [])
        acquire.assert_not_called()
        self.assertEqual(result['waves'][0][0]['status'], 'deferred_allocation')
        self.assertEqual(result['allocations']['api']['order'], [])

    def test_explicit_assignment_retains_its_contract(self):
        runner = test_wave_runner.FakeRunner()
        with mock.patch('llm_router.selection.select', side_effect=AssertionError('unexpected allocation')):
            result = self.run_batch(assignment={'api': 'codex'}, unit_runner=runner)
        self.assertTrue(result['ok'])
        self.assertEqual([call[1] for call in runner.calls], ['codex'])
        self.assertNotIn('allocations', result)

    def test_injected_quota_retains_its_contract(self):
        runner = test_wave_runner.FakeRunner()
        with mock.patch('llm_router.selection.select', side_effect=AssertionError('unexpected allocation')):
            result = self.run_batch(quota_left={'cursor': 1}, unit_runner=runner)
        self.assertTrue(result['ok'])
        self.assertEqual([call[1] for call in runner.calls], ['cursor'])

    def test_locked_worker_update_preserves_branch_and_refuses_non_pool(self):
        manifest = unit_worktrees.create_batch(self.repo, test_wave_runner.UNITS[:1], {'api': 'codex'},
                                               policy=self.policy, batch_id='allocation-wave')
        original = deepcopy(manifest['units'][0])
        with self.assertRaises(unit_worktrees.Refused):
            unit_worktrees.update_worker('allocation-wave', 'api', 'grok-bot', policy=self.policy)
        entry = unit_worktrees.update_worker('allocation-wave', 'api', 'cursor', policy=self.policy,
                                             allocation=selected(['cursor'])['allocation'])
        self.assertEqual(entry['branch'], original['branch'])
        self.assertEqual(entry['worktree'], original['worktree'])
        self.assertEqual(entry['worker'], 'cursor')
