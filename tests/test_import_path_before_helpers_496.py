"""Test modules must select this checkout before importing llm_router."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


class ImportPathBeforeHelpersTests(unittest.TestCase):
    def test_module_import_uses_checkout_src_without_helpers_first(self):
        tests = Path(__file__).resolve().parent
        expected = tests.parent / 'src' / 'llm_router' / '__init__.py'
        env = {name: value for name, value in os.environ.items()
               if name != 'PYTHONPATH' and not name.startswith('GIT_CONFIG_')}
        result = subprocess.run(
            [sys.executable, '-c',
             'import test_reviewer_gaps_399, llm_router; print(llm_router.__file__)'],
            cwd=tests, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(Path(result.stdout.strip()).resolve(), expected.resolve())


if __name__ == '__main__':
    unittest.main()
