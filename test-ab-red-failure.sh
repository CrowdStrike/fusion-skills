#!/usr/bin/env bash
#
# test-ab-red-failure.sh — run-ab-test.sh must stop when the --no-skill RED run fails.
#
# That run goes to the background so it can be timed out, and its exit status
# used to be dropped. A crash or a timeout then printed "Baseline saved" and ran
# GREEN against whatever baseline.json an earlier run left behind. The test runs
# run-ab-test.sh from a temp copy of the repo whose test-skill.sh is a stub, with
# its results in a temp dir. No network, no Claude, no CID.
set -uo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/ab-red-failure.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0
check() { # check <desc> <command...>  — passes when the command succeeds
  local desc="$1"; shift
  if "$@"; then echo "  ✅ $desc"; PASS=$((PASS + 1));
  else echo "  ❌ $desc"; FAIL=$((FAIL + 1)); fi
}
not() { ! "$@"; }

# A git repo holding run-ab-test.sh, a stub test-skill.sh, and the dirs the
# GREEN extract copies, so the script runs end to end without the real harness.
mkdir -p "$WORK/repo/skills" "$WORK/repo/common" "$WORK/repo/hooks" "$WORK/repo/use-cases" "$WORK/repo/.claude-plugin"
cp "$REPO/run-ab-test.sh" "$WORK/repo/"
: > "$WORK/repo/skills/.keep"; : > "$WORK/repo/common/.keep"; : > "$WORK/repo/hooks/.keep"; : > "$WORK/repo/use-cases/.keep"
echo '{}' > "$WORK/repo/.claude-plugin/plugin.json"
# The stub records each call. In the RED call (--no-plugin) it behaves as
# STUB_RED says: "crash" exits 1, "hang" sleeps past the timeout, "ok" saves a
# fresh baseline. The GREEN call just records that it ran.
cat > "$WORK/repo/test-skill.sh" <<'STUB'
#!/usr/bin/env bash
echo "test-skill.sh $*" >> "$AB_CALLS"
save=""; prev=""
for a in "$@"; do [ "$prev" = "--save" ] && save="$a"; prev="$a"; done
case " $* " in
  *" --no-plugin "*)
    case "$STUB_RED" in
      crash) exit 1 ;;
      hang) bash -c 'sleep 3; touch "$CHILD_MARKER"'; exit 0 ;;
      ok) echo '{"fresh":true}' > "$save" ;;
    esac ;;
esac
exit 0
STUB
chmod +x "$WORK/repo/run-ab-test.sh" "$WORK/repo/test-skill.sh"
git -C "$WORK/repo" init -q -b main && git -C "$WORK/repo" add -A \
  && git -C "$WORK/repo" -c user.name=t -c user.email=t@example.com commit -q -m init

export AB_CALLS="$WORK/calls.log"
export CHILD_MARKER="$WORK/child-survived"
RESULTS="$WORK/results"
run_no_skill() { # run_no_skill <STUB_RED>  — fresh results with an old baseline; sets RC
  rm -rf "$RESULTS"; mkdir -p "$RESULTS"; : > "$AB_CALLS"
  echo '{"stale":true}' > "$RESULTS/baseline.json"
  git -C "$WORK/repo" rev-parse HEAD > "$RESULTS/baseline-main-sha"
  STUB_RED="$1" FUSION_AB_RESULTS_DIR="$RESULTS" \
    "$WORK/repo/run-ab-test.sh" --no-skill --skip-plugin-manage --timeout 2 > "$WORK/out.log" 2>&1
  RC=$?
}
green_ran() { grep -q -- "--baseline" "$AB_CALLS"; }
said_saved() { grep -q "Baseline saved" "$WORK/out.log"; }
stale_kept() { grep -q '"stale"' "$RESULTS/baseline.json" 2>/dev/null; }

echo "== a crashed --no-skill RED run stops before GREEN =="
run_no_skill crash
check "exits non-zero" test "$RC" -ne 0
check "never says the baseline was saved" not said_saved
check "never runs GREEN" not green_ran
check "removes the old baseline so it can't be reused" not stale_kept

echo "== a timed-out --no-skill RED run stops before GREEN =="
run_no_skill hang
check "exits non-zero" test "$RC" -ne 0
check "says the RED run timed out" grep -q "timed out" "$WORK/out.log"
check "never runs GREEN" not green_ran
check "removes the old baseline so it can't be reused" not stale_kept

echo "== a passing --no-skill RED run still runs GREEN =="
run_no_skill ok
check "exits 0" test "$RC" -eq 0
check "GREEN compares against the fresh baseline" grep -q '"fresh"' "$RESULTS/baseline.json"
check "runs GREEN" green_ran
check "a no-skill baseline is not cached for normal runs" test ! -e "$RESULTS/baseline-main-sha"
sleep 2
check "the timed-out child did not outlive its wrapper" test ! -e "$CHILD_MARKER"

echo ""
echo "== $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
