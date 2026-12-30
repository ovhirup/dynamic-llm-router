"""The test bootstrap must import llm_router from this checkout."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)


class HelpersImportPathTests(unittest.TestCase):
    def test_llm_router_comes_from_checkout_src_first(self):
        src = Path(__file__).resolve().parents[1] / 'src'
        self.assert_imports_from(src)

    def test_explicit_pythonpath_source_override_is_preserved(self):
        src = Path(__file__).resolve().parents[1] / 'src'
        with tempfile.TemporaryDirectory(prefix='helpers-import-') as temporary:
            override = Path(temporary) / 'src'
            shutil.copytree(src, override,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            self.assert_imports_from(override.resolve(), pythonpath=str(override))

    def assert_imports_from(self, src, *, pythonpath=None):
        env = {name: value for name, value in os.environ.items()
               if not name.startswith('GIT_CONFIG_') and name != 'PYTHONPATH'}
        if pythonpath is not None:
            env['PYTHONPATH'] = pythonpath
        result = subprocess.run(
            [sys.executable, '-c',
             'import helpers, json, llm_router, sys; '
             'print(json.dumps([llm_router.__file__, sys.path[0]]))'],
            cwd=Path(__file__).resolve().parent, env=env,
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        origin, first = json.loads(result.stdout)
        imported = Path(origin).resolve()
        self.assertTrue(imported.is_relative_to(src), f'{imported} is outside {src}')
        self.assertEqual(first, str(src))


if __name__ == '__main__':
    unittest.main()
