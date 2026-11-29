"""Suite-wide stubs: unit tests never read the keychain or call a live worker CLI.

Imported from conftest (all tests) and from helpers (so real_read_claude_oauth_token is set
even if a test module is imported before conftest in a one-off run). Idempotent.
Tests that pass a fake runner still exercise the real check.
"""
import subprocess

from llm_router import preflight


def install():
    if getattr(preflight, '_suite_stubs_installed', False):
        return
    preflight._real_read_claude_oauth_token = preflight.read_claude_oauth_token
    preflight._real_check_worker = preflight.check_worker
    preflight.read_claude_oauth_token = lambda runner=None: None

    def _check_worker_for_tests(policy, worker, now=None, runner=subprocess.run, timeouts=None,
                                token_reader=None):
        if runner is subprocess.run:
            return {
                'ok': True,
                'reason': 'skipped_under_tests',
                'message': f'{worker} live sign-in check skipped under tests.',
            }
        return preflight._real_check_worker(policy, worker, now=now, runner=runner, timeouts=timeouts,
                                            token_reader=token_reader)

    preflight.check_worker = _check_worker_for_tests
    preflight._suite_stubs_installed = True


install()
