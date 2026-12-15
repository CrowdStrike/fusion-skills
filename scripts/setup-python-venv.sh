#!/usr/bin/env bash
set -euo pipefail

# setup-python-venv.sh
# Creates/updates the fusion-skills managed venv at ~/.cache/claude-code-fusion/venv.
# uv-first (fast; uses the Python found on the system, never downloads one) with a
# `python -m venv` fallback.
# Idempotent: skips reinstall when requirements.txt is unchanged and the last
# install is under FUSION_VENV_REFRESH_DAYS (7) old; rebuilds if the venv's Python
# drifts out of the supported range. Installs with --upgrade, so the unpinned
# crowdstrike-falconpy moves to its latest release on every install and refresh.
# Installs from PyPI, or from the package index in PIP_INDEX_URL (pip and uv) or
# UV_DEFAULT_INDEX (uv).

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ROOT="$(dirname "$SCRIPT_DIR")"

# shellcheck source=./python-detect.sh
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/python-detect.sh"

VENV_DIR="${HOME}/.cache/claude-code-fusion/venv"
_pd_set_venv_bins "$VENV_DIR"
REQUIREMENTS_FILE="${PLUGIN_ROOT}/requirements.txt"
REQUIREMENTS_HASH_FILE="${VENV_DIR}/.requirements.sha256"
PYTHON_VERSION_FILE="${VENV_DIR}/.python.version"

_calc_hash() {
    local file="$1"
    if command -v sha256sum &>/dev/null; then
        sha256sum "$file" | awk '{print $1}'
    else
        shasum -a 256 "$file" | awk '{print $1}'
    fi
}

_has_uv() { command -v uv &>/dev/null; }

_index_hint() {
    echo "If your network blocks public PyPI, set PIP_INDEX_URL (or UV_DEFAULT_INDEX for uv) to your package mirror and run FUSION_VENV_REFRESH_DAYS=0 ${SCRIPT_DIR}/setup-python-venv.sh to retry now." >&2
}

# Is the existing venv's Python still supported?
_check_venv_python_version() {
    [[ -x "$VENV_PYTHON_BIN" ]] || return 1
    local version
    version=$(_pd_get_python_version "$VENV_PYTHON_BIN" 2>/dev/null) || return 1
    _pd_is_version_supported "$version"
}

_create_venv_with_uv() {
    local python_bin="$1" version
    version=$(_pd_get_python_version "$python_bin")
    echo -e "${GREEN}[uv]${NC} Creating venv with Python $version: $VENV_DIR"
    if ! uv venv "$VENV_DIR" --python "$python_bin" --quiet 2>/dev/null; then
        echo -e "${YELLOW}[uv] venv creation failed, falling back to standard venv${NC}" >&2
        return 1
    fi
    echo "$version" > "$PYTHON_VERSION_FILE"
}

_create_venv() {
    local python_bin="$1" version
    version=$(_pd_get_python_version "$python_bin")
    echo "Creating venv with Python $version: $VENV_DIR"
    "$python_bin" -m venv "$VENV_DIR" || {
        echo -e "${RED}ERROR: Failed to create Python venv${NC}" >&2
        local platform
        platform=$(_pd_detect_platform)
        [[ "$platform" == "debian" ]] && echo "Try: sudo apt install python3.13-venv" >&2
        exit 2
    }
    echo "$version" > "$PYTHON_VERSION_FILE"
}

# A failed refresh leaves the installed packages in place, so keep using them:
# restamp the marker (retry after the next interval) and exit 0. A failed first
# install, requirements change, or rebuilt venv still falls through to the error.
_refresh_failed() {
    [[ "$refresh_only" == "true" ]] || return 0
    touch "$REQUIREMENTS_HASH_FILE"
    echo -e "${YELLOW}Couldn't $1; keeping the current packages and trying again in ${FUSION_VENV_REFRESH_DAYS} days.${NC}" >&2
    _index_hint
    exit 0
}

# One setup at a time. Skill scripts often start in parallel, and a refresh
# reinstalls crowdstrike-falconpy, so a second run importing it mid-reinstall
# can crash. mkdir is atomic and works everywhere (macOS has no flock). A lock
# older than 10 minutes was left by a killed run, so take it over.
LOCK_DIR="${HOME}/.cache/claude-code-fusion/.venv-setup.lock"
_acquire_lock() {
    mkdir -p "$(dirname "$LOCK_DIR")"
    local waited=0
    until mkdir "$LOCK_DIR" 2>/dev/null; do
        if [[ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +10 2>/dev/null)" ]]; then
            rmdir "$LOCK_DIR" 2>/dev/null || true
            continue
        fi
        [[ $waited -eq 0 ]] && echo "Waiting for another fusion-skills venv setup to finish..." >&2
        if (( waited >= 900 )); then
            echo -e "${RED}ERROR: another venv setup has held ${LOCK_DIR} for 15 minutes. If no setup is running, delete it and try again.${NC}" >&2
            exit 2
        fi
        sleep 1; waited=$((waited + 1))
    done
    trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT
}

main() {
    local python_bin refresh_only=false
    _acquire_lock
    python_bin=$(find_compatible_python) || { print_install_instructions; exit 2; }
    local python_version
    python_version=$(_pd_get_python_version "$python_bin")

    if [[ -d "$VENV_DIR" ]]; then
        # Rebuild if the venv's Python drifted out of range.
        if ! _check_venv_python_version; then
            local old_version="unknown"
            [[ -f "$PYTHON_VERSION_FILE" ]] && old_version=$(cat "$PYTHON_VERSION_FILE")
            echo -e "${YELLOW}Rebuilding venv: Python $old_version -> $python_version${NC}"
            rm -rf "$VENV_DIR"
            if _has_uv; then _create_venv_with_uv "$python_bin" || _create_venv "$python_bin"
            else _create_venv "$python_bin"; fi
        fi

        # Fast path: requirements unchanged and refreshed recently -> nothing to do.
        if [[ -f "$REQUIREMENTS_HASH_FILE" ]] && _check_venv_python_version; then
            local current_hash cached_hash
            current_hash=$(_calc_hash "$REQUIREMENTS_FILE")
            cached_hash=$(cat "$REQUIREMENTS_HASH_FILE")
            if [[ "$current_hash" == "$cached_hash" ]]; then
                _pd_marker_is_stale "$REQUIREMENTS_HASH_FILE" || exit 0
                refresh_only=true
            fi
        fi
    else
        echo -e "${YELLOW}Setting up the fusion-skills Python environment...${NC}"
        if _has_uv; then _create_venv_with_uv "$python_bin" || _create_venv "$python_bin"
        else _create_venv "$python_bin"; fi
    fi

    if [[ "$refresh_only" == "true" ]]; then
        echo "Refreshing dependencies (last updated over ${FUSION_VENV_REFRESH_DAYS} days ago)"
    else
        echo "Installing dependencies from requirements.txt"
    fi
    local install_success=false

    # Behind a proxy that answers the index with a block page, pip and uv read it
    # as an index with no files, keep the installed FalconPy because it still
    # satisfies the requirement, and exit 0. Reinstalling the unpinned package
    # makes a blocked index fail the install instead of passing quietly.
    local unpinned_pkg="crowdstrike-falconpy"

    # uv install (fast), native TLS. uv ignores PIP_INDEX_URL, so pass it along
    # when no uv index is set.
    if _has_uv; then
        if [[ -n "${PIP_INDEX_URL:-}" && -z "${UV_DEFAULT_INDEX:-}${UV_INDEX_URL:-}" ]]; then
            export UV_DEFAULT_INDEX="$PIP_INDEX_URL"
        fi
        echo -e "${GREEN}[uv]${NC} Attempting fast install..."
        if uv pip install --native-tls --quiet --upgrade --reinstall-package "$unpinned_pkg" -r "$REQUIREMENTS_FILE" --python "$VENV_PYTHON_BIN" 2>/dev/null; then
            install_success=true
        else
            echo -e "${YELLOW}[uv] install failed, falling back to pip${NC}" >&2
        fi
    fi

    # pip fallback (works everywhere).
    if [[ "$install_success" != "true" ]]; then
        echo "Installing with pip..."
        # ensurepip installs pip3 and pip3.X but not always a bare pip, so check
        # for and call pip through the venv's Python instead of a script name.
        if ! "$VENV_PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
            "$VENV_PYTHON_BIN" -m ensurepip >/dev/null 2>&1 || {
                _refresh_failed "bootstrap pip"
                echo -e "${YELLOW}ensurepip failed, recreating venv with standard python${NC}" >&2
                rm -rf "$VENV_DIR"; _create_venv "$python_bin"; refresh_only=false
            }
        fi
        if ! "$VENV_PYTHON_BIN" -m pip install --quiet --upgrade pip; then
            _refresh_failed "upgrade pip"
            echo -e "${RED}ERROR: Failed to upgrade pip${NC}" >&2; _index_hint; exit 2
        fi
        if ! "$VENV_PYTHON_BIN" -m pip install --quiet --upgrade -r "$REQUIREMENTS_FILE" \
            || ! "$VENV_PYTHON_BIN" -m pip install --quiet --upgrade --force-reinstall --no-deps "$unpinned_pkg"; then
            _refresh_failed "refresh dependencies"
            echo -e "${RED}ERROR: Failed to install dependencies from $REQUIREMENTS_FILE${NC}" >&2; _index_hint; exit 2
        fi
    fi

    _calc_hash "$REQUIREMENTS_FILE" > "$REQUIREMENTS_HASH_FILE"
    echo -e "${GREEN}[OK] fusion-skills venv ready: ${VENV_DIR} (Python $python_version)${NC}"
    exit 0
}

main "$@"
