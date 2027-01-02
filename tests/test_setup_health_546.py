"""Synthetic setup drift, migration and review eligibility regressions (#546)."""
from copy import deepcopy
import contextlib
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401 (isolates all config/state paths)
from llm_router import config, roles, selection, session_preferences, setup_health, setup_profile, setup_wizard
from test_usage_snapshot import NOW


def profile(workers=('codex', 'cursor', 'grok-bot'), **kwargs):
    tools = {name: {'auth': 'verified' if name != 'grok-bot' else 'user_verified',
                    'requested_capabilities': {'worker': True, 'orchestrator': False},
                    'smoke': {'passed': True}}
             for name in workers}
    return setup_wizard.build_profile(tools, **kwargs)


def snapshot():
    data = profile()
    data['setup']['version'] = 1
    data['class_order'] = {name: list(data['worker_order']) for name in config.TASK_CLASSES}
    data['role_order'] = {role: ['codex', 'grok-bot'] for role in roles.ROLES}
    return data


def policy(data):
    return config.deep_merge(config.defaults(), data)


class SetupDefaults546Tests(unittest.TestCase):
    def test_fresh_setup_saves_only_explicit_orders_and_follows_future_defaults(self):
        data = profile()
        self.assertEqual(data['setup']['version'], 2)
        self.assertEqual(data['role_order'], {})
        self.assertEqual(data['class_order'], {})
        changed = dict(roles.DEFAULT_ROLE_ORDER, judge=['cursor', 'codex'])
        with mock.patch.object(roles, 'DEFAULT_ROLE_ORDER', changed):
            self.assertEqual(roles.role_order(policy(data), 'judge')[0], 'cursor')

    def test_explicit_new_role_order_survives_default_changes(self):
        data = profile(role_order={'judge': ['codex']})
        self.assertEqual(setup_profile.validate_profile(data)['role_order'], {'judge': ['codex']})
        self.assertEqual(roles.role_order(policy(data), 'judge'), ['codex'])

    def test_unspecified_reserves_inherit_but_explicit_values_are_saved(self):
        self.assertTrue(all(not settings for settings in profile()['allocation']['providers'].values()))
        data = profile(reserves={'codex': 25})
        self.assertEqual(data['allocation']['providers']['codex'], {'reserve_percent': 25})
        self.assertEqual(data['allocation']['providers']['cursor'], {})

    def test_wizard_blank_reserve_answer_does_not_save_a_default_snapshot(self):
        from test_setup_wizard import answers, fake_which
        read = answers({'codex': {'worker': True}}, consent=False)
        with mock.patch.object(setup_profile, 'write_profile', side_effect=AssertionError('dry-run write')):
            result = setup_wizard.run_setup(input_fn=read, output_fn=lambda message: None,
                                            which=fake_which(('codex',)), env={'PATH': '/fake'}, dry_run=True)
        self.assertNotIn('reserve_percent', result['config']['allocation']['providers']['codex'])

    def test_explicit_empty_role_list_and_ban_never_fall_back_to_bot(self):
        configured = policy(profile())
        configured['role_order'] = {'judge': []}
        self.assertEqual(roles.role_order(configured, 'judge'), [])
        self.assertIsNone(roles.select_for_role('judge', configured, eligible=['grok-bot'])['worker'])
        bare = config.defaults()
        bare['never'] = ['grok-bot']
        self.assertIsNone(roles.select_for_role('judge', bare, eligible=[])['worker'])

    def test_saved_snapshot_is_reported_without_rewriting_or_enabling_cursor_reviews(self):
        from llm_router import setup_health
        data = snapshot()
        before = deepcopy(data)
        result = setup_health.routing_health(policy(data), saved_profile=data,
                                             eligible=['codex', 'cursor'])
        judge = result['roles']['judge']
        self.assertEqual(judge['origin'], 'unknown')
        self.assertEqual(judge['saved_order'], ['codex', 'grok-bot'])
        self.assertIn('cursor', judge['default_order'])
        self.assertNotIn('cursor', judge['effective_order'])
        self.assertNotIn('cursor', judge['eligible_workers'])
        self.assertTrue(judge['differs_from_defaults'])
        self.assertEqual(data, before)
        self.assertEqual(set(result['roles']), set(roles.ROLES))

    def test_review_with_no_worker_reports_saved_overrides_exclusions_and_author(self):
        configured = policy(snapshot())
        result = roles.select_for_role('judge', configured, eligible=['codex', 'cursor', 'grok-bot'],
                                       exclude=['grok-bot'], author_worker='codex')
        self.assertIsNone(result['worker'])
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['reason'], 'no_eligible_worker')
        self.assertIn('saved', result['explain'])
        self.assertIn('codex', result['explain'])
        self.assertIn('grok-bot', result['explain'])
        self.assertIn('author', result['explain'])
        self.assertEqual(result['diagnostics']['excluded_workers'], ['grok-bot'])
        self.assertEqual(result['diagnostics']['saved_order'], ['codex', 'grok-bot'])

    def test_disabled_workers_and_budget_are_visible_and_not_enabled(self):
        from llm_router import setup_health
        configured = policy(profile(workers=('codex', 'cursor')))
        configured['quota']['cursor']['enabled'] = False
        result = setup_health.routing_health(configured, eligible=['codex', 'cursor'], meters={'codex': 99})
        judge = result['roles']['judge']
        self.assertNotIn('cursor', judge['effective_order'])
        self.assertEqual(judge['eligible_workers'], [])
        self.assertEqual(judge['selection']['diagnostics']['gate_reasons']['cursor'], 'meter_disabled')
        self.assertEqual(judge['selection']['diagnostics']['gate_reasons']['codex'], 'pacing_threshold')
        self.assertNotIn('claude', judge['effective_order'])

    def test_pins_are_reported_and_cannot_bypass_review_author_exclusion(self):
        from llm_router import setup_health
        pins = {'default': None, 'roles': {'judge': {'worker': 'codex', 'reason': 'chosen reviewer'}}}
        data = profile(worker_overrides=pins)
        result = setup_health.routing_health(policy(data), saved_profile=data,
                                             eligible=['codex', 'cursor'], author_worker='codex')
        judge = result['roles']['judge']
        self.assertEqual(judge['pin'], pins['roles']['judge'])
        self.assertEqual(judge['eligible_workers'], [])
        self.assertIsNone(judge['selection']['worker'])

    def test_pin_outside_role_preferences_matches_dispatch_without_rewriting_profile(self):
        pin = {'worker': 'aider-ollama', 'reason': 'chosen local planner'}
        for version in (1, 2):
            for source in ('default', 'role'):
                with self.subTest(version=version, source=source):
                    pins = {'default': pin if source == 'default' else None,
                            'roles': {'planner': pin} if source == 'role' else {}}
                    data = profile(workers=('codex', 'aider-ollama'), worker_overrides=pins,
                                   model='synthetic-model')
                    data['setup']['version'] = version
                    configured = policy(data)
                    before = deepcopy(configured)
                    intent = session_preferences.resolve_worker(configured, role='planner', audit=False)
                    dispatched = selection.select_for_worker(
                        0, intent['worker'], policy=configured, role='planner', io={}, now=NOW,
                        health_opener=lambda url, timeout: (200, {'models': [{'name': 'synthetic-model'}]}))
                    self.assertEqual(dispatched['worker'], 'aider-ollama')
                    with mock.patch.object(config, 'state_dir', side_effect=AssertionError('state IO')):
                        planner = setup_health.routing_health(
                            configured, saved_profile=data, eligible=dispatched['eligible'])['roles']['planner']
                    self.assertNotIn('aider-ollama', planner['configured_order'])
                    self.assertEqual(planner['effective_order'], ['aider-ollama'])
                    self.assertTrue(planner['enabled'])
                    self.assertEqual(planner['eligible_workers'], ['aider-ollama'])
                    self.assertEqual(planner['selection']['worker'], dispatched['worker'])
                    self.assertEqual(configured, before)
                    self.assertEqual(data['role_order'], {})
                    self.assertEqual(data['class_order'], {})

    def test_pinned_candidates_keep_configuration_and_observation_gates(self):
        for worker, gate in (('aider-ollama', 'never'), ('codex', 'meter_disabled'),
                             ('grok-build', 'grok_build_not_allowed'),
                             ('aider-ollama', 'explicit_exclusion'), ('aider-ollama', 'not_eligible')):
            with self.subTest(worker=worker, gate=gate):
                data = profile(workers=(worker,), worker_overrides={
                    'default': None, 'roles': {'planner': {'worker': worker, 'reason': 'chosen planner'}}})
                configured = policy(data)
                if gate == 'never':
                    configured['never'] = [worker]
                elif gate == 'meter_disabled':
                    configured['quota'][worker]['enabled'] = False
                planner = setup_health.routing_health(
                    configured, eligible=[] if gate == 'not_eligible' else [worker],
                    exclude=[worker] if gate == 'explicit_exclusion' else [])['roles']['planner']
                self.assertEqual(planner['effective_order'], [worker] if gate in (
                    'explicit_exclusion', 'not_eligible') else [])
                self.assertEqual(planner['eligible_workers'], [])
                self.assertIsNone(planner['selection']['worker'])
                self.assertEqual(planner['selection']['diagnostics']['gate_reasons'][worker], gate)

    def test_local_pin_cannot_enable_judge_or_advisor(self):
        data = profile(workers=('codex', 'aider-ollama'), worker_overrides={
            'default': {'worker': 'aider-ollama', 'reason': 'local preference'}, 'roles': {}})
        report = setup_health.routing_health(policy(data), eligible=['codex', 'aider-ollama'])
        for role in roles.NEVER_LOCAL_ROLES:
            with self.subTest(role=role):
                self.assertEqual(report['roles'][role]['effective_order'], [])
                self.assertFalse(report['roles'][role]['enabled'])
                self.assertEqual(report['roles'][role]['eligible_workers'], [])
                self.assertIsNone(report['roles'][role]['selection']['worker'])


class SetupMigration546Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'setup.json'
        self.data = snapshot()
        self.path.write_text(json.dumps(self.data))
        self.before = self.path.read_bytes()

    def test_migration_dry_run_default_preserves_bytes_and_unknown_choices(self):
        from llm_router import setup_health
        result = setup_health.migrate_profile(self.path, inherit_roles=['judge'])
        self.assertFalse(result['applied'])
        self.assertIsNone(result['backup'])
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertNotIn('judge', result['proposed_profile']['role_order'])
        self.assertEqual(result['proposed_profile']['role_order']['coder'], ['codex', 'grok-bot'])
        self.assertEqual(list(self.path.parent.glob('*.backup-*')), [])

    def test_approved_migration_backs_up_and_preserves_unselected_lists_and_pins(self):
        from llm_router import setup_health
        self.data['setup']['worker_overrides']['roles']['coder'] = {'worker': 'codex', 'reason': 'chosen'}
        self.path.write_text(json.dumps(self.data))
        before = self.path.read_bytes()
        result = setup_health.migrate_profile(self.path, inherit_roles=['judge'], apply=True)
        self.assertTrue(result['applied'])
        self.assertEqual(Path(result['backup']).read_bytes(), before)
        self.assertEqual(stat.S_IMODE(Path(result['backup']).stat().st_mode), 0o600)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved['setup'], self.data['setup'])
        self.assertEqual(saved['class_order'], self.data['class_order'])
        self.assertNotIn('judge', saved['role_order'])
        self.assertIn('cursor', roles.role_order(policy(saved), 'judge'))
        self.assertNotIn('cursor', roles.role_order(policy(saved), 'coder'))
        self.assertEqual(setup_health.routing_health(policy(saved))['roles']['coder']['origin'], 'unknown')

    def test_failed_backup_and_invalid_selection_leave_profile_unchanged(self):
        from llm_router import setup_health
        with self.assertRaises(config.ConfigError):
            setup_health.migrate_profile(self.path, inherit_roles=['unknown'], apply=True)
        with mock.patch.object(setup_profile, 'write_profile', side_effect=OSError('backup unavailable')):
            with self.assertRaises(OSError):
                setup_health.migrate_profile(self.path, inherit_roles=['judge'], apply=True)
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_module_command_is_dry_by_default_and_requires_explicit_path(self):
        from llm_router import setup_health
        output = io.StringIO()
        with mock.patch.object(config, 'load_policy', side_effect=AssertionError('no implicit config')):
            with contextlib.redirect_stdout(output):
                code = setup_health.main(['migrate', '--profile', str(self.path), '--inherit-role', 'judge'])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(output.getvalue())['applied'])
        self.assertEqual(self.path.read_bytes(), self.before)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            setup_health.main(['health'])

    def test_migration_rejects_symlink_and_protected_path_before_reading(self):
        from llm_router import setup_health
        link = self.path.parent / 'alias.json'
        link.symlink_to(self.path)
        for path in (link, self.path.parent / 'config.json'):
            with self.subTest(path=path.name), self.assertRaises(config.ConfigError):
                setup_health.migrate_profile(path, inherit_roles=['judge'], apply=True)
        self.assertEqual(self.path.read_bytes(), self.before)
