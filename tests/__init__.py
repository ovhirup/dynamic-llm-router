"""Clear inherited Git variables and prefer this checkout's src when this package is imported.

Discovery started inside this directory does not import the package. ``test_check``
loads this file while the suite is collected, so the documented suite command is
covered before any test body runs. A case may still set Git variables itself.
"""

import os
from pathlib import Path
import sys

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / 'src'


def scrub_inherited_git_env():
    """Drop process variables that change Git repository discovery or config."""
    for name in list(os.environ):
        if name.startswith('GIT_'):
            os.environ.pop(name, None)


def prefer_checkout_src():
    """Put explicit PYTHONPATH entries, then this checkout's src, ahead of installed packages.

    Importing ``tests`` as a package runs before any test module, so modules that import
    llm_router before helpers (#496) also load this checkout. The tests directory is added so
    their ``import helpers`` style imports resolve. Mirrors the #481 rule in helpers.py.
    """
    pythonpath = [str(Path(entry).resolve())
                  for entry in os.environ.get('PYTHONPATH', '').split(os.pathsep) if entry]
    front = [*pythonpath, str(_SRC)]
    sys.path[:] = [*front, *(entry for entry in sys.path if entry not in front)]
    if str(_TESTS) not in sys.path:
        sys.path.insert(len(front), str(_TESTS))


scrub_inherited_git_env()
if __name__ == 'tests':
    prefer_checkout_src()
