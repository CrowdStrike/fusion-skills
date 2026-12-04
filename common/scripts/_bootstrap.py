"""Cold-start dependency bootstrap for fusion-skills entry-point scripts.

The skill's Python scripts depend on `crowdstrike-falconpy` (and `pyyaml`). Those
live in a managed virtualenv at ``~/.cache/claude-code-fusion/venv``, created by
the plugin's SessionStart hook and used by ``scripts/python.sh``. But a script may be
launched with a bare ``python script.py`` — for example from a cloned repo in dev
mode, where the plugin hook never fired — using an interpreter that has no
falconpy installed. That produces a ``ModuleNotFoundError`` at the first API call.

``ensure_deps()`` makes the scripts resilient to how they are launched: if a
required dependency (``falconpy`` or ``yaml``) is missing from the current interpreter, it
re-executes the script through ``scripts/python.sh``, which runs (and, on demand,
builds) the managed venv. If both are already importable — the normal case,
including when already running inside the venv — it does nothing.

A guard environment variable prevents an infinite re-exec loop: if the managed
venv itself lacks one, the second run lets the import fail with its natural,
clear error rather than re-execing forever.
"""

import os
import sys
from importlib.util import find_spec

# Set in the child environment before re-exec so a venv that is somehow still
# missing a dependency fails naturally instead of looping.
_GUARD_ENV = "FUSION_SKILLS_BOOTSTRAPPED"

# Dependencies an entry point needs before its own imports. A bare interpreter
# can have either one without the other (pyyaml ships with many system Pythons;
# falconpy rarely does), so both are probed. Entry points import yaml only
# after ensure_deps() for the same reason.
_REQUIRED_PACKAGES = ("falconpy", "yaml")


def _python_sh_path():
    """Absolute path to scripts/python.sh, resolved relative to this file.

    This module lives at ``<repo>/common/scripts/_bootstrap.py``; the wrapper is
    at ``<repo>/scripts/python.sh``.
    """
    here = os.path.dirname(os.path.realpath(__file__))
    return os.path.join(here, "..", "..", "scripts", "python.sh")


def ensure_deps(script_path):
    """Re-exec through the managed venv if a required dependency is missing.

    Call this at the top of an entry-point script, after the ``sys.path`` insert
    that makes ``common/scripts`` importable and before importing ``auth``::

        import _bootstrap
        _bootstrap.ensure_deps(__file__)
        from auth import get_client

    Args:
        script_path: The calling script's ``__file__``, re-run verbatim in the
            managed venv (with its original command-line arguments).

    Returns:
        None. Either the current interpreter already has the dependency (returns
        normally) or the process is replaced via ``os.execv`` and does not return.
    """
    if all(find_spec(name) is not None for name in _REQUIRED_PACKAGES):
        return  # Dependencies present — nothing to do.

    if os.environ.get(_GUARD_ENV):
        # Already re-exec'd once and a dependency is still missing. Let the import
        # fail naturally with a clear error rather than looping.
        return

    wrapper = _python_sh_path()
    if not os.path.exists(wrapper):
        # No wrapper to hand off to; let the natural import error surface.
        return

    os.environ[_GUARD_ENV] = "1"
    # Re-run this exact script with its original args through the venv wrapper.
    args = [wrapper, os.path.realpath(script_path), *sys.argv[1:]]
    os.execv(wrapper, args)
