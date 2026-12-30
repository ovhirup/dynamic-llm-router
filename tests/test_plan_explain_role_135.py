"""plan --explain JSON keeps per-worker role_fit and the role-pin source (#135)."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401  (bootstrap before importing llm_router)
from llm_router import cli, config, selection
from test_allocation_selection import fake_io, observation
from test_session_preferences import policy as setup_policy
from test_usage_snapshot import NOW


def metered_policy(**overrides):
    configured = setup_policy(workers=('claude', 'codex'), orchestrators=('claude', 'codex'),
                              preferred='codex', **overrides)
    configured['claude_account_check'] = {'enabled': False}
    return configured


class PlanExplainRoleTests(unittest.TestCase):
    def explain(self, role, configured):
        calls = []
        cache = {name: observation(name) for name in ('claude', 'codex')}
        original = selection.select

        def frozen(chars, **kwargs):
            return original(chars, now=NOW, io=fake_io(cache, calls), **kwargs)

        output = io.StringIO()
        with mock.patch.object(config, 'load_policy', return_value=configured):
            with mock.patch.object(selection, 'select', side_effect=frozen):
                with contextlib.redirect_stdout(output):
                    code = cli.main(['plan', '--explain', '--json', '--role', role, '--cached-only'])
        self.assertEqual(calls, [])
        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload['as_of'], NOW.isoformat())
        self.assertIn('explanation', payload)
        return payload

    def assert_role_fit_key(self, scores):
        self.assertTrue(scores)
        for worker, row in scores.items():
            self.assertIn('role_fit', row, worker)
            self.assertIsInstance(row['role_fit'], float)

    def test_explain_json_role_fit_and_role_pin_source_for_two_roles(self):
        orchestrators = {
            'coder': {'orchestrator': 'claude', 'reason': 'coder orchestrator pin'},
            'planner': {'orchestrator': 'codex', 'reason': 'planner orchestrator pin'},
        }
        wide = metered_policy(orchestrator_overrides={'roles': orchestrators})
        coder = self.explain('coder', wide)
        planner = self.explain('planner', wide)
        self.assert_role_fit_key(coder['scores'])
        self.assert_role_fit_key(planner['scores'])
        self.assertEqual(set(coder['scores']), {'codex', 'claude'})
        self.assertEqual(coder['scores']['codex']['role_fit'], 1.0)
        self.assertEqual(coder['scores']['claude']['role_fit'], 0.0)
        self.assertEqual(planner['scores']['claude']['role_fit'], 1.0)
        self.assertEqual(planner['scores']['codex']['role_fit'], 0.0)
        self.assertEqual(coder['orchestrator_preview']['source'], 'role_pin')
        self.assertEqual(planner['orchestrator_preview']['source'], 'role_pin')

        pins = {
            'coder': {'worker': 'claude', 'reason': 'design-heavy repo'},
            'planner': {'worker': 'codex', 'reason': 'planning seat'},
        }
        pinned = metered_policy(worker_overrides={'default': None, 'roles': pins})
        coder_pin = self.explain('coder', pinned)
        planner_pin = self.explain('planner', pinned)
        self.assert_role_fit_key(coder_pin['scores'])
        self.assert_role_fit_key(planner_pin['scores'])
        self.assertEqual(coder_pin['worker_override']['source'], 'role_pin')
        self.assertEqual(planner_pin['worker_override']['source'], 'role_pin')
        self.assertEqual(coder_pin['worker'], 'claude')
        self.assertEqual(planner_pin['worker'], 'codex')
        self.assertEqual(set(coder_pin['scores']), {'claude'})
        self.assertEqual(coder_pin['scores']['claude']['role_fit'], 1.0)
        self.assertEqual(set(planner_pin['scores']), {'codex'})
        self.assertEqual(planner_pin['scores']['codex']['role_fit'], 1.0)

    def test_dropped_json_key_fails_named_assertion(self):
        # Dropping role_fit, or a role-pin source literal, must fail that named assertion.
        if os.environ.get('PLAN_EXPLAIN_MUTATION_CHILD'):
            return
        positive = (
            'test_plan_explain_role_135.PlanExplainRoleTests.'
            'test_explain_json_role_fit_and_role_pin_source_for_two_roles')
        cases = (
            ('role_fit',
             'llm_router/allocation_policy.py',
             'scores[name] = dict(components, role_fit=role_fit, score=score, reason=why)',
             'role_fit=role_fit, ',
             '',
             "self.assertIn('role_fit', row, worker)"),
            ('worker_override_source',
             'llm_router/session_preferences.py',
             "chosen, source, why = pin['worker'], 'role_pin' if role in "
             "setup['worker_overrides']['roles'] else 'default_pin', pin['reason']",
             "'role_pin'",
             "'dropped'",
             "self.assertEqual(coder_pin['worker_override']['source'], 'role_pin')"),
            ('orchestrator_preview_source',
             'llm_router/session_preferences.py',
             "chosen, source, why = pin['orchestrator'], 'role_pin', pin['reason']",
             "'role_pin'",
             "'dropped'",
             "self.assertEqual(coder['orchestrator_preview']['source'], 'role_pin')"),
        )
        for name, relative, needle, old, new, failure in cases:
            with self.subTest(key=name):
                code, output = _run_json_key_mutant(relative, needle, old, new, positive)
                self.assertNotEqual(code, 0, output[-1500:])
                self.assertIn('FAIL:', output)
                self.assertIn(failure, output)
                self.assertIn('FAILED', output)


def _run_json_key_mutant(relative, needle, old, new, test_name):
    repo = Path(__file__).resolve().parents[1]
    source_path = repo / 'src' / relative
    source = source_path.read_text()
    if old not in needle or source.count(needle) != 1:
        raise AssertionError('plan explain JSON assignment is missing or not unique')
    updated = source.replace(needle, needle.replace(old, new, 1), 1)
    if source.count(old) - updated.count(old) != needle.count(old):
        raise AssertionError('plan explain JSON key was not dropped from exactly one assignment')
    compile(updated, source_path.name, 'exec')
    temp = tempfile.TemporaryDirectory(prefix='plan-explain-mutant-')
    try:
        dest = Path(temp.name) / 'src'
        shutil.copytree(repo / 'src', dest, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (dest / relative).write_text(updated)
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_CONFIG_')}
        env['PYTHONPATH'] = str(dest)
        env['PLAN_EXPLAIN_MUTATION_CHILD'] = '1'
        proc = subprocess.run(
            [sys.executable, '-m', 'unittest', test_name],
            cwd=repo / 'tests', env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors='replace', timeout=180)
        return proc.returncode, proc.stdout
    finally:
        temp.cleanup()


if __name__ == '__main__':
    unittest.main()
