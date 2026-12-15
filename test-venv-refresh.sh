#!/usr/bin/env bash
#
# test-venv-refresh.sh — guards how scripts/setup-python-venv.sh keeps the
# unpinned crowdstrike-falconpy current.
#
# pip and uv leave an installed package alone when it already satisfies the
# requirement, so an install without --upgrade kept whatever FalconPy a venv got
# on its first run. The script now installs with --upgrade and reinstalls once
# the marker is older than FUSION_VENV_REFRESH_DAYS. A refresh that fails (no
# network) keeps the working venv instead of failing every run. FalconPy is
# force-reinstalled so a proxy block page fails the install rather than passing.
#
# This test is hermetic: the real setup-python-venv.sh runs against a fake HOME,
# a fake python3 and a fake pip that log their arguments. A failing uv sends it
# down the pip path. No venv build, no network.
set -uo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/venv-refresh.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0
check() { # check <desc> <command...>  — passes when the command succeeds
  local desc="$1"; shift
  if "$@"; then echo "  ✅ $desc"; PASS=$((PASS + 1));
  else echo "  ❌ $desc"; FAIL=$((FAIL + 1)); fi
}
hash_of() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | awk '{print $1}'; }

mkdir -p "$WORK/plugin/scripts" "$WORK/bin"
cp "$REPO/scripts/setup-python-venv.sh" "$REPO/scripts/python-detect.sh" "$WORK/plugin/scripts/"
printf 'crowdstrike-falconpy>=1.6.5\npyyaml==6.0.4\n' > "$WORK/plugin/requirements.txt"
SETUP="$WORK/plugin/scripts/setup-python-venv.sh"

export HOME="$WORK/home"
VENV="$HOME/.cache/claude-code-fusion/venv"
MARKER="$VENV/.requirements.sha256"
LOG="$WORK/pip.log"

# A fake interpreter: reports 3.13, makes venvs, and logs any other call.
# A venv "has pip" when its bin/ holds a pip-installed file; `-m pip` then runs
# the fake pip, and fails like real Python ("No module named pip") without it.
# `-m ensurepip` adds pip, and rejects options real ensurepip doesn't have
# (it has no --quiet). ENSUREPIP_FAIL makes it fail, as on a Python built
# without it.
cat > "$WORK/fake-python" <<'PY'
#!/usr/bin/env bash
bin="$(cd "$(dirname "$0")" && pwd)"
if [[ "$1" == "--version" ]]; then echo "Python 3.13.1"; exit 0; fi
if [[ "$1 $2" == "-m pip" ]]; then
  [[ -f "$bin/pip-installed" ]] || { echo "No module named pip" >&2; exit 1; }
  shift 2; exec "$FAKE_PIP" "$@"
fi
echo "python $*" >> "$PIP_LOG"
if [[ "$1 $2" == "-m venv" ]]; then mkdir -p "$3/bin"; cp "$0" "$3/bin/python3"; touch "$3/bin/pip-installed"; exit 0; fi
if [[ "$1 $2" == "-m ensurepip" ]]; then
  [[ -n "${ENSUREPIP_FAIL:-}" ]] && exit 1
  for a in "${@:3}"; do case "$a" in --upgrade|--default-pip|--altinstall) ;; *) echo "unrecognized arguments: $a" >&2; exit 2;; esac; done
  touch "$bin/pip-installed"; exit 0
fi
PY
# A fake pip: logs its arguments, and fails when PIP_FAIL is set (no network).
# INDEX_BLOCKED acts like a proxy block page: an install that the installed
# packages already satisfy passes, and only a forced reinstall fails.
cat > "$WORK/fake-pip" <<'PIP'
#!/usr/bin/env bash
echo "pip $*" >> "$PIP_LOG"
[[ -n "${INDEX_BLOCKED:-}" && " $* " == *" --force-reinstall "* ]] && exit 1
[[ -z "${PIP_FAIL:-}" ]]
PIP
chmod +x "$WORK/fake-python" "$WORK/fake-pip"
export FAKE_PIP="$WORK/fake-pip"
cp "$WORK/fake-python" "$WORK/bin/python3"

# The fake python3 shadows the system one. By default uv fails, which sends the
# script down its pip path. UV_WORKS makes uv succeed (and log), and with
# INDEX_BLOCKED only a uv install that reinstalls a package fails.
cat > "$WORK/bin/uv" <<'UV'
#!/usr/bin/env bash
[[ -n "${UV_WORKS:-}" ]] || exit 127
echo "uv $*" >> "$PIP_LOG"
[[ -n "${INDEX_BLOCKED:-}" && " $* " == *" --reinstall-package "* ]] && exit 1
exit 0
UV
chmod +x "$WORK/bin/uv"
export PATH="$WORK/bin:$PATH" PIP_LOG="$LOG"
unset PIP_FAIL ENSUREPIP_FAIL INDEX_BLOCKED UV_WORKS PYTHON_BIN FUSION_VENV_REFRESH_DAYS

make_venv() { # an installed venv: fake python + pip, marker for current requirements
  rm -rf "$VENV"; mkdir -p "$VENV/bin"
  cp "$WORK/fake-python" "$VENV/bin/python3"; touch "$VENV/bin/pip-installed"
  echo "3.13" > "$VENV/.python.version"
  hash_of "$WORK/plugin/requirements.txt" > "$MARKER"
  : > "$LOG"
}
age_marker() { touch -t 202001010000 "$MARKER"; }
installed_with_upgrade() { grep -q -- "pip install --quiet --upgrade -r .*requirements.txt" "$LOG"; }
pip_ran() { [ -s "$LOG" ]; }
marker_is_fresh() { [ -f "$MARKER" ] && [ -z "$(find "$MARKER" -mmin +60)" ]; }

echo "== a recent marker for the current requirements skips the install =="
make_venv
"$SETUP" >/dev/null 2>&1; rc=$?
check "exits 0" test "$rc" -eq 0
check "pip did not run" bash -c "! [ -s '$LOG' ]"

echo "== a marker older than the refresh interval reinstalls with --upgrade =="
make_venv; age_marker
out=$("$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "dependencies were installed with --upgrade" installed_with_upgrade
check "says it is refreshing" grep -q "Refreshing dependencies" <<<"$out"
check "the marker was restamped" marker_is_fresh

echo "== a requirements change installs with --upgrade =="
make_venv
echo "stale" > "$MARKER"
"$SETUP" >/dev/null 2>&1; rc=$?
check "exits 0" test "$rc" -eq 0
check "dependencies were installed with --upgrade" installed_with_upgrade
check "the marker matches the current requirements" test "$(cat "$MARKER")" = "$(hash_of "$WORK/plugin/requirements.txt")"

echo "== FUSION_VENV_REFRESH_DAYS sets the interval =="
make_venv
touch -t "$(date -v-3d +%Y%m%d%H%M 2>/dev/null || date -d '3 days ago' +%Y%m%d%H%M)" "$MARKER"
FUSION_VENV_REFRESH_DAYS=7 "$SETUP" >/dev/null 2>&1
check "a 3-day-old marker is kept on a 7-day interval" bash -c "! [ -s '$LOG' ]"
FUSION_VENV_REFRESH_DAYS=2 "$SETUP" >/dev/null 2>&1
check "the same marker is refreshed on a 2-day interval" installed_with_upgrade

echo "== a failed refresh keeps the venv and waits for the next interval =="
make_venv; age_marker
out=$(PIP_FAIL=1 "$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "pip was tried" pip_ran
check "warns that it kept the current packages" grep -q "keeping the current packages" <<<"$out"
check "the marker still matches the requirements" test "$(cat "$MARKER")" = "$(hash_of "$WORK/plugin/requirements.txt")"
check "the marker was restamped, so the next run doesn't retry" marker_is_fresh

echo "== a refresh behind an index block page doesn't pass quietly (pip) =="
make_venv; age_marker
out=$(INDEX_BLOCKED=1 "$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "warns that it kept the current packages" grep -q "keeping the current packages" <<<"$out"
check "points at the package mirror" grep -q "PIP_INDEX_URL" <<<"$out"

echo "== a refresh behind an index block page doesn't pass quietly (uv) =="
make_venv; age_marker
out=$(UV_WORKS=1 INDEX_BLOCKED=1 "$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "uv reinstalled FalconPy" grep -q "uv pip install .*--reinstall-package crowdstrike-falconpy" "$LOG"
check "falls back to pip" grep -q "^pip install" "$LOG"
check "warns that it kept the current packages" grep -q "keeping the current packages" <<<"$out"

echo "== a uv refresh with a reachable index succeeds without pip =="
make_venv; age_marker
out=$(UV_WORKS=1 "$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "pip didn't run" bash -c "! grep -q '^pip ' '$LOG'"
check "doesn't warn" bash -c '! grep -q "keeping the current packages" <<<"$1"' _ "$out"
check "the marker was restamped" marker_is_fresh

echo "== a refresh in a venv without pip bootstraps it and installs =="
make_venv; age_marker
rm "$VENV/bin/pip-installed"   # a uv-built venv has no pip until ensurepip runs
out=$("$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "ensurepip installed pip" test -f "$VENV/bin/pip-installed"
check "dependencies were installed with --upgrade" installed_with_upgrade
check "doesn't fall back to keeping the old packages" bash -c '! grep -q "keeping the current packages" <<<"$1"' _ "$out"

echo "== a setup waits for one already in progress =="
make_venv; age_marker
LOCK="$HOME/.cache/claude-code-fusion/.venv-setup.lock"
mkdir "$LOCK"
"$SETUP" > "$WORK/waiter.out" 2>&1 & waiter=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do grep -q "Waiting for" "$WORK/waiter.out" && break; sleep 0.2; done
check "says it is waiting" grep -q "Waiting for another fusion-skills venv setup" "$WORK/waiter.out"
check "doesn't install while the lock is held" bash -c "! [ -s '$LOG' ]"
touch "$MARKER"; rmdir "$LOCK"   # the other setup finishes and leaves a fresh marker
wait "$waiter"; rc=$?
check "exits 0 once the lock is free" test "$rc" -eq 0
check "finds the venv current and doesn't reinstall" bash -c "! [ -s '$LOG' ]"
check "releases the lock" test ! -d "$LOCK"

echo "== a lock left by a killed setup is taken over =="
make_venv; age_marker
mkdir "$LOCK"; touch -t 202001010000 "$LOCK"
"$SETUP" >/dev/null 2>&1; rc=$?
check "exits 0" test "$rc" -eq 0
check "dependencies were installed with --upgrade" installed_with_upgrade
check "releases the lock" test ! -d "$LOCK"

echo "== a refresh that can't bootstrap pip keeps the working venv =="
make_venv; age_marker
rm "$VENV/bin/pip-installed"   # no pip, and ensurepip fails
touch "$VENV/installed-package"
out=$(ENSUREPIP_FAIL=1 PIP_FAIL=1 "$SETUP" 2>&1); rc=$?
check "exits 0" test "$rc" -eq 0
check "the installed packages are still there" test -f "$VENV/installed-package"
check "warns that it kept the current packages" grep -q "keeping the current packages" <<<"$out"
check "the marker was restamped" marker_is_fresh

echo "== a first install that can't bootstrap pip rebuilds the venv =="
make_venv
rm "$VENV/bin/pip-installed"
echo "stale" > "$MARKER"
touch "$VENV/installed-package"
out=$(ENSUREPIP_FAIL=1 PIP_FAIL=1 "$SETUP" 2>&1); rc=$?
check "exits 2" test "$rc" -eq 2
check "the old venv was replaced" test ! -f "$VENV/installed-package"
check "doesn't claim it kept the current packages" bash -c '! grep -q "keeping the current packages" <<<"$1"' _ "$out"

echo "== FUSION_VENV_REFRESH_DAYS=0 retries right after a failed refresh =="
make_venv; age_marker
out=$(PIP_FAIL=1 "$SETUP" 2>&1)
check "the hint names the retry command" grep -q "FUSION_VENV_REFRESH_DAYS=0" <<<"$out"
: > "$LOG"
"$SETUP" >/dev/null 2>&1
check "a plain rerun waits for the next interval" bash -c "! [ -s '$LOG' ]"
# A marker dated ahead of now is younger than any `find -mmin` cutoff, so only
# the DAYS=0 shortcut can trigger this retry, whatever find's rounding.
touch -t "$(date -d '+5 minutes' +%Y%m%d%H%M 2>/dev/null || date -v+5M +%Y%m%d%H%M)" "$MARKER"
: > "$LOG"
FUSION_VENV_REFRESH_DAYS=0 "$SETUP" >/dev/null 2>&1; rc=$?
check "exits 0" test "$rc" -eq 0
check "dependencies were reinstalled with --upgrade" installed_with_upgrade

echo "== a failed install after a requirements change is still an error =="
make_venv
echo "stale" > "$MARKER"
out=$(PIP_FAIL=1 "$SETUP" 2>&1); rc=$?
check "exits 2" test "$rc" -eq 2
check "reports the failed install" grep -q "Failed to" <<<"$out"
check "the marker was not updated" test "$(cat "$MARKER")" = "stale"

echo ""
echo "== $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
