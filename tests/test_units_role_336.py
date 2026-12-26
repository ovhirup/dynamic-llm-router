"""Issue #336: visible units run --role overrides and units create --role pins."""
import contextlib
import io
import json
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import cli, selection, unit_worktrees, wave_runner
import test_allocation_cli
import test_allocation_dispatch
import test_wave_runner


class UnitsRole336Tests(unittest.TestCase):
    setUp = test_wave_runner.WaveRunnerTests.setUp
    tearDown = test_wave_runner.WaveRunnerTests.tearDown

    def run_cli(self, argv):
        return test_allocation_cli.run(argv)

    def test_units_run_role_override_visible_when_file_role_differs(self):
        units = [dict(test_wave_runner.UNITS[0], role='searcher')]
        roles = []

        def select(chars, **kwargs):
            roles.append(kwargs['role'])
            worker = 'codex' if len(roles) == 1 else 'claude'
            return test_allocation_dispatch.selected([worker], role=kwargs['role'])

        with mock.patch.object(selection, 'select', side_effect=select):
            result = wave_runner.run_batch(
                self.repo, units, policy=self.policy, role='judge',
                unit_runner=test_wave_runner.FakeRunner(),
                acquire_slot=lambda _policy, _worker: ('uncapped', None),
            )
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['role_pin'], 'judge')
        self.assertEqual(result['role_overrides'], [{'id': 'api', 'from': 'searcher', 'pinned': 'judge'}])
        self.assertEqual(roles, ['judge', 'judge'])

    def test_units_run_omitted_role_leaves_file_roles_and_no_override_summary(self):
        units_file = self.base / 'units.json'
        units_file.write_text(json.dumps([dict(test_wave_runner.UNITS[0], role='planner')]))
        captured = []
        fake = test_wave_runner.FakeRunner()
        real_batch = wave_runner.run_batch

        def select(chars, **kwargs):
            captured.append(kwargs['role'])
            return test_allocation_dispatch.selected(['codex'], role=kwargs['role'])

        def batch(*args, **kwargs):
            return real_batch(*args, unit_runner=fake,
                              acquire_slot=lambda _policy, _worker: ('uncapped', None), **kwargs)

        with mock.patch.object(wave_runner, 'run_batch', side_effect=batch), \
                mock.patch.object(selection, 'select', side_effect=select), \
                mock.patch.object(cli, 'orchestrator_decision', return_value=None), \
                mock.patch('llm_router.config.load_policy', return_value=self.policy):
            code, output = self.run_cli(['units', 'run', '--repo', str(self.repo), '--units-file', str(units_file)])
        self.assertEqual(code, 0, output)
        result = json.loads(output)
        self.assertNotIn('role_pin', result)
        self.assertNotIn('role_overrides', result)
        self.assertEqual(captured, ['planner', 'planner'])
        entry = unit_worktrees.load_manifest(result['batch_id'], self.policy)['units'][0]
        self.assertEqual(entry['role'], 'planner')

    def test_units_create_and_run_reject_invalid_role_before_work(self):
        parser, _ = cli.build_parser()
        base_argv = ['units', 'run', '--repo', str(self.repo), '--units-file', 'synthetic-units.json']
        create_argv = ['units', 'create', '--repo', str(self.repo), '--units-file', 'synthetic-units.json']
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as run_bad:
            parser.parse_args(base_argv + ['--role', 'invalid'])
        self.assertEqual(run_bad.exception.code, 2)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as create_bad:
            parser.parse_args(create_argv + ['--role', 'invalid'])
        self.assertEqual(create_bad.exception.code, 2)

    def test_units_create_role_pin_written_to_manifest(self):
        units_file = self.base / 'units.json'
        units_file.write_text(json.dumps({'units': [dict(test_wave_runner.UNITS[0], role='coder')],
                                          'assign': {'api': 'codex'}}))
        with mock.patch('llm_router.config.load_policy', return_value=self.policy):
            code, output = self.run_cli(['units', 'create', '--repo', str(self.repo),
                                           '--units-file', str(units_file), '--role', 'judge'])
        self.assertEqual(code, 0, output)
        result = json.loads(output)
        entry = result['units'][0]
        self.assertEqual(entry['role'], 'judge')
        persisted = unit_worktrees.load_manifest(result['batch_id'], self.policy)['units'][0]
        self.assertEqual(persisted['role'], 'judge')


if __name__ == '__main__':
    unittest.main()