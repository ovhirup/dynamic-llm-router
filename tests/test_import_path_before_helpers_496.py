"""#496: a test module that imports llm_router before helpers still gets this checkout's src."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import helpers  # noqa: F401  (bootstrap before importing llm_router)

CHECKOUT = Path(__file__).resolve().parents[1]
SRC = CHECKOUT / 'src'

# test_reviewer_gaps_399 runs `from llm_router import ...` and never imports helpers first.
PROBE = (
    'import json, sys, llm_router; '
    'import tests.test_reviewer_gaps_399 as module; '
    'print(json.dumps([llm_router.__file__, module.roles.__file__, sys.path[0]]))'
)


class ImportPathBeforeHelpersTests(unittest.TestCase):
    def test_module_importing_llm_router_before_helpers_uses_checkout_src(self):
        env = {name: value for name, value in os.environ.items()
               if not name.startswith('GIT_CONFIG_') and name != 'PYTHONPATH'}
        result = subprocess.run(
            [sys.executable, '-c', 'import tests; ' + PROBE],
            cwd=CHECKOUT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        package_file, roles_file, first = json.loads(result.stdout.strip().splitlines()[-1])
        for origin in (package_file, roles_file):
            imported = Path(origin).resolve()
            self.assertTrue(imported.is_relative_to(SRC), f'{imported} is outside {SRC}')
        self.assertEqual(first, str(SRC))


if __name__ == '__main__':
    unittest.main()
