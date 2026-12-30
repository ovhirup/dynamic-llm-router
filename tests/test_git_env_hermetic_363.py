"""Regression coverage for ambient Git settings at unittest startup."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class GitEnvironmentHermeticTests(unittest.TestCase):
    def test_focused_review_cases_ignore_inherited_git_config_and_locations(self):
        # The top-level entry point does not import this directory as a package.
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ)
            root = Path(directory)
            src = Path(__file__).resolve().parents[1] / 'src'
            current = env.get('PYTHONPATH')
            env['PYTHONPATH'] = str(src) if not current else str(src) + os.pathsep + current
            numbered = 'GIT_CONFIG_' + 'KEY_0'
            env.update({
                'GIT_CONFIG_COUNT': 'not-a-count',
                numbered: 'fixture.inheritedDiagnostic',
                'GIT_CONFIG_VALUE_0': 'synthetic-config-value',
                'GIT_CONFIG_PARAMETERS': 'invalid synthetic config parameters',
                'GIT_CONFIG_GLOBAL': str(root / 'absent-config'),
                'GIT_DIR': str(root / 'absent-repository'),
                'GIT_WORK_TREE': str(root / 'absent-worktree'),
                'GIT_INDEX_FILE': str(root / 'absent-index'),
                'GIT_COMMON_DIR': str(root / 'absent-common'),
                'GIT_OBJECT_DIRECTORY': str(root / 'absent-objects'),
                'GIT_ALTERNATE_OBJECT_DIRECTORIES': str(root / 'absent-alternates'),
                'GIT_NAMESPACE': 'synthetic-namespace',
            })
            result = subprocess.run(
                [sys.executable, '-m', 'unittest',
                 'test_check.CheckTests.test_review_refuses_without_done_check_or_meter',
                 'test_check_submodules.SubmoduleCheckTests.test_submodule_change_reaches_review_packet',
                 '-v'],
                cwd=Path(__file__).resolve().parent, env=env, capture_output=True, text=True,
                timeout=180,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Ran 2 tests', result.stderr)
        self.assertTrue(result.stderr.rstrip().endswith('OK'), result.stderr)

    def test_package_import_scrubs_git_environment_without_changing_other_settings(self):
        env = dict(os.environ)
        env.update({'GIT_CONFIG_COUNT': 'not-a-count', 'GIT_DIR': 'absent-repository',
                    'DLR_HERMETIC_SENTINEL': 'preserved'})
        result = subprocess.run(
            [sys.executable, '-c',
             'import os, tests; '
             'assert not any(name.startswith("GIT_") for name in os.environ); '
             'assert os.environ["DLR_HERMETIC_SENTINEL"] == "preserved"'],
            cwd=Path(__file__).resolve().parents[1], env=env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
