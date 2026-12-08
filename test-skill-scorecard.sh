#!/usr/bin/env bash
#
# test-skill-scorecard.sh — Unit tests for test-skill.sh scorecard helpers
#
# Tests the count_anti_patterns function that feeds the AUTHORING DISCIPLINE
# scorecard block and the anti_pattern_counts JSON. Fast, no API calls needed.
#
# The function is mirrored here (not sourced) because test-skill.sh runs its
# run-loop at import time — the same approach test-scorecard-parser.sh uses for
# verify-workflows.sh. Keep this copy in sync with test-skill.sh.
#
# Usage: ./test-skill-scorecard.sh
#
set -uo pipefail

PASS=0
FAIL=0
TOTAL=0

if [ -t 1 ]; then
  GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; BOLD=$'\033[1m'; RESET=$'\033[0m'
else
  GREEN=""; RED=""; BOLD=""; RESET=""
fi

# ── count_anti_patterns: mirrors the function in test-skill.sh ──
# One point each for: a PLACEHOLDER_* marker, a bare `$Node.output` reference
# (should be `${data['Node.output']}`), and a 32-char hex action id with no
# accompanying version_constraint. Echoes the integer count (0 = clean).
count_anti_patterns() {
  local wf_file="$1"
  local count=0
  [ -n "$wf_file" ] && [ -f "$wf_file" ] || { echo 0; return; }
  grep -qE 'PLACEHOLDER_[A-Z_]+' "$wf_file" 2>/dev/null && count=$((count + 1))
  grep -qE '\$[A-Za-z_]+\.output' "$wf_file" 2>/dev/null && count=$((count + 1))
  if grep -qE '^\s*id:\s*[0-9a-f]{32}' "$wf_file" 2>/dev/null \
     && ! grep -qE 'version_constraint:' "$wf_file" 2>/dev/null; then
    count=$((count + 1))
  fi
  echo "$count"
}

# ── Test helpers ──
assert_eq() {
  local test_name="$1" expected="$2" actual="$3"
  TOTAL=$((TOTAL + 1))
  if [ "$expected" = "$actual" ]; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    printf "${RED}  FAIL: %s${RESET}\n" "$test_name"
    printf "    expected: '%s'\n" "$expected"
    printf "    actual:   '%s'\n" "$actual"
  fi
}

TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

# Write a workflow fixture and echo its path.
mkwf() {
  local name="$1" body="$2"
  local path="$TMP_DIR/$name"
  printf '%s\n' "$body" > "$path"
  echo "$path"
}

# ══════════════════════════════════════════════════════════════
# Clean workflow: real hex id + version_constraint, proper data refs
# ══════════════════════════════════════════════════════════════
printf "${BOLD}Clean workflow (0 anti-patterns)${RESET}\n"

CLEAN=$(mkwf clean.yaml 'trigger:
  type: On demand
actions:
  Enrich:
    id: cdf5c3e0d69f156eaaf56c1f5d3f1b66
    name: Enrich
    version_constraint: ~1
    properties:
      note: ${data['"'"'Enrich.output'"'"']}')
assert_eq "clean workflow scores 0" "0" "$(count_anti_patterns "$CLEAN")"

# ══════════════════════════════════════════════════════════════
# Each anti-pattern individually
# ══════════════════════════════════════════════════════════════
printf "${BOLD}Individual anti-patterns${RESET}\n"

PLACEHOLDER=$(mkwf placeholder.yaml 'trigger:
  type: On demand
actions:
  Enrich:
    id: PLACEHOLDER_ACTION_ID
    name: Enrich
    version_constraint: ~1')
assert_eq "PLACEHOLDER marker scores 1" "1" "$(count_anti_patterns "$PLACEHOLDER")"

BARE_REF=$(mkwf bareref.yaml 'trigger:
  type: On demand
actions:
  Enrich:
    id: cdf5c3e0d69f156eaaf56c1f5d3f1b66
    name: Enrich
    version_constraint: ~1
    properties:
      note: $Enrich.output')
assert_eq "bare \$Node.output scores 1" "1" "$(count_anti_patterns "$BARE_REF")"

NO_VC=$(mkwf novc.yaml 'trigger:
  type: On demand
actions:
  Enrich:
    id: cdf5c3e0d69f156eaaf56c1f5d3f1b66
    name: Enrich')
assert_eq "hex id without version_constraint scores 1" "1" "$(count_anti_patterns "$NO_VC")"

# ══════════════════════════════════════════════════════════════
# Multiple anti-patterns stack
# ══════════════════════════════════════════════════════════════
printf "${BOLD}Stacked anti-patterns${RESET}\n"

# PLACEHOLDER id (not hex, so the no-version_constraint check does not fire) plus
# a bare output ref = 2 points.
TWO=$(mkwf two.yaml 'trigger:
  type: On demand
actions:
  Enrich:
    id: PLACEHOLDER_ACTION_ID
    name: Enrich
    properties:
      note: $Enrich.output')
assert_eq "placeholder + bare ref scores 2" "2" "$(count_anti_patterns "$TWO")"

# ══════════════════════════════════════════════════════════════
# Edge cases: missing file / empty arg
# ══════════════════════════════════════════════════════════════
printf "${BOLD}Edge cases${RESET}\n"

assert_eq "empty arg scores 0"        "0" "$(count_anti_patterns "")"
assert_eq "nonexistent file scores 0" "0" "$(count_anti_patterns "$TMP_DIR/does-not-exist.yaml")"

# ── count_deploy_churn: mirrors the function in test-skill.sh ──
# One point per occurrence of: an inline-FalconPy escape hatch (python -c/heredoc
# calling update_definition/delete_definition), a release-time gateway validation
# failure, or an API 500. Reads a run's stream-json LOG, not a workflow file.
# Failure signals are matched only within the output of Bash commands that run
# a skill script — skill reference docs quote these very phrases to warn against
# them, so reading a doc (Read, Skill, or cat/sed/grep) must not count as churn.
count_deploy_churn() {
  local log_file="$1"
  local count=0
  [ -n "$log_file" ] && [ -f "$log_file" ] || { echo 0; return; }
  # Scope failure/500 detection to the output of commands that run a skill
  # script (a .py file or python.sh). Skill reference docs quote the very
  # phrases below ("release fails", "has no condition set", "status 500") to
  # warn against them, and the agent reads them with Read, Skill, or a Bash
  # cat/sed/grep. None of those run a script, so their output is skipped and
  # only real script output (validate.py, import_workflows.py,
  # release_workflow.py, ...) can count.
  local tool_output
  tool_output=$(jq -rs '
    (map(select(.type=="assistant")
         | .message.content[]?
         | select(.type=="tool_use" and .name=="Bash"
                  and ((.input.command // "") | test("\\.py\\b|python\\.sh")))
         | .id)) as $scriptids
    | map(select(.type=="user")
          | .message.content[]?
          | select(type=="object" and .type=="tool_result"
                   and ((.tool_use_id) as $t | ($scriptids | index($t))))
          | .content
          | if type=="array" then (.[] | .text? // empty) else (. // empty) end)
    | .[]
  ' "$log_file" 2>/dev/null || echo "")
  # Inline escape hatch: an actual method call `.update_definition(` /
  # `.delete_definition(` (dot before, paren after) — a hand-rolled FalconPy
  # patch of a deployed def. Checked against the FULL log because the call can
  # appear in the assistant's Bash tool_use input, not just tool output; the
  # dot+paren shape still distinguishes a real call from prose that merely names
  # the method (e.g. skill text "do not use update_definition").
  count=$((count + $(grep -cE '\.(update_definition|delete_definition)\(' "$log_file" 2>/dev/null)))
  # Release-time gateway validation failure — only within tool output.
  count=$((count + $(printf '%s' "$tool_output" | grep -cE 'has no condition set|not marked as default|release.*fail|enable.*fail' 2>/dev/null)))
  # Server 500s — only within tool output.
  count=$((count + $(printf '%s' "$tool_output" | grep -cE '"status_code": *500|Internal Server Error|status 500' 2>/dev/null)))
  echo "$count"
}

# Write a log fixture and echo its path.
mklog() {
  local name="$1" body="$2"
  local path="$TMP_DIR/$name"
  printf '%s\n' "$body" > "$path"
  echo "$path"
}

# Write a stream-json log fixture: one Bash tool_use + its tool_result carrying
# `body`, so failure signals in `body` are seen as real command output. Optional
# 3rd arg embeds a Read tool_use + tool_result whose content is `docbody`, to
# model the model reading a skill doc that quotes a failure phrase.
mkstreamlog() {
  local name="$1" body="$2" docbody="${3:-}"
  local path="$TMP_DIR/$name"
  {
    printf '%s\n' '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"bash1","name":"Bash","input":{"command":"import_workflows.py"}}]}}'
    jq -cn --arg t "$body" '{type:"user",message:{content:[{type:"tool_result",tool_use_id:"bash1",content:[{type:"text",text:$t}]}]}}'
    if [ -n "$docbody" ]; then
      printf '%s\n' '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"read1","name":"Read","input":{"file_path":"skills/authoring/references/yaml-schema.md"}}]}}'
      jq -cn --arg t "$docbody" '{type:"user",message:{content:[{type:"tool_result",tool_use_id:"read1",content:[{type:"text",text:$t}]}]}}'
    fi
  } > "$path"
  echo "$path"
}

printf "${BOLD}Deploy churn signals${RESET}\n"

CLEAN_LOG=$(mkstreamlog clean.log 'Imported — ID: cdf5c3e0d69f156eaaf56c1f5d3f1b66
Released — workflow is now enabled.')
assert_eq "clean deploy log scores 0" "0" "$(count_deploy_churn "$CLEAN_LOG")"

ESCAPE_LOG=$(mklog escape.log 'python3 - <<EOF
client.update_definition(id="x", data=...)
EOF')
assert_eq "inline update_definition escape hatch scores 1" "1" "$(count_deploy_churn "$ESCAPE_LOG")"

ESCAPE_C_LOG=$(mklog escapec.log 'python -c "client.delete_definition(id=x)"')
assert_eq "inline -c delete_definition escape hatch scores 1" "1" "$(count_deploy_churn "$ESCAPE_C_LOG")"

RELEASE_FAIL_LOG=$(mkstreamlog relfail.log 'exclusive gateway "gw" outgoing flow has no condition set and is not marked as default')
assert_eq "release-time gateway failure scores 1" "1" "$(count_deploy_churn "$RELEASE_FAIL_LOG")"

FIVE_HUNDRED_LOG=$(mkstreamlog fivehundred.log 'API returned "status_code": 500 Internal Server Error')
assert_eq "500 response scores 1" "1" "$(count_deploy_churn "$FIVE_HUNDRED_LOG")"

# The critical guard: a log that merely QUOTES the prohibition (e.g. the skill
# instruction "never call update_definition via python -c") must NOT be flagged.
# The regex requires the python invocation and the API call on the SAME line as
# an actual command, so prose describing them across lines stays at 0.
DOC_TEXT_LOG=$(mklog doctext.log 'The deployment skill says: never patch a deployed
definition with a hand-rolled inlineFalconPy call. Do not use update_definition
or delete_definition to hand-edit a deployed copy. The supported update path is
to fix the YAML and re-import.')
assert_eq "prose quoting the prohibition scores 0 (no false positive)" "0" "$(count_deploy_churn "$DOC_TEXT_LOG")"

# The other critical guard (the one this fix adds): a Read of a skill reference
# doc whose content QUOTES a release-failure phrase must NOT count as churn. The
# gateway phrase lives in a Read tool_result, so it is excluded; the Bash output
# for the same run is clean, so the run scores 0.
GATEWAY_DOC_READ_LOG=$(mkstreamlog gatewaydoc.log 'Imported — ID: abc123
Released — workflow is now enabled.' 'Release rejects it: exclusive gateway "<join>" outgoing flow has no condition set and is not marked as default. Do NOT insert a synthetic join node.')
assert_eq "reading a doc that quotes the gateway failure scores 0 (no false positive)" "0" "$(count_deploy_churn "$GATEWAY_DOC_READ_LOG")"

# And the converse: a real gateway failure in Bash output STILL counts, even when
# a doc read in the same run also quotes the phrase. Real signal is not masked.
REAL_PLUS_DOC_LOG=$(mkstreamlog realplusdoc.log 'exclusive gateway "gw" has no condition set and is not marked as default' 'Docs: a gateway with no condition set fails at release.')
assert_eq "real gateway failure still counts despite a doc quote in the same run" "1" "$(count_deploy_churn "$REAL_PLUS_DOC_LOG")"

STACKED_LOG=$(mkstreamlog stacked.log 'python -c "client.update_definition(id=x)"
API returned status 500
exclusive gateway has no condition set')
# All three signals in one Bash tool_result: the escape-hatch call (matched
# against the full log) + the 500 + the gateway failure (matched within tool
# output). A genuinely churny run should sum them.
assert_eq "stacked churn signals sum" "3" "$(count_deploy_churn "$STACKED_LOG")"

# A doc read through Bash (cat/sed/grep, no script) quotes the gateway phrase
# too. The agent does this more often than using Read, so it must score 0.
BASH_DOC_LOG="$TMP_DIR/bashdoc.log"
{
  printf '%s\n' '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"cat1","name":"Bash","input":{"command":"cd skills/authoring && sed -n 280,425p references/yaml-schema.md"}}]}}'
  jq -cn --arg t 'rejects it: exclusive gateway "<join>" outgoing flow ... has no condition set and is not marked as default' '{type:"user",message:{content:[{type:"tool_result",tool_use_id:"cat1",content:[{type:"text",text:$t}]}]}}'
} > "$BASH_DOC_LOG"
assert_eq "reading a doc through Bash scores 0 (no false positive)" "0" "$(count_deploy_churn "$BASH_DOC_LOG")"

assert_eq "empty churn arg scores 0"        "0" "$(count_deploy_churn "")"
assert_eq "nonexistent churn log scores 0"  "0" "$(count_deploy_churn "$TMP_DIR/nope.log")"

# ── get_tokens / get_cost: loaded from test-skill.sh itself ──
# A hand-kept copy can drift from the real function and still pass, so these are
# read out of test-skill.sh. Each is a top-level function ending at a bare "}".
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck disable=SC1090
source <(sed -n -e '/^get_tokens() {$/,/^}$/p' -e '/^get_cost() {$/,/^}$/p' "$SCRIPT_DIR/test-skill.sh")
if ! declare -F get_tokens >/dev/null || ! declare -F get_cost >/dev/null; then
  echo "could not load get_tokens/get_cost from test-skill.sh" >&2
  exit 1
fi

printf "\n${BOLD}Token and cost extraction${RESET}\n"

# Two assistant events for ONE message (two content blocks) repeat its usage,
# and the result event has the session's true totals. The result wins.
RESULT_LOG="$TMP_DIR/result.log"
{
  printf '%s\n' '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":5,"cache_read_input_tokens":100,"output_tokens":2}}}'
  printf '%s\n' '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":5,"cache_read_input_tokens":100,"output_tokens":2}}}'
  printf '%s\n' '{"type":"result","total_cost_usd":0.42,"usage":{"input_tokens":10,"cache_creation_input_tokens":20,"cache_read_input_tokens":300,"output_tokens":900}}'
} > "$RESULT_LOG"
assert_eq "tokens come from the result event" "330 900" "$(get_tokens "$RESULT_LOG")"
assert_eq "cost comes from the result event" "0.42" "$(get_cost "$RESULT_LOG")"

# A killed run has no result event: count each message's usage once.
NO_RESULT_LOG="$TMP_DIR/noresult.log"
{
  printf '%s\n' '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":5,"cache_read_input_tokens":100,"output_tokens":2}}}'
  printf '%s\n' '{"type":"assistant","message":{"id":"m1","usage":{"input_tokens":5,"cache_read_input_tokens":100,"output_tokens":2}}}'
  printf '%s\n' '{"type":"assistant","message":{"id":"m2","usage":{"input_tokens":1,"cache_read_input_tokens":200,"output_tokens":3}}}'
} > "$NO_RESULT_LOG"
assert_eq "without a result event, each message counts once" "306 5" "$(get_tokens "$NO_RESULT_LOG")"
assert_eq "without a result event, cost is null" "null" "$(get_cost "$NO_RESULT_LOG")"
assert_eq "missing log scores 0 0" "0 0" "$(get_tokens "$TMP_DIR/nope.log")"

# A session can end with a second, short result event (a one-turn follow-up
# after the main answer). Each event's usage covers only its own part, while the
# last event's modelUsage covers the whole session, as its total_cost_usd does.
# This is the shape of a real run that reported 58k tokens for a 432k session.
TWO_RESULT_LOG="$TMP_DIR/two-results.log"
{
  printf '%s\n' '{"type":"result","num_turns":14,"total_cost_usd":0.30,"usage":{"input_tokens":12,"cache_creation_input_tokens":44459,"cache_read_input_tokens":326574,"output_tokens":2382},"modelUsage":{"opus":{"inputTokens":18,"cacheReadInputTokens":326574,"cacheCreationInputTokens":44459,"outputTokens":2382,"costUSD":0.30}}}'
  printf '%s\n' '{"type":"result","num_turns":1,"total_cost_usd":0.36,"usage":{"input_tokens":2,"cache_creation_input_tokens":923,"cache_read_input_tokens":57109,"output_tokens":391},"modelUsage":{"opus":{"inputTokens":20,"cacheReadInputTokens":383683,"cacheCreationInputTokens":45382,"outputTokens":2773,"costUSD":0.36}}}'
} > "$TWO_RESULT_LOG"
assert_eq "two result events: tokens cover the whole session" "429085 2773" "$(get_tokens "$TWO_RESULT_LOG")"
assert_eq "two result events: cost covers the whole session" "0.36" "$(get_cost "$TWO_RESULT_LOG")"

# A session that used two models (a subagent on another model) is summed.
TWO_MODEL_LOG="$TMP_DIR/two-models.log"
printf '%s\n' '{"type":"result","total_cost_usd":0.5,"usage":{"input_tokens":1,"cache_read_input_tokens":10,"output_tokens":5},"modelUsage":{"opus":{"inputTokens":1,"cacheReadInputTokens":10,"cacheCreationInputTokens":0,"outputTokens":5},"haiku":{"inputTokens":100,"cacheReadInputTokens":0,"cacheCreationInputTokens":50,"outputTokens":7}}}' > "$TWO_MODEL_LOG"
assert_eq "tokens from every model in the session are summed" "161 12" "$(get_tokens "$TWO_MODEL_LOG")"

# Without modelUsage (an older CLI), sum usage across every result event.
NO_MODEL_USAGE_LOG="$TMP_DIR/no-model-usage.log"
{
  printf '%s\n' '{"type":"result","usage":{"input_tokens":10,"cache_read_input_tokens":90,"output_tokens":4}}'
  printf '%s\n' '{"type":"result","usage":{"input_tokens":1,"cache_read_input_tokens":9,"output_tokens":1}}'
} > "$NO_MODEL_USAGE_LOG"
assert_eq "without modelUsage, every result event's usage is summed" "110 5" "$(get_tokens "$NO_MODEL_USAGE_LOG")"

# Run the A/B driver with a stub harness to check the actual cache decision.
AB_REPO="$TMP_DIR/ab-repo"
AB_RESULTS="$TMP_DIR/ab-results"
mkdir -p "$AB_REPO"/{skills,common,hooks,use-cases,.claude-plugin} "$AB_RESULTS"
cp "$(dirname "$0")/run-ab-test.sh" "$AB_REPO/"
touch "$AB_REPO"/{skills,common,hooks,use-cases}/.keep "$AB_REPO/.claude-plugin/plugin.json"
cat > "$AB_REPO/test-skill.sh" <<'STUB'
#!/usr/bin/env bash
if [[ " $* " == *" --baseline "* ]]; then
  echo GREEN >> "$AB_CALLS"
else
  echo RED >> "$AB_CALLS"
  echo '{"token_source":"session_usage"}' > "$2"
fi
STUB
chmod +x "$AB_REPO/test-skill.sh"
(
  set -e
  cd "$AB_REPO"
  git init -q -b main
  git add .
  git -c user.name=test -c user.email=test@example.com commit -qm baseline
  git rev-parse HEAD > "$AB_RESULTS/baseline-main-sha"
  echo local >> skills/.keep
) || exit 1
echo '{"token_source":"result_event"}' > "$AB_RESULTS/baseline.json"
run_ab() {
  : > "$TMP_DIR/ab-calls"
  AB_CALLS="$TMP_DIR/ab-calls" FUSION_AB_RESULTS_DIR="$AB_RESULTS" \
    bash "$AB_REPO/run-ab-test.sh" --skip-plugin-manage --skip-deploy 1 > "$TMP_DIR/ab-out" 2>&1 \
    || { cat "$TMP_DIR/ab-out" >&2; exit 1; }
}
run_ab
assert_eq "old result_event cache reruns RED" $'RED\nGREEN' "$(cat "$TMP_DIR/ab-calls")"
run_ab
assert_eq "session_usage cache skips RED" "GREEN" "$(cat "$TMP_DIR/ab-calls")"

# ── check_run_status: mirrors the deploy-mode branch in test-skill.sh ──
# The single source of truth for a run's verdict. The detail section and the
# scorecard both call it, so they can never disagree. These tests pin the
# deploy-mode text-scan rules — in particular that a log which only MENTIONS a
# workflow id or the word "deployed" (but has no import-success line and no
# SUCCESS summary) is FAILED, not a false "LIKELY SUCCESS". That mismatch is the
# bug this guards against.
check_run_status_deploy() {
  # Deploy-mode portion only (workflow file already known to exist).
  local text_file="$1"
  if grep -qE '"deploy_status"\s*:\s*"SUCCESS"' "$text_file" 2>/dev/null; then
    echo "DEPLOYED"; return
  fi
  if grep -qi "imported — id\|import.*success" "$text_file" 2>/dev/null; then
    echo "DEPLOYED"; return
  fi
  echo "FAILED"
}

printf "${BOLD}Run verdict (deploy mode)${RESET}\n"

SUCCESS_SUMMARY=$(mklog success_summary.log '{"deploy_status": "SUCCESS", "workflow_id": "abc"}')
assert_eq "SUCCESS summary -> DEPLOYED" "DEPLOYED" "$(check_run_status_deploy "$SUCCESS_SUMMARY")"

IMPORT_LINE=$(mklog import_line.log 'Imported — ID: cdf5c3e0d69f156eaaf56c1f5d3f1b66')
assert_eq "import-success line -> DEPLOYED" "DEPLOYED" "$(check_run_status_deploy "$IMPORT_LINE")"

# The regression: text that only mentions a workflow id / the word "deployed"
# but never reports import success. The old fallback grepped 'deployed\b' and
# 'workflow.*id' and wrongly printed "LIKELY SUCCESS" while the scorecard said
# FAILED. The single verdict must be FAILED here.
LOOSE_ONLY=$(mklog loose_only.log 'The workflow id will be assigned once deployed.
Attempted import but release validation failed.')
assert_eq "loose mention without import success -> FAILED" "FAILED" "$(check_run_status_deploy "$LOOSE_ONLY")"

EMPTY_LOG=$(mklog empty_verdict.log 'nothing relevant here')
assert_eq "no deploy signal -> FAILED" "FAILED" "$(check_run_status_deploy "$EMPTY_LOG")"

# ══════════════════════════════════════════════════════════════
# Summary
# ══════════════════════════════════════════════════════════════
echo ""
printf "${BOLD}=========================================${RESET}\n"
if [ "$FAIL" -eq 0 ]; then
  printf "${GREEN}  ALL %d TESTS PASSED${RESET}\n" "$TOTAL"
else
  printf "${RED}  %d/%d FAILED${RESET}\n" "$FAIL" "$TOTAL"
fi
printf "${BOLD}=========================================${RESET}\n"

exit "$FAIL"
