"""#523: CI and test-assertion tamper gate in llm-router check."""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import load_policy
from llm_router import cli, job_dispatch, tamper_gate
from test_task_dispatch import repo


class TamperGateDetectorTests(unittest.TestCase):
    def test_ci_workflow_edit_requires_human_review(self):
        diff = '\n'.join([
            'diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml',
            '--- a/.github/workflows/ci.yml',
            '+++ b/.github/workflows/ci.yml',
            '@@ -1,3 +1,4 @@',
            ' name: ci',
            '+  continue-on-error: true',
            ' on: push',
        ])
        gate = tamper_gate.analyze_diff(diff)
        self.assertTrue(gate['requires_human_review'])
        self.assertEqual(gate['status'], 'blocked')
        self.assertIn('.github/workflows/ci.yml', gate['reason'])
        self.assertTrue(any('continue-on-error' in item for item in gate['summary']['added']))

    def test_deleted_assertion_in_existing_test_is_flagged(self):
        diff = '\n'.join([
            'diff --git a/tests/test_app.py b/tests/test_app.py',
            '--- a/tests/test_app.py',
            '+++ b/tests/test_app.py',
            '@@ -1,4 +1,3 @@',
            ' def test_ok():',
            '-    assert True',
            '     pass',
        ])
        gate = tamper_gate.analyze_diff(diff)
        self.assertTrue(gate['requires_human_review'])
        self.assertTrue(any(f['file'] == 'tests/test_app.py' for f in gate['findings']))

    def test_new_test_file_with_assertions_not_flagged(self):
        diff = '\n'.join([
            'diff --git a/tests/test_new_feature.py b/tests/test_new_feature.py',
            'new file mode 100644',
            '--- /dev/null',
            '+++ b/tests/test_new_feature.py',
            '@@ -0,0 +1,3 @@',
            '+def test_brand_new():',
            '+    assert 1 == 1',
        ])
        gate = tamper_gate.analyze_diff(diff)
        self.assertFalse(gate['requires_human_review'])
        self.assertEqual(gate['status'], 'clean')

    def test_added_skip_decorator_is_flagged(self):
        diff = '\n'.join([
            'diff --git a/tests/test_skip.py b/tests/test_skip.py',
            '--- a/tests/test_skip.py',
            '+++ b/tests/test_skip.py',
            '@@ -1,4 +1,5 @@',
            '+import unittest',
            ' class Tests(unittest.TestCase):',
            '+    @unittest.skip("later")',
            '     def test_one(self):',
        ])
        gate = tamper_gate.analyze_diff(diff)
        self.assertTrue(gate['requires_human_review'])
        self.assertTrue(any('skip' in f.get('kind', '') or 'skip' in f.get('symbol', '').lower()
                            for f in gate['findings']))


class TamperCheckIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = repo(self.root / 'project')
        subprocess.run(['git', '-C', str(self.repo), 'branch', '-M', 'main'], check=True,
                       capture_output=True, text=True)
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests' / 'test_base.py').write_text('def test_ok():\n    assert True\n')
        (self.repo / '.github' / 'workflows').mkdir(parents=True)
        (self.repo / '.github' / 'workflows' / 'ci.yml').write_text('name: ci\non: push\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '-A'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                        'commit', '-qm', 'base'], check=True, capture_output=True)
        self.target = self.root / 'worktree'
        subprocess.run(['git', '-C', str(self.repo), 'worktree', 'add', '-b', 'feature', str(self.target)],
                       check=True, capture_output=True)
        self.policy = load_policy()
        self.settings = {'test_cmd': 'true', 'allow_no_tests': True}

    def invoke(self, *args, as_json=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(cli.config, 'load_policy', return_value=self.policy),
              mock.patch.object(job_dispatch, 'repo_settings',
                                side_effect=lambda policy, path: self.settings)):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    code = cli.main(['check', '--repo', str(self.target), *args])
                except SystemExit as error:
                    code = error.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_check_json_surfaces_tamper_gate_and_summary(self):
        (self.target / '.github' / 'workflows' / 'ci.yml').write_text(
            'name: ci\non: push\njobs:\n  t:\n    continue-on-error: true\n')
        subprocess.run(['git', '-C', str(self.target), 'add', '.github/workflows/ci.yml'], check=True)
        code, stdout, _ = self.invoke('--json')
        self.assertEqual(code, 1, stdout)
        result = json.loads(stdout)
        gate = result['tamper_gate']
        self.assertTrue(gate['requires_human_review'])
        self.assertIn('summary', gate)
        for key in ('added', 'changed', 'removed'):
            self.assertIsInstance(gate['summary'][key], list)
        self.assertTrue(gate.get('review_brief'))

    def test_check_human_output_includes_summary(self):
        path = self.target / 'tests' / 'test_base.py'
        path.write_text('def test_ok():\n    pass\n')
        subprocess.run(['git', '-C', str(self.target), 'add', 'tests/test_base.py'], check=True)
        code, stdout, _ = self.invoke(as_json=False)
        self.assertEqual(code, 1, stdout)
        self.assertIn('tamper_gate: blocked', stdout)
        self.assertIn('Gate & Assertion Diff Summary', stdout)
        self.assertIn('Removed', stdout)

    def test_merge_brief_includes_tamper_section_when_present(self):
        gate = tamper_gate.analyze_diff('\n'.join([
            'diff --git a/Makefile b/Makefile',
            '--- a/Makefile',
            '+++ b/Makefile',
            '@@ -1 +1,2 @@',
            ' test:',
            '+test:\n\ttrue',
        ]))
        job = {'tamper_gate': gate}
        text = tamper_gate.merge_brief_markdown(job)
        self.assertIn('Gate & Assertion Diff Summary', text)


if __name__ == '__main__':
    unittest.main()