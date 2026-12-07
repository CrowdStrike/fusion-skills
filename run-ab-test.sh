#!/usr/bin/env bash
#
# run-ab-test.sh — A/B test: baseline ref (RED) vs local branch (GREEN) for the
# fusion-skills plugin.
#
# Usage:
#   ./run-ab-test.sh              # baseline (main) vs local skills (5 runs each)
#   ./run-ab-test.sh 3            # 3 runs per phase
#   ./run-ab-test.sh --ref v1.2.2 # compare local branch against a specific tag
#   ./run-ab-test.sh --no-skill   # no plugin vs local skills (needs timeout/gtimeout)
#   ./run-ab-test.sh --fresh      # force baseline re-run even if cached
#   ./run-ab-test.sh --skip-deploy        # author + validate only (no live API)
#   ./run-ab-test.sh --release-check      # also release each deployed workflow
#   ./run-ab-test.sh --skip-plugin-manage # don't disable/enable installed plugins
#
# Smart baseline caching:
#   First run:  RED (baseline ref) + GREEN (local branch)
#   Next runs:  Reuses cached baseline if ref hasn't changed, runs GREEN only
#   ref moves:  Detects stale baseline, re-runs RED automatically
#
# Uses claude --plugin-dir to load the plugin from either:
#   RED:   a temp checkout of the baseline ref (default: main)
#   GREEN: a git-archive snapshot of the local working tree (committed and
#          uncommitted tracked changes), extracted the same way as RED
#
set -euo pipefail

# ── Argument parsing ──────────────────────────────────────────
RUNS=5
NO_SKILL=0
FRESH=0
SKIP_DEPLOY=0
SKIP_PLUGIN_MANAGE_ARG=0
RELEASE_CHECK=0
BASELINE_REF=main
BASELINE_TIMEOUT=1800  # 30 minutes default for no-skill baseline

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-skill)
      NO_SKILL=1
      shift
      ;;
    --fresh)
      FRESH=1
      shift
      ;;
    --skip-deploy)
      SKIP_DEPLOY=1
      shift
      ;;
    --skip-plugin-manage)
      SKIP_PLUGIN_MANAGE_ARG=1
      shift
      ;;
    --release-check)
      RELEASE_CHECK=1
      shift
      ;;
    --ref)
      BASELINE_REF="$2"
      shift 2
      ;;
    --timeout)
      BASELINE_TIMEOUT="$2"
      shift 2
      ;;
    [0-9]*)
      RUNS="$1"
      shift
      ;;
    *)
      echo "Usage: $0 [--no-skill] [--fresh] [--skip-deploy] [--skip-plugin-manage] [--release-check] [--ref <git-ref>] [--timeout <seconds>] [N]"
      exit 1
      ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")" && pwd)"
# Override with FUSION_AB_RESULTS_DIR to keep results apart (test-ab-red-failure.sh does).
AB_RESULTS_DIR="${FUSION_AB_RESULTS_DIR:-/tmp/fusion-skill-ab}"
RED_DIR="$AB_RESULTS_DIR/red-runs"
GREEN_DIR="$AB_RESULTS_DIR/green-runs"
BASELINE_JSON="$AB_RESULTS_DIR/baseline.json"

# Pass-through flag for the inner test harness.
EXTRA_TEST_FLAGS=()
[ "$SKIP_DEPLOY" = "1" ] && EXTRA_TEST_FLAGS+=(--skip-deploy)
[ "$RELEASE_CHECK" = "1" ] && EXTRA_TEST_FLAGS+=(--release-check)

# Clean up deployed Fusion workflows from a phase directory.
#
# Deletes via the Workflows delete API (delete_workflow.py, FalconPy
# delete_definitions) — no browser. Deletes exactly the definition IDs the
# phase's runs imported (the import script's "Imported — ID: <id>" line in each
# run log), never by name: a model-chosen name can match a real workflow that
# already exists in the tenant. Skipped entirely in --skip-deploy mode, where
# nothing was imported.
cleanup_phase_workflows() {
  local phase_dir="$1"
  [ "$SKIP_DEPLOY" = "1" ] && return 0
  [ -d "$phase_dir" ] || return 0

  local ids=()
  local log def_id
  for log in "$phase_dir"/run-*.log; do
    [ -f "$log" ] || continue
    while IFS= read -r def_id; do
      [ -n "$def_id" ] && ids+=(--id "$def_id")
    done < <(grep -oE 'Imported — ID: [a-f0-9]{32}' "$log" 2>/dev/null | grep -oE '[a-f0-9]{32}')
  done

  if [ ${#ids[@]} -eq 0 ]; then
    return 0
  fi

  local delete_py="$REPO_ROOT/skills/deployment/scripts/delete_workflow.py"
  echo "  Deleting $(( ${#ids[@]} / 2 )) imported workflow(s) by definition ID..."
  # Best-effort: a failed delete must never abort the A/B run, so swallow
  # non-zero exit. delete_workflow.py reports what it deleted.
  python3 "$delete_py" "${ids[@]}" --yes || \
    echo "  NOTE: cleanup reported issues (see output above). Continuing."
}

BASELINE_SHA_FILE="$AB_RESULTS_DIR/baseline-main-sha"
OPTIMIZED_JSON="$AB_RESULTS_DIR/optimized.json"
MAIN_EXTRACT_DIR="$AB_RESULTS_DIR/main-branch"
GREEN_EXTRACT_DIR="$AB_RESULTS_DIR/local-branch"
mkdir -p "$AB_RESULTS_DIR"

# GREEN is extracted the same way as RED rather than loaded from the working tree.
# An A/A run (identical skills on both sides) showed a working-tree GREEN reading
# extra reference docs in 9 of 10 runs against 4 of 10 for the extracted RED, so
# the two phases must differ only in the skills under test. `git stash create`
# snapshots uncommitted tracked changes without touching the working tree or the
# stash list; untracked files can't be archived, so they're reported instead.
extract_green() {
  local snap
  snap=$(git -C "$REPO_ROOT" stash create 2>/dev/null)
  [ -n "$snap" ] || snap=HEAD
  rm -rf "$GREEN_EXTRACT_DIR"
  mkdir -p "$GREEN_EXTRACT_DIR"
  git -C "$REPO_ROOT" archive "$snap" | tar -x -C "$GREEN_EXTRACT_DIR"
  local untracked
  untracked=$(git -C "$REPO_ROOT" ls-files --others --exclude-standard -- skills common hooks use-cases scripts 2>/dev/null)
  if [ -n "$untracked" ]; then
    echo "WARNING: untracked files are not in the GREEN snapshot; commit or git add them to test them:"
    printf '  %s\n' $untracked
  fi
}

# Run the harness in place from the repo. The baseline (RED) plugin is extracted
# to a separate dir via `git archive` and loaded with --plugin-dir; the working
# tree is never checked out, so test-skill.sh is stable across both phases and
# finds its schema, venv, and scripts/skill-isolation.sh via its own dir.
TEST_SKILL="$REPO_ROOT/test-skill.sh"

# ── Baseline staleness check ─────────────────────────────────
SKIP_RED=0
if [ "$NO_SKILL" != "1" ] && [ "$FRESH" != "1" ]; then
  CURRENT_BASELINE_SHA=$(git -C "$REPO_ROOT" rev-parse "$BASELINE_REF" 2>/dev/null || echo "")

  if [ -f "$BASELINE_JSON" ] && [ -f "$BASELINE_SHA_FILE" ] && [ -n "$CURRENT_BASELINE_SHA" ]; then
    CACHED_SHA=$(cat "$BASELINE_SHA_FILE")
    # A baseline saved before test-skill.sh read tokens from the result event
    # double-counted them, so it can't be compared with a new run.
    if [ "$RELEASE_CHECK" = "1" ] && ! jq -e '[.release_results[]? | select(. != null)] | length > 0' "$BASELINE_JSON" >/dev/null 2>&1; then
      echo "========================================="
      echo "  BASELINE HAS NO RELEASE CHECK"
      echo "========================================="
      echo "  --release-check needs release results for both phases. Re-running RED phase."
      echo ""
    elif ! jq -e '.token_source == "result_event"' "$BASELINE_JSON" >/dev/null 2>&1; then
      echo "========================================="
      echo "  OUTDATED BASELINE DETECTED"
      echo "========================================="
      echo "  The cached baseline counted tokens per streamed message, which"
      echo "  double-counts. Re-running RED phase."
      echo ""
    elif [ "$CACHED_SHA" = "$CURRENT_BASELINE_SHA" ]; then
      SKIP_RED=1
      BASELINE_RUNS=$(jq -r '.runs // 0' "$BASELINE_JSON" 2>/dev/null || echo "?")
      echo "========================================="
      echo "  CACHED BASELINE FOUND"
      echo "========================================="
      echo "  Baseline ref:  $BASELINE_REF"
      echo "  Baseline SHA:  ${CURRENT_BASELINE_SHA:0:10}"
      echo "  Baseline runs: $BASELINE_RUNS"
      echo "  Baseline file: $BASELINE_JSON"
      echo ""
      echo "  Skipping RED phase — baseline ref hasn't changed."
      echo "  Use --fresh to force a new baseline."
      echo ""
    else
      echo "========================================="
      echo "  STALE BASELINE DETECTED"
      echo "========================================="
      echo "  Cached SHA:  ${CACHED_SHA:0:10}"
      echo "  Current SHA: ${CURRENT_BASELINE_SHA:0:10}"
      echo ""
      echo "  Baseline ref ($BASELINE_REF) has moved. Re-running RED phase."
      echo ""
    fi
  fi
fi

# ── Extract baseline ref to temp dir ─────────────────────────
if [ "$NO_SKILL" != "1" ]; then
  if [ "$SKIP_RED" != "1" ]; then
    echo "Extracting $BASELINE_REF plugin..."
    if ! git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
      echo "ERROR: $REPO_ROOT is not a git repository."
      echo "  run-ab-test.sh extracts the baseline ref via 'git archive'."
      echo "  Initialize the repo and commit a baseline before A/B testing."
      exit 1
    fi
    rm -rf "$MAIN_EXTRACT_DIR"
    mkdir -p "$MAIN_EXTRACT_DIR"
    # Extract the full plugin structure (skills, hooks, .claude-plugin, etc.).
    git -C "$REPO_ROOT" archive "$BASELINE_REF" | tar -x -C "$MAIN_EXTRACT_DIR"
    echo "  Extracted to: $MAIN_EXTRACT_DIR"
    echo ""
  fi
fi

if [ "$NO_SKILL" = "1" ]; then
  RUNS=1
  echo "========================================="
  echo "  A/B TEST: no-skill vs with-skill (1 run each)"
  echo "========================================="
  echo "  Baseline timeout: ${BASELINE_TIMEOUT}s"
  echo ""
  echo "  No-skill mode runs 1 vs 1 since the no-skill run is"
  echo "  expected to struggle without action discovery + validation."
else
  echo "========================================="
  if [ "$SKIP_RED" = "1" ]; then
    echo "  A/B TEST: GREEN only (${RUNS} runs, cached baseline)"
  else
    echo "  A/B TEST: ${RUNS} runs per phase"
  fi
  echo "========================================="
fi
echo "  Repo root:     $REPO_ROOT"
echo "  Baseline ref:  $BASELINE_REF (${MAIN_EXTRACT_DIR:-N/A})"
echo "  Local branch:  $REPO_ROOT (snapshot in $GREEN_EXTRACT_DIR)"
[ "$SKIP_DEPLOY" = "1" ] && echo "  Mode:          author + validate only (--skip-deploy)"
if [ "$SKIP_RED" != "1" ]; then
  echo "  RED results:   $RED_DIR"
fi
echo "  GREEN results: $GREEN_DIR"
echo ""

# ── Pre-flight: ensure local plugin differs from baseline ────
extract_green
if [ "$NO_SKILL" != "1" ]; then
  if [ "$SKIP_RED" = "1" ] && [ ! -d "$MAIN_EXTRACT_DIR" ]; then
    echo "Extracting $BASELINE_REF for pre-flight check..."
    rm -rf "$MAIN_EXTRACT_DIR"
    mkdir -p "$MAIN_EXTRACT_DIR"
    git -C "$REPO_ROOT" archive "$BASELINE_REF" | tar -x -C "$MAIN_EXTRACT_DIR"
  fi

  PREFLIGHT_DIFF=0
  # All six skills live under skills/; common/, hooks/, and use-cases/ stay at root.
  for dir in skills common hooks use-cases; do
    if [ -d "$MAIN_EXTRACT_DIR/$dir" ] || [ -d "$GREEN_EXTRACT_DIR/$dir" ]; then
      if ! diff -rq "$MAIN_EXTRACT_DIR/$dir" "$GREEN_EXTRACT_DIR/$dir" >/dev/null 2>&1; then
        PREFLIGHT_DIFF=1
        break
      fi
    fi
  done
  # Also check top-level files that affect plugin behavior.
  for f in CLAUDE.md hooks.json; do
    if [ -f "$MAIN_EXTRACT_DIR/$f" ] || [ -f "$GREEN_EXTRACT_DIR/$f" ]; then
      if ! diff -q "$MAIN_EXTRACT_DIR/$f" "$GREEN_EXTRACT_DIR/$f" >/dev/null 2>&1; then
        PREFLIGHT_DIFF=1
        break
      fi
    fi
  done
  if [ "$PREFLIGHT_DIFF" = "0" ]; then
    echo "ERROR: Local plugin files are identical to $BASELINE_REF."
    echo ""
    echo "  The A/B test compares baseline ref ($BASELINE_REF) skills (RED) vs local skills (GREEN)."
    echo "  If they're the same, the test is meaningless."
    echo ""
    echo "  Directories checked: workflows/, authoring/, deployment/, execution/, lookup-files/, setup/, common/, hooks/, use-cases/"
    echo "  Files checked: CLAUDE.md, hooks.json"
    echo ""
    exit 1
  fi
  echo "Pre-flight: local plugin files differ from $BASELINE_REF. Good."
  echo ""
fi

# ── Fresh run: prompt for workflow cleanup ───────────────────
if [ "$FRESH" = "1" ]; then
  echo "⚠️  Fresh run requested. Disable/delete test workflows in the Falcon"
  echo "   console (Fusion → Workflows) to avoid name collisions on import."
  echo ""
  if [ -d "$RED_DIR" ]; then
    echo "  Cleaning up RED phase workflows..."
    cleanup_phase_workflows "$RED_DIR"
  fi
  if [ -d "$GREEN_DIR" ]; then
    echo "  Cleaning up GREEN phase workflows..."
    cleanup_phase_workflows "$GREEN_DIR"
  fi
  echo ""
  read -p "  Press Enter when ready (or Ctrl+C to abort)... "
  echo ""
fi

# ── Disable installed Fusion plugins ─────────────────────────
# --plugin-dir adds a plugin, but installed marketplace plugins take priority.
# Disable them so --plugin-dir is the only source of Fusion skills/hooks.
ENABLED_FUSION_PLUGINS=()
if [ "$SKIP_PLUGIN_MANAGE_ARG" != "1" ]; then
  PLUGIN_LIST=$(claude plugin list 2>/dev/null || true)
  while IFS= read -r plugin; do
    if [ -n "$plugin" ] && echo "$PLUGIN_LIST" | grep -A3 "$plugin" | grep -q "enabled"; then
      ENABLED_FUSION_PLUGINS+=("$plugin")
    fi
  done < <(echo "$PLUGIN_LIST" | grep -oE '(fusion|falcon-fusion|crowdstrike-falcon-fusion)@[^ ]*' || true)

  if [ ${#ENABLED_FUSION_PLUGINS[@]} -gt 0 ]; then
    echo "Disabling installed Fusion plugins (using --plugin-dir instead):"
    for plugin in "${ENABLED_FUSION_PLUGINS[@]}"; do
      echo "  Disabling: $plugin"
      claude plugin disable "$plugin" 2>/dev/null || true
    done
    # Re-enable on exit (even if interrupted).
    trap 'echo ""; echo "Re-enabling Fusion plugins..."; for p in "${ENABLED_FUSION_PLUGINS[@]}"; do echo "  Enabling: $p"; claude plugin enable "$p" 2>/dev/null || true; done' EXIT
    echo ""
  fi
fi

# ── RED Phase ─────────────────────────────────────────────────
if [ "$SKIP_RED" = "1" ]; then
  echo "========================================="
  echo "  RED PHASE: Skipped (using cached baseline)"
  echo "========================================="
  echo ""
  echo "  Baseline: $BASELINE_JSON"
  echo ""

elif [ "$NO_SKILL" = "1" ]; then
  echo "========================================="
  echo "  RED PHASE: No skills (Fusion plugins disabled)"
  echo "========================================="
  echo ""
  echo "  Running 1 baseline test with ${BASELINE_TIMEOUT}s timeout..."
  echo ""

  TIMEOUT_BIN=$(command -v timeout || command -v gtimeout || true)
  if [ -z "$TIMEOUT_BIN" ]; then
    echo "ERROR: --no-skill needs 'timeout' or 'gtimeout' (brew install coreutils)" >&2
    exit 1
  fi
  # Use a process-group timeout so Claude can't outlive the test wrapper.
  # This run writes the same JSON as a normal baseline, so invalidate its SHA.
  rm -f "$BASELINE_JSON" "$BASELINE_SHA_FILE"
  RED_RC=0
  "$TIMEOUT_BIN" --kill-after=5s "$BASELINE_TIMEOUT" \
    "$TEST_SKILL" --save "$BASELINE_JSON" --runs 1 --dir "$RED_DIR" --no-plugin --skip-plugin-manage "${EXTRA_TEST_FLAGS[@]+"${EXTRA_TEST_FLAGS[@]}"}" || RED_RC=$?
  if [ "$RED_RC" -eq 124 ] || [ "$RED_RC" -eq 137 ]; then
    echo "  Baseline timed out after ${BASELINE_TIMEOUT}s"
  fi
  if [ "$RED_RC" -eq 0 ] && [ ! -s "$BASELINE_JSON" ]; then
    RED_RC=1
  fi
  if [ "$RED_RC" -ne 0 ]; then
    rm -f "$BASELINE_JSON" "$BASELINE_SHA_FILE"
    echo ""
    echo "  RED phase failed (exit $RED_RC), so there is no baseline to compare against."
    echo "  Skipping GREEN. Fix the failure above, or raise --timeout, and re-run."
    exit 1
  fi

else
  echo "========================================="
  echo "  RED PHASE: Baseline ($BASELINE_REF)"
  echo "========================================="
  echo ""

  rm -f "$BASELINE_JSON" "$BASELINE_SHA_FILE"
  "$TEST_SKILL" --save "$BASELINE_JSON" --runs "$RUNS" --dir "$RED_DIR" \
    --plugin-dir "$MAIN_EXTRACT_DIR" --skip-plugin-manage "${EXTRA_TEST_FLAGS[@]+"${EXTRA_TEST_FLAGS[@]}"}"

  if [ ! -s "$BASELINE_JSON" ]; then
    echo "  RED did not produce a baseline; skipping GREEN."
    exit 1
  fi
  # Save baseline SHA so we can detect staleness later.
  git -C "$REPO_ROOT" rev-parse "$BASELINE_REF" > "$BASELINE_SHA_FILE"
  echo ""
  echo "  Baseline SHA saved: $(cat "$BASELINE_SHA_FILE")"
fi

if [ "$SKIP_RED" != "1" ]; then
  echo ""
  echo "Baseline saved to: $BASELINE_JSON"
  echo ""

  # Clean up RED phase workflows so GREEN phase can reuse the same names.
  echo "Cleaning up RED phase workflows..."
  cleanup_phase_workflows "$RED_DIR"
  echo "  Done."
  echo ""
fi

# ── GREEN Phase: local branch ────────────────────────────────
# Clean up previous GREEN phase workflows before starting.
if [ -d "$GREEN_DIR" ]; then
  echo "Cleaning up previous GREEN phase workflows..."
  cleanup_phase_workflows "$GREEN_DIR"
  rm -rf "$GREEN_DIR"
  echo "  Done."
  echo ""
fi

echo "========================================="
echo "  GREEN PHASE: Local branch skills"
echo "========================================="
echo ""

"$TEST_SKILL" --save "$OPTIMIZED_JSON" --baseline "$BASELINE_JSON" --runs "$RUNS" --dir "$GREEN_DIR" \
  --plugin-dir "$GREEN_EXTRACT_DIR" --skip-plugin-manage "${EXTRA_TEST_FLAGS[@]+"${EXTRA_TEST_FLAGS[@]}"}"

echo ""
echo "========================================="
echo "  A/B TEST COMPLETE"
echo "========================================="
echo "  Baseline: $BASELINE_JSON"
echo "  Optimized: $OPTIMIZED_JSON"
if [ "$SKIP_RED" != "1" ]; then
  echo "  RED runs:  $RED_DIR"
fi
echo "  GREEN runs: $GREEN_DIR"
echo ""
