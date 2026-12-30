"""Clear inherited Git location and config variables when this package is imported.

Discovery started inside this directory does not import the package. ``test_check``
loads this file while the suite is collected, so the documented suite command is
covered before any test body runs. A case may still set Git variables itself.
"""

import os


def scrub_inherited_git_env():
    """Drop process variables that change Git repository discovery or config."""
    for name in list(os.environ):
        if name.startswith('GIT_'):
            os.environ.pop(name, None)


scrub_inherited_git_env()
