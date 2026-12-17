"""
Validate CrowdStrike Fusion workflow YAML files.

Performs three levels of validation:
  1. Pre-flight: checks header comment, required top-level keys, PLACEHOLDER markers
  2. Structural: parses YAML and validates schema rules (action IDs, trigger types, etc.)
  3. API: dry-run import via POST /workflows/entities/definitions/import/v1?validate_only=true

Usage:
    python validate.py workflow.yaml                    # Validate one file
    python validate.py *.yaml                           # Validate multiple files
    python validate.py --preflight-only workflow.yaml   # Skip API call (runs pre-flight + structural)
"""
# pylint: disable=too-many-lines

import argparse
import re
import sys
import os


sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "common", "scripts"))
import _bootstrap  # pylint: disable=wrong-import-position
_bootstrap.ensure_deps(__file__)  # re-exec via managed venv if deps are missing
import yaml  # pylint: disable=wrong-import-position
from auth import get_client  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REQUIRED_KEYS = {"name", "trigger"}
PLACEHOLDER_PATTERN = re.compile(r"PLACEHOLDER_[A-Z_]+")
# An action id from the catalog is an opaque token: one or more segments of
# lowercase letters and digits, joined by '_' or '~'. Do NOT assume a fixed
# length or hex-only alphabet — real catalog ids vary by action type. Live
# examples from the platform:
#   ad9b77de3da84531b79740e5b4076571                             (32 hex, plain)
#   9012345678abcdef9012a3b4c5d6e7f89                            (33 hex, a "CrowdStrike Test" catalog fixture)
#   01gvk6e58p1815t6gz84000001_18df367939034f1bb97e336c5cd14de4  (26-char ULID _ 32 hex, custom IOC / API integration)
#   96915a3748b64a079458e21f1fdf4b8c_<longer second segment>     (event query, unequal halves)
# The lowercase-only alphabet still rejects UPPER_SNAKE placeholders
# (PLACEHOLDER_*, VIRUSTOTAL_CONFIG_ID) and anything with punctuation or spaces,
# which is what this check is really guarding against.
ACTION_ID_PATTERN = re.compile(r"^[0-9a-z]+([_~][0-9a-z]+)*$")
# The JSON model's placeholder activity uses id "placeholder", which matches the
# pattern above, imports, and passes the dry run, then fails release (confirmed
# live). cs.placeholder.new(...) in a condition releases and so ships unnoticed.
PLACEHOLDER_ACTION_IDS = {"placeholder"}
PLACEHOLDER_CEL_PATTERN = re.compile(r"\bcs\.placeholder\.new\s*\(")
# A real credential config id (HTTP action definition_id) is exactly 32 hex
# chars, e.g. 7227ab386bd646c18b27716e8fff8d26. Anything else — an
# ALL_CAPS_UNDERSCORE token or a PLACEHOLDER_* — is a placeholder that imports
# as a broken reference.
CREDENTIAL_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
DATA_REF_PATTERN = re.compile(r"\$\{data\[")
# A Scheduled trigger's start_date/end_date, as console exports write them.
SCHEDULE_DATE_PATTERN = re.compile(r"^\d{2}-\d{2}-\d{4}$")
VALID_TRIGGER_TYPES = {"On demand", "Signal", "Scheduled", "Inbound webhook"}
# SubModel is the loop-internal trigger in the JSON model. A workflow with
# `trigger.type: SubModel` passes import and the API dry run, then fails release
# (confirmed live). A child workflow called from another uses On demand.
LOOP_ONLY_TRIGGER_TYPE = "SubModel"
SUBMODEL_TRIGGER_ERROR = (
    "ERROR: 'SubModel' is the loop-internal trigger, not a workflow trigger. It "
    "imports and passes the dry run, then fails release. A workflow called from "
    "another workflow uses an 'On demand' trigger, and Fusion offers it as an "
    "action to the caller."
)

# Wrong ways to reference runtime data that a weaker model reaches for. The
# correct forms are ${data['<node>.<field>']} and the null-safe
# ${data[?'<node>.<field>'].orValue(...)} (both documented in the skill). These
# patterns catch the clearly-wrong mistakes so they fail authoring instead of at
# release as an unresolved-variable error:
#   $trigger.x / $GetUser.out / $loop.item  -> bare $token (no ${data[...]})
#   $(data['x'])                            -> shell-style $(...) instead of ${...}
#   $action.output.body                     -> dotted $token.output.* literal
# NOTE: ${data[?'...']} (CEL optional chaining) is VALID and intentionally not
# flagged. Matches a leading '$' NOT followed by '{' (double-brace interpolation
# is the only valid shape). Reported as WARNING with the correct form.
BAD_DATA_REF_PATTERNS = [
    (re.compile(r"\$\(\s*data\["), "$(data['...']) uses shell-style $(...) — use ${data['...']}"),
    (re.compile(r"\$(?!\{)[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_.\[\]#'\"]+"),
     "a bare $token.field reference — wrap runtime data as ${data['<node>.<field>']}"),
]

# Release-time reference forms that pass import + local structural checks but the
# release validator rejects as "unknown variable" (confirmed live). Each matches
# inside a ${data['...']} reference. Keyed to a specific finding so the message
# names the correct replacement.
RELEASE_BAD_REF_PATTERNS = [
    (re.compile(r"data\['[^']*\.HTTP\.body\.[^']*'\]"),
     "an HTTP response reference with a '.HTTP.body.' prefix. Release rejects it "
     "as an unknown variable — use the direct path ${data['<Action>.<json.path>']} "
     "(no '.HTTP.body.'). See references/http-actions.md."),
    (re.compile(r"data\['[^']*\.events\.\d+\.[^']*'\]"),
     "an Event Query output using '.events.<n>.'. Release rejects it — the output "
     "is an array at .results, referenced as ${data['<Action>.results'][0].Field}. "
     "See references/event-query-action.md."),
    (re.compile(r"data\['[^']*\.faas\.nlpassistant[^']*'\]"),
     "a Charlotte AI reference with lowercase '.faas.'. Field names are "
     "case-sensitive; release rejects it — use '.FaaS.nlpassistantapi..."
     "'. See references/charlotte-ai-action.md."),
    (re.compile(r"data\['[^']*\.\d+\.[^']*'\]"),
     "a numeric array index inside the data['...'] quotes (e.g. "
     "'.results.0.field'). Release rejects it as 'not found' — the index goes "
     "OUTSIDE the brackets: ${data['<Action>.results'][0].field}, not "
     "'<Action>.results.0.field'. See references/event-query-action.md and "
     "http-actions.md."),
]

# Output namespaces that appear only in the LONG-form data reference
# ${data['<node>.<namespace>.<field>']}. When the producing action is PINNED
# (version_constraint set), the platform addresses the collapsed
# ${data['<node>.<field>']} output and release rejects the namespaced path as an
# unknown variable (confirmed live, PR #34). An UNPINNED action legitimately
# keeps the long form, so the guard fires only when the referenced node is
# pinned. Maps the namespace prefix to the collapsed replacement hint.
PINNED_COLLAPSE_NAMESPACES = {
    "device.query": "devices",
    "device.get_details": "<field>",
    "logscale.query_event": "results",
}

# Outputs every Inline.HTTPRequest exposes without a _cs_inline_output_schema
# (shown in the console's Workflow data panel and returned in execution results).
HTTP_BUILTIN_OUTPUTS = frozenset({
    "response_status_code",
    "raw_response_body",
    "response_headers",
    "request_method",
    "request_url",
})

# Trigger fields that resolve on the base `event: Investigatable` (multi-product
# Detection) trigger but are REJECTED at release on the dedicated
# `event: Investigatable/NGSIEM` trigger with `unknown variable "..."` (confirmed
# live). On the NG-SIEM trigger the product is fixed, so use a static string.
NGSIEM_EVENT = "Investigatable/NGSIEM"
NGSIEM_REJECTED_TRIGGER_FIELDS = (
    "Trigger.Detection.Product",
    "Trigger.Detection.Description",
)

# Exposed data record fields that trigger discovery advertises on the Recon
# notification trigger, yet release rejects as `unknown variable "..."`
# (confirmed live). EDRs is a list of records, and it is partial or missing on
# many notifications anyway; read records with the Get exposed data records
# action instead. The generic list-of-objects check skips this parent so the
# two messages don't contradict each other.
RECON_EVENT = "ReconNotification"
RECON_EDRS_FIELD = "Trigger.ReconNotification.EDRs"
RECON_REJECTED_EDR_FIELDS = (
    "Trigger.ReconNotification.EDRs.Email",
    "Trigger.ReconNotification.EDRs.HostName",
)

# A Signal trigger's version_constraint picks its payload namespace (confirmed
# live on NG-SIEM, EPP, Identity, Zero Trust, Case, Workflow execution, Audit
# event, Phishing email, and Host state triggers). Unpinned or ~0, the fields
# are under Trigger.Category.<...>. Pinned to ~1, they are under the event's
# own namespace: Trigger.Detection.*, Trigger.ZeroTrust.*, Trigger.Case.*, and
# so on. Reading the other form imports and passes the dry run, then release
# rejects it as an unknown variable.
TRIGGER_CATEGORY_NAMESPACE = "Trigger.Category."

# Fields every trigger in the catalog carries, two segments deep. They resolve
# on unpinned, ~0, and ~1 triggers alike (confirmed live on NG-SIEM, Zero Trust,
# and Case). Regenerate from search_triggers: every top-level field name with
# exactly one dot.
COMMON_TRIGGER_FIELDS = frozenset({
    "Trigger.ID",
    "Trigger.Category",
    "Trigger.CID",
    "Trigger.Name",
    "Trigger.SourceEventID",
    "Trigger.SourceEventURL",
    "Trigger.SpecVersion",
    "Trigger.ObservedTime",
})
_EXPRESSION_KEYS = ("cel_expression", "expression")
# Keys under a loop's for: block whose whole value is an expression: the
# for-each input array and a while loop's CEL or FQL condition.
_LOOP_EXPRESSION_KEYS = ("input", "cel_condition", "condition")

# NG-SIEM detection trigger fields that are multivalued (list(string)), confirmed
# against the search_triggers payload schema. Comparing one to a string literal
# (`!= ''` / `== ''`) is a CEL type error the release validator rejects with
# "found no matching overload for '_!=_' applied to '(list(string), string)'".
# Presence must be tested with `.size() > 0`; index an element with `[0]`. Import
# and structural checks pass, so this only surfaces at release without a guard.
NGSIEM_ARRAY_FIELDS = (
    "SourceIPs",
    "DestinationIPs",
    "SourceHosts",
    "DestinationHosts",
    "HostNames",
    "UserNames",
    "SourceProducts",
    "SourceVendors",
)

# Matches a CEL comparison of an NG-SIEM array field against a string literal:
#   data['...SourceIPs'] != ''   /   data['...UserNames'] == ""
# The field-name alternation is filled in at import time from NGSIEM_ARRAY_FIELDS.
_NGSIEM_ARRAY_STRING_CMP_RE = re.compile(
    r"data\[\s*['\"]Trigger\.Detection\.NGSIEM\.(?:"
    + "|".join(NGSIEM_ARRAY_FIELDS)
    + r")['\"]\s*\]\s*[=!]=\s*['\"]\s*['\"]"
)

# The Charlotte AI - LLM Completion action is a plugin action referenced by
# compound id only (no `class:` field), so it can't be recognised by class.
# Its id always begins with this Charlotte AI plugin prefix; the segment after
# the underscore identifies the LLM Completion operation.
CHARLOTTE_LLM_ID_PREFIX = "bdfecafafdb44919a458fcf51d6b93a7_"

# The CrowdStrike HTTP Request calls the Falcon platform API and requires a
# credential. (The Cloud HTTP Request, 1ba474f407d9228fc8fa02cdce8ae8ef, can be
# authored credential-less.)
CROWDSTRIKE_HTTP_REQUEST_ID = "ad9b77de3da84531b79740e5b4076571"

# The built-in "Send email" action. It has no class and is referenced by id, so
# match on the id. Its recipient list property is `to`.
SEND_EMAIL_ID = "07413ef9ba7c47bf5a242799f59902cc"
# The Request human input "send email" action also sends an email with a required
# `to` recipient. Release rejects a missing `to` ('A value is required for the
# property "to"'), but server-side validate_only does not — same recipient rules
# as Send email, so it runs the same check.
REQUEST_HUMAN_INPUT_EMAIL_ID = "d6731c10b24834e2e0f4bd9d390a29c8"
EMAIL_RECIPIENT_ACTIONS = {
    SEND_EMAIL_ID: "Send email",
    REQUEST_HUMAN_INPUT_EMAIL_ID: "Request human input (send email)",
}

# Fake recipient domains a model invents instead of asking for a real address.
# `yourcompany`/`yourorg`/`example`/`company` etc. look plausible but dead-end at
# runtime (Send email only delivers to Falcon users and CID-approved domains).
FAKE_EMAIL_DOMAIN_PATTERN = re.compile(
    r"@(?:your|my|the)?(?:company|companyname|org|organization|domain|email)"
    r"|@example\.(?:com|org|net)"
    r"|@(?:acme|contoso|foo|bar|test|sample|placeholder)\.",
    re.IGNORECASE,
)

# The only keys a Fusion workflow may have at the top level. `disconnected_nodes`,
# `output_fields`, and `summary` appear in real console exports; the rest are the
# documented schema. Any other top-level key means the model invented an
# off-schema shape (e.g. `nodes`/`edges`/`steps`, or bare action labels dumped at
# the root instead of nested under `actions:`). Such files import as an empty
# workflow and then fail release, yet slip past every check keyed on
# `data.get("actions")`.
ALLOWED_TOP_LEVEL_KEYS = {
    "name", "description", "trigger", "actions",
    "conditions", "loops", "output_fields", "disconnected_nodes", "summary",
}


def preflight_check(file_path):
    """
    Local checks before hitting the API. Returns list of warning/error strings.
    Empty list means all pre-flight checks passed.
    """
    issues = []

    if not os.path.isfile(file_path):
        return [f"ERROR: File not found: {file_path}"]

    with open(file_path, encoding="utf-8") as f:
        content = f.read()

    lines = content.splitlines()

    # Check header comment
    if not lines or not lines[0].startswith("#"):
        issues.append("WARNING: Missing header comment (first line should start with #)")

    # Check for required top-level keys (simple text scan — not a full YAML parser)
    for key in REQUIRED_KEYS:
        # Match key at start of line (top-level) followed by colon
        if not re.search(rf"^{key}\s*:", content, re.MULTILINE):
            issues.append(f"ERROR: Missing required top-level key '{key}'")

    # Check for PLACEHOLDER markers
    placeholders = PLACEHOLDER_PATTERN.findall(content)
    if placeholders:
        unique = sorted(set(placeholders))
        issues.append(f"ERROR: Found PLACEHOLDER markers that must be replaced: {', '.join(unique)}")

    # Flag an invalid trigger 'type' at pre-flight too (structural catches it, but
    # surfacing it in the first gate is cheaper feedback). A near-miss like
    # 'On_demand' (underscore) for 'On demand' is the common mistake. Parse the
    # YAML in a guarded block so a nested schema `type:` (e.g. type: string inside
    # trigger.parameters) is never mistaken for the trigger's own type; if the file
    # doesn't parse, skip silently and let structural_check report the parse error.
    try:
        parsed = yaml.safe_load(content)
    except yaml.YAMLError:
        parsed = None
    if isinstance(parsed, dict):
        trig = parsed.get("trigger")
        if isinstance(trig, dict):
            ttype = trig.get("type")
            if ttype == LOOP_ONLY_TRIGGER_TYPE:
                issues.append(SUBMODEL_TRIGGER_ERROR)
            elif ttype and ttype not in VALID_TRIGGER_TYPES:
                issues.append(
                    f"ERROR: Invalid trigger type '{ttype}'. Must be one of: "
                    f"{', '.join(sorted(VALID_TRIGGER_TYPES))} (note the space in "
                    f"'On demand', not 'On_demand')."
                )

    return issues


def _collect_node_labels(data):
    """Collect all defined node labels from actions, loops, and conditions.

    Recurses through nested loops so a label defined inside a loop-within-a-loop
    is still counted — real Content Library playbooks nest sub-models several
    levels deep, and a shallow scan would flag their inner references as dangling.
    """
    labels = set()
    for key in ("actions", "conditions"):
        section = data.get(key, {})
        if isinstance(section, dict):
            labels.update(section.keys())
    loops = data.get("loops", {})
    if isinstance(loops, dict):
        for loop_name, loop_def in loops.items():
            labels.add(loop_name)
            if isinstance(loop_def, dict):
                labels.update(_collect_node_labels(loop_def))
    return labels


# A real class is PascalCase, e.g. Inline.HTTPRequest or CreateVariable. A
# lowercase dotted value such as rtr.list_processes is the action's namespace,
# and setting it as the class fails release (confirmed live on Retrieve running
# processes, which releases with no class). Test.* classes belong to the
# "CrowdStrike Test" catalog fixtures, which fail release however they're set.
_NAMESPACE_CLASS_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")


def _validate_action_class(label, action, issues):
    """Flag a class that is really a namespace, or a test-fixture class."""
    cls = str(action.get("class") or "")
    if _NAMESPACE_CLASS_RE.match(cls):
        issues.append(
            f"ERROR: Action '{label}' has class '{cls}', which is the action's "
            f"namespace, not a class, and fails release. Remove it, or copy the "
            f"class from action_search.py --details <id> if one is listed."
        )
    elif cls.startswith("Test."):
        issues.append(
            f"ERROR: Action '{label}' is a CrowdStrike Test catalog fixture "
            f"(class '{cls}'), which fails release. Use a real action: "
            f"action_search.py --search lists the real ones."
        )


def _validate_action(label, action, issues):
    """Validate a single action dict."""
    if not isinstance(action, dict):
        return
    if "id" not in action:
        issues.append(f"ERROR: Action '{label}' missing required 'id' field")
    elif not ACTION_ID_PATTERN.match(str(action["id"])):
        issues.append(
            f"ERROR: Action '{label}' has invalid id '{action['id']}' "
            f"(not a catalog identifier — expected lowercase letters and digits, "
            f"optionally joined by '_' or '~'. Run action_search.py to get the real ID)"
        )
    elif len(set(str(action["id"]))) == 1:
        issues.append(
            f"ERROR: Action '{label}' has a fake id '{action['id']}' "
            f"(all-same-character). Run action_search.py to get the real ID."
        )
    elif str(action["id"]).lower() in PLACEHOLDER_ACTION_IDS:
        issues.append(
            f"ERROR: Action '{label}' has the placeholder id '{action['id']}'. It "
            f"imports and passes the dry run, then fails release. Run "
            f"action_search.py to get the real ID."
        )
    if "name" not in action:
        issues.append(f"ERROR: Action '{label}' missing required 'name' field")
    _validate_action_class(label, action, issues)
    if "class" in action and "version_constraint" not in action:
        issues.append(
            f"ERROR: Action '{label}' has 'class' but missing "
            f"'version_constraint' (add ~<major> of the action's semantic_version, "
            f"~0 if it has none; see action_search.py --details <id>)"
        )
    _validate_action_properties(label, action, issues)


def _validate_crowdstrike_http_auth(label, action, properties, issues):
    """Check a CrowdStrike HTTP Request's credential reference."""
    if str(action.get("id", "")) != CROWDSTRIKE_HTTP_REQUEST_ID:
        return
    # The CrowdStrike HTTP Request takes only UseExisting or CreateNew.
    # Authored with none, it imports and releases, then every run fails
    # with 'The value provided for "Authentication" is not one of the
    # allowed values' (confirmed live). Only the Cloud HTTP Request can be
    # authored credential-less.
    auth_option = properties.get("authentication_option")
    if auth_option not in ("UseExisting", "CreateNew"):
        issues.append(
            f"ERROR: CrowdStrike HTTP Request '{label}' has no "
            f"authentication_option. This action takes only 'UseExisting' "
            f"(with the user's config_id and config_name) or 'CreateNew'. "
            f"Without one it releases, then every run fails. Ask the user "
            f"which saved credential to use. See references/http-actions.md."
        )
    # A saved credential is referenced by its 32-hex config_id and its
    # config_name (console exports of a CrowdStrike HTTP Request with Use
    # existing carry both). A made-up id imports as a broken reference.
    if auth_option == "UseExisting":
        config_id = properties.get("config_id")
        if not CREDENTIAL_ID_PATTERN.match(str(config_id or "")):
            issues.append(
                f"ERROR: CrowdStrike HTTP Request '{label}' uses "
                f"'UseExisting' but its config_id '{config_id}' isn't a "
                f"32-char hex credential id. Use the saved credential's real "
                f"config_id, or ask the user which credential to use. Never "
                f"invent one. See references/http-actions.md."
            )
        if not str(properties.get("config_name") or "").strip():
            issues.append(
                f"ERROR: CrowdStrike HTTP Request '{label}' uses "
                f"'UseExisting' but has no config_name. Set it to the saved "
                f"credential's name. See references/http-actions.md."
            )


def _validate_action_properties(label, action, issues):
    """Check per-class required properties that the release validator enforces.

    These properties import cleanly but fail at release with errors like
    "HTTP Request actions missing required fields request_http_method and
    request_content_type". Catching them here turns a release-time failure —
    which forces an edit/re-import cycle — into a pre-deploy validation error.
    """
    properties = action.get("properties")
    if not isinstance(properties, dict):
        properties = {}

    # Inline.HTTPRequest: the http_transaction block must set the method and
    # content type. Without them the release validator rejects the workflow.
    if action.get("class") == "Inline.HTTPRequest":
        transaction = properties.get("http_transaction")
        if not isinstance(transaction, dict):
            issues.append(
                f"ERROR: HTTP Request action '{label}' is missing its "
                f"'http_transaction' block under 'properties' (needs "
                f"request_http_method and request_content_type). See "
                f"references/http-actions.md."
            )
        else:
            for field in ("request_http_method", "request_content_type"):
                if not transaction.get(field):
                    issues.append(
                        f"ERROR: HTTP Request action '{label}' is missing "
                        f"required '{field}' in its http_transaction. Release "
                        f"validation rejects HTTP actions without it."
                    )

        # definition_id references a console credential config by its 32-char
        # hex id. It is OPTIONAL: the recommended shape is to author the HTTP
        # action WITHOUT it (credential-less) and configure auth in the console
        # after deploy. But when present it must be a real config id, not a
        # placeholder like VIRUSTOTAL_CREDENTIAL_CONFIG_ID — that placeholder
        # imports as a broken reference and dead-ends the user, and server-side
        # validation does not catch it.
        definition_id = properties.get("definition_id")
        if definition_id is not None and not CREDENTIAL_ID_PATTERN.match(
            str(definition_id)
        ):
            fix = (
                "Use the saved credential's real config_id and config_name, or "
                "ask the user which credential to use."
                if str(action.get("id", "")) == CROWDSTRIKE_HTTP_REQUEST_ID else
                "Author this HTTP action without a definition_id (leave "
                "authentication unset) and configure the credential in the "
                "Falcon console after deploy."
            )
            issues.append(
                f"ERROR: HTTP action '{label}' has a placeholder definition_id "
                f"'{definition_id}'. {fix} Only set definition_id to a real "
                f"32-char hex config id the user provides."
            )

    # Keyed on the action id, so it also covers one authored without class.
    _validate_crowdstrike_http_auth(label, action, properties, issues)

    # Charlotte AI - LLM Completion (compound id, no class): requires a prompt
    # and a model name. Referenced by id only, so match on the plugin prefix.
    if str(action.get("id", "")).startswith(CHARLOTTE_LLM_ID_PREFIX):
        for field in ("user_prompt", "model_name"):
            if not properties.get(field):
                issues.append(
                    f"ERROR: Charlotte AI LLM action '{label}' is missing "
                    f"required '{field}' property. Release validation rejects "
                    f"the LLM Completion action without it. See "
                    f"references/charlotte-ai-action.md."
                )

    # Send email: the recipient list must be non-empty and use the correct
    # field name `to`. An empty/missing `to:` — or the recipient placed under a
    # wrong key like `recipients:` — imports and passes server-side validation,
    # but the email reaches no one at runtime (the API ignores unknown keys), a
    # silent dead workflow. `to` is the only recipient field in the action's
    # catalog schema. Resolve the recipient (ask the user; org domain in CI).
    email_action_label = EMAIL_RECIPIENT_ACTIONS.get(str(action.get("id", "")))
    if email_action_label:
        _validate_send_email(label, properties, issues, email_action_label)

    if action.get("class") == "Inline.QueryEvent":
        _validate_event_query_config(label, action, properties, issues)


def _validate_event_query_config(label, action, properties, issues):
    """Event Query release-config checks: correct field names in inline_configuration.

    The minimal shape `query`/`time_range`/`repo` passes import + structural
    checks but release rejects it ("Missing repo or view; Missing search start
    time; Missing search end time"). The release validator wants the full
    console-export config: `search_query`, `repo_or_view`, `start`/`end`. Confirmed
    live; matches the shipped close-duplicate-detections.yaml export.
    """
    config = action.get("inline_configuration", {})
    config = config.get("config", {}) if isinstance(config, dict) else {}
    # The wrong minimal shape puts query/time_range/repo directly under properties.
    if properties.get("time_range") or properties.get("repo") or properties.get("query"):
        issues.append(
            f"ERROR: Event Query action '{label}' uses the minimal "
            f"query/time_range/repo shape. Release rejects it — use the full "
            f"inline_configuration.config with search_query, repo_or_view, and "
            f"start/end, plus a top-level logscale_search_start_time. See "
            f"references/event-query-action.md."
        )
        return
    if isinstance(config, dict) and config:
        if config.get("repo") and not config.get("repo_or_view"):
            issues.append(
                f"ERROR: Event Query action '{label}' config uses 'repo:' — "
                f"release requires 'repo_or_view:'. See "
                f"references/event-query-action.md."
            )
        if config.get("time_range") and not (config.get("start") or config.get("end")):
            issues.append(
                f"ERROR: Event Query action '{label}' config uses 'time_range:' — "
                f"release requires 'start:' and 'end:'. See "
                f"references/event-query-action.md."
            )
        # A real Event Query config (has search_query or repo_or_view) must carry
        # BOTH start and end inside the config block. Setting only the top-level
        # logscale_search_start_time is not enough — release fails with "Missing
        # search start time" / "Missing search end time". Confirmed live.
        if config.get("search_query") or config.get("repo_or_view"):
            missing = [k for k in ("start", "end") if not config.get(k)]
            if missing:
                fields = " and ".join(f"'{m}:'" for m in missing)
                issues.append(
                    f"ERROR: Event Query action '{label}' config is missing "
                    f"{fields} inside inline_configuration.config. Release fails "
                    f"with \"Missing search start time\"/\"Missing search end "
                    f"time\" — the top-level logscale_search_start_time does not "
                    f"substitute for them. Add 'start:' (e.g. 7d) and 'end:' "
                    f"(e.g. now). See references/event-query-action.md."
                )
        _check_detection_hydration_join(label, config, issues)
        _check_alert_population_query(label, config, issues)


# Matches the detection-hydration anti-pattern: filtering the wrong event-store
# field 'Ngsiem.detection.id' against a query argument ('= ?arg'). The trigger
# hands a *composite* DetectionID that is stored in 'Ngsiem.alert.id'; querying
# 'Ngsiem.detection.id' (a different, short ID the trigger never provides)
# returns zero rows, so hydration silently yields nothing and every downstream
# enrichment gate falls through. Confirmed live (0 rows vs 3 rows). Optional
# whitespace around '=' and after '?'; the correct 'Ngsiem.alert.id' form does
# not match.
_DETECTION_ID_JOIN_RE = re.compile(r"Ngsiem\.detection\.id\s*=\s*\?\s*\w")


def _check_detection_hydration_join(label, config, issues):
    """Flag a hydration query joining on 'Ngsiem.detection.id' instead of 'alert.id'.

    A Signal trigger's composite ``DetectionID`` lives in the event store as
    ``Ngsiem.alert.id``. Matching it against ``Ngsiem.detection.id`` — the
    intuitive-but-wrong field — returns zero rows at runtime while passing
    import, structural, and release validation, producing a workflow that
    deploys cleanly and enriches nothing. Fires only on the ``= ?arg`` join
    form so the labelled ``# WRONG`` doc example and the correct ``alert.id``
    form are never flagged. See references/event-query-vs-api.md.
    """
    query = config.get("search_query")
    if isinstance(query, str) and _DETECTION_ID_JOIN_RE.search(query):
        issues.append(
            f"ERROR: Event Query action '{label}' hydrates a detection by "
            f"matching 'Ngsiem.detection.id = ?...'. The trigger never provides "
            f"that field. The trigger's composite DetectionID is stored in "
            f"'Ngsiem.alert.id' for all detection types — change the join field to "
            f"'Ngsiem.alert.id'. For correlation-rule detections that query returns "
            f"multiple records (the underlying events plus a correlation meta-event), "
            f"so filter it (e.g. '| xdr_type != correlation-rule-detection | "
            f"report_name != *') to the real events. As "
            f"written this query returns zero rows at runtime and the workflow "
            f"enriches nothing, despite releasing cleanly. See "
            f"references/event-query-vs-api.md."
        )


# Matches an Event Query that fetches a *population* of Falcon alerts/detections
# the workflow does not already hold — the connector-dependent trap. Two signals
# must BOTH be present for the query to look like a population fetch:
#   1. it targets an alert/detection repo or event type, and
#   2. it filters on severity (the "high-severity alerts" ask).
# A query that instead joins a held detection by argument
# (`Ngsiem.alert.id=?detectID`) is legitimate enrichment and is excluded, as are
# queries against ordinary NG-SIEM telemetry (failed logins, custom parsers) that
# name no alert repo.
_ALERT_POPULATION_REPO_RE = re.compile(
    r"xdr_indicatorsrepo|#repo\s*=\s*[\"']?(?:detections|alerts)|DetectionSummaryEvent",
    re.IGNORECASE,
)
_SEVERITY_FILTER_RE = re.compile(r"severity", re.IGNORECASE)
# A held-detection hydration join: `<field>=?arg` (the query already has the ID).
_HELD_DETECTION_JOIN_RE = re.compile(r"\.(alert|detection)\.id\s*=\s*\?", re.IGNORECASE)


def _check_alert_population_query(label, config, issues):
    """Flag an Event Query used to fetch an alert/detection *population*.

    "Fetch all high-severity alerts from the last 24h" asks for a population of
    Falcon platform objects the workflow does not hold. An Event Query runs
    against NG-SIEM/LogScale repos, whose alert contents are connector-dependent
    and silently return nothing on many tenants — so the correct tool is a
    CrowdStrike HTTP Request to ``/alerts/queries/alerts/v2``. This fires only
    when the query targets an alert/detection repo AND filters on severity, and
    never when it joins a held detection by argument (legitimate enrichment).
    See references/event-query-vs-api.md.
    """
    query = config.get("search_query")
    if not isinstance(query, str):
        return
    if _HELD_DETECTION_JOIN_RE.search(query):
        return  # enriching a detection the workflow already holds — legitimate
    if _ALERT_POPULATION_REPO_RE.search(query) and _SEVERITY_FILTER_RE.search(query):
        issues.append(
            f"ERROR: Event Query action '{label}' fetches an alert/detection "
            f"population by severity from an NG-SIEM repo. That data is a Falcon "
            f"platform object whose NG-SIEM contents are connector-dependent and "
            f"can silently return nothing — do NOT use an Event Query. Use a "
            f"CrowdStrike HTTP Request (Inline.HTTPRequest) to "
            f"/alerts/queries/alerts/v2 with FQL severity_name:'High' and a "
            f"created_timestamp bound. It needs a console credential "
            f"(authentication_option UseExisting or CreateNew). Enriching a "
            f"detection the workflow already holds "
            f"(Ngsiem.alert.id=?id) stays an Event Query. See "
            f"references/event-query-vs-api.md."
        )


def _validate_send_email(label, properties, issues, action_label="Send email"):
    """Email recipient checks (Send email / Request human input): non-empty `to`,
    right field name, real address."""
    recipients = properties.get("to")
    if not recipients:
        if properties.get("recipients"):
            issues.append(
                f"ERROR: {action_label} action '{label}' puts recipients under "
                f"'recipients:', which is not a valid field — the recipient field "
                f"is 'to'. The email reaches no one at runtime. Rename "
                f"'recipients' to 'to'."
            )
        else:
            issues.append(
                f"ERROR: {action_label} action '{label}' has an empty or missing "
                f"'to:' recipient. Release validation rejects it ('A value is "
                f"required for the property \"to\"'), and it delivers to no one at "
                f"runtime. Set 'to' to a variable the user supplies (a trigger "
                f"parameter, WorkflowCustomVariable, or a value from a prior step) "
                f"— email only delivers to Falcon users and CID-approved domains."
            )
        return
    # A populated `to` can still be a fabricated stand-in
    # (soc-team@yourcompany.com, x@example.com). It looks real, so nothing flags
    # it — but it dead-ends at runtime (no CID approves example.com). Force a real
    # address or, better, a variable/data reference.
    addrs = recipients if isinstance(recipients, list) else [recipients]
    for addr in addrs:
        if isinstance(addr, str) and FAKE_EMAIL_DOMAIN_PATTERN.search(addr):
            issues.append(
                f"ERROR: {action_label} action '{label}' has a placeholder "
                f"recipient '{addr}'. It looks real but is a fabricated "
                f"stand-in that dead-ends at runtime (no CID approves "
                f"example.com/yourcompany.com-style domains). Use a variable the "
                f"user supplies (trigger parameter or WorkflowCustomVariable) or a "
                f"real CID-approved address; do not hardcode a fake domain."
            )


def _validate_next_refs(label, action, all_labels, issues):
    """Check that next references point to defined labels and use list form."""
    if not isinstance(action, dict):
        return
    if "next" not in action:
        return
    next_refs = action["next"]
    if isinstance(next_refs, str):
        # A scalar `next: Target` passes local YAML parsing but the import API
        # rejects the whole file with "import file must be a valid YAML file".
        # Every valid workflow uses list form. Flag it as an error with the fix.
        issues.append(
            f"ERROR: Action '{label}' has a scalar 'next: {next_refs}'. The "
            f"import API requires list form — write 'next:' with a '- {next_refs}' "
            f"item beneath it. A scalar value is rejected at import as \"import "
            f"file must be a valid YAML file\"."
        )
        return
    if isinstance(next_refs, list):
        for ref in next_refs:
            if ref not in all_labels:
                issues.append(
                    f"WARNING: Action '{label}' references '{ref}' in 'next' "
                    f"but no action/loop/condition with that name exists"
                )


def _validate_conditions(conditions, issues):
    """Check that each condition node carries a match expression.

    Every entry under ``conditions`` is an exclusive-gateway outgoing flow, and
    each needs a ``cel_expression`` or ``expression``. ``else`` only adds the
    condition's no-match branch. Two failures, neither caught by import or the
    API dry run:

    * No expression and no ``else``: release fails with "exclusive gateway ...
      has no condition set and is not marked as default".
    * An ``else`` but no expression: the definition imports, and then the
      workflow list API fails for every caller in the CID ("encountered a
      default flow but the previous condition was not found") until it is
      deleted (confirmed live).

    A node-level ``default: true`` does NOT satisfy the requirement: the release
    API does not honor it (verified live against the tenant — a bare
    ``default: true`` pass-through node, including the console-exported
    ``default_gateway_decision_*`` shape, fails release with the error above).
    The gateway's default flow is expressed as the ``else`` branch of the
    expression-bearing condition, not as a separate ``default: true`` node.
    """
    if not isinstance(conditions, dict):
        return
    for label, cond in conditions.items():
        if not isinstance(cond, dict):
            continue
        display = cond.get("display")
        if display is not None and not isinstance(display, list):
            issues.append(
                f"ERROR: Condition '{label}' has a 'display' that isn't a list. "
                f"The API rejects it with \"import file must be a valid YAML "
                f"file\". Write it as a list: 'display:' then '- {display}' on "
                f"the next line."
            )
        has_expression = bool(cond.get("cel_expression") or cond.get("expression"))
        has_else = bool(cond.get("else"))
        if has_else and not has_expression:
            issues.append(
                f"ERROR: Condition '{label}' has an 'else:' branch but no match "
                f"expression ('cel_expression'/'expression'). Import and the dry "
                f"run accept it, but the definition then breaks the workflow list "
                f"API for the whole CID (\"encountered a default flow but the "
                f"previous condition was not found\") until it is deleted. Give "
                f"the condition a 'cel_expression'; 'else:' only adds its "
                f"no-match branch."
            )
        elif not has_expression:
            issues.append(
                f"ERROR: Condition '{label}' has no match expression "
                f"('cel_expression'/'expression'). Release fails with "
                f"\"exclusive gateway ... has no condition set and is not marked "
                f"as default\". A node-level 'default: true' does NOT satisfy "
                f"this; the release API does not honor it. A gated branch needs a "
                f"'cel_expression'/'expression', and its no-match fallthrough goes "
                f"in 'else:'. To fan out, list branch targets directly in the "
                f"source node's 'next:'."
            )


def _validate_loops(data, trigger, all_labels, issues, top_level=True):
    """Validate loop definitions, their actions, and any nested loops.

    Recurses into loops-within-loops so a condition or action defined several
    levels deep is still checked. A release-time "exclusive gateway ... has no
    condition set" failure often originates in a nested-loop condition that a
    shallow (one-level) scan would skip — the same gap that let deeply-nested
    Content Library playbooks pass validation yet fail at release.

    The ``for.input`` -> ``trigger.parameters.properties`` membership check runs
    only for ``top_level`` loops: a nested loop iterates over its parent loop's
    current item or output, not a trigger parameter, so applying that check to
    inner loops would flag valid workflows.
    """
    loops = data.get("loops", {})
    if not isinstance(loops, dict):
        return
    for loop_name, loop_def in loops.items():
        if not isinstance(loop_def, dict):
            continue
        loop_actions = loop_def.get("actions", {})
        if isinstance(loop_actions, dict):
            for label, action in loop_actions.items():
                _validate_action(label, action, issues)
                _validate_next_refs(label, action, all_labels, issues)

        _validate_conditions(loop_def.get("conditions", {}), issues)

        # Recurse into nested loops (loops defined inside this loop). Nested
        # loops don't draw for.input from trigger params, so top_level=False.
        _validate_loops(loop_def, trigger, all_labels, issues, top_level=False)

        if not top_level:
            continue
        loop_for = loop_def.get("for", {})
        if not isinstance(loop_for, dict):
            continue
        loop_input = loop_for.get("input")
        if not loop_input or not isinstance(trigger, dict):
            continue
        # A loop's for.input may iterate over one of four sources: a trigger
        # parameter (bare name), a prior action's output
        # (`<action_label>.<field>...`), a custom variable
        # (`WorkflowCustomVariable.<name>`), or a Signal trigger's own event
        # namespace (`Trigger.Category.*` / `Trigger.Detection.*`). Only a BARE
        # name (no dot) is a trigger-parameter reference, so only flag that form
        # when it is undefined. A dotted reference to a defined node, a custom
        # variable, or the trigger namespace is a valid data reference, not a
        # missing trigger param.
        if "." in loop_input:
            head = loop_input.split(".", 1)[0]
            if head in all_labels or head == "WorkflowCustomVariable":
                continue  # Valid action-output / custom-variable iteration.
            if head == "Trigger":
                # Signal triggers expose event fields under Trigger.Category.* /
                # Trigger.Detection.* rather than in parameters.properties (those
                # are for On-demand triggers). Which of the two resolves depends
                # on the trigger's pin; _validate_trigger_namespace checks that.
                continue
        params = trigger.get("parameters", {})
        if not isinstance(params, dict):
            continue
        props = params.get("properties", {})
        if isinstance(props, dict) and loop_input not in props:
            issues.append(
                f"WARNING: Loop '{loop_name}' references "
                f"'{loop_input}' in for.input but it is not "
                f"defined in trigger.parameters.properties, a prior action's "
                f"output, or a custom variable"
            )


def _edge_targets(node):
    """Return the node labels a top-level node points at.

    Follows ``next`` and ``else`` (each a scalar or a list). For ``else_if`` it
    follows the documented string form (a label naming the next condition to
    chain to) and, defensively, a list of clause dicts each carrying a ``next``.
    Non-string entries are ignored so a malformed edge can't crash the walk.
    """
    targets = []
    if not isinstance(node, dict):
        return targets
    for key in ("next", "else"):
        value = node.get(key)
        if isinstance(value, list):
            targets.extend(v for v in value if isinstance(v, str))
        elif isinstance(value, str):
            targets.append(value)
    else_if = node.get("else_if")
    if isinstance(else_if, str):
        # Documented form: else_if is a STRING naming the next condition node to
        # chain to (if / else-if / else). Real console exports use this.
        targets.append(else_if)
    elif isinstance(else_if, list):
        for clause in else_if:
            if isinstance(clause, str):
                targets.append(clause)
            elif isinstance(clause, dict):
                nxt = clause.get("next")
                if isinstance(nxt, list):
                    targets.extend(v for v in nxt if isinstance(v, str))
                elif isinstance(nxt, str):
                    targets.append(nxt)
    return targets


def _validate_reachability(data, trigger, issues):
    """Flag top-level nodes not reachable from the trigger (disjoint graph).

    The release-time validator walks the graph from the trigger and rejects any
    workflow with an unreachable node: "disjoint node" and/or "At least one
    action or valid loop should be defined after the trigger". The most common
    cause is a trigger with a ``type`` and ``event`` but no ``next:`` edge, so
    the entire action graph is severed from the trigger. Import and API
    validate_only do NOT catch this, so a draft passes every local check and
    then fails release — the exact churn seen when a weaker model authors a
    workflow but forgets to wire the trigger to its first action.

    Reachability is computed over TOP-LEVEL nodes only (actions, conditions,
    loops). A loop's internal actions have their own entry edge and are not
    top-level nodes, so they never count as disjoint here.
    """
    top_nodes = {}
    for section in ("actions", "conditions", "loops"):
        nodes = data.get(section, {})
        if isinstance(nodes, dict):
            top_nodes.update(nodes)

    if not top_nodes:
        return  # Nothing to reach — an empty workflow is caught elsewhere.

    roots = trigger.get("next", []) if isinstance(trigger, dict) else []
    if isinstance(roots, str):
        roots = [roots]
    elif not isinstance(roots, list):
        roots = []

    if not roots:
        issues.append(
            "ERROR: Trigger has no 'next:' edge, so no action is reachable from "
            "it. Release fails with \"At least one action or valid loop should "
            "be defined after the trigger\". Add a 'next:' list under 'trigger:' "
            "naming the first action to run."
        )
        return

    reachable = set()
    stack = [r for r in roots if isinstance(r, str)]
    while stack:
        label = stack.pop()
        if label in reachable:
            continue
        reachable.add(label)
        if label in top_nodes:
            stack.extend(_edge_targets(top_nodes[label]))

    unreachable = [label for label in top_nodes if label not in reachable]
    if unreachable:
        preview = ", ".join(sorted(unreachable)[:5])
        more = "" if len(unreachable) <= 5 else f" (+{len(unreachable) - 5} more)"
        issues.append(
            f"ERROR: {len(unreachable)} node(s) are not reachable from the "
            f"trigger and will be rejected at release as \"disjoint node\": "
            f"{preview}{more}. Every action, condition, and loop must be "
            f"connected via a 'next:'/'else:' edge on a path from the trigger."
        )


def _validate_data_refs(file_path, issues):
    """Check data reference syntax: unclosed ${data[...]} and wrong-form refs."""
    with open(file_path, encoding="utf-8") as f:
        content = f.read()
    for match in DATA_REF_PATTERN.finditer(content):
        start = match.start()
        rest = content[start:]
        if "${data['" not in rest[:10] and '${data["' not in rest[:10]:
            continue
        bracket_count = 0
        closed = False
        for ch in rest:
            if ch == "{":
                bracket_count += 1
            elif ch == "}":
                bracket_count -= 1
                if bracket_count == 0:
                    closed = True
                    break
        if not closed:
            line_num = content[:start].count("\n") + 1
            issues.append(
                f"WARNING: Unclosed data reference at line {line_num}"
            )

    # Flag wrong-form data references. These pass YAML parsing and import, then
    # fail at release (or silently pass through as a literal string) because the
    # runtime can't resolve them. The only valid form is ${data['<node>.<field>']}.
    seen = set()
    for pattern, advice in BAD_DATA_REF_PATTERNS:
        for m in pattern.finditer(content):
            snippet = m.group(0)
            line_num = content[:m.start()].count("\n") + 1
            key = (line_num, snippet)
            if key in seen:
                continue
            seen.add(key)
            issues.append(
                f"WARNING: Invalid data reference '{snippet}' at line {line_num}: "
                f"{advice}."
            )

    # Release-time-only wrong forms (unknown-variable rejections). These are
    # ERRORs, not warnings: they pass import but fail release, forcing an
    # edit/re-import cycle.
    for pattern, advice in RELEASE_BAD_REF_PATTERNS:
        for m in pattern.finditer(content):
            snippet = m.group(0)
            line_num = content[:m.start()].count("\n") + 1
            key = (line_num, snippet)
            if key in seen:
                continue
            seen.add(key)
            issues.append(
                f"ERROR: Data reference '{snippet}' at line {line_num} is {advice}"
            )


def _interpolations(text):
    """Return the contents of every ${...} span in a string value.

    Braces are matched (ignoring any inside quotes), so a CEL map literal inside
    the span doesn't end it early. An unclosed span runs to the end of the text.
    """
    spans = []
    start = text.find("${")
    while start != -1:
        depth, i, quote = 0, start + 1, None
        while i < len(text):
            ch = text[i]
            if quote:
                if ch == "\\":
                    i += 1  # an escaped character can't close the quote
                elif ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        spans.append(text[start + 2:i])
        start = text.find("${", i)
    return spans


def _cel_texts(data):
    """Return the CEL text the workflow evaluates, from the parsed YAML.

    That is every ${...} span in a string value, plus the whole value of a
    condition's ``cel_expression``/``expression``, a loop's ``for.input``, and
    a while loop's ``for.cel_condition``/``for.condition``.
    Comments are already gone (yaml.safe_load drops them), and prose outside
    ${...} (a description, an email body) isn't CEL, so neither counts as a
    reference.
    """
    texts = []

    def walk(node, key=None, parent_key=None):
        if isinstance(node, dict):
            for child_key, value in node.items():
                walk(value, child_key, key)
        elif isinstance(node, list):
            for value in node:
                walk(value, key, parent_key)
        elif isinstance(node, str):
            if key in _EXPRESSION_KEYS or (
                parent_key == "for" and key in _LOOP_EXPRESSION_KEYS
            ):
                texts.append(node)
            else:
                texts.extend(_interpolations(node))

    walk(data)
    return texts


_QUOTED_TRIGGER_PATH_RE = re.compile(r"data\[\??\s*['\"](Trigger\.[^'\"]+)['\"]\s*\]")
_BARE_TRIGGER_PATH_RE = re.compile(r"(?<![\w.$'\"\]])(Trigger(?:\.[A-Za-z0-9_#]+)+)(\s*\()?")
_STRING_LITERAL_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")


def _trigger_refs(data):
    """Return the set of (path, called) trigger references the workflow reads.

    ``path`` is the dotted ``Trigger.*`` path. ``called`` is True for a bare
    reference followed by a method call (``Trigger.Case.Alerts.map(...)``); the
    method name is dropped from the path.
    """
    refs = set()
    for text in _cel_texts(data):
        for m in _QUOTED_TRIGGER_PATH_RE.finditer(text):
            refs.add((m.group(1), False))
        # Blank string literals so a quoted mention isn't read as a bare path.
        for m in _BARE_TRIGGER_PATH_RE.finditer(_STRING_LITERAL_RE.sub("''", text)):
            path, called = m.group(1), bool(m.group(2))
            if called:
                path = path.rsplit(".", 1)[0]
            refs.add((path, called))
    return refs


def _validate_ngsiem_trigger_fields(trigger, refs, cel_texts, issues):
    """Flag trigger fields that release rejects on the NG-SIEM Signal trigger.

    Two release-only failures, both caught only here (import and structural
    checks pass):

    1. ``Trigger.Detection.Product`` / ``Trigger.Detection.Description`` resolve on
       the base ``event: Investigatable`` trigger but are rejected on the
       dedicated ``event: Investigatable/NGSIEM`` trigger.
    2. A CEL comparison of an NG-SIEM array field (``SourceIPs``, ``UserNames``,
       etc.) against a string literal (``!= ''``). Those fields are
       ``list(string)``; release rejects the comparison as a type error. Use
       ``.size() > 0`` instead.

    Which namespace the trigger exposes (``Trigger.Category.*`` or
    ``Trigger.Detection.*``) depends on its pin, so that check lives in
    ``_validate_trigger_namespace``. Dotted MITRE paths are covered by
    ``_validate_complex_trigger_fields``.

    Only check when the workflow actually uses the NG-SIEM trigger, so the base-
    ``Investigatable`` (EPP) examples that legitimately use these fields are
    unaffected.
    """
    if not isinstance(trigger, dict) or trigger.get("event") != NGSIEM_EVENT:
        return
    paths = {path for path, _ in refs}
    for field in NGSIEM_REJECTED_TRIGGER_FIELDS:
        if any(p == field or p.startswith(field + ".") for p in paths):
            issues.append(
                f"ERROR: '{field}' does not resolve on the "
                f"'{NGSIEM_EVENT}' trigger — release rejects it as an unknown "
                f"variable. It is available on the base 'event: Investigatable' "
                f"trigger only. On the NG-SIEM trigger the product is fixed "
                f"('NGSIEM'); use a static string instead. See "
                f"references/trigger-types.md."
            )
    if any(_NGSIEM_ARRAY_STRING_CMP_RE.search(text) for text in cel_texts):
        issues.append(
            "ERROR: a CEL expression compares an NG-SIEM array field "
            "(e.g. Trigger.Detection.NGSIEM.SourceIPs) against a string literal "
            "(\"!= ''\" or \"== ''\"). These fields are multivalued "
            "(list(string)), so release rejects the comparison with \"found no "
            "matching overload for '_!=_' applied to '(list(string), string)'\". "
            "Test presence with \".size() > 0\" and index an element with "
            "\"[0]\" (e.g. for a URL or variable value). Array fields: "
            f"{', '.join(NGSIEM_ARRAY_FIELDS)}. See references/trigger-types.md."
        )


def _validate_ondemand_param_refs(trigger, file_path, issues):
    """Flag On demand trigger parameters read with a Trigger. prefix.

    An On demand trigger's parameters are top-level data: ``data['ip']``, not
    ``data['Trigger.ip']``. Confirmed live: the prefixed form imports and passes
    the API dry run, but release fails with only "Workflow has validation errors
    and cannot be enabled".
    """
    if not isinstance(trigger, dict) or trigger.get("type") != "On demand":
        return
    params = trigger.get("parameters")
    props = params.get("properties") if isinstance(params, dict) else None
    if not isinstance(props, dict) or not props:
        return
    with open(file_path, encoding="utf-8") as f:
        content = f.read()
    for name in props:
        if re.search(r"\bTrigger\." + re.escape(str(name)) + r"\b", content):
            issues.append(
                f"ERROR: On demand parameter '{name}' is read as 'Trigger.{name}'. "
                f"On demand parameters have no prefix: use ${{data['{name}']}}. "
                "The prefixed form imports but release fails with \"Workflow has "
                "validation errors and cannot be enabled\"."
            )


# Trigger fields whose catalog type is `complex`: lists of objects. A dotted
# path to a child (Trigger.Case.Alerts.ID) imports and passes the dry run, then
# release rejects it as an unknown variable (confirmed live on Case.Alerts,
# Process.AssociatedFiles, and PhishingEmail.InternetHeaders). Read the list
# with data['...'] and map it: data['Trigger.Case.Alerts'].map(a, a.ID). The
# bare form (Trigger.Case.Alerts.map(...)) fails release too.
#
# Generated from the live search_triggers catalog (242 triggers, 2026-12-09):
# every field that has child `fields`, minus children of another listed field,
# with the leading "Trigger." dropped. Regenerate the same way when triggers
# are added. These are the ~1 paths; the catalog doesn't list the unpinned
# Trigger.Category.* form, so that form isn't checked.
COMPLEX_TRIGGER_FIELDS = frozenset({
    "ActionRequestEvent.ActionRequestCreated.Clarification.Questions",
    "ApplicationAsset.AIUsages.AIUsage",
    "ApplicationAsset.ApplicationAssetDiscovered.CVESummary",
    "ApplicationAsset.ApplicationAssetDiscovered.LibrariesAndVersions",
    "ApplicationAsset.MCPConnections.MCPConnection",
    "ApplicationAsset.MCPServers.MCPServer",
    "ApplicationAsset.ReachableCVEs.ReachableCVE",
    "AssetManagement.NewExternalAsset.Services",
    "AssetManagement.NewExternalService.Service.Applications",
    "AssetManagement.UnmanagedUnsupportedAssetChange.AssetDeviceSlotChange.SlotInfo",
    "AutomatedLead.MitreAttack",
    "Case.Alerts",
    "Case.Comments",
    "Case.CustomFields",
    "Case.Events",
    "Case.Leads",
    "Case.SLAs",
    "CloudRegistrationEvent.AccountHealthEvent.NewIssues",
    "CloudRegistrationEvent.AccountHealthEvent.OldIssues",
    "CloudRisk.Remediations",
    "CloudSecurityAssessment.Configuration.Findings",
    "Detection.CDP.DestinationAssetInsights",
    "Detection.CDP.SourceAssetInsights",
    "Detection.DataProtection.AnomalyIndicators",
    "Detection.DataProtection.ContentPatterns",
    "Detection.DataProtection.DataClassifications",
    "Detection.DataProtection.DataLabels",
    "Detection.DataProtection.Destination.LocalApplicationProcesses",
    "Detection.DataProtection.FileCategoryCounts",
    "Detection.DataProtection.OriginWebLocations",
    "Detection.EPP.GrandParentProcess.AssociatedFiles",
    "Detection.EPP.ParentProcess.AssociatedFiles",
    "Detection.EPP.Process.AssociatedFiles",
    "Detection.MitreAttack",
    "DeviceControlExceptionWarning.ExcludedGroups",
    "DeviceControlExceptionWarning.ExcludedUsers",
    "DeviceControlExceptionWarning.IncludedGroups",
    "DeviceControlExceptionWarning.IncludedUsers",
    "FalconAudit.Detection.CDP.DestinationAssetInsights",
    "FalconAudit.Detection.CDP.SourceAssetInsights",
    "FalconAudit.Detection.EPP.Process.AssociatedFiles",
    "FalconAudit.RTR.SessionEnd.RetrievedFiles",
    "KubernetesAndContainers.ImageAssessment.Vulnerabilities.VulnerabilityDetails",
    "MonitoredEmail.InternetHeaders",
    "PhishingEmail.InternetHeaders",
    "PhishingEmail.MicrosoftO365.InternetHeaders",
    "ReconNotification.EDRs",
    "ServerlessFunctions.Vulnerabilities.Vulnerability",
})


def _complex_field(segments):
    """Return True if these path segments (after 'Trigger.') name a list-of-objects field."""
    return ".".join(segments) in COMPLEX_TRIGGER_FIELDS


def _complex_parent(path):
    """Return the list-of-objects field a dotted trigger path reads into, or None.

    ``Trigger.Case.Alerts.ID`` returns ``Trigger.Case.Alerts``. A ``.#`` right
    after the field is a loop item reference, not a dotted read, so it's skipped.
    """
    segments = path.split(".")[1:]
    for end in range(len(segments) - 1, 0, -1):
        if segments[end] != "#" and _complex_field(segments[:end]):
            return "Trigger." + ".".join(segments[:end])
    return None


def _validate_complex_trigger_fields(trigger, refs, issues):
    """Flag dotted paths into list-of-object trigger fields, and bare list calls.

    ``data['Trigger.Case.Alerts'].map(a, a.ID)`` releases. A dotted path into
    the list (``Trigger.Case.Alerts.ID``) and the bare form with a method call
    (``Trigger.Case.Alerts.map(...)``, ``Trigger.Case.Alerts.size()``) both fail
    release (confirmed live). The Recon EDRs field has its own guard.
    """
    if not isinstance(trigger, dict) or trigger.get("type") != "Signal":
        return
    seen = set()
    for path, called in sorted(refs):
        if path == RECON_EDRS_FIELD or path.startswith(RECON_EDRS_FIELD + "."):
            continue
        if called and _complex_field(path.split(".")[1:]) and path not in seen:
            seen.add(path)
            issues.append(
                f"ERROR: '{path}' is a list of objects, read in the bare form "
                f"with a method call. Release rejects that form (confirmed live). "
                f"Wrap the list as data['{path}'], e.g. "
                f"data['{path}'].map(x, x.<field>) or data['{path}'].size() > 0. "
                f"See references/trigger-types.md."
            )
        parent = _complex_parent(path)
        if parent and parent not in seen:
            seen.add(parent)
            issues.append(
                f"ERROR: '{parent}.<field>' reads into a list of objects. Release "
                f"rejects the dotted path as an unknown variable. Read the list and "
                f"map it: data['{parent}'].map(x, x.<field>), or test it with "
                f"data['{parent}'].exists(x, x.<field> == '...'). See "
                f"references/trigger-types.md."
            )


def _trigger_major(trigger):
    """Return the trigger's pinned major version as an int, or None if unpinned.

    Reads the first number after any range operator, so ``>=1`` and ``^1`` count
    as pinned to major 1 rather than as unpinned. Only ``~<major>`` is tested live.
    """
    m = re.match(r"^[\s~^>=]*(\d+)", str(trigger.get("version_constraint") or ""))
    return int(m.group(1)) if m else None


def _namespace_of(path):
    """Return the namespace segment of a trigger path (Category, Detection, ...)."""
    parts = path.split(".")
    return parts[1] if len(parts) > 2 else None


def _validate_trigger_namespace(trigger, refs, issues):
    """Flag trigger fields read in the namespace the trigger's pin doesn't expose.

    Confirmed live on the NG-SIEM, EPP, Identity, Zero Trust, Case, Workflow
    execution, Audit event, Phishing email, and Host state triggers. Unpinned
    or ~0, the payload is under Trigger.Category.<...>, and any other namespace
    (Trigger.Detection.*, Trigger.ZeroTrust.*, Trigger.Case.*) fails release.
    Pinned to ~1, it is under the event's own namespace and Trigger.Category.*
    fails release. The common fields in COMMON_TRIGGER_FIELDS, and their
    subpaths, resolve either way.
    Every case imports and passes the dry run, then fails release.
    """
    if not isinstance(trigger, dict) or trigger.get("type") != "Signal":
        return
    major = _trigger_major(trigger)
    event = trigger.get("event", "")
    # A common field's subpaths (Trigger.ObservedTime.Hour) resolve like the
    # field itself (confirmed live), so they aren't a namespace. Category is a
    # common field too, but its subpaths are the unpinned payload.
    namespaces = {
        ns for path, _ in refs
        if (ns := _namespace_of(path))
        and (ns == "Category" or f"Trigger.{ns}" not in COMMON_TRIGGER_FIELDS)
    }
    if major and "Category" in namespaces:
        issues.append(
            f"ERROR: The '{event}' trigger is pinned to "
            f"'{trigger.get('version_constraint')}', but the workflow reads "
            f"'Trigger.Category.*' fields. A pinned trigger exposes its event's own "
            f"namespace (e.g. Trigger.Detection.*), and release rejects "
            f"Trigger.Category.* as an unknown variable. Use the paths "
            f"trigger_search.py --fields '{event}' prints, or leave the trigger "
            f"unpinned to keep Trigger.Category.*. See references/trigger-types.md."
        )
    own = sorted(namespaces - {"Category"})
    if not major and own:
        pin = "unpinned" if major is None else f"pinned to '{trigger.get('version_constraint')}'"
        listed = ", ".join(f"Trigger.{ns}.*" for ns in own)
        issues.append(
            f"ERROR: The '{event}' trigger is {pin}, but the workflow reads "
            f"{listed}. Unpinned and ~0 triggers expose only Trigger.Category.* "
            f"and the common fields (Trigger.SourceEventURL, Trigger.ObservedTime, "
            f"...), so release rejects these as unknown variables. Add "
            f"'version_constraint: ~1' to the trigger (keeping these paths), or "
            f"switch them to Trigger.Category.*. See references/trigger-types.md."
        )


def _validate_placeholder_cel(cel_texts, issues):
    """Flag cs.placeholder.new(...) in an expression.

    It releases (confirmed live), so a placeholder condition would ship and
    evaluate to whatever stand-in value it holds.
    """
    if any(PLACEHOLDER_CEL_PATTERN.search(text) for text in cel_texts):
        issues.append(
            "ERROR: The workflow uses cs.placeholder.new(...). It releases, so a "
            "placeholder condition ships unnoticed. Write the real expression."
        )


_HAS_CALL_RE = re.compile(r"(?<![\w.])has\s*\(")


def _has_arguments(text):
    """Yield the argument text of each has(...) call outside a string literal."""
    masked = _STRING_LITERAL_RE.sub(lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + m.group(0)[-1], text)
    for match in _HAS_CALL_RE.finditer(masked):
        depth, i = 1, match.end()
        while i < len(masked) and depth:
            depth += {"(": 1, ")": -1}.get(masked[i], 0)
            i += 1
        if not depth:
            yield text[match.end():i - 1].strip()


def _validate_has_index(cel_texts, issues):
    """Flag has() whose argument ends in an index instead of a field name.

    CEL's has() takes a field selection. has(x[0].SHA256) releases, while
    has(x[0]['SHA256']) and has(data['field']) fail release (confirmed live).
    """
    bad = sorted({arg for text in cel_texts for arg in _has_arguments(text) if arg.endswith("]")})
    for arg in bad:
        issues.append(
            f"ERROR: has({arg}) ends in an index, which fails release: has() needs a "
            "field selection such as has(x[0].name). Use that form, or a null-safe "
            "read like data[?'field'].orValue('') or x[0].name != null."
        )


def _validate_recon_trigger_fields(trigger, refs, issues):
    """Flag exposed data record fields that release rejects on the Recon trigger.

    ``trigger_search.py --fields ReconNotification`` lists ``EDRs`` (a list of
    ``{Email, HostName}``), but release rejects ``EDRs.Email`` and
    ``EDRs.HostName`` as "unknown variable" (confirmed live), and the list is
    partial or missing on many notifications. Only check when the workflow uses
    the Recon notification trigger.
    """
    if not isinstance(trigger, dict) or trigger.get("event") != RECON_EVENT:
        return
    paths = {path for path, _ in refs}
    for field in RECON_REJECTED_EDR_FIELDS:
        if field in paths:
            issues.append(
                f"ERROR: '{field}' is advertised by trigger discovery but "
                f"release rejects it as an unknown variable on the "
                f"'{RECON_EVENT}' trigger. The trigger's exposed data records "
                f"are also partial or missing on many notifications. Read them "
                f"with the Get exposed data records from a Recon notification "
                f"action instead. See references/trigger-types.md."
            )


def _collect_http_actions(data):
    """Map label -> action for every Inline.HTTPRequest, including loop bodies."""
    found = {}
    actions = data.get("actions", {})
    if isinstance(actions, dict):
        found.update({
            label: action for label, action in actions.items()
            if isinstance(action, dict) and action.get("class") == "Inline.HTTPRequest"
        })
    loops = data.get("loops", {})
    if isinstance(loops, dict):
        for loop_def in loops.values():
            if isinstance(loop_def, dict):
                found.update(_collect_http_actions(loop_def))
    return found


def _validate_http_output_schema(data, file_path, issues):
    """Release requires _cs_inline_output_schema to reference HTTP response fields.

    An Inline.HTTPRequest whose response fields are read by a downstream action
    (``${data['<label>.<json.path>']}``) MUST declare a ``_cs_inline_output_schema``
    inside its ``http_transaction`` block. Without it, import and structural
    checks pass but release rejects every body-field reference as "property
    contains unknown variable". Confirmed live; the shipped VirusTotal example
    carries the schema.
    """
    actions = _collect_http_actions(data)
    if not actions:
        return
    try:
        with open(file_path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return
    for label, action in actions.items():
        transaction = action.get("properties", {}).get("http_transaction")
        has_schema = (
            isinstance(transaction, dict)
            and transaction.get("_cs_inline_output_schema")
        )
        if has_schema:
            continue
        # Referenced with a sub-path? (a bare ${data['<label>']} with no field
        # doesn't need a response schema — only field access does, and the
        # built-in outputs every HTTP action has don't either.) Matches the
        # null-safe data[?'...'] form too.
        referenced = any(
            m.group(1) not in HTTP_BUILTIN_OUTPUTS
            for m in re.finditer(
                r"data\[\??'" + re.escape(label) + r"\.([^'.\[]+)[^']*'\]", content
            )
        )
        if referenced:
            issues.append(
                f"ERROR: HTTP action '{label}' has its response fields referenced "
                f"downstream but is missing '_cs_inline_output_schema' in its "
                f"http_transaction. Release rejects the references as unknown "
                f"variables. Add the response JSON-schema string. See "
                f"references/http-actions.md."
            )


def _collect_pinned_action_labels(data):
    """Return the set of action labels that declare a ``version_constraint``.

    Actions live under ``actions:`` but can also nest inside condition branches
    and loops, so walk the whole structure. A real action node is a mapping that
    carries an ``id``; its label is the key that maps to it.
    """
    pinned = set()

    def walk(node):
        if isinstance(node, dict):
            for label, value in node.items():
                if (
                    isinstance(value, dict)
                    and "id" in value
                    and "version_constraint" in value
                ):
                    pinned.add(label)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return pinned


def _validate_pinned_data_paths(data, file_path, issues):
    """Flag long-form namespaced data refs to a PINNED action.

    ``${data['<node>.<namespace>.<field>']}`` releases fine when <node> is
    unpinned, but with a ``version_constraint`` the platform addresses the
    collapsed ``${data['<node>.<field>']}`` output and release rejects the
    namespaced path as an unknown variable (confirmed live, PR #34). Import and
    api_validate both pass, so this only surfaces at release.
    """
    pinned = _collect_pinned_action_labels(data)
    if not pinned:
        return
    try:
        with open(file_path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return
    seen = set()
    for match in re.finditer(r"data\[\??'([^']+)'\]", content):
        path = match.group(1)
        node, _, rest = path.partition(".")
        if node not in pinned or not rest or path in seen:
            continue
        lowered = rest.lower()
        for namespace, collapsed in PINNED_COLLAPSE_NAMESPACES.items():
            if lowered.startswith(namespace + "."):
                seen.add(path)
                issues.append(
                    f"ERROR: '{node}' has version_constraint set but is "
                    f"referenced with the long namespaced path "
                    f"${{data['{path}']}}. A pinned action addresses its "
                    f"collapsed output, so release rejects this as an unknown "
                    f"variable. Drop the '{namespace}' namespace — "
                    f"${{data['{node}.{collapsed}']}}. See "
                    f"references/best-practices.md."
                )
                break


def _collect_declared_variables(data):
    """Collect every WorkflowCustomVariable name the workflow declares.

    A custom variable becomes real in one of two ways: a ``CreateVariable``
    action declares it under ``properties.variable_schema.properties`` (its keys
    are the names), or any action sets it through a ``properties.WorkflowCustomVariable``
    block (its keys are the names). Recurses into loops so a variable created
    inside a sub-model still counts.
    """
    declared = set()

    def _scan(section):
        if not isinstance(section, dict):
            return
        for action in section.values():
            if not isinstance(action, dict):
                continue
            props = action.get("properties", {})
            if isinstance(props, dict):
                schema = props.get("variable_schema", {})
                if isinstance(schema, dict):
                    schema_props = schema.get("properties", {})
                    if isinstance(schema_props, dict):
                        declared.update(schema_props.keys())
                setter = props.get("WorkflowCustomVariable", {})
                if isinstance(setter, dict):
                    declared.update(setter.keys())

    _scan(data.get("actions", {}))
    loops = data.get("loops", {})
    if isinstance(loops, dict):
        for loop_def in loops.values():
            if isinstance(loop_def, dict):
                declared.update(_collect_declared_variables(loop_def))
    return declared


def _validate_custom_variable_refs(data, file_path, issues):
    """Flag ``WorkflowCustomVariable.<name>`` references to undeclared variables.

    A reference to a custom variable that no ``CreateVariable``/``UpdateVariable``
    declares imports and api_validates fine, then fails at release with
    ``property "..." contains unknown variable "WorkflowCustomVariable.<name>"``.
    Declared names come from the parsed workflow; references are found by scanning
    the raw file, which catches every form uniformly: ``${data['WorkflowCustomVariable.x']}``,
    ``${{WorkflowCustomVariable.x}}``, a bare ``WorkflowCustomVariable.x`` in a
    condition expression or loop ``for.input``, and loop-item ``WorkflowCustomVariable.x.#``
    (the name is the first segment). The pattern only matches dotted references, so
    a ``WorkflowCustomVariable:`` setter block or a ``variable_schema`` declaration
    is never mistaken for a reference.

    A name segment may itself contain a hyphen (e.g. ``resolved-user-id``) — but
    a hyphen only extends the match when
    the character right after it is a letter or underscore, not a digit. This
    keeps a declared name like ``retries`` from swallowing an adjacent, unspaced
    CEL subtraction (a bare ``WorkflowCustomVariable.retries-1``, i.e. "retries
    minus 1") into one bogus token ``retries-1``. The one accepted trade-off: a
    declared name whose segment starts with a digit right after a hyphen (e.g.
    ``retry-1-status``) still truncates at the hyphen — narrower than fully
    permissive, but far rarer than the arithmetic case it guards against.
    """
    try:
        with open(file_path, encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return
    referenced = {
        m.group(1)
        for m in re.finditer(r"WorkflowCustomVariable\.(\w+(?:-[A-Za-z_]\w*)*)", content)
    }
    if not referenced:
        return
    declared = _collect_declared_variables(data)
    for name in sorted(referenced - declared):
        issues.append(
            f"ERROR: reference to undefined WorkflowCustomVariable '{name}' — "
            f"declare it in a CreateVariable action's variable_schema (or set it "
            f"via UpdateVariable) before referencing it, or reference a prior "
            f"action's output directly (e.g. ${{data['<Action>.results'][0].<field>}}). "
            f"Release rejects an undeclared variable as an unknown variable. "
            f"Declared: {sorted(declared)}."
        )


def _validate_top_level_shape(data, issues):
    """Flag off-schema top-level keys and a missing ``actions:`` section.

    A Fusion workflow nests its steps under ``actions:`` (plus optional
    ``conditions:``/``loops:``). A weaker model sometimes invents a different
    graph shape — ``nodes``/``edges``, ``steps``/``outputs``, or the action
    labels dumped straight at the top level with no ``actions:`` wrapper. Every
    downstream check reads ``data.get("actions", {})``, finds nothing, and
    passes trivially, so the file validates clean and then fails at import or
    release. Catch it here: any top-level key outside the known schema is an
    error, and a workflow whose trigger fans out to actions must actually define
    an ``actions:`` section.
    """
    unknown = [k for k in data if k not in ALLOWED_TOP_LEVEL_KEYS]
    if unknown:
        issues.append(
            f"ERROR: Unknown top-level key(s): {', '.join(sorted(unknown))}. A "
            f"workflow's steps go under 'actions:' (with optional 'conditions:' "
            f"and 'loops:'), not under invented keys like 'nodes'/'edges'/"
            f"'steps', and action labels must be nested inside 'actions:', not "
            f"placed at the top level. Allowed top-level keys: "
            f"{', '.join(sorted(ALLOWED_TOP_LEVEL_KEYS))}."
        )
    trigger = data.get("trigger", {})
    trigger_targets = trigger.get("next") if isinstance(trigger, dict) else None
    has_node_section = any(
        isinstance(data.get(section), dict)
        for section in ("actions", "conditions", "loops")
    )
    if trigger_targets and not has_node_section:
        issues.append(
            "ERROR: The trigger points at a node via 'next:', but the workflow "
            "defines no 'actions:' (or 'conditions:'/'loops:') section. Nest "
            "every action node under a top-level 'actions:' mapping."
        )


def _validate_fake_variable_emails(data, issues):
    """Flag a fabricated ``@example.com``-style email seeded into a WorkflowCustomVariable
    (a ``CreateVariable`` schema ``default`` or an ``UpdateVariable`` setter value).
    Routed through a variable it dead-ends at runtime like a hardcoded recipient, but
    referencing it in a Send email ``to:`` hides it from the recipient check. Recurses
    into loops."""

    def _check(name, value):
        if isinstance(value, str) and FAKE_EMAIL_DOMAIN_PATTERN.search(value):
            issues.append(
                f"ERROR: WorkflowCustomVariable '{name}' is seeded with a placeholder "
                f"email '{value}'. It dead-ends at runtime (no CID delivers to "
                f"example.com/yourcompany.com-style domains) and, referenced in a Send "
                f"email 'to:', slips past the recipient check. Leave it without a "
                f"hardcoded default (set it in the console or from a trigger parameter), "
                f"or use a real CID-approved address."
            )

    actions = data.get("actions")
    if isinstance(actions, dict):
        for action in actions.values():
            props = action.get("properties", {}) if isinstance(action, dict) else {}
            if not isinstance(props, dict):
                continue
            schema = props.get("variable_schema")
            schema_props = schema.get("properties", {}) if isinstance(schema, dict) else {}
            if isinstance(schema_props, dict):
                for name, spec in schema_props.items():
                    if isinstance(spec, dict):
                        _check(name, spec.get("default"))
            setter = props.get("WorkflowCustomVariable")
            if isinstance(setter, dict):
                for name, value in setter.items():
                    _check(name, value)
    loops = data.get("loops")
    if isinstance(loops, dict):
        for loop_def in loops.values():
            if isinstance(loop_def, dict):
                _validate_fake_variable_emails(loop_def, issues)


def _validate_trigger(trigger, issues):
    """Validate the trigger block: type, event, schedule, parameters, next."""
    if not isinstance(trigger, dict):
        return
    trigger_type = trigger.get("type")
    if not trigger_type:
        issues.append(
            "ERROR: Trigger is missing a 'type'. "
            f"Must be one of: {', '.join(sorted(VALID_TRIGGER_TYPES))}"
        )
    elif trigger_type == LOOP_ONLY_TRIGGER_TYPE:
        issues.append(SUBMODEL_TRIGGER_ERROR)
    elif trigger_type not in VALID_TRIGGER_TYPES:
        issues.append(
            f"ERROR: Invalid trigger type '{trigger_type}'. "
            f"Must be one of: {', '.join(sorted(VALID_TRIGGER_TYPES))}"
        )
    # Signal triggers must name their event source in an 'event' field (the
    # trigger category, e.g. 'Investigatable/NGSIEM'). Without it the import
    # API fails with code 2003 "unknown trigger event named ". Discover the
    # value with trigger_search.py.
    if trigger_type == "Signal" and not trigger.get("event"):
        issues.append(
            "ERROR: Signal trigger is missing an 'event' field (the trigger "
            "category, e.g. 'Investigatable/NGSIEM'). Import fails without it. "
            "Discover the value with trigger_search.py."
        )

    # Scheduled triggers also require an 'event' field naming the trigger
    # category, which is 'Schedule'. Without it the import API fails the same
    # way as Signal — code 2003 "unknown trigger event named " on the trigger
    # node — even though a 'schedule:' block with cron/timezone is present.
    if trigger_type == "Scheduled" and not trigger.get("event"):
        issues.append(
            "ERROR: Scheduled trigger is missing an 'event' field. Set "
            "'event: Schedule' (the trigger category). Import fails without it "
            "with code 2003 'unknown trigger event named '. The cron and "
            "timezone go in the 'schedule:' block; the 'event' is separate."
        )

    # The Scheduled 'schedule' block's cron/timezone fields are named
    # 'time_cycle' and 'tz', NOT 'cron'/'timezone'. The wrong names import
    # cleanly but fail at release with "missing timer_event_definition or
    # schedule parameters for trigger" (confirmed live). A standalone
    # Scheduled workflow with no 'schedule:' block also has validation
    # errors and won't release (confirmed live). Foundry apps can leave the
    # block out of a template, but that's foundry-skills territory.
    schedule = trigger.get("schedule")
    if trigger_type == "Scheduled" and not isinstance(schedule, dict):
        issues.append(
            "ERROR: Scheduled trigger has no 'schedule:' block. It imports, "
            "then fails release. Add 'schedule:' with 'time_cycle' (the cron "
            "expression), 'tz', 'start_date', 'end_date', and "
            "'skip_concurrent'. See references/trigger-types.md."
        )
    if isinstance(schedule, dict):
        for key in ("start_date", "end_date"):
            value = schedule.get(key)
            if value and not SCHEDULE_DATE_PATTERN.match(str(value)):
                issues.append(
                    f"ERROR: Scheduled trigger's '{key}: {value}' isn't in "
                    f"the MM-DD-YYYY form console exports use (e.g. "
                    f"'10-23-2026'). Other forms, such as '2027-01-01', fail "
                    f"release. Leave it as \"\" unless bounding the schedule."
                )
        if "cron" in schedule and "time_cycle" not in schedule:
            issues.append(
                "ERROR: Scheduled trigger's schedule uses 'cron:' — the release "
                "field is 'time_cycle:'. 'cron' imports but fails release with "
                "'missing timer_event_definition or schedule parameters'. Rename "
                "'cron' to 'time_cycle'."
            )
        if "timezone" in schedule and "tz" not in schedule:
            issues.append(
                "ERROR: Scheduled trigger's schedule uses 'timezone:' — the "
                "release field is 'tz:'. Rename 'timezone' to 'tz' (e.g. "
                "'tz: Etc/UTC')."
            )
        if "time_cycle" not in schedule:
            issues.append(
                "ERROR: Scheduled trigger's schedule block has no 'time_cycle' "
                "(the cron expression, e.g. '0 */6 * * *'). Release fails "
                "without it. See references/trigger-types.md."
            )

    # Signal triggers fire from an event and carry no caller-supplied input,
    # so a 'parameters' schema on them is invalid: any field it declares
    # becomes an undefined variable at release ("Signal triggers do not
    # support parameters"). Only On demand triggers take input parameters.
    if trigger_type == "Signal" and trigger.get("parameters"):
        issues.append(
            "ERROR: Signal trigger has a 'parameters' schema. Signal "
            "triggers fire from an event and take no input parameters — the "
            "fields it declares become undefined variables at release. Move "
            "runtime inputs to WorkflowCustomVariable/CreateVariable actions, "
            "or use an On demand trigger if the workflow needs caller inputs."
        )

    # A scalar `trigger.next: Target` parses locally but the import API
    # rejects the file with "import file must be a valid YAML file". Every
    # valid workflow uses list form under the trigger.
    trigger_next = trigger.get("next")
    if isinstance(trigger_next, str):
        issues.append(
            f"ERROR: Trigger has a scalar 'next: {trigger_next}'. The import "
            f"API requires list form — write 'next:' with a '- {trigger_next}' "
            f"item beneath it. A scalar value is rejected at import as "
            f"\"import file must be a valid YAML file\"."
        )


def structural_check(file_path):
    """
    Validate YAML structure against workflow schema rules.
    Returns list of issue strings. Empty list means all checks passed.
    """
    issues = []

    try:
        with open(file_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        return [f"ERROR: YAML parse error: {exc}"]

    if not isinstance(data, dict):
        return ["ERROR: YAML did not parse as a dictionary"]

    _validate_top_level_shape(data, issues)

    trigger = data.get("trigger", {})
    _validate_trigger(trigger, issues)

    all_labels = _collect_node_labels(data)

    actions = data.get("actions", {})
    if isinstance(actions, dict):
        for label, action in actions.items():
            _validate_action(label, action, issues)
            _validate_next_refs(label, action, all_labels, issues)

    _validate_conditions(data.get("conditions", {}), issues)
    _validate_loops(data, trigger, all_labels, issues)
    _validate_reachability(data, trigger, issues)
    _validate_data_refs(file_path, issues)
    _validate_http_output_schema(data, file_path, issues)
    cel_texts = _cel_texts(data)
    refs = _trigger_refs(data)
    _validate_ngsiem_trigger_fields(trigger, refs, cel_texts, issues)
    _validate_trigger_namespace(trigger, refs, issues)
    _validate_complex_trigger_fields(trigger, refs, issues)
    _validate_placeholder_cel(cel_texts, issues)
    _validate_has_index(cel_texts, issues)
    _validate_recon_trigger_fields(trigger, refs, issues)
    _validate_ondemand_param_refs(trigger, file_path, issues)
    _validate_pinned_data_paths(data, file_path, issues)
    _validate_custom_variable_refs(data, file_path, issues)
    _validate_fake_variable_emails(data, issues)

    return issues


def api_validate(file_path):
    """
    Validate via the CrowdStrike import API with validate_only=true.
    Returns (success: bool, message: str).
    """
    try:
        client = get_client()
        resp = client.import_definition(data_file=file_path, validate_only=True)
        body = resp["body"]
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg
        # The import API reports schema/trigger/graph problems as a 200 with an
        # empty top-level `errors` list but a non-empty `validation_errors` array
        # INSIDE each resource — e.g. a Scheduled trigger missing `event:` comes
        # back as resources[0].validation_errors = [{code: 2003, message:
        # "unknown trigger event named ", node_id: "trigger"}]. Release then
        # rejects the same file. Surface these so the dry-run matches release.
        resource_errors = []
        for resource in body.get("resources", []):
            if not isinstance(resource, dict):
                continue
            for verr in resource.get("validation_errors", []) or []:
                message = verr.get("message", "").strip() or f"code {verr.get('code')}"
                node = verr.get("node_id")
                resource_errors.append(f"{message} (node: {node})" if node else message)
        if resource_errors:
            return False, "; ".join(resource_errors)
        if resp["status_code"] not in (200, 201):
            return False, f"API returned status {resp['status_code']}"
        return True, "OK"
    except (ConnectionError, RuntimeError, OSError) as exc:
        return False, str(exc)


def validate_file(file_path, preflight_only=False):
    """
    Validate a single file. Returns (passed: bool, messages: list[str]).
    """
    messages = []

    # Pre-flight
    issues = preflight_check(file_path)
    has_errors = any(i.startswith("ERROR") for i in issues)
    messages.extend(issues)

    if has_errors:
        messages.append("Pre-flight FAILED — fix errors above before structural validation")
        return False, messages

    if not issues:
        messages.append("Pre-flight passed")

    # Structural validation
    struct_issues = structural_check(file_path)
    struct_errors = any(i.startswith("ERROR") for i in struct_issues)
    messages.extend(struct_issues)

    if struct_errors:
        messages.append("Structural validation FAILED — fix errors above before API validation")
        return False, messages

    if not struct_issues:
        messages.append("Structural validation passed")

    if preflight_only:
        return True, messages

    # API validation
    ok, msg = api_validate(file_path)
    if ok:
        messages.append("API validation passed")
    else:
        messages.append(f"API validation FAILED: {msg}")

    return ok, messages


def main():
    """CLI entry point for workflow validation."""
    parser = argparse.ArgumentParser(description="Validate Fusion workflow YAML files")
    parser.add_argument("files", nargs="+", metavar="FILE", help="YAML file(s) to validate")
    parser.add_argument("--preflight-only", action="store_true", help="Skip API validation")
    args = parser.parse_args()

    all_passed = True
    for fp in args.files:
        print(f"\n  {os.path.basename(fp)}")
        passed, messages = validate_file(fp, preflight_only=args.preflight_only)
        for m in messages:
            prefix = "    \u2713" if not m.startswith(("ERROR", "WARNING")) and "FAILED" not in m else "    \u2717"
            print(f"{prefix} {m}")
        if not passed:
            all_passed = False
        print()

    if all_passed:
        print("All files passed validation.")
    else:
        print("Some files failed validation.")
        sys.exit(1)


if __name__ == "__main__":
    main()
