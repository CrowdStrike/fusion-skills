#!/usr/bin/env bash
# Run response actions live and save what a real success and a real failure return.
#
# Imports, releases, and runs one On demand workflow per case, waits for the run
# to report a final status, saves its full execution record
# (get_execution_results.py --json), then deletes the workflow. A run that never
# reports a final status keeps its workflow and prints its execution ID.
# Contain device is always followed by Lift Containment, even when the
# contain step fails. Results land in $OUT_DIR (default: ./live-run-results).
#
# Cases (pick some with CASES; the default runs all of them):
#   contain-success / contain-failure        Contain device, then Lift Containment
#   contain-branch-success / -failure        branch on Workflow.Execution.Errors
#   contain-after-failure                    same branch after an earlier failed action
#   contain-node-check-success / -failure    branch on errors whose SourceNodeID is the action
#   okta-revoke-success / okta-revoke-failure  Okta - Revoke Sessions
# The *-failure cases only use IDs that belong to nothing, so they contain no
# host and revoke no sessions. Every other contain case contains TEST_DEVICE_ID
# for a few seconds.
#
# Variables:
#   TEST_DEVICE_ID   Sensor ID (AID) of a host you can contain briefly (needed by
#                    every contain case that isn't a *-failure case)
#   OKTA_CONFIG_ID   config_id of the Okta SOAR Actions Store app in this CID (enables the Okta cases)
#   TEST_OKTA_USER   Okta user ID (00u...) whose sessions you can revoke (okta-revoke-success)
#   CASES            Space-separated case names to run (default: all)
#   OUT_DIR          Where to write results (default: ./live-run-results)
#   WAIT_SECONDS     How long to wait for a run's final status (default: 600)
#   FALCON_PROFILE   Credentials profile to use (same as every fusion-skills script)
#
# Examples:
#   CASES="contain-failure contain-node-check-failure" scripts/live-response-outcomes.sh
#   TEST_DEVICE_ID=<aid> OKTA_CONFIG_ID=<config> TEST_OKTA_USER=00u... \
#     scripts/live-response-outcomes.sh

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/scripts/python.sh"
OUT_DIR="${OUT_DIR:-$PWD/live-run-results}"
STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# A well-formed sensor ID / Okta user ID that belongs to nothing, for the failure cases.
MISSING_DEVICE_ID="0000000000000000000000000000dead"
MISSING_OKTA_USER="00u0000000000000dead"

CASES="${CASES:-all}"

# wanted <slug> : true when CASES is "all" or lists the slug.
wanted() {
    [ "$CASES" = all ] && return 0
    case " $CASES " in *" $1 "*) return 0 ;; esac
    return 1
}

if wanted contain-success || wanted contain-branch-success || wanted contain-after-failure || wanted contain-node-check-success; then
    : "${TEST_DEVICE_ID:?Set TEST_DEVICE_ID to the sensor ID (AID) of a host you can contain briefly}"
fi
mkdir -p "$OUT_DIR"

# write_workflow <file> <name> <actions-yaml> [conditions-yaml] : On demand workflow with no inputs.
write_workflow() {
    cat > "$1" <<EOF
# Live run: $2
name: $2
description: Captures the real output of a response action for fusion-skills.
trigger:
    next:
        - ${FIRST_NODE:-Act}
    name: On demand
    type: On demand
actions:
$3
${4:-}
EOF
}

# The execution-results API can report "In progress" for minutes after a run has
# finished (a 10 s run took over 3 min to show Completed), so poll it directly
# for up to WAIT_SECONDS and keep the workflow until a final status comes back.
WAIT_SECONDS="${WAIT_SECONDS:-600}"
FINAL_STATUSES="completed succeeded failed canceled nonrecoverable"

# run_case <slug> <workflow-file> : import, release, run, wait for a final record, then delete.
run_case() {
    local slug="$1" file="$2" id out exec_id status waited=0
    out="$OUT_DIR/$STAMP-$slug.json"
    echo
    echo "== $slug"
    "$PY" "$ROOT/skills/authoring/scripts/validate.py" "$file" || { echo "  validation failed, skipping"; return 1; }
    id="$("$PY" "$ROOT/skills/deployment/scripts/import_workflows.py" --replace "$file" | awk '/Imported — ID:/{print $NF}' | tail -1)"
    if [ -z "$id" ]; then echo "  import failed, skipping"; return 1; fi
    echo "  definition $id"
    if ! "$PY" "$ROOT/skills/deployment/scripts/release_workflow.py" --id "$id"; then
        echo "  release failed; nothing ran"
        delete_definition "$id"
        return 1
    fi
    exec_id="$("$PY" "$ROOT/skills/execution/scripts/trigger_workflow.py" --id "$id" --params '{}' 2>&1 \
        | awk '/Execution ID:/{print $NF}' | tail -1)"
    if [ -z "$exec_id" ]; then
        echo "  execute failed; nothing ran"
        delete_definition "$id"
        return 1
    fi
    echo "  execution $exec_id (waiting up to ${WAIT_SECONDS}s for a final status)"
    while :; do
        "$PY" "$ROOT/skills/execution/scripts/get_execution_results.py" --execution-id "$exec_id" --json > "$out" 2>/dev/null
        status="$(python3 -c 'import json,sys; print(str(json.load(open(sys.argv[1])).get("status","")).lower())' "$out" 2>/dev/null)"
        case " $FINAL_STATUSES " in *" $status "*) break ;; esac
        if [ "$waited" -ge "$WAIT_SECONDS" ]; then
            echo "  still '${status:-unknown}' after ${WAIT_SECONDS}s; KEPT workflow $id"
            echo "  re-read later: scripts/python.sh skills/execution/scripts/get_execution_results.py --execution-id $exec_id --json"
            return 1
        fi
        sleep 15
        waited=$((waited + 15))
    done
    echo "  $status after ~${waited}s -> $out"
    delete_definition "$id"
}

delete_definition() {
    "$PY" "$ROOT/skills/deployment/scripts/delete_workflow.py" --id "$1" --yes >/dev/null \
        && echo "  deleted $1" || echo "  DELETE FAILED for $1: remove it in the console"
}

# --- Contain device ---------------------------------------------------------
# Lift Containment runs after Contain device either way (continue_on_error), so a
# real host never stays contained.
contain_actions() {
    cat <<EOF
    Act:
        id: bec9fbeb4999d207937854fd56088107
        name: Contain device
        continue_on_error: true
        next:
            - Lift
        properties:
            device_id: $1
            note: fusion-skills live run, lifted right after
        version_constraint: ~0
    Lift:
        id: 7de24e850dcfbb0de34471b5ef9b79a0
        name: Lift Containment
        properties:
            device_id: $1
            note: fusion-skills live run cleanup
        version_constraint: ~1
EOF
}

if wanted contain-success; then
    write_workflow "$WORK/contain-ok.yaml" "Live run - contain success" "$(contain_actions "$TEST_DEVICE_ID")"
    run_case contain-success "$WORK/contain-ok.yaml"
fi
if wanted contain-failure; then
    write_workflow "$WORK/contain-fail.yaml" "Live run - contain failure" "$(contain_actions "$MISSING_DEVICE_ID")"
    run_case contain-failure "$WORK/contain-fail.yaml"
fi

# --- Can a later condition see that Contain device failed? -------------------
# Contain device (continue_on_error) feeds a condition on Workflow.Execution.Errors,
# the check the AbuseIPDB example uses. The saved activities show which branch
# ran: "SawErrors" (the condition matched) or "NoErrors" (its else branch). Each
# branch writes one line to the log repo, then lifts containment.
branch_actions() {
    cat <<EOF
    Act:
        id: bec9fbeb4999d207937854fd56088107
        name: Contain device
        continue_on_error: true
        next:
            - errors_present
        properties:
            device_id: $1
            note: fusion-skills live run, lifted right after
        version_constraint: ~0
    SawErrors:
        id: 04c59ceb6dff9e6cd89e5f5cf13121ab
        name: Write to log repo - SawErrors
        next:
            - LiftAfterErrors
        properties:
            _fields:
                - \${Workflow.Definition.Name}
            custom_json:
                WorkflowErrors: \${data['Workflow.Execution.Errors']}
        version_constraint: ~1
    NoErrors:
        id: 04c59ceb6dff9e6cd89e5f5cf13121ab
        name: Write to log repo - NoErrors
        next:
            - LiftAfterNoErrors
        properties:
            _fields:
                - \${Workflow.Definition.Name}
        version_constraint: ~1
    LiftAfterErrors:
        id: 7de24e850dcfbb0de34471b5ef9b79a0
        name: Lift Containment - after errors
        properties:
            device_id: $1
            note: fusion-skills live run cleanup
        version_constraint: ~1
    LiftAfterNoErrors:
        id: 7de24e850dcfbb0de34471b5ef9b79a0
        name: Lift Containment - after no errors
        properties:
            device_id: $1
            note: fusion-skills live run cleanup
        version_constraint: ~1
EOF
}

branch_conditions() {
    cat <<'EOF'
conditions:
    errors_present:
        next:
            - SawErrors
        cel_expression: data['Workflow.Execution.Errors'] != null && data['Workflow.Execution.Errors'].size() > 0
        display:
            - Workflow.Execution.Errors is not empty
        else:
            - NoErrors
EOF
}

if wanted contain-branch-success; then
    write_workflow "$WORK/branch-ok.yaml" "Live run - contain branch success" "$(branch_actions "$TEST_DEVICE_ID")" "$(branch_conditions)"
    run_case contain-branch-success "$WORK/branch-ok.yaml"
fi
if wanted contain-branch-failure; then
    write_workflow "$WORK/branch-fail.yaml" "Live run - contain branch failure" "$(branch_actions "$MISSING_DEVICE_ID")" "$(branch_conditions)"
    run_case contain-branch-failure "$WORK/branch-fail.yaml"
fi

# --- Does an earlier failure leak into a later action's check? ---------------
# Contain a nonexistent AID first (fails, continue_on_error), then contain the
# real host (succeeds), then branch on Workflow.Execution.Errors. If SawErrors
# runs, the errors list is run-wide, so it can't tell you whether the *second*
# action worked. Both branches lift the real host.
after_failure_actions() {
    cat <<EOF
    Earlier:
        id: bec9fbeb4999d207937854fd56088107
        name: Contain device - earlier failure
        continue_on_error: true
        next:
            - Act
        properties:
            device_id: $MISSING_DEVICE_ID
            note: fusion-skills live run, expected to fail
        version_constraint: ~0
$(branch_actions "$1")
EOF
}

if wanted contain-after-failure; then
    FIRST_NODE=Earlier write_workflow "$WORK/after-failure.yaml" "Live run - contain after earlier failure" "$(after_failure_actions "$TEST_DEVICE_ID")" "$(branch_conditions)"
    run_case contain-after-failure "$WORK/after-failure.yaml"
fi

# --- Per-action check: only errors whose SourceNodeID is the action ----------
# Each Workflow.Execution.Errors entry names the node that failed
# ({"SourceNodeID": "Act", "ErrorCode": 400, ...}), so filter on it. Same shape
# as contain-after-failure: with a real Act after a failed Earlier, NoErrors
# should run; with a nonexistent Act, SawErrors should.
node_conditions() {
    cat <<'EOF'
conditions:
    errors_present:
        next:
            - SawErrors
        cel_expression: data['Workflow.Execution.Errors'] != null && data['Workflow.Execution.Errors'].exists(e, e.SourceNodeID == 'Act')
        display:
            - Act reported an error
        else:
            - NoErrors
EOF
}

if wanted contain-node-check-success; then
    FIRST_NODE=Earlier write_workflow "$WORK/node-ok.yaml" "Live run - per-node check success" "$(after_failure_actions "$TEST_DEVICE_ID")" "$(node_conditions)"
    run_case contain-node-check-success "$WORK/node-ok.yaml"
fi
if wanted contain-node-check-failure; then
    FIRST_NODE=Earlier write_workflow "$WORK/node-fail.yaml" "Live run - per-node check failure" "$(after_failure_actions "$MISSING_DEVICE_ID")" "$(node_conditions)"
    run_case contain-node-check-failure "$WORK/node-fail.yaml"
fi

# --- Okta Revoke Sessions ---------------------------------------------------
okta_actions() {
    cat <<EOF
    Act:
        id: 5092e629ba5f421abc057b72ea123c59
        name: Okta - Revoke Sessions
        continue_on_error: true
        properties:
            config_id: $OKTA_CONFIG_ID
            params:
                path:
                    Okta User ID: $1
                query:
                    oauthTokens: false
        version_constraint: ~0
EOF
}

if ! wanted okta-revoke-success && ! wanted okta-revoke-failure; then
    :
elif [ -n "${OKTA_CONFIG_ID:-}" ]; then
    if wanted okta-revoke-success; then
        if [ -n "${TEST_OKTA_USER:-}" ]; then
            write_workflow "$WORK/okta-ok.yaml" "Live run - okta revoke success" "$(okta_actions "$TEST_OKTA_USER")"
            run_case okta-revoke-success "$WORK/okta-ok.yaml"
        else
            echo; echo "== okta-revoke-success skipped (set TEST_OKTA_USER)"
        fi
    fi
    if wanted okta-revoke-failure; then
        write_workflow "$WORK/okta-fail.yaml" "Live run - okta revoke failure" "$(okta_actions "$MISSING_OKTA_USER")"
        run_case okta-revoke-failure "$WORK/okta-fail.yaml"
    fi
else
    echo; echo "== Okta cases skipped (set OKTA_CONFIG_ID, and TEST_OKTA_USER for the success case)"
fi

echo
echo "Results in $OUT_DIR:"
ls -1 "$OUT_DIR"/"$STAMP"-*.json 2>/dev/null
echo "Compare each pair's activities (status, result fields) to see what differs between success and failure."
