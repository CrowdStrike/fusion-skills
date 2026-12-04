#!/usr/bin/env bash
#
# test-verify-workflows.sh — hermetic guards for verify-workflows.sh's safety rules.
#
# The verifier must never act on a definition it did not create, and its skip
# flags must keep every remote operation they promise to skip. Every Python helper
# runs through a stub (PYTHON=stub) that logs its arguments and plays back canned
# answers, and a stub `claude` stands in for the browser agent. No network.
set -uo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/verify-workflows.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0
check() { # check <desc> <cond-rc>
  if [ "$2" -eq 0 ]; then echo "  ✅ $1"; PASS=$((PASS + 1));
  else echo "  ❌ $1"; FAIL=$((FAIL + 1)); fi
}

for s in skills/authoring/scripts/validate.py skills/deployment/scripts/query_workflows.py \
         skills/deployment/scripts/import_workflows.py skills/execution/scripts/trigger_workflow.py \
         skills/execution/scripts/get_execution_results.py skills/deployment/scripts/release_workflow.py \
         skills/deployment/scripts/delete_workflow.py skills/lookup-files/scripts/verify_lookup.py; do
  mkdir -p "$WORK/$(dirname "$s")"; : > "$WORK/$s"
done
cp "$REPO/verify-workflows.sh" "$WORK/"

# Stub interpreter: $1 is the helper script, the rest are its arguments.
# Every call is logged as "<script> <args>". Answers are canned:
#   import  -> prints the imported definition's name and a fixed new ID
#   query   -> reports an existing same-name definition (EXISTING_ID)
#   trigger -> a completed execution; results -> status Completed
#   verify_lookup -> success unless STUB_LOOKUP_FAIL=1
cat > "$WORK/stub-python" <<'STUB'
#!/usr/bin/env bash
script="$(basename "$1")"; shift
echo "$script $*" >> "$CALL_LOG"
case "$script" in
  import_workflows.py)
    yaml="${!#}"
    grep -m1 '^name:' "$yaml" >> "$CALL_LOG.imported"
    echo "  OK: imported (ID: 0123456789abcdef0123456789abcdef)" ;;
  query_workflows.py)
    echo '{"duplicates":[{"name":"Same","existing_id":"ffffffffffffffffffffffffffffffff"}]}' ;;
  trigger_workflow.py) echo "Execution ID: exec-1" ;;
  get_execution_results.py) echo '{"status":"Completed"}' ;;
  verify_lookup.py)
    if [ "${STUB_LOOKUP_FAIL:-0}" = 1 ]; then echo '{"success":false,"message":"no rows"}'; exit 1; fi
    echo '{"success":true,"message":"ok"}' ;;
esac
exit 0
STUB
chmod +x "$WORK/stub-python"
mkdir -p "$WORK/bin"
cat > "$WORK/bin/claude" <<'STUB'
#!/usr/bin/env bash
echo "claude $*" >> "$CALL_LOG"
STUB
chmod +x "$WORK/bin/claude"

mkdir -p "$WORK/wf" "$WORK/lookups"
cat > "$WORK/wf/same.yaml" <<'YAML'
name: 'Same'
trigger:
  type: On demand
YAML
printf 'ip\n1.2.3.4\n' > "$WORK/lookups/l.csv"

export CALL_LOG="$WORK/calls.log"
run() { # run <args...>  — fresh log each run; sets RC
  : > "$CALL_LOG"; : > "$CALL_LOG.imported"
  PATH="$WORK/bin:$PATH" PYTHON="$WORK/stub-python" FALCON_LOGIN_EMAIL=x@example.com \
    VIRUSTOTAL_API_KEY=unused "$WORK/verify-workflows.sh" --dir "$WORK/wf" "$@" > "$WORK/out.log" 2>&1
  RC=$?
}
only_validate_ran() { ! grep -qv '^validate.py' "$CALL_LOG"; }

echo "== a same-name definition in the CID is never reused =="
run --skip-browser
grep -q "^trigger_workflow.py --id 0123456789abcdef0123456789abcdef" "$CALL_LOG"; check "executes the definition this run imported" $?
! grep -q "ffffffffffffffffffffffffffffffff" "$CALL_LOG"; check "never touches the pre-existing definition's ID" $?
grep -qE "^name: 'Same \[verify-[0-9a-f]+\]'$" "$CALL_LOG.imported"; check "imports under a unique verify name" $?
grep -q "^delete_workflow.py --id 0123456789abcdef0123456789abcdef" "$CALL_LOG"; check "deletes its own copy by default" $?
grep -q '"workflow_name": "Same"' "$WORK/wf/verify-workflows.json"; check "report keeps the YAML's own name" $?

echo "== --keep leaves the imported copy in place =="
run --skip-browser --keep
! grep -q "^delete_workflow.py" "$CALL_LOG"; check "no delete call" $?

echo "== --skip-deploy makes no remote calls, even with a lookup dir =="
run --skip-deploy --lookup-dir "$WORK/lookups"
only_validate_ran; check "only validate.py ran" $?
FUSION_LOOKUP_DIR="$WORK/lookups" run --skip-deploy
only_validate_ran; check "FUSION_LOOKUP_DIR is ignored too" $?

echo "== --skip-execute skips the browser phase (no credential save or publish) =="
run --skip-execute
! grep -q "^claude" "$CALL_LOG"; check "browser agent not started" $?
! grep -qE "^(release|trigger)_workflow.py" "$CALL_LOG"; check "no release or trigger" $?

echo "== a failed lookup check fails the run =="
STUB_LOOKUP_FAIL=1 run --skip-browser --lookup-dir "$WORK/lookups"
[ "$RC" -ne 0 ]; check "text mode exits non-zero" $?
STUB_LOOKUP_FAIL=1 run --skip-browser --json --lookup-dir "$WORK/lookups"
[ "$RC" -ne 0 ]; check "--json mode exits non-zero" $?
run --skip-browser --lookup-dir "$WORK/lookups"
[ "$RC" -eq 0 ]; check "a passing lookup check still exits 0" $?

echo "== the report only uses keys verify-result-schema.json allows =="
SCHEMA="$REPO/verify-result-schema.json"
undeclared() { # undeclared <report-jq-path> <schema-jq-path>
  jq -n --slurpfile r "$WORK/wf/verify-workflows.json" --slurpfile s "$SCHEMA" \
    "[(\$r[0]$1 | keys[])] - [(\$s[0]$2.properties | keys[])] | .[]"
}
[ -z "$(undeclared '' '')" ]; check "top-level keys declared" $?
[ -z "$(undeclared '.workflows[]' '.properties.workflows.items')" ]; check "workflow keys declared" $?
[ -z "$(undeclared '.lookups[]' '.properties.lookups.items')" ]; check "lookup keys declared" $?

echo "== Phase 2 opens this run's copy, and cleanup waits for it =="
cat > "$WORK/wf/same.yaml" <<'YAML'
name: 'Same'
trigger:
  type: Signal
YAML
run
grep -q "Same \[verify-" "$CALL_LOG"; check "browser prompt names the verify copy" $?
claude_line="$(grep -n '^claude' "$CALL_LOG" | head -1 | cut -d: -f1)"
delete_line="$(grep -n '^delete_workflow.py' "$CALL_LOG" | head -1 | cut -d: -f1)"
[ -n "$claude_line" ] && [ -n "$delete_line" ] && [ "$delete_line" -gt "$claude_line" ]; check "copy is deleted after the browser phase, not before" $?
jq -e '.workflows[0].cleanup == "PASS"' "$WORK/wf/verify-workflows.json" >/dev/null; check "report records the deferred cleanup" $?

echo "== a name with a quote survives the rename =="
cat > "$WORK/wf/same.yaml" <<'YAML'
name: 'Bob''s Block'
trigger:
  type: On demand
YAML
run --skip-browser
grep -qE "^name: 'Bob''s Block \[verify-[0-9a-f]+\]'$" "$CALL_LOG.imported"; check "quote stays escaped in the copy" $?

echo ""
echo "== $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
