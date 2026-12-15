#!/usr/bin/env bash
#
# test-python-wrapper.sh — regression guard for scripts/python.sh's venv check.
#
# A first install that fails (for example, on a network that blocks public PyPI)
# used to leave a venv with a Python binary but no packages. python.sh only
# checked for the binary, so every later run skipped the install and died with
# "No module named 'falconpy'". It now also requires the marker that
# setup-python-venv.sh writes after a successful install, and treats a marker
# older than the refresh interval as out of date so new FalconPy releases land.
#
# This test is hermetic: python.sh runs from a temp copy beside a stub
# setup-python-venv.sh, against a fake HOME. No venv build, no network.
set -uo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/python-wrapper.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0
check() { # check <desc> <command...>  — passes when the command succeeds
  local desc="$1"; shift
  if "$@"; then echo "  ✅ $desc"; PASS=$((PASS + 1));
  else echo "  ❌ $desc"; FAIL=$((FAIL + 1)); fi
}
ran_in_venv() { [[ "$out" == *"venv python ran"* ]]; }
marker_is_current() { [ "$(cat "$VENV/.requirements.sha256")" = "$(hash_of "$WORK/requirements.txt")" ]; }

mkdir -p "$WORK/scripts"
cp "$REPO/scripts/python.sh" "$REPO/scripts/python-detect.sh" "$WORK/scripts/"
printf 'pyyaml==6.0.2\n' > "$WORK/requirements.txt"
hash_of() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | awk '{print $1}'; }
# The stub records that it ran and writes the current requirements' hash, like a
# successful install.
cat > "$WORK/scripts/setup-python-venv.sh" <<'STUB'
#!/usr/bin/env bash
touch "$HOME/setup-ran"
req="$(dirname "$0")/../requirements.txt"
if command -v sha256sum >/dev/null; then sha256sum "$req"; else shasum -a 256 "$req"; fi \
  | awk '{print $1}' > "$HOME/.cache/claude-code-fusion/venv/.requirements.sha256"
STUB
chmod +x "$WORK/scripts/setup-python-venv.sh"

# A fake venv whose python just echoes, so python.sh's exec is observable.
export HOME="$WORK/home"
VENV="$HOME/.cache/claude-code-fusion/venv"
mkdir -p "$VENV/bin"
printf '#!/usr/bin/env bash\necho "venv python ran"\n' > "$VENV/bin/python3"
chmod +x "$VENV/bin/python3"

echo "== a venv without the install marker is rebuilt =="
out=$("$WORK/scripts/python.sh" script.py 2>&1)
check "setup-python-venv.sh ran" test -f "$HOME/setup-ran"
check "the script then ran in the venv" ran_in_venv

echo "== a venv with the install marker is used as is =="
rm -f "$HOME/setup-ran"
out=$("$WORK/scripts/python.sh" script.py 2>&1)
check "setup-python-venv.sh did not run" test ! -f "$HOME/setup-ran"
check "the script ran in the venv" ran_in_venv

echo "== a marker for older requirements triggers a reinstall =="
rm -f "$HOME/setup-ran"
printf 'pyyaml==6.0.3\n' > "$WORK/requirements.txt"   # the pin changed
out=$("$WORK/scripts/python.sh" script.py 2>&1)
check "setup-python-venv.sh ran" test -f "$HOME/setup-ran"
check "the marker now matches the current requirements" marker_is_current
check "the script then ran in the venv" ran_in_venv

echo "== a matching marker is not reinstalled again =="
rm -f "$HOME/setup-ran"
"$WORK/scripts/python.sh" script.py >/dev/null 2>&1
check "setup-python-venv.sh did not run" test ! -f "$HOME/setup-ran"

echo "== a matching marker older than the refresh interval triggers a reinstall =="
rm -f "$HOME/setup-ran"
touch -t 202001010000 "$VENV/.requirements.sha256"   # same hash, years old
out=$("$WORK/scripts/python.sh" script.py 2>&1)
check "setup-python-venv.sh ran" test -f "$HOME/setup-ran"
check "the script then ran in the venv" ran_in_venv

echo "== a marker inside a longer refresh interval is used as is =="
rm -f "$HOME/setup-ran"
touch -t "$(date -v-3d +%Y%m%d%H%M 2>/dev/null || date -d '3 days ago' +%Y%m%d%H%M)" "$VENV/.requirements.sha256"
FUSION_VENV_REFRESH_DAYS=7 "$WORK/scripts/python.sh" script.py >/dev/null 2>&1
check "a 3-day-old marker is not refreshed on a 7-day interval" test ! -f "$HOME/setup-ran"
FUSION_VENV_REFRESH_DAYS=2 "$WORK/scripts/python.sh" script.py >/dev/null 2>&1
check "the same marker is refreshed on a 2-day interval" test -f "$HOME/setup-ran"

echo "== a current venv waits for a setup already in progress =="
rm -f "$HOME/setup-ran"
hash_of "$WORK/requirements.txt" > "$VENV/.requirements.sha256"
LOCK="$HOME/.cache/claude-code-fusion/.venv-setup.lock"
mkdir "$LOCK"
"$WORK/scripts/python.sh" script.py > "$WORK/wait.out" 2>&1 & runner=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do grep -q "Waiting for" "$WORK/wait.out" && break; sleep 0.2; done
check "says it is waiting" grep -q "Waiting for the fusion-skills venv setup" "$WORK/wait.out"
check "the script hasn't run while the lock is held" bash -c "! grep -q 'venv python ran' '$WORK/wait.out'"
rmdir "$LOCK"
wait "$runner"
check "the script runs once the lock is free" grep -q "venv python ran" "$WORK/wait.out"
check "setup-python-venv.sh did not run" test ! -f "$HOME/setup-ran"

echo ""
echo "== $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
