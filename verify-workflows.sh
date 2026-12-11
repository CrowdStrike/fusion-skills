#!/usr/bin/env bash
#
# verify-workflows.sh — Verify that Fusion workflow YAML files actually work.
#
# Two-phase verification, mirroring foundry-skills verify-apps.sh.
#
# Phase 1 (script-based) runs each workflow through up to five steps, each
# calling a fusion-skills Python script:
#
#   1. validate  — skills/authoring/scripts/validate.py --preflight-only   (no creds)
#   2. deploy    — skills/deployment/scripts/import_workflows.py            (creds)
#   3. execute   — skills/deployment/scripts/release_workflow.py, then
#                  skills/execution/scripts/trigger_workflow.py --wait      (creds)
#   4. results   — skills/execution/scripts/get_execution_results.py        (creds)
#   5. cleanup   — skills/deployment/scripts/delete_workflow.py --id (optional)  (creds)
#
# Phase 2 (browser) runs by DEFAULT, like foundry-skills. It drives the Falcon
# console via a nested `claude` + Playwright MCP and routes each workflow by
# trigger type: Signal/Scheduled/SubModel workflows are RENDER-TESTED (opened in
# the console editor to confirm the graph draws with zero console errors — they
# fire on real events and can't be triggered here), while On-demand workflows are
# EXECUTED after selecting the existing VirusTotal credential only for an
# eligible probe with --use-virustotal. Opt out with --skip-browser (or
# SKIP_BROWSER=1); browser verification is skipped
# automatically when nothing is deployed (e.g. --skip-deploy), so CI stays
# credential-free. The VirusTotal credential must already exist in the console
# (create it once from an HTTP action's Authentication > Create new); the key
# itself never passes through this script, the agent prompt, or its log.
#
# Each workflow is imported as a copy named '<name> [verify-<id>]', and every
# later phase acts on that copy's definition ID. A workflow already in the CID,
# even one with the same name, is never executed, edited, published, or deleted.
# Cleanup deletes the copies through the Workflows delete API (delete_workflow.py
# --id) by default; pass --keep to leave them deployed.
#
# Each step captures its exit code and output. If a step fails, it is marked
# FAIL and dependent steps are marked SKIP (e.g. deploy fails -> execute and
# results are skipped). The validate-only path (--skip-deploy) needs no
# credentials, so it is safe to run in CI.
#
# Output: a structured JSON report (verify-result-schema.json shape) plus a
# colorized console table.
#
# Usage:
#   ./verify-workflows.sh --dir ./wf                          # full run: script + browser
#   ./verify-workflows.sh --dir ./wf --skip-browser           # script phase only
#   ./verify-workflows.sh --dir ./wf --skip-deploy            # validate only, no creds
#   ./verify-workflows.sh --dir ./wf --keep --timeout 90
#   ./verify-workflows.sh --dir ./wf --json | jq .
#
# Flags:
#   --dir PATH       Directory of workflow YAML files to verify
#   --skip-execute   Validate + deploy only (no execution, no browser phase)
#   --skip-deploy    Validate only (no API calls — implies --skip-execute and
#                    skips --lookup-dir)
#   --skip-browser   Skip Phase 2 browser verification (also: SKIP_BROWSER=1)
#   --keep           Leave the imported verify copies deployed (default: delete)
#   --json           Emit the JSON report only (progress goes to stderr)
#   --timeout N      Execution poll timeout in seconds (default 60)
#
# Environment variables:
#   VERIFY_MODEL     Model driving Phase 2 browser verification (default: opus, the latest Opus alias; set to sonnet to test with a weaker model)
#
set -uo pipefail

# Maintainer tooling needs a current bash. macOS ships bash 3.2 (frozen in 2006,
# and in range of Shellshock / CVE-2014-6271); install one with `brew install bash`.
if (( BASH_VERSINFO[0] < 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 3) )); then
  echo "verify-workflows.sh needs bash 4.3+ (brew install bash)" >&2
  exit 1
fi

# ── Colors (disabled when stdout is not a TTY or in --json mode) ────────────
if [ -t 1 ]; then
  GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; YELLOW=$'\033[1;33m'
  BLUE=$'\033[0;34m'; CYAN=$'\033[0;36m'; BOLD=$'\033[1m'; RESET=$'\033[0m'
else
  GREEN=""; RED=""; YELLOW=""; BLUE=""; CYAN=""; BOLD=""; RESET=""
fi

# ── Defaults ────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BASE_DIR="${FUSION_WF_DIR:-/tmp/fusion-skill-test}"
SKIP_EXECUTE=0
SKIP_DEPLOY=0
# Delete this run's imported copies at the end unless --keep is passed.
DO_CLEANUP=1
JSON_ONLY=0
# Browser verification (Phase 2) runs by default, like foundry-skills. Opt out
# with --skip-browser or SKIP_BROWSER=1.
BROWSER_VERIFY=$( [ "${SKIP_BROWSER:-0}" = "1" ] && echo 0 || echo 1 )
USE_VIRUSTOTAL=0
TIMEOUT=60
PYTHON="${PYTHON:-python3}"
# Optional directory of lookup CSVs to verify end to end via CQL match().
LOOKUP_DIR="${FUSION_LOOKUP_DIR:-}"

VALIDATE_PY="$SCRIPT_DIR/skills/authoring/scripts/validate.py"
IMPORT_PY="$SCRIPT_DIR/skills/deployment/scripts/import_workflows.py"
TRIGGER_PY="$SCRIPT_DIR/skills/execution/scripts/trigger_workflow.py"
RESULTS_PY="$SCRIPT_DIR/skills/execution/scripts/get_execution_results.py"
RELEASE_PY="$SCRIPT_DIR/skills/deployment/scripts/release_workflow.py"
DELETE_PY="$SCRIPT_DIR/skills/deployment/scripts/delete_workflow.py"
VERIFY_LOOKUP_PY="$SCRIPT_DIR/skills/lookup-files/scripts/verify_lookup.py"
VERIFY_COPY_PY="$SCRIPT_DIR/scripts/verify_copy.py"
# Falcon cloud used to build the console URL for the Phase 2 browser step.
CLEANUP_CLOUD="${FALCON_CLEANUP_CLOUD:-us-2}"

usage() {
  cat <<'EOF'
Usage: verify-workflows.sh [--dir PATH] [--skip-execute] [--skip-deploy]
                           [--skip-browser] [--use-virustotal] [--lookup-dir PATH]
                           [--keep] [--json] [--timeout N]

  --dir PATH        Directory of workflow YAML files to verify
  --skip-execute    Validate + deploy only (no execution, no browser phase)
  --skip-deploy     Validate only (no API calls — implies --skip-execute and
                    skips --lookup-dir)
  --skip-browser    Skip Phase 2 browser verification (also: SKIP_BROWSER=1).
                    Phase 2 drives the Falcon console (nested `claude` +
                    Playwright MCP), routing by trigger type: Signal/Scheduled/
                    SubModel workflows are render-tested (graph draws with zero
                    console errors). Needs a console login. Skipped when nothing deployed.
  --use-virustotal  Allow Phase 2 to select the existing 'VirusTotal' credential
                    for trusted On-demand workflows with a single HTTP GET to
                    https://www.virustotal.com/api/v3/. Review all actions before
                    enabling this option; execution is not sandboxed.
  --lookup-dir PATH Directory of lookup CSVs to verify end to end. Each is
                    uploaded, resolved via a CQL match() round-trip (a known
                    row must come back), then deleted. Needs NGSIEM read+write
                    scope (also: FUSION_LOOKUP_DIR). Skipped if unset or
                    with --skip-deploy. A failed lookup fails the run.
  --keep            Leave the imported '<name> [verify-<id>]' copies deployed
                    (default: delete them). --cleanup is accepted as the default.
  --json            Emit the JSON report only (progress goes to stderr)
  --timeout N       Execution poll timeout in seconds (default 60)
EOF
}

# ── Argument parsing ──────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir)         BASE_DIR="$2"; shift 2 ;;
    --skip-execute) SKIP_EXECUTE=1; shift ;;
    --skip-deploy) SKIP_DEPLOY=1; SKIP_EXECUTE=1; shift ;;
    --cleanup)     DO_CLEANUP=1; shift ;;
    --keep)        DO_CLEANUP=0; shift ;;
    --json)        JSON_ONLY=1; shift ;;
    --skip-browser) BROWSER_VERIFY=0; shift ;;
    --use-virustotal) USE_VIRUSTOTAL=1; shift ;;
    --lookup-dir)  LOOKUP_DIR="$2"; shift 2 ;;
    --timeout)     TIMEOUT="$2"; shift 2 ;;
    -h|--help)     usage; exit 0 ;;
    *)             echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

REPORT_FILE="$BASE_DIR/verify-workflows.json"

# ── Progress output ─────────────────────────────────────────────────────────
# In --json mode, progress goes to stderr so stdout stays pure JSON for piping.
say() {
  if [ "$JSON_ONLY" = "1" ]; then
    printf "%b\n" "$1" >&2
  else
    printf "%b\n" "$1"
  fi
}

# ── Dependency checks ─────────────────────────────────────────────────────
if ! command -v jq >/dev/null 2>&1; then
  printf "%bERROR: jq is required but not found in PATH.%b\n" "$RED" "$RESET" >&2
  exit 1
fi

# Fail loudly (not per-workflow) if a helper script is missing — otherwise a
# bad path would surface as every workflow "failing" validation, hiding the
# real cause. Only the scripts a given run actually uses are required.
REQUIRED_SCRIPTS=("$VALIDATE_PY" "$VERIFY_COPY_PY")
if [ "$SKIP_DEPLOY" != "1" ]; then
  REQUIRED_SCRIPTS+=("$IMPORT_PY")
fi
if [ "$SKIP_EXECUTE" != "1" ]; then
  REQUIRED_SCRIPTS+=("$RELEASE_PY" "$TRIGGER_PY" "$RESULTS_PY")
fi
if [ "$DO_CLEANUP" = "1" ]; then
  REQUIRED_SCRIPTS+=("$DELETE_PY")
fi
for script in "${REQUIRED_SCRIPTS[@]}"; do
  if [ ! -f "$script" ]; then
    printf "%bERROR: required script not found: %s%b\n" "$RED" "$script" "$RESET" >&2
    printf "  This is a bug in verify-workflows.sh (wrong path), not a workflow failure.\n" >&2
    exit 1
  fi
done

# --skip-deploy promises no API calls, and --skip-execute promises no execution.
# The lookup round-trip uploads and deletes a file, and the browser phase saves a
# credential and publishes, so each is off when its flag says so.
if [ "$SKIP_DEPLOY" = "1" ] && [ -n "$LOOKUP_DIR" ]; then
  LOOKUP_DIR=""
  LOOKUP_SKIPPED_NOTE="Lookup verification skipped (--skip-deploy makes no API calls)."
fi
[ "$SKIP_EXECUTE" = "1" ] && BROWSER_VERIFY=0

# ── Discover workflow YAML files ──────────────────────────────────────────
if [ ! -d "$BASE_DIR" ]; then
  printf "%bERROR: directory %s does not exist. Pass --dir PATH.%b\n" "$RED" "$BASE_DIR" "$RESET" >&2
  exit 1
fi

YAML_FILES=()
while IFS= read -r f; do
  [ -n "$f" ] && YAML_FILES+=("$f")
done < <(find "$BASE_DIR" -type f \( -name '*.yaml' -o -name '*.yml' \) 2>/dev/null | sort)

if [ ${#YAML_FILES[@]} -eq 0 ]; then
  printf "%bERROR: no *.yaml/*.yml files found in %s%b\n" "$RED" "$BASE_DIR" "$RESET" >&2
  exit 1
fi

say "${BLUE}==========================================${RESET}"
say "${BLUE}  VERIFY-WORKFLOWS${RESET}"
say "${BLUE}==========================================${RESET}"
say "  Directory:  $BASE_DIR"
say "  Workflows:  ${#YAML_FILES[@]}"
say "  Deploy:     $( [ "$SKIP_DEPLOY" = 1 ] && echo "skipped (--skip-deploy)" || echo "yes" )"
say "  Execute:    $( [ "$SKIP_EXECUTE" = 1 ] && echo "skipped" || echo "yes (timeout ${TIMEOUT}s)" )"
say "  Browser:    $( [ "$BROWSER_VERIFY" = 1 ] && echo "yes (Phase 2)" || echo "skipped" )"
say "  Cleanup:    $( [ "$DO_CLEANUP" = 1 ] && echo "yes" || echo "no (--keep)" )"
[ -n "${LOOKUP_SKIPPED_NOTE:-}" ] && say "  ${YELLOW}${LOOKUP_SKIPPED_NOTE}${RESET}"
say ""

# ── Helpers ───────────────────────────────────────────────────────────────

# The workflow's top-level name, parsed by verify_copy.py as the importer reads
# it, so the header, the report, and the deployed copy never disagree. Empty when
# the file has no name (the caller falls back to the filename).
extract_name() {
  "$PYTHON" "$VERIFY_COPY_PY" --name "$1" 2>/dev/null
}

# Extract the trigger type from a workflow YAML's trigger block. Returns the
# value of the trigger's `type:` field (e.g. "Signal", "On demand", "Scheduled",
# "SubModel", "Inbound webhook"), or empty if none is found.
extract_trigger_type() {
  sed -n -E "s/^[[:space:]]+type:[[:space:]]*['\"]?([A-Za-z ]+).*/\1/p" "$1" 2>/dev/null \
    | grep -m1 -E 'Signal|On demand|Scheduled|SubModel|Inbound webhook' \
    | sed -E "s/[[:space:]]+$//"
}

# Return 0 if a workflow YAML uses an action that needs a console-configured
# credential (an HTTP request action or an explicit config_id). Such an
# On-demand workflow cannot be API-executed until Phase 2 configures the
# credential in the console; a credential-free one can be executed immediately.
workflow_needs_credential() {
  grep -qiE 'Inline\.HTTPRequest|Cloud HTTP|http_transaction|config_id' "$1" 2>/dev/null
}

# A per-run tag for the imported copies' names, so they can never collide with
# a definition already in the CID or with another verify run.
VERIFY_RUN_ID="$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
COPY_DIR="$(mktemp -d "${TMPDIR:-/tmp}/verify-workflows-copies.XXXXXX")"
trap 'rm -rf "$COPY_DIR"' EXIT

# Delete a deployed workflow by definition ID via the Workflows delete API.
# Deleting by ID (not name) guarantees only this run's definition is removed,
# never another definition that happens to share its name.
# Returns 0 on success; output is the script's report/error.
delete_workflow() {
  "$PYTHON" "$DELETE_PY" --id "$1" --yes 2>&1
}

# Return 0 if this run imported the given definition ID. Every phase that changes
# or deletes a definition checks this first.
CREATED_IDS=" "
created_by_run() {
  [ -n "$1" ] && case "$CREATED_IDS" in *" $1 "*) return 0 ;; esac
  return 1
}

# Return 0 if an execution-results status (any case) means success. The API
# reports "Completed" for a normal successful run; "Succeeded" is accepted too,
# matching SUCCESS_STATUSES in get_execution_results.py.
# The most useful line from a failed trigger_workflow.py --wait run: the failed
# action's error (printed as "Failed action: ...") ahead of the generic
# "Execution Failed" status line.
first_exec_error() {
  local line
  line="$(printf '%s\n' "$1" | grep -m1 'Failed action:')"
  [ -n "$line" ] || line="$(printf '%s\n' "$1" | grep -m1 -iE 'FAILED|error|Timeout')"
  printf '%s' "$line" | sed 's/^[[:space:]]*//'
}

is_success_status() {
  case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in
    completed|succeeded) return 0 ;;
  esac
  return 1
}

# JSON accumulator for per-workflow results.
WORKFLOWS_JSON="[]"
RUN=0

# On-demand workflows whose execution is deferred until Phase 2 configures their
# credential. Each entry is "RUN|WF_NAME|DEF_ID"; the post-browser step executes
# them via the API and folds the verdict back into WORKFLOWS_JSON.
DEFERRED_EXEC=()
# This run's copies whose delete waits for Phase 2. Each entry is "RUN|WF_NAME|DEF_ID".
PENDING_CLEANUP=()
# Phase 2 runs only outside --json mode; see the browser phase below.
BROWSER_WILL_RUN=$( [ "$BROWSER_VERIFY" = "1" ] && [ "$JSON_ONLY" != "1" ] && echo 1 || echo 0 )

# ── Per-workflow verification loop ──────────────────────────────────────────
for wf_file in "${YAML_FILES[@]}"; do
  RUN=$((RUN + 1))
  WF_BASENAME="$(basename "$wf_file")"
  WF_NAME="$(extract_name "$wf_file")"
  [ -z "$WF_NAME" ] && WF_NAME="${WF_BASENAME%.*}"
  WF_TRIGGER_TYPE="$(extract_trigger_type "$wf_file")"
  COPY_TAG="$(printf '%s%04x' "$VERIFY_RUN_ID" "$RUN")"
  DEPLOYED_NAME="$WF_NAME [verify-$COPY_TAG]"

  # Default every step to N/A, then set as we go.
  V_STATUS="N/A"; D_STATUS="N/A"; E_STATUS="N/A"; R_STATUS="N/A"; C_STATUS="N/A"
  NOTES=""
  DEF_ID=""
  EXEC_ID=""

  say "${CYAN}── Run $RUN: $WF_NAME ($WF_BASENAME) ──${RESET}"

  # ── Step 1: Validate (preflight + structural; no credentials needed) ──
  if VALIDATE_OUT="$("$PYTHON" "$VALIDATE_PY" --preflight-only "$wf_file" 2>&1)"; then
    V_STATUS="PASS"
    say "  validate:  ${GREEN}PASS${RESET}"
  else
    V_STATUS="FAIL"
    say "  validate:  ${RED}FAIL${RESET}"
    # Capture the first ERROR line for the notes field.
    FIRST_ERR="$(printf '%s\n' "$VALIDATE_OUT" | grep -m1 -E 'ERROR|FAILED' | sed 's/^[[:space:]]*//')"
    NOTES="validate: ${FIRST_ERR:-validation failed}"
  fi

  # ── Step 2: Deploy ──
  if [ "$SKIP_DEPLOY" = "1" ]; then
    D_STATUS="SKIP"
    say "  deploy:    ${YELLOW}SKIP${RESET} (--skip-deploy)"
  elif [ "$V_STATUS" != "PASS" ]; then
    D_STATUS="SKIP"
    say "  deploy:    ${YELLOW}SKIP${RESET} (validate failed)"
  else
    # Import a uniquely named copy and act only on the ID it returns. A
    # same-name definition already in the CID is someone's workflow, not proof
    # that this YAML deployed. verify_copy.py parses the name with PyYAML, as the
    # importer does, so the copy's name is exactly DEPLOYED_NAME. Validation ran
    # on the original above; the duplicate check is moot for a unique name.
    COPY_FILE="$COPY_DIR/$RUN-$WF_BASENAME"
    if ! COPY_OUT="$("$PYTHON" "$VERIFY_COPY_PY" "$wf_file" "$COPY_FILE" " [verify-$COPY_TAG]" 2>&1)"; then
      D_STATUS="FAIL"
      NOTES="${NOTES:+$NOTES; }deploy: could not make the verify copy: ${COPY_OUT#ERROR: }"
      say "  deploy:    ${RED}FAIL${RESET} (${COPY_OUT#ERROR: })"
    elif DEPLOYED_NAME="$(jq -er '.deployed_name | strings | select(length > 0)' <<<"$COPY_OUT")" \
         && DEPLOY_OUT="$("$PYTHON" "$IMPORT_PY" --json --skip-validate --skip-duplicate-check "$COPY_FILE" 2>"$COPY_DIR/import.log")"; then
      if DEF_ID="$(jq -ers '
        select(length == 1) | .[0] | arrays | select(length == 1)
        | .[0] | select(.status == "IMPORTED") | .definition_id | strings
        | select(test("^[0-9a-f]{32}$") and length == 32)
      ' <<<"$DEPLOY_OUT" 2>/dev/null)"; then
        # Preserve a trailing newline in the YAML name in the report as well.
        WF_NAME="$(jq -jr '.name + "\u0001"' <<<"$COPY_OUT")"
        WF_NAME="${WF_NAME%$'\001'}"
        CREATED_IDS="$CREATED_IDS$DEF_ID "
        D_STATUS="PASS"
        say "  deploy:    ${GREEN}PASS${RESET} (as '$DEPLOYED_NAME', ID: $DEF_ID)"
      else
        D_STATUS="FAIL"
        NOTES="${NOTES:+$NOTES; }deploy: importer did not return one valid definition ID"
        say "  deploy:    ${RED}FAIL${RESET} (invalid import result)"
      fi
    else
      D_STATUS="FAIL"
      FIRST_ERR="$(grep -m1 -iE 'FAILED|error' "$COPY_DIR/import.log" 2>/dev/null | sed 's/^[[:space:]]*//')"
      NOTES="${NOTES:+$NOTES; }deploy: ${FIRST_ERR:-import failed}"
      say "  deploy:    ${RED}FAIL${RESET}"
    fi
  fi

  # ── Step 3: Execute ──
  if [ "$SKIP_EXECUTE" = "1" ]; then
    E_STATUS="SKIP"
    say "  execute:   ${YELLOW}SKIP${RESET}"
  elif [ "$D_STATUS" != "PASS" ]; then
    E_STATUS="SKIP"
    say "  execute:   ${YELLOW}SKIP${RESET} (deploy not successful)"
  elif [ -n "$WF_TRIGGER_TYPE" ] && [ "$WF_TRIGGER_TYPE" != "On demand" ]; then
    # Only On demand workflows can be run via the execute API with empty params.
    # Signal triggers fire on real CrowdStrike events, Scheduled run on a cron,
    # SubModel are invoked by a parent workflow, and Inbound webhook fires on an
    # external POST to its generated URL — none can be triggered here without a
    # real/mock event, so this is a SKIP, not a FAIL.
    E_STATUS="SKIP"
    NOTES="${NOTES:+$NOTES; }execute: ${WF_TRIGGER_TYPE} trigger — not API-executable without a real event"
    say "  execute:   ${YELLOW}SKIP${RESET} (${WF_TRIGGER_TYPE} trigger — needs a real event)"
  elif [ -z "$DEF_ID" ]; then
    E_STATUS="SKIP"
    NOTES="${NOTES:+$NOTES; }execute: no definition ID captured"
    say "  execute:   ${YELLOW}SKIP${RESET} (no definition ID)"
  elif workflow_needs_credential "$COPY_FILE"; then
    if [ "$BROWSER_WILL_RUN" = "1" ] && [ "$USE_VIRUSTOTAL" = "1" ] \
       && [[ ! "$DEPLOYED_NAME" =~ [[:cntrl:]] ]] \
       && "$PYTHON" "$VERIFY_COPY_PY" --is-virustotal-probe "$COPY_FILE"; then
      E_STATUS="PENDING"
      DEFERRED_EXEC+=("${RUN}|${WF_NAME}|${DEF_ID}")
      say "  execute:   ${YELLOW}DEFERRED${RESET} (will run only after successful VirusTotal configuration)"
    else
      E_STATUS="SKIP"
      NOTES="${NOTES:+$NOTES; }execute: credentialed workflow requires manual verification or an eligible --use-virustotal run"
      say "  execute:   ${YELLOW}SKIP${RESET} (credential not configured)"
    fi
  elif created_by_run "$DEF_ID" && ! RELEASE_OUT="$("$PYTHON" "$RELEASE_PY" --id "$DEF_ID" 2>&1)"; then
    # An imported definition is disabled, and the execute API refuses to run a
    # disabled definition, so release (enable) what this run imported. A reused
    # pre-existing definition keeps whatever state its owner gave it.
    E_STATUS="FAIL"
    FIRST_ERR="$(printf '%s\n' "$RELEASE_OUT" | grep -m1 -iE 'FAILED|error' | sed 's/^[[:space:]]*//')"
    NOTES="${NOTES:+$NOTES; }release: ${FIRST_ERR:-release failed}"
    say "  execute:   ${RED}FAIL${RESET} (release failed)"
  else
    EXEC_START="$(date +%s)"
    # Pass empty params so the trigger never drops into interactive mode.
    if EXEC_OUT="$("$PYTHON" "$TRIGGER_PY" --id "$DEF_ID" --params '{}' --wait --timeout "$TIMEOUT" 2>&1)"; then
      EXEC_END="$(date +%s)"
      EXEC_ID="$(printf '%s\n' "$EXEC_OUT" | grep -oE 'Execution ID: .+' | head -1 | sed 's/Execution ID: //' | tr -d '[:space:]')"
      E_STATUS="PASS"
      ELAPSED=$((EXEC_END - EXEC_START))
      NOTES="${NOTES:+$NOTES; }execution completed in ${ELAPSED}s"
      say "  execute:   ${GREEN}PASS${RESET} (${ELAPSED}s, exec: ${EXEC_ID:-unknown})"
    else
      E_STATUS="FAIL"
      FIRST_ERR="$(first_exec_error "$EXEC_OUT")"
      NOTES="${NOTES:+$NOTES; }execute: ${FIRST_ERR:-execution did not complete}"
      say "  execute:   ${RED}FAIL${RESET}"
    fi
  fi

  # ── Step 4: Results ──
  if [ "$SKIP_EXECUTE" = "1" ]; then
    R_STATUS="SKIP"
    say "  results:   ${YELLOW}SKIP${RESET}"
  elif [ "$E_STATUS" != "PASS" ] || [ -z "$EXEC_ID" ]; then
    R_STATUS="SKIP"
    say "  results:   ${YELLOW}SKIP${RESET} (no successful execution)"
  else
    if RESULT_OUT="$("$PYTHON" "$RESULTS_PY" --execution-id "$EXEC_ID" --json 2>&1)"; then
      STATUS_VAL="$(printf '%s' "$RESULT_OUT" | jq -r '.status // empty' 2>/dev/null | tr '[:upper:]' '[:lower:]')"
      if is_success_status "$STATUS_VAL"; then
        R_STATUS="PASS"
        say "  results:   ${GREEN}PASS${RESET} ($STATUS_VAL)"
      else
        R_STATUS="FAIL"
        NOTES="${NOTES:+$NOTES; }results: status=${STATUS_VAL:-unknown}"
        say "  results:   ${RED}FAIL${RESET} (status: ${STATUS_VAL:-unknown})"
      fi
    else
      R_STATUS="FAIL"
      NOTES="${NOTES:+$NOTES; }results: could not fetch"
      say "  results:   ${RED}FAIL${RESET} (fetch error)"
    fi
  fi

  # ── Step 5: Cleanup ──
  if [ "$DO_CLEANUP" != "1" ]; then
    # Nothing to clean if we never deployed; otherwise it was left intentionally.
    if [ -n "$DEF_ID" ]; then
      C_STATUS="SKIP"
      say "  cleanup:   ${YELLOW}SKIP${RESET} (--keep; left '$DEPLOYED_NAME' deployed)"
    else
      C_STATUS="N/A"
    fi
  elif [ -z "$DEF_ID" ]; then
    C_STATUS="N/A"
    say "  cleanup:   ${YELLOW}N/A${RESET} (nothing deployed)"
  elif ! created_by_run "$DEF_ID"; then
    C_STATUS="SKIP"
    NOTES="${NOTES:+$NOTES; }cleanup: left pre-existing definition in place"
    say "  cleanup:   ${YELLOW}SKIP${RESET} (definition existed before this run; left in place)"
  elif [ "$E_STATUS" = "PENDING" ] || [ "$BROWSER_WILL_RUN" = "1" ]; then
    # Phase 2 opens this copy in the console, and a credential-gated one is
    # executed after that. Deleting it now would leave nothing to open or run,
    # so the final cleanup pass deletes it once both are done.
    C_STATUS="PENDING"
    PENDING_CLEANUP+=("${RUN}|${WF_NAME}|${DEF_ID}")
    say "  cleanup:   ${YELLOW}DEFERRED${RESET} (will delete after Phase 2)"
  else
    if DEL_OUT="$(delete_workflow "$DEF_ID" 2>&1)"; then
      C_STATUS="PASS"
      say "  cleanup:   ${GREEN}PASS${RESET} (deleted '$WF_NAME' via API)"
    else
      C_STATUS="FAIL"
      FIRST_ERR="$(printf '%s\n' "$DEL_OUT" | grep -m1 -iE 'ERROR|FAIL' | sed 's/^[[:space:]]*//')"
      NOTES="${NOTES:+$NOTES; }cleanup: ${FIRST_ERR:-API delete failed}"
      say "  cleanup:   ${RED}FAIL${RESET}"
    fi
  fi

  say ""

  # ── Build JSON entry ──
  ENTRY="$(jq -n \
    --arg name "$WF_NAME" \
    --arg deployed_name "$( [ -n "$DEF_ID" ] && printf '%s' "$DEPLOYED_NAME" )" \
    --argjson run "$RUN" \
    --arg trigger "$WF_TRIGGER_TYPE" \
    --arg validate "$V_STATUS" \
    --arg deploy "$D_STATUS" \
    --arg execute "$E_STATUS" \
    --arg results "$R_STATUS" \
    --arg cleanup "$C_STATUS" \
    --arg notes "$NOTES" \
    '{
      workflow_name: $name,
      run: $run,
      trigger_type: $trigger,
      validate: $validate,
      deploy: $deploy,
      execute: $execute,
      results: $results,
      cleanup: $cleanup
    } + (if $deployed_name == "" then {} else {deployed_name: $deployed_name} end)
      + (if $notes == "" then {} else {notes: $notes} end)')"
  WORKFLOWS_JSON="$(printf '%s' "$WORKFLOWS_JSON" | jq --argjson e "$ENTRY" '. + [$e]')"
done

# ── Optional: lookup-file match() verification ──────────────────────────────
# For each CSV in --lookup-dir, prove the lookup works end to end: upload it,
# run a CQL match() query that must return a known row, then delete it. This is
# credential-only (NGSIEM read+write) and needs no browser. A file that uploads
# but can't be resolved by match() FAILS — that is exactly the class of bug the
# skill's old default-domain behavior caused.
LOOKUPS_JSON="[]"
if [ -n "$LOOKUP_DIR" ]; then
  if [ ! -d "$LOOKUP_DIR" ]; then
    say "${YELLOW}Lookup verification skipped: directory not found: $LOOKUP_DIR${RESET}"
  elif [ ! -f "$VERIFY_LOOKUP_PY" ]; then
    say "${YELLOW}Lookup verification skipped: verify_lookup.py not found${RESET}"
  else
    CSV_FILES=()
    while IFS= read -r f; do
      [ -n "$f" ] && CSV_FILES+=("$f")
    done < <(find "$LOOKUP_DIR" -type f -name '*.csv' 2>/dev/null | sort)

    if [ ${#CSV_FILES[@]} -eq 0 ]; then
      say "${YELLOW}Lookup verification skipped: no *.csv in $LOOKUP_DIR${RESET}"
    else
      say ""
      say "${BLUE}  Lookup verification (match() round-trip): ${#CSV_FILES[@]} file(s)${RESET}"
      for csv_file in "${CSV_FILES[@]}"; do
        csv_name="$(basename "$csv_file")"
        LK_OUT="$("$PYTHON" "$VERIFY_LOOKUP_PY" --file "$csv_file" --json 2>&1)"
        LK_OK="$(printf '%s' "$LK_OUT" | jq -r '.success' 2>/dev/null)"
        LK_MSG="$(printf '%s' "$LK_OUT" | jq -r '.message // .error // "no result"' 2>/dev/null)"
        if [ "$LK_OK" = "true" ]; then
          say "  lookup: ${GREEN}PASS${RESET} $csv_name"
          LK_STATUS="PASS"
        else
          say "  lookup: ${RED}FAIL${RESET} $csv_name — $LK_MSG"
          LK_STATUS="FAIL"
        fi
        LK_ENTRY="$(jq -n --arg f "$csv_name" --arg s "$LK_STATUS" --arg m "$LK_MSG" \
          '{lookup: $f, status: $s, notes: $m}')"
        LOOKUPS_JSON="$(printf '%s' "$LOOKUPS_JSON" | jq --argjson e "$LK_ENTRY" '. + [$e]')"
      done
    fi
  fi
fi

# ── Optional Phase 2: browser verification (render-test + execute) ──────────
# Mirrors foundry-skills' verify-apps.sh browser phase. Routes each deployed
# workflow by trigger type, because Fusion has no API to create an HTTP-action
# credential and Signal workflows cannot be triggered without a real event:
#
#   * Signal / Scheduled / SubModel / Inbound webhook  -> RENDER-TEST: open the
#     workflow in the console editor and confirm the graph draws on the canvas with
#     zero console errors (the #62 "Can not create edge ... nonexistant source"
#     failure). No credential, no execution — the render is the check, exactly as
#     verify-apps render-tests Foundry workflows that need credentialed integrations.
#   * Eligible --use-virustotal On demand -> select the existing credential and publish.
#
# Driven by a nested `claude` agent using Playwright MCP (no pip dependency).
# See skills/deployment/references/console-verification.md for the procedure.
if [ "$BROWSER_VERIFY" = "1" ] && [ "$JSON_ONLY" != "1" ]; then
  if ! command -v claude >/dev/null 2>&1; then
    say "${YELLOW}Phase 2 (browser) skipped: 'claude' CLI not found.${RESET}"
  else
    # Only explicitly eligible, deferred entries receive the credential.
    # The console agent works on this run's copies, found by their unique names.
    DEPLOYED_ONDEMAND="$(printf '%s' "$WORKFLOWS_JSON" \
      | jq -r '.[] | select(.execute == "PENDING") | .deployed_name')"
    DEPLOYED_RENDER="$(printf '%s' "$WORKFLOWS_JSON" \
      | jq -r '.[] | select(.deploy == "PASS" and .trigger_type != "On demand" and .deployed_name)
                   | .deployed_name | select(test("[[:cntrl:]]") | not)')"
    if [ -z "$DEPLOYED_ONDEMAND" ] && [ -z "$DEPLOYED_RENDER" ]; then
      say "${YELLOW}Phase 2 (browser) skipped: no workflows deployed successfully.${RESET}"
    else
      # The VirusTotal credential is created once in the console by a person,
      # so the API key never reaches this script, the agent's prompt or
      # arguments, or the stream-json log. The agent only selects it.
      if [ -n "$DEPLOYED_ONDEMAND" ] && [ -n "${VIRUSTOTAL_API_KEY:-}" ]; then
        say "${YELLOW}  VIRUSTOTAL_API_KEY is ignored: create a 'VirusTotal' credential in the console once, and Phase 2 selects it.${RESET}"
      fi
      # The browser opens a FRESH context with no saved SSO session, so the
      # login email field is EMPTY. Offer the agent the email to type so it can
      # sign in on its own; otherwise it waits for the human. Set FALCON_LOGIN_EMAIL
      # to skip this prompt.
      LOGIN_EMAIL="${FALCON_LOGIN_EMAIL:-${GITLAB_USER_EMAIL:-}}"
      if [ -z "$LOGIN_EMAIL" ]; then
        printf "%bFalcon login email (the browser opens a fresh session and must sign in).%b\n" "$YELLOW" "$RESET" >&2
        read -rp "  Enter Falcon login email (or leave blank to log in manually): " LOGIN_EMAIL
      fi
      FALCON_URL="${FALCON_URL:-https://$( { [ "$CLEANUP_CLOUD" = us-1 ] && echo falcon.crowdstrike.com; } || { [ "$CLEANUP_CLOUD" = eu-1 ] && echo falcon.eu-1.crowdstrike.com; } || echo falcon.us-2.crowdstrike.com )}"
      BROWSER_LOG="$BASE_DIR/verify-browser.log"

      # Build the per-workflow task list the agent works through.
      RENDER_LIST="$(printf '%s' "$DEPLOYED_RENDER" | sed 's/^/  - /')"
      ONDEMAND_LIST="$(printf '%s' "$DEPLOYED_ONDEMAND" | sed 's/^/  - /')"

      say "${BLUE}  Phase 2 (browser): render-testing event/webhook workflows, executing On-demand…${RESET}"
      [ -n "$DEPLOYED_RENDER" ]   && say "  Render-test: $(printf '%s' "$DEPLOYED_RENDER" | tr '\n' ' ')"
      [ -n "$DEPLOYED_ONDEMAND" ] && say "  Execute:     $(printf '%s' "$DEPLOYED_ONDEMAND" | tr '\n' ' ')"
      say "  A browser opens at the Falcon console — log in if prompted."
      [ -z "$LOGIN_EMAIL" ] && say "${YELLOW}  No login email given — sign in manually in the browser window when it opens (you have 5 minutes).${RESET}"
      say "  Log: $BROWSER_LOG"

      BROWSER_PROMPT="You are verifying Falcon Fusion workflows in the CrowdStrike Falcon console.

## Login
- Navigate to ${FALCON_URL}/workflow/fusion
- This is a FRESH browser with no saved session, so an Okta/SSO login page will
  appear and the email field will be EMPTY (nothing is pre-filled). Do NOT press
  Enter on an empty field — that does nothing and wastes attempts.
$( [ -n "$LOGIN_EMAIL" ] && printf -- '- Sign in yourself: take a browser_snapshot, click the email textbox, TYPE\n  '\''%s'\'', then submit by pressing Enter (preferred) or clicking Continue/Log-In.\n  An Ember glow overlay can swallow a synthetic button click, so Enter on the\n  focused field is more reliable. After submitting, wait 2-3s and snapshot again;\n  SSO redirects through Okta to the '\''All workflows'\'' page on its own. If a second\n  email/confirm step appears, repeat.' "$LOGIN_EMAIL" || printf -- '- No email was provided, so a HUMAN will sign in manually in the browser window.\n  Do NOT type, click, or press Enter on the login page. Just WAIT and poll: take a\n  browser_snapshot every 15s for UP TO 5 MINUTES until the URL leaves the login/\n  Okta host and the '\''All workflows'\'' page is visible. The human needs time to type\n  their email and complete SSO — do not give up, do not close the browser, do not\n  report failure while still on a login page before the 5 minutes elapse.' )
- Once you reach 'All workflows', proceed. If after login you are NOT on the
  workflows page, navigate to ${FALCON_URL}/workflow/fusion again.

## Browser guidelines
- Use browser_snapshot (not screenshots) for element discovery. Wait for page loads between steps.

## RENDER-TEST these workflows (Signal/Scheduled/SubModel/Inbound webhook — triggered by real events or an external webhook POST, so NOT executable here):
${RENDER_LIST:-  (none)}

For EACH render-test workflow:
1. Open it from the All workflows list and click 'Edit' to open the editor canvas.
2. Watch the browser console messages while the canvas draws. A RENDER FAILURE is
   a console error like 'Can not create edge X with nonexistant source Y' followed
   by a blank or partial canvas (0 nodes, Test/Save/Publish locked).
3. A PASS = the full workflow graph draws with ZERO console errors and the action
   nodes are visible on the canvas. Record render=PASS or render=FAIL.
4. Do NOT configure credentials or execute these. The render IS the check.

## CONFIGURE + PUBLISH these workflows (On demand — the API executes them after you finish):
${ONDEMAND_LIST:-  (none)}

These workflows will be EXECUTED by the harness over the API once you have
configured their credential and published them — you do NOT execute them here.
Your job is only the part the API cannot do: select the existing credential and publish.
For EACH one:
1. Open the exact named verify copy, click 'Edit', and locate its single Cloud HTTP Request.
   Before changing anything, confirm it uses GET and the URL starts literally with
   https://www.virustotal.com/api/v3/ (no expression in the scheme or host).
   If the copy, action, method, or URL does not match, do not attach a credential
   or publish. Record configure=FAIL and move on.
2. In Authentication, open the dropdown ('Create new' / 'Use existing' / 'None').
   - Choose 'Use existing' and select the configuration named 'VirusTotal'.
   - If no 'VirusTotal' configuration exists, do NOT choose 'Create new' and do NOT
     enter any key. Record configure=FAIL with the note 'no VirusTotal credential in
     the console; create one named VirusTotal, then rerun' and move on.
3. 'Save draft', then 'Publish', then set workflow Status to On. Record configure=PASS once published.
4. Do NOT execute the workflow — the harness runs it over the API and checks the result. Do NOT set Status back to Off (the API needs it On to run).

## Output
Respond with valid JSON. Each result reports the check that applied to that workflow:
{\"results\":[{\"workflow\":\"NAME\",\"mode\":\"render|configure\",\"render\":\"PASS|FAIL|NA\",\"configure\":\"PASS|FAIL|NA\",\"verified\":true|false,\"notes\":\"...\"}]}
A render-test workflow is verified=true iff render==PASS. A configure workflow is verified=true iff configure==PASS (existing credential selected and published)."
      # The agent has a shell, so keep the key out of its environment as well.
      env -u CLAUDECODE -u VIRUSTOTAL_API_KEY claude --no-session-persistence -p "$BROWSER_PROMPT" \
        --dangerously-skip-permissions \
        --model "${VERIFY_MODEL:-opus}" \
        --verbose --output-format stream-json \
        > "$BROWSER_LOG" 2>&1 || true

      # Merge the agent's verdicts. It emits a JSON object with a "results"
      # array, embedded in the stream-json log with escaped newlines; reconstruct
      # the assistant text first, then find the results blob, falling back to a
      # raw grep. If nothing parseable comes back, treat every attempted workflow
      # as FAIL — "could not verify" is not a pass.
      BROWSER_JSON="$(jq -r 'select(.type=="assistant") | .message.content[]? | select(.type=="text") | .text' "$BROWSER_LOG" 2>/dev/null \
        | grep -oE '\{"results":\[.*\]\}' | tail -1)"
      if [ -z "$BROWSER_JSON" ]; then
        BROWSER_JSON="$(grep -oE '\{"results":\[.*\]\}' "$BROWSER_LOG" 2>/dev/null | tail -1)"
      fi

      # Score every deployed workflow (both lists) from the verdict.
      ALL_VERIFIED="$(printf '%s\n%s' "$DEPLOYED_RENDER" "$DEPLOYED_ONDEMAND")"
      while IFS= read -r wf; do
        [ -z "$wf" ] && continue
        verdict="FAIL"; vnote="browser verify produced no parseable result"
        if [ -n "$BROWSER_JSON" ]; then
          mode=render
          if grep -Fxq -- "$wf" <<<"$DEPLOYED_ONDEMAND"; then mode=configure; fi
          v="$(printf '%s' "$BROWSER_JSON" | jq -r --arg w "$wf" --arg m "$mode" \
               '[.results[]? | select(.workflow == $w)] |
                if length == 1 and .[0].mode == $m and .[0][$m] == "PASS" and .[0].verified == true
                then "PASS" else "FAIL" end' 2>/dev/null)"
          n="$(printf '%s' "$BROWSER_JSON" | jq -r --arg w "$wf" \
               '.results[]? | select(.workflow == $w) | .notes // ""' 2>/dev/null | head -1)"
          [ -n "$v" ] && verdict="$v"
          [ -n "$n" ] && vnote="$n"
        fi
        WORKFLOWS_JSON="$(printf '%s' "$WORKFLOWS_JSON" | jq \
          --arg w "$wf" --arg v "$verdict" --arg n "$vnote" \
          'map(if .deployed_name == $w
               then . + {browser_verify: $v}
                    + (if $n == "" then {} else {notes: ((.notes // "") + (if (.notes // "") == "" then "" else "; " end) + "browser: " + $n)} end)
               else . end)')"
        case "$verdict" in
          PASS) say "  browser:   ${GREEN}PASS${RESET} ($wf)" ;;
          *)    say "  browser:   ${RED}FAIL${RESET} ($wf — $vnote)" ;;
        esac
      done <<< "$ALL_VERIFIED"
      say "${BLUE}  Phase 2 complete — full log at $BROWSER_LOG${RESET}"
    fi
  fi
fi

# ── Post-Phase-2: execute the deferred credential-gated On-demand workflows ──
# Execute only workflows with a matching successful configuration verdict.
if [ "${#DEFERRED_EXEC[@]}" -gt 0 ]; then
  if [ "$BROWSER_VERIFY" != "1" ] || [ "$JSON_ONLY" = "1" ]; then
    say "${YELLOW}  ${#DEFERRED_EXEC[@]} credential-gated workflow(s) not executed (browser phase did not run to configure the credential).${RESET}"
    for entry in "${DEFERRED_EXEC[@]}"; do
      D_RUN="${entry%%|*}"
      WORKFLOWS_JSON="$(printf '%s' "$WORKFLOWS_JSON" | jq --argjson r "$D_RUN" \
        'map(if .run == $r then . + {execute: "SKIP", results: "SKIP"} else . end)')"
    done
  else
    say "${BLUE}  Executing ${#DEFERRED_EXEC[@]} credential-gated On-demand workflow(s) via API…${RESET}"
    for entry in "${DEFERRED_EXEC[@]}"; do
      D_RUN="${entry%%|*}"; D_NAME="${entry#*|}"; D_NAME="${D_NAME%|*}"
      D_ID="${entry##*|}"
      D_EXEC="FAIL"; D_RESULTS="FAIL"; D_NOTE=""
      # On-demand workflows can declare required trigger inputs (e.g. ip,
      # notify_email). Executing with an empty payload would be rejected at
      # input validation before any action runs, so --autofill fills every
      # required param the workflow declares (email-type fields get LOGIN_EMAIL;
      # ip/domain/hash/etc. get schema-valid indicator values).
      if ! created_by_run "$D_ID" || ! jq -e --argjson run "$D_RUN" \
           'any(.[]; .run == $run and .browser_verify == "PASS")' <<<"$WORKFLOWS_JSON" >/dev/null; then
        D_NOTE="execute: VirusTotal configuration was not confirmed"
        say "  execute:   ${RED}FAIL${RESET} ($D_NAME — $D_NOTE)"
      elif EXEC_OUT="$("$PYTHON" "$TRIGGER_PY" --id "$D_ID" --autofill ${LOGIN_EMAIL:+--email "$LOGIN_EMAIL"} --wait --timeout "$TIMEOUT" 2>&1)"; then
        EXEC_ID="$(printf '%s\n' "$EXEC_OUT" | grep -oE 'Execution ID: .+' | head -1 | sed 's/Execution ID: //' | tr -d '[:space:]')"
        D_EXEC="PASS"
        if [ -n "$EXEC_ID" ] && RESULT_OUT="$("$PYTHON" "$RESULTS_PY" --execution-id "$EXEC_ID" --json 2>&1)"; then
          STATUS_VAL="$(printf '%s' "$RESULT_OUT" | jq -r '.status // empty' 2>/dev/null | tr '[:upper:]' '[:lower:]')"
          if is_success_status "$STATUS_VAL"; then
            D_RESULTS="PASS"
            say "  execute:   ${GREEN}PASS${RESET} ($D_NAME — succeeded via API after credential config)"
          else
            D_NOTE="results: status=${STATUS_VAL:-unknown}"
            say "  execute:   ${RED}FAIL${RESET} ($D_NAME — status ${STATUS_VAL:-unknown})"
          fi
        else
          D_NOTE="results: could not fetch"
          say "  execute:   ${RED}FAIL${RESET} ($D_NAME — triggered but no results)"
        fi
      else
        D_NOTE="execute: $(first_exec_error "$EXEC_OUT")"
        say "  execute:   ${RED}FAIL${RESET} ($D_NAME — trigger did not complete)"
      fi
      WORKFLOWS_JSON="$(printf '%s' "$WORKFLOWS_JSON" | jq \
        --argjson run "$D_RUN" --arg e "$D_EXEC" --arg r "$D_RESULTS" --arg n "$D_NOTE" \
        'map(if .run == $run
             then . + {execute: $e, results: $r}
                  + (if $n == "" then {} else {notes: ((.notes // "") + (if (.notes // "") == "" then "" else "; " end) + $n)} end)
             else . end)')"
    done
  fi
fi

# ── Final cleanup: delete the copies whose delete waited for Phase 2 ──
for entry in "${PENDING_CLEANUP[@]+"${PENDING_CLEANUP[@]}"}"; do
  P_RUN="${entry%%|*}"; P_NAME="${entry#*|}"; P_NAME="${P_NAME%|*}"; P_ID="${entry##*|}"
  P_ERR=""
  if DEL_OUT="$(delete_workflow "$P_ID" 2>&1)"; then
    P_STATUS="PASS"
    say "  cleanup:   ${GREEN}PASS${RESET} (deleted the '$P_NAME' copy via API)"
  else
    P_STATUS="FAIL"
    P_ERR="$(printf '%s\n' "$DEL_OUT" | grep -m1 -iE 'ERROR|FAIL' | sed 's/^[[:space:]]*//')"
    say "  cleanup:   ${RED}FAIL${RESET} ($P_NAME — ${P_ERR:-API delete failed})"
  fi
  WORKFLOWS_JSON="$(printf '%s' "$WORKFLOWS_JSON" | jq \
    --argjson r "$P_RUN" --arg c "$P_STATUS" --arg n "$P_ERR" \
    'map(if .run == $r
         then . + {cleanup: $c}
              + (if $n == "" then {} else {notes: ((.notes // "") + (if (.notes // "") == "" then "" else "; " end) + "cleanup: " + $n)} end)
         else . end)')"
done

# ── Summary string ───────────────────────────────────────────────────────
# A workflow "passed" if none of its run steps are FAIL (SKIP/N/A are allowed,
# e.g. validate-only runs). PASS in every executed step counts as a pass.
TOTAL=${#YAML_FILES[@]}
PASSED="$(printf '%s' "$WORKFLOWS_JSON" | jq '[.[] | select(
    (.validate != "FAIL") and (.deploy != "FAIL") and
    (.execute != "FAIL") and (.execute != "PENDING") and
    (.results != "FAIL") and (.cleanup != "FAIL") and
    (.browser_verify != "FAIL")
  )] | length')"
SUMMARY="$PASSED/$TOTAL workflows passed all checks"
LOOKUP_FAILED="$(printf '%s' "$LOOKUPS_JSON" | jq '[.[] | select(.status != "PASS")] | length')"
LOOKUP_TOTAL="$(printf '%s' "$LOOKUPS_JSON" | jq 'length')"
if [ "$LOOKUP_TOTAL" -gt 0 ]; then
  SUMMARY="$SUMMARY; $((LOOKUP_TOTAL - LOOKUP_FAILED))/$LOOKUP_TOTAL lookups passed"
fi
# Non-zero exit if any workflow or requested lookup check failed, so CI can gate on it.
run_failed() { [ "$PASSED" -lt "$TOTAL" ] || [ "$LOOKUP_FAILED" -gt 0 ]; }

# ── Write JSON report ─────────────────────────────────────────────────────
REPORT="$(jq -n --argjson workflows "$WORKFLOWS_JSON" --argjson lookups "$LOOKUPS_JSON" \
  --arg summary "$SUMMARY" \
  '{workflows: $workflows, summary: $summary}
   + (if ($lookups | length) > 0 then {lookups: $lookups} else {} end)')"
mkdir -p "$BASE_DIR"
printf '%s\n' "$REPORT" > "$REPORT_FILE"

# ── JSON-only mode: emit report to stdout and stop ──
if [ "$JSON_ONLY" = "1" ]; then
  printf '%s\n' "$REPORT"
  run_failed && exit 1
  exit 0
fi

# ── Colorized scorecard table ───────────────────────────────────────────────
# Pad plain text to a fixed width, then wrap color so borders stay aligned.
colorize() {
  local status="$1" width="$2" cell color
  cell="$(printf "%-${width}s" "$status")"
  case "$status" in
    PASS) color="$GREEN" ;;
    FAIL) color="$RED" ;;
    SKIP) color="$YELLOW" ;;
    *)    color="$RESET" ;;
  esac
  printf "%s%s%s" "$color" "$cell" "$RESET"
}

WF_W=29
ST_W=8
hr() {  # horizontal rule: $1=left $2=mid $3=right
  printf "%s" "$1"
  printf '─%.0s' $(seq 1 $((WF_W + 2)))
  for _ in 1 2 3 4 5; do printf "%s" "$2"; printf '─%.0s' $(seq 1 $((ST_W + 2))); done
  printf "%s\n" "$3"
}

printf "${BLUE}  VERIFY-WORKFLOWS SCORECARD${RESET}\n"
hr "┌" "┬" "┐"
printf "│ ${BOLD}%-${WF_W}s${RESET} │ ${BOLD}%-${ST_W}s${RESET} │ ${BOLD}%-${ST_W}s${RESET} │ ${BOLD}%-${ST_W}s${RESET} │ ${BOLD}%-${ST_W}s${RESET} │ ${BOLD}%-${ST_W}s${RESET} │\n" \
  "Workflow" "Validate" "Deploy" "Execute" "Results" "Cleanup"
hr "├" "┼" "┤"

printf '%s' "$WORKFLOWS_JSON" | jq -r \
  '.[] | [.workflow_name, .validate, .deploy, .execute, .results, .cleanup] | @tsv' | \
while IFS=$'\t' read -r name v d e r c; do
  # Truncate long workflow names to keep the table aligned.
  disp="$name"
  [ ${#disp} -gt $WF_W ] && disp="${disp:0:$((WF_W - 1))}…"
  printf "│ %-${WF_W}s │ %s │ %s │ %s │ %s │ %s │\n" \
    "$disp" \
    "$(colorize "$v" "$ST_W")" \
    "$(colorize "$d" "$ST_W")" \
    "$(colorize "$e" "$ST_W")" \
    "$(colorize "$r" "$ST_W")" \
    "$(colorize "$c" "$ST_W")"
done
hr "└" "┴" "┘"

printf "\n  ${BOLD}%s${RESET}\n" "$SUMMARY"
printf "  JSON report: %s\n\n" "$REPORT_FILE"

if run_failed; then
  exit 1
fi
exit 0
