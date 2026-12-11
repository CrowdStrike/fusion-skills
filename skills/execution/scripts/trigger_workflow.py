"""
Trigger a CrowdStrike Fusion workflow and optionally wait for results.

Executes an on-demand workflow by definition ID, passing parameters either as a
JSON string (--params) or via interactive prompts derived from the workflow's
parameter schema. With --wait, polls until the execution reaches a terminal
state.

Usage:
    python trigger_workflow.py --id <def_id> --params '{"device_id":"abc123"}'
    python trigger_workflow.py --id <def_id>                     # Interactive parameter prompt
    python trigger_workflow.py --id <def_id> --params '{}' --wait --timeout 120
    python trigger_workflow.py --id <def_id> --autofill --email me@example.com --wait
"""

import argparse
import json
import time
import sys
import os

# Add the shared common/scripts directory (two levels up) to sys.path so the
# auth module resolves no matter where this script is launched from.
sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.realpath(__file__)),
        "..", "..", "..", "common", "scripts",
    ),
)
import _bootstrap  # pylint: disable=wrong-import-position
_bootstrap.ensure_deps(__file__)  # re-exec via managed venv if deps are missing
from auth import get_client, raise_for_api_error, raise_if_timed_out, RequestTimedOut  # pylint: disable=wrong-import-position

# fetch_results and TERMINAL_STATUSES live alongside this script.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from get_execution_results import (  # pylint: disable=wrong-import-position
    fetch_results, normalize_status, summarize, TERMINAL_STATUSES, SUCCESS_STATUSES,
)

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def get_workflow_params_schema(definition_id):
    """Fetch the parameter schema for a workflow definition."""
    try:
        client = get_client()
        resp = client.search_definitions(filter=f"id:'{definition_id}'")
        body = resp["body"]
        resources = body.get("resources", [])
        if not resources:
            return None
        trigger = resources[0].get("trigger", {})
        return trigger.get("parameters", {}).get("properties", {})
    except (ConnectionError, RuntimeError, OSError):
        return None


def get_trigger_parameters(definition_id):
    """
    Fetch the full On-demand parameter schema (properties AND required list).

    Returns a (properties, required) tuple. Unlike get_workflow_params_schema,
    which returns only the properties for interactive prompting, this exposes the
    JSON-schema `required` array so callers can autofill the mandatory inputs a
    workflow will reject an execution for if omitted.

    Raises RuntimeError on an API error: an empty schema would make --autofill
    silently fill nothing and the execution fail input validation.
    """
    client = get_client()
    resp = client.search_definitions(filter=f"id:'{definition_id}'")
    raise_for_api_error(resp, "Fetching the workflow's trigger parameters")
    resources = resp["body"].get("resources", [])
    if not resources:
        return {}, []
    params = resources[0].get("trigger", {}).get("parameters", {})
    return params.get("properties", {}) or {}, params.get("required", []) or []


def heuristic_value(field_name, field_schema):
    """
    Derive a schema-valid placeholder value for a required parameter.

    Used by autofill_params to satisfy a workflow's required On-demand inputs
    when no explicit override is supplied. The goal is a value that (a) matches
    the declared JSON-schema type so input validation passes, and (b) is
    semantically plausible for common indicator field names so an enrichment
    workflow has something real to act on. Explicit overrides always win over
    these guesses — see autofill_params.
    """
    ftype = (field_schema or {}).get("type", "string")

    # Non-string types get a minimal schema-valid value regardless of name.
    non_string = {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}
    if ftype in non_string:
        return non_string[ftype]

    # String-typed: guess by field name so indicator enrichment gets real input.
    name = field_name.lower()
    # Ordered (substring, value) pairs; first match wins.
    guesses = [
        ("email", "verify@example.com"),
        ("ip", "185.220.101.1"),   # a Tor exit node — returns a real VirusTotal verdict
        ("domain", "example.com"),
        ("url", "https://example.com"),
        ("sha256", "275a021bbfb6489e54d471899f7db9d1663fc695ec2fe2a2c4538aabf651fd0f"),  # EICAR test-file SHA-256
        ("hash", "44d88612fea8a8f36de82e1278abb02f"),
    ]
    for needle, value in guesses:
        if needle in name:
            return value
    return "test"


def autofill_params(params, properties, required, overrides=None):
    """
    Fill any required parameters missing from `params`.

    Precedence for each missing required field: an explicit override (from the
    caller) first, then a name/type heuristic. Fields already present in `params`
    are left untouched. Returns a new merged dict; does not mutate the input.
    """
    merged = dict(params or {})
    overrides = overrides or {}
    for name in required:
        if name in merged:
            continue
        if name in overrides:
            merged[name] = overrides[name]
        else:
            merged[name] = heuristic_value(name, (properties or {}).get(name, {}))
    return merged


def prompt_for_params(schema):
    """Interactively prompt the user for each parameter."""
    params = {}
    if not schema:
        print("  No parameter schema found. Enter JSON manually:")
        raw = input("  > ")
        return json.loads(raw) if raw.strip() else {}

    print("\n  Enter parameter values (leave blank for optional fields):\n")
    for field_name, field_schema in schema.items():
        title = field_schema.get("title", field_name)
        ftype = field_schema.get("type", "string")
        desc = field_schema.get("description", "")
        prompt_text = f"  {title} ({ftype})"
        if desc:
            prompt_text += f" — {desc}"
        prompt_text += ": "

        value = input(prompt_text)
        if not value:
            continue

        # Type coercion
        if ftype == "integer":
            value = int(value)
        elif ftype == "boolean":
            value = value.lower() in ("true", "1", "yes")
        elif ftype == "array":
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                # Treat as comma-separated strings
                value = [v.strip() for v in value.split(",")]
        elif ftype == "object":
            value = json.loads(value)

        params[field_name] = value

    return params


def execute_workflow(definition_id, params, depth=1):
    """
    Execute a workflow. Returns (success, execution_id, response_body).

    Raises RequestTimedOut when the execute request timed out, since the run
    may have started anyway.
    """
    try:
        client = get_client()
        resp = client.execute(
            definition_id=[definition_id],
            depth=depth,
            body=params,
        )
        raise_if_timed_out(resp)
        body = resp["body"]
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, None, msg

        resources = body.get("resources", [])
        # The execute endpoint returns resources as a list of bare execution-ID
        # strings, not objects. Handle both shapes defensively.
        exec_id = None
        if resources:
            first = resources[0]
            exec_id = first if isinstance(first, str) else first.get("id")
        return True, exec_id, body
    except (ConnectionError, RuntimeError, OSError) as exc:
        return False, None, str(exc)


def poll_results(execution_id, timeout=120, interval=5, stream=None):
    """
    Poll for execution results until a terminal state or timeout.

    Delegates the single-fetch + envelope parsing to fetch_results so this
    script and get_execution_results.py stay in sync on the API response shape.
    Progress goes to ``stream`` (stdout by default; stderr under --json so
    stdout stays parseable). Returns the result dict or None on timeout.
    """
    stream = stream or sys.stdout
    start = time.time()
    print(f"\n  Polling for results (timeout: {timeout}s)...", file=stream)
    while time.time() - start < timeout:
        ok, msg, result = fetch_results(execution_id)
        if ok and result:
            status = result.get("status", "")
            if normalize_status(status) in TERMINAL_STATUSES:
                return result
            print(f"    Status: {status} ({int(time.time() - start)}s elapsed)", file=stream)
        else:
            print(f"    Poll error: {msg}", file=stream)
        time.sleep(interval)

    print(f"  Timeout after {timeout}s — execution may still be running.", file=stream)
    return None


def report_result(result, as_json):
    """Print a terminal execution result; exit 1 unless the run succeeded."""
    status = result.get("status", "?")
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"\n  Execution {status}")
        for line in summarize(result):
            print(line)
    if normalize_status(status) not in SUCCESS_STATUSES:
        sys.exit(1)


def _gather_params(args):
    """Build the execution parameters from --params, --autofill, or prompts."""
    # Get parameters
    if args.params:
        params = json.loads(args.params)
    elif args.autofill:
        # --autofill is non-interactive: start empty and let autofill (below)
        # populate the required inputs. Do NOT drop into the interactive prompt.
        params = {}
    else:
        # Interactive mode
        schema = get_workflow_params_schema(args.id)
        params = prompt_for_params(schema)

    # Autofill required params the caller did not supply. Used by the verify
    # harness so an On-demand workflow with required inputs (e.g. ip,
    # notify_email) is not rejected at input validation before any action runs.
    if args.autofill:
        try:
            properties, required = get_trigger_parameters(args.id)
        except (ConnectionError, RuntimeError, OSError) as exc:
            print(f"\n  ERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        overrides = {}
        if args.email:
            overrides = {n: args.email for n in required
                         if "email" in n.lower()}
        params = autofill_params(params, properties, required, overrides)
    return params


def main():
    """CLI entry point for workflow execution."""
    parser = argparse.ArgumentParser(description="Trigger a Fusion workflow")
    parser.add_argument("--id", required=True, metavar="DEF_ID", help="Workflow definition ID")
    parser.add_argument("--params", metavar="JSON", help="Execution parameters as JSON string")
    parser.add_argument("--autofill", action="store_true",
                        help="Fill any required trigger params missing from --params "
                             "using name/type heuristics (non-interactive verification)")
    parser.add_argument("--email", metavar="ADDR",
                        help="Override value for email-type required params when --autofill is set")
    parser.add_argument("--wait", action="store_true", help="Poll for execution results")
    parser.add_argument("--timeout", type=int, default=120, help="Poll timeout in seconds (default: 120)")
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    args = parser.parse_args()
    # The interactive prompt writes to stdout and waits on stdin, which would
    # corrupt the JSON document and hang a non-interactive caller.
    if args.json and args.params is None and not args.autofill:
        parser.error("--json can't prompt for parameters; pass --params "
                     "(use --params '{}' for none) or --autofill")

    params = _gather_params(args)

    # Under --json, progress goes to stderr so stdout is a single JSON document.
    log = sys.stderr if args.json else sys.stdout
    print(f"\n  Executing workflow {args.id}", file=log)
    print(f"  Parameters: {json.dumps(params, indent=2)}", file=log)

    try:
        ok, exec_id, resp = execute_workflow(args.id, params)
    except RequestTimedOut as exc:
        msg = (f"the execute request timed out ({exc}), so the run may have started. "
               "Don't run it again: check the workflow's executions in the Falcon "
               "console first.")
        print(f"\n  Execution UNKNOWN: {msg}", file=log)
        if args.json:
            print(json.dumps({"definition_id": args.id, "status": "unknown",
                              "message": msg}, indent=2))
        sys.exit(1)

    if not ok or not exec_id:
        reason = (str(resp) if not ok else
                  "the API accepted the request but returned no execution ID.")
        print(f"\n  Execution FAILED: {reason}", file=log)
        if args.json:
            print(json.dumps({"definition_id": args.id, "status": "error",
                              "message": reason}, indent=2))
        sys.exit(1)

    print(f"  Execution ID: {exec_id}", file=log)

    if args.json and not args.wait:
        print(json.dumps(resp, indent=2))
        return

    # Poll for results
    if args.wait:
        result = poll_results(exec_id, timeout=args.timeout, stream=log)
        if result:
            report_result(result, args.json)
        else:
            print("  No results returned within timeout.", file=log)
            if args.json:
                print(json.dumps({"execution_id": exec_id, "status": "timeout"}, indent=2))
            sys.exit(1)
    elif not args.wait:
        print("\n  Execution submitted. Use --wait to poll for results.")


if __name__ == "__main__":
    main()
