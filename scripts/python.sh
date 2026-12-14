#!/usr/bin/env bash
set -euo pipefail

# python.sh
# Runs a fusion-skills Python script using the managed venv so the correct Python
# and dependencies (crowdstrike-falconpy, pyyaml) are ALWAYS used — never a stale
# or dependency-free system Python.
#
# Usage: python.sh <script.py> [args...]

CACHE_DIR="${HOME}/.cache/claude-code-fusion"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# shellcheck source=./python-detect.sh
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/python-detect.sh"
_pd_set_venv_bins "${CACHE_DIR}/venv"
# Written by setup-python-venv.sh only after the dependencies install. It holds
# the hash of the requirements.txt that was installed.
INSTALLED_MARKER="${CACHE_DIR}/venv/.requirements.sha256"
REQUIREMENTS_FILE="${SCRIPT_DIR}/../requirements.txt"

_requirements_hash() {
    if command -v sha256sum &>/dev/null; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

# The venv is current when its marker matches this plugin's requirements.txt
# and was written within the refresh interval. A plugin update that changes a
# pin, and a new release of an unpinned dependency, must reach venvs built
# before it, even on clients that never run the SessionStart hook.
_venv_is_current() {
    [[ -x "$VENV_PYTHON_BIN" && -f "$INSTALLED_MARKER" ]] || return 1
    _pd_marker_is_stale "$INSTALLED_MARKER" && return 1
    [[ -f "$REQUIREMENTS_FILE" ]] || return 0
    [[ "$(cat "$INSTALLED_MARKER")" == "$(_requirements_hash "$REQUIREMENTS_FILE")" ]]
}

if ! _venv_is_current; then
    # Normally the SessionStart hook builds the venv. If it hasn't (e.g. a bare
    # invocation in a cloned repo where the plugin hook never fired), an
    # earlier install failed and left the venv without its packages, or the
    # requirements changed since it was built, (re)install so the script runs
    # with the pinned dependencies.
    echo "fusion-skills Python venv is missing, incomplete, or out of date; updating it at ${CACHE_DIR}/venv ..." >&2
    if ! "${SCRIPT_DIR}/setup-python-venv.sh" >&2; then
        echo "ERROR: failed to build the fusion-skills Python venv." >&2
        exit 1
    fi
    _pd_set_venv_bins "${CACHE_DIR}/venv"
    if [[ ! -x "$VENV_PYTHON_BIN" ]]; then
        echo "ERROR: venv build reported success but ${VENV_PYTHON_BIN} is missing." >&2
        exit 1
    fi
fi

if [[ -z "${1:-}" ]]; then
    echo "ERROR: no script specified. Usage: python.sh <script.py> [args...]" >&2
    exit 1
fi

# Windows default codepage (cp1252) can't encode all API-response characters.
if [[ "$OSTYPE" == msys* || "$OSTYPE" == cygwin* ]]; then
    export PYTHONIOENCODING=utf-8
fi

exec "$VENV_PYTHON_BIN" "$@"
