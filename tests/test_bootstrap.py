"""Tests for the cold-start dependency bootstrap (`_bootstrap.ensure_deps`).

The shim re-execs a script through the managed venv wrapper when the marker
dependency (falconpy) is missing, so a bare `python script.py` in a
dependency-free interpreter still runs. These tests exercise the decision logic
without actually replacing the process, by patching `find_spec` and `os.execv`.
"""

import os
import shutil
import subprocess
import sys

import pytest

import _bootstrap


def _patch(monkeypatch, *, has_marker, guard=False, wrapper_exists=True):
    """Configure the environment `ensure_deps` inspects and capture execv calls."""
    monkeypatch.setattr(
        _bootstrap, "find_spec", lambda name: object() if has_marker else None
    )
    monkeypatch.setattr(_bootstrap.os.path, "exists", lambda _p: wrapper_exists)
    if guard:
        monkeypatch.setenv(_bootstrap._GUARD_ENV, "1")
    else:
        monkeypatch.delenv(_bootstrap._GUARD_ENV, raising=False)
    calls = []
    monkeypatch.setattr(_bootstrap.os, "execv", lambda path, args: calls.append((path, args)))
    return calls


def test_returns_without_reexec_when_dependency_present(monkeypatch):
    """Dependency already importable -> no re-exec, just return."""
    calls = _patch(monkeypatch, has_marker=True)
    _bootstrap.ensure_deps("/some/script.py")
    assert calls == []


def test_reexecs_through_wrapper_when_dependency_missing(monkeypatch):
    """Marker missing -> re-exec through scripts/python.sh with the script + argv."""
    calls = _patch(monkeypatch, has_marker=False)
    monkeypatch.setattr(_bootstrap.sys, "argv", ["script.py", "--flag", "value"])
    _bootstrap.ensure_deps("/repo/skills/x/scripts/script.py")

    assert len(calls) == 1
    _path, args = calls[0]
    # Wrapper is invoked with: [wrapper, abs_script_path, *original_args]
    assert args[0].endswith(os.path.join("scripts", "python.sh"))
    assert args[1] == os.path.abspath("/repo/skills/x/scripts/script.py")
    assert args[2:] == ["--flag", "value"]


def test_guard_prevents_reexec_loop(monkeypatch):
    """If already bootstrapped once, do not re-exec again (avoids infinite loop)."""
    calls = _patch(monkeypatch, has_marker=False, guard=True)
    _bootstrap.ensure_deps("/repo/script.py")
    assert calls == []


def test_no_reexec_when_wrapper_absent(monkeypatch):
    """Missing wrapper -> let the natural import error surface, do not execv."""
    calls = _patch(monkeypatch, has_marker=False, wrapper_exists=False)
    _bootstrap.ensure_deps("/repo/script.py")
    assert calls == []


def test_sets_guard_env_before_reexec(monkeypatch):
    """The guard env var must be set in the child so the child won't loop."""
    _patch(monkeypatch, has_marker=False)
    monkeypatch.setattr(_bootstrap.sys, "argv", ["script.py"])
    _bootstrap.ensure_deps("/repo/script.py")
    assert os.environ.get(_bootstrap._GUARD_ENV) == "1"


def test_reexecs_when_only_pyyaml_is_missing(monkeypatch):
    """falconpy present but PyYAML missing still needs the managed venv."""
    monkeypatch.setattr(_bootstrap, "find_spec", lambda name: None if name == "yaml" else object())
    monkeypatch.setattr(_bootstrap.os.path, "exists", lambda _p: True)
    monkeypatch.delenv(_bootstrap._GUARD_ENV, raising=False)
    calls = []
    monkeypatch.setattr(_bootstrap.os, "execv", lambda path, args: calls.append(args))
    monkeypatch.setattr(_bootstrap.sys, "argv", ["script.py"])
    _bootstrap.ensure_deps("/repo/script.py")
    assert len(calls) == 1


ENTRY_POINTS = [
    os.path.join("skills", "authoring", "scripts", "validate.py"),
    os.path.join("skills", "deployment", "scripts", "import_workflows.py"),
    os.path.join("skills", "deployment", "scripts", "query_workflows.py"),
]


@pytest.mark.parametrize("script", ENTRY_POINTS, ids=os.path.basename)
def test_entry_point_hands_off_before_importing_yaml(tmp_path, script):
    """In an interpreter with no site-packages, the script must reach the
    bootstrap (and so the wrapper) rather than die on `import yaml`."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Stand-in wrapper: proves the hand-off happened, with the original args.
    wrapper_dir = tmp_path / "repo"
    shutil.copytree(os.path.join(repo, "common"), wrapper_dir / "common")
    shutil.copytree(os.path.join(repo, "skills"), wrapper_dir / "skills")
    (wrapper_dir / "scripts").mkdir()
    stub = wrapper_dir / "scripts" / "python.sh"
    stub.write_text('#!/bin/sh\necho "handed off: $2"\n')
    stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != _bootstrap._GUARD_ENV}
    result = subprocess.run(
        [sys.executable, "-S", "-I", str(wrapper_dir / script), "--help"],
        capture_output=True, text=True, env=env, timeout=30, check=False,
    )
    assert "No module named 'yaml'" not in result.stderr
    assert result.stdout.strip() == "handed off: --help"
