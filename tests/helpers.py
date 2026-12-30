"""Test helpers: every test runs against temp config/state dirs and fake workers only.

Importing this module points LLM_ROUTER_CONFIG_DIR / LLM_ROUTER_STATE_DIR at a throwaway directory,
so no test can read or write the real user config, caches or ledger, and no real agent CLI is run.
"""
import atexit
import copy
import os
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

# Prefer this checkout over installed packages, preserving explicit source overrides.
_pythonpath = [str(Path(entry).resolve())
               for entry in os.environ.get('PYTHONPATH', '').split(os.pathsep) if entry]
sys.path[:0] = [*_pythonpath, str(Path(__file__).resolve().parents[1] / 'src')]

_ROOT = tempfile.mkdtemp(prefix='llm-router-tests-')
atexit.register(shutil.rmtree, _ROOT, True)
os.environ['LLM_ROUTER_CONFIG_DIR'] = os.path.join(_ROOT, 'config')
os.environ['LLM_ROUTER_STATE_DIR'] = os.path.join(_ROOT, 'state')
os.environ.pop('LLM_ROUTER_CONFIG', None)

Path(os.environ['LLM_ROUTER_CONFIG_DIR']).mkdir(parents=True)
Path(os.environ['LLM_ROUTER_CONFIG_DIR'], 'config.json').write_text(json.dumps({
    'worker_order': ['codex', 'grok-build', 'cursor', 'developer'],
    'run_job': {'allow_grok_build': True},
}))

from llm_router import config, cooldown  # noqa: E402
from llm_router import preflight as _preflight  # noqa: E402
from preflight_stubs import install as _install_preflight_stubs  # noqa: E402
from fake_worker import FakeWorkerHarness, fake_worker_argv  # noqa: E402,F401  (re-exported)

# Unit tests never read the live macOS keychain or call a real worker CLI.
_install_preflight_stubs()
real_read_claude_oauth_token = _preflight._real_read_claude_oauth_token

# A quota-error test persists a cooldown; clear it so no other test inherits a cooled worker.
_run = unittest.TestCase.run


def _run_without_cooldowns(self, result=None):
    cooldown.path().unlink(missing_ok=True)
    return _run(self, result)


unittest.TestCase.run = _run_without_cooldowns

# A private term used only in tests (any made-up word works).
TERM = 'Zephyrquill'


def load_policy(**override):
    policy = copy.deepcopy(config.load_policy(override=override or None))
    return policy
