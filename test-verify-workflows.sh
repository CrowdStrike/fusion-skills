#!/usr/bin/env bash
#
# test-verify-workflows.sh — hermetic guards for verify-workflows.sh's safety rules.
#
# The verifier must never act on a definition it did not create, and its skip
# flags must keep every remote operation they promise to skip. Every Python helper
# that calls the API runs through a stub (PYTHON=stub) that logs its arguments and
# plays back canned answers; verify_copy.py, which only rewrites a local file, runs
# for real. A stub `claude` stands in for the browser agent. No network.
set -uo pipefail

# Maintainer tooling needs a current bash. macOS ships bash 3.2 (frozen in 2006,
# and in range of Shellshock / CVE-2014-6271); install one with `brew install bash`.
if (( BASH_VERSINFO[0] < 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 3) )); then
  echo "test-verify-workflows.sh needs bash 4.3+ (brew install bash)" >&2
  exit 1
fi

REPO="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/verify-workflows.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0
check() { # check <desc> <command...>  — passes when the command succeeds
  local desc="$1"; shift
  if "$@"; then echo "  ✅ $desc"; PASS=$((PASS + 1));
  else echo "  ❌ $desc"; FAIL=$((FAIL + 1)); fi
}
not() { ! "$@"; }
report_has() { jq -e "$1" "$WORK/wf/verify-workflows.json" >/dev/null; }

for s in skills/authoring/scripts/validate.py skills/deployment/scripts/query_workflows.py \
         skills/deployment/scripts/import_workflows.py skills/execution/scripts/trigger_workflow.py \
         skills/execution/scripts/get_execution_results.py skills/deployment/scripts/release_workflow.py \
         skills/deployment/scripts/delete_workflow.py skills/lookup-files/scripts/verify_lookup.py; do
  mkdir -p "$WORK/$(dirname "$s")"; : > "$WORK/$s"
done
cp "$REPO/verify-workflows.sh" "$WORK/"
mkdir -p "$WORK/scripts" "$WORK/common"
cp "$REPO/scripts/verify_copy.py" "$WORK/scripts/"
cp -R "$REPO/common/scripts" "$WORK/common/"
# Run verify-workflows.sh with the same bash as this test.
BASH_UNDER_TEST="${BASH:-bash}"
# verify_copy.py needs PyYAML. Use the interpreter that has it (CI's venv, or
# REAL_PYTHON=...), and stop with a clear message rather than report false failures.
REAL_PYTHON="${REAL_PYTHON:-$(command -v python3)}"
if ! "$REAL_PYTHON" -c 'import yaml' 2>/dev/null; then
  echo "test-verify-workflows.sh needs a Python with PyYAML: activate .venv or set REAL_PYTHON." >&2
  exit 1
fi
export REAL_PYTHON

# Stub interpreter: $1 is the helper script, the rest are its arguments.
# Every call is logged as "<script> <args>". Answers are canned:
#   import  -> prints the imported definition's name and a fixed new ID
#   query   -> reports an existing same-name definition (EXISTING_ID)
#   trigger -> a completed execution; results -> status Completed
#   verify_lookup -> success unless STUB_LOOKUP_FAIL=1
cat > "$WORK/stub-python" <<'STUB'
#!/usr/bin/env bash
script="$(basename "$1")"
# verify_copy.py only rewrites a local file, so it runs for real.
[ "$script" = verify_copy.py ] && exec "$REAL_PYTHON" "$@"
shift
echo "$script $*" >> "$CALL_LOG"
case "$script" in
  import_workflows.py)
    yaml="${!#}"
    # Record the name the importer would read: parsed, not the raw line.
    "$REAL_PYTHON" -c 'import sys, yaml; print("name: " + yaml.safe_load(open(sys.argv[1]))["name"])' \
      "$yaml" >> "$CALL_LOG.imported"
    echo "  OK: imported (ID: 0123456789abcdef0123456789abcdef)" >&2
    case "${STUB_IMPORT:-ok}" in
      missing) echo '[]' ;;
      multiple) echo '[{"status":"IMPORTED","definition_id":"0123456789abcdef0123456789abcdef"},{"status":"IMPORTED","definition_id":"ffffffffffffffffffffffffffffffff"}]' ;;
      *) echo '[{"status":"IMPORTED","definition_id":"0123456789abcdef0123456789abcdef"}]' ;;
    esac ;;
  query_workflows.py)
    echo '{"duplicates":[{"name":"Same","existing_id":"ffffffffffffffffffffffffffffffff"}]}' ;;
  trigger_workflow.py)
    echo "Execution ID: exec-1"
    if [ "${STUB_TRIGGER:-ok}" = fail ]; then
      printf '\n  Execution Failed\n  Failed action: Create Python script (Failed, error 500): boom\n'
      exit 1
    fi ;;
  get_execution_results.py) echo '{"status":"Completed"}' ;;
  verify_lookup.py)
    if [ "${STUB_LOOKUP_FAIL:-0}" = 1 ]; then echo '{"success":false,"message":"no rows"}'; exit 1; fi
    echo '{"success":true,"message":"ok"}' ;;
esac
exit 0
STUB
chmod +x "$WORK/stub-python"
mkdir -p "$WORK/bin"
# The stub agent records its arguments, its prompt, and its environment, so the
# test can check the VirusTotal key reaches none of them.
cat > "$WORK/bin/claude" <<'STUB'
#!/usr/bin/env bash
echo "claude $*" >> "$CALL_LOG"
printf '%s' "$*" > "$CALL_LOG.prompt"
env > "$CALL_LOG.env"
if [ "${STUB_BROWSER:-missing}" != missing ]; then
  name="$(sed -n 's/^name: //p' "$CALL_LOG.imported" | head -1)"
  mode="${STUB_BROWSER}"
  jq -cn --arg name "$name" --arg mode "$mode" \
    '{results:[{workflow:$name,mode:$mode,configure:"PASS",verified:true}]}' |
    jq -cRs '{type:"assistant",message:{content:[{type:"text",text:.}]}}'
fi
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
  : > "$CALL_LOG"; : > "$CALL_LOG.imported"; : > "$CALL_LOG.prompt"; : > "$CALL_LOG.env"
  PATH="$WORK/bin:$PATH" PYTHON="$WORK/stub-python" FALCON_LOGIN_EMAIL=x@example.com \
    VIRUSTOTAL_API_KEY=vt-secret-key-123 "$BASH_UNDER_TEST" "$WORK/verify-workflows.sh" --dir "$WORK/wf" "$@" > "$WORK/out.log" 2>&1
  RC=$?
}
only_validate_ran() { ! grep -qv '^validate.py' "$CALL_LOG"; }

echo "== a same-name definition in the CID is never reused =="
run --skip-browser
check "executes the definition this run imported" grep -q "^trigger_workflow.py --id 0123456789abcdef0123456789abcdef" "$CALL_LOG"
check "never touches the pre-existing definition's ID" not grep -q "ffffffffffffffffffffffffffffffff" "$CALL_LOG"
check "imports under a unique verify name" grep -qE "^name: Same \[verify-[0-9a-f]+\]$" "$CALL_LOG.imported"
check "deletes its own copy by default" grep -q "^delete_workflow.py --id 0123456789abcdef0123456789abcdef" "$CALL_LOG"
check "report keeps the YAML's own name" grep -q '"workflow_name": "Same"' "$WORK/wf/verify-workflows.json"

echo "== ambiguous or missing import results cannot authorize API actions =="
for mode in missing multiple; do
  STUB_IMPORT="$mode" run --skip-browser
  check "$mode results fail deploy" report_has '.workflows[0].deploy == "FAIL"'
  check "$mode results never release, trigger, or delete" \
    not grep -qE '^(release|trigger|delete)_workflow.py' "$CALL_LOG"
done

echo "== --keep leaves the imported copy in place =="
run --skip-browser --keep
check "no delete call" not grep -q "^delete_workflow.py" "$CALL_LOG"

echo "== --skip-deploy makes no remote calls, even with a lookup dir =="
run --skip-deploy --lookup-dir "$WORK/lookups"
check "only validate.py ran" only_validate_ran
FUSION_LOOKUP_DIR="$WORK/lookups" run --skip-deploy
check "FUSION_LOOKUP_DIR is ignored too" only_validate_ran

echo "== --skip-execute skips the browser phase (no credential save or publish) =="
run --skip-execute
check "browser agent not started" not grep -q "^claude" "$CALL_LOG"
check "no release or trigger" not grep -qE "^(release|trigger)_workflow.py" "$CALL_LOG"

echo "== a failed lookup check fails the run =="
STUB_LOOKUP_FAIL=1 run --skip-browser --lookup-dir "$WORK/lookups"
check "text mode exits non-zero" test "$RC" -ne 0
STUB_LOOKUP_FAIL=1 run --skip-browser --json --lookup-dir "$WORK/lookups"
check "--json mode exits non-zero" test "$RC" -ne 0
run --skip-browser --lookup-dir "$WORK/lookups"
check "a passing lookup check still exits 0" test "$RC" -eq 0

echo "== the report only uses keys verify-result-schema.json allows =="
SCHEMA="$REPO/verify-result-schema.json"
undeclared() { # undeclared <report-jq-path> <schema-jq-path>
  jq -n --slurpfile r "$WORK/wf/verify-workflows.json" --slurpfile s "$SCHEMA" \
    "[(\$r[0]$1 | keys[])] - [(\$s[0]$2.properties | keys[])] | .[]"
}
check "top-level keys declared" test -z "$(undeclared '' '')"
check "workflow keys declared" test -z "$(undeclared '.workflows[]' '.properties.workflows.items')"
check "lookup keys declared" test -z "$(undeclared '.lookups[]' '.properties.lookups.items')"

echo "== Phase 2 opens this run's copy, and cleanup waits for it =="
cat > "$WORK/wf/same.yaml" <<'YAML'
name: 'Same'
trigger:
  type: Signal
YAML
run
check "browser prompt names the verify copy" grep -q "Same \[verify-" "$CALL_LOG"
claude_line="$(grep -n '^claude' "$CALL_LOG" | head -1 | cut -d: -f1)"
delete_line="$(grep -n '^delete_workflow.py' "$CALL_LOG" | head -1 | cut -d: -f1)"
deleted_after_browser() { [ -n "$claude_line" ] && [ -n "$delete_line" ] && [ "$delete_line" -gt "$claude_line" ]; }
check "copy is deleted after the browser phase, not before" deleted_after_browser
check "report records the deferred cleanup" report_has '.workflows[0].cleanup == "PASS"'

echo "== the VirusTotal key never reaches the browser agent =="
cat > "$WORK/wf/same.yaml" <<'YAML'
name: 'Same'
trigger:
  type: On demand
actions:
  call:
    class: Inline.HTTPRequest
    properties:
      http_transaction:
        request_http_method: GET
        request_url: https://www.virustotal.com/api/v3/ip_addresses/192.0.2.5
YAML
run
check "credential selection requires explicit opt-in" test ! -s "$CALL_LOG.prompt"
run --use-virustotal
check "browser agent ran for the On-demand workflow" test -s "$CALL_LOG.prompt"
check "key is absent from the prompt, arguments, and logs" \
  not grep -q "vt-secret-key-123" "$CALL_LOG.prompt" "$CALL_LOG" "$WORK/wf/verify-browser.log" "$WORK/out.log"
check "key is absent from the agent's environment" not grep -q "vt-secret-key-123" "$CALL_LOG.env"
check "agent is told to select the existing credential" grep -q "Use existing" "$CALL_LOG.prompt"
check "agent is never told to create a credential" not grep -qiE "create the credential|Create new':" "$CALL_LOG.prompt"
check "without a verdict the verifier never runs the workflow" not grep -q "^trigger_workflow.py" "$CALL_LOG"
STUB_BROWSER=render run --use-virustotal
check "a render verdict cannot authorize execution" not grep -q "^trigger_workflow.py" "$CALL_LOG"
STUB_BROWSER=configure run --use-virustotal
check "a successful matching configuration permits execution" grep -q "^trigger_workflow.py" "$CALL_LOG"
check "the configured probe passes" report_has '.workflows[0].results == "PASS"'

echo "== non-VirusTotal requests are never passed to the credential agent =="
for destination in 'https://api.example.org/api/v3/example' 'https://${data.host}/api/v3/example'; do
  "$REAL_PYTHON" -c '
import sys
from pathlib import Path
import yaml
path = Path(sys.argv[1])
workflow = yaml.safe_load(path.read_text())
workflow["actions"]["call"]["properties"]["http_transaction"]["request_url"] = sys.argv[2]
path.write_text(yaml.safe_dump(workflow))
' "$WORK/wf/same.yaml" "$destination"
  run --use-virustotal
  check "$destination is outside the credential flow" test ! -s "$CALL_LOG.prompt"
  check "unsupported workflow is not run" not grep -q '^trigger_workflow.py' "$CALL_LOG"
done

echo "== unusual names reach the importer exactly as written =="
# Each case: the YAML name line, then the name a YAML parser reads from it.
name_case() { # name_case <desc> <yaml name line> <expected parsed name>
  printf '%s\ntrigger:\n  type: On demand\n' "$2" > "$WORK/wf/same.yaml"
  run --skip-browser
  imported="$(sed -n 's/^name: //p' "$CALL_LOG.imported")"
  reported="$(jq -r '.workflows[0].workflow_name' "$WORK/wf/verify-workflows.json")"
  deployed="$(jq -r '.workflows[0].deployed_name' "$WORK/wf/verify-workflows.json")"
  case "$imported" in "$3 [verify-"*"]") ok=0 ;; *) ok=1 ;; esac
  check "$1: importer sees '$3 [verify-…]' (got '$imported')" test "$ok" -eq 0
  check "$1: report names it '$3'" test "$reported" = "$3"
  check "$1: deployed_name matches the import" test "$deployed" = "$imported"
}
name_case "single quote" "name: 'Bob''s Block'" "Bob's Block"
name_case "backslashes" 'name: C:\temp\new' 'C:\temp\new'
name_case "trailing comment" 'name: "X"  # a note' "X"
name_case "escaped double quotes" 'name: "Q \"x\""' 'Q "x"'
printf 'name: >-\n  Folded\n  Name\ntrigger:\n  type: On demand\n' > "$WORK/wf/same.yaml"
run --skip-browser
check "block scalar: imported as one line" grep -qE "^name: Folded Name \[verify-[0-9a-f]+\]$" "$CALL_LOG.imported"

echo "== bash older than 4.3 is refused with a hint =="
if [ -x /bin/bash ] && (( $(/bin/bash -c 'echo $(( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] ))') < 403 )); then
  old_out="$(/bin/bash "$WORK/verify-workflows.sh" --dir "$WORK/wf" 2>&1)"; old_rc=$?
  check "verify-workflows.sh exits non-zero" test "$old_rc" -ne 0
  check "and says how to fix it" grep -q "needs bash 4.3+ (brew install bash)" <<<"$old_out"
else
  echo "  (skipped: no bash older than 4.3 at /bin/bash)"
fi

echo "== a failed run records the failed action's error =="
STUB_TRIGGER=fail run --skip-browser
check "execute notes name the failed action" report_has '.workflows[0].notes | test("execute: Failed action: Create Python script")'

echo "== a YAML with no name fails deploy instead of importing unrenamed =="
printf 'trigger:\n  type: On demand\n' > "$WORK/wf/same.yaml"
run --skip-browser
check "nothing imported" not grep -q "^import_workflows.py" "$CALL_LOG"
check "deploy recorded as FAIL" report_has '.workflows[0].deploy == "FAIL"'

echo ""
echo "== $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
