# Gate self-test mini-suites (tests/fixtures/gate/*) run only via llm-router gate --pytest-target.
collect_ignore = ['fixtures/gate']

# Never live-probe a worker CLI or read the macOS keychain during the unit suite.
# This module does not load tests.helpers, so tests that manage their own config dirs stay unchanged.
from preflight_stubs import install as _install_preflight_stubs  # noqa: E402

_install_preflight_stubs()
