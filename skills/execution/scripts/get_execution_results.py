"""
Fetch results for a CrowdStrike Fusion workflow execution.

Given an execution ID (returned by trigger_workflow.py), retrieve the current
status of that execution and of each action it ran. This performs a single
fetch. Use monitor_execution.py to poll until the execution reaches a terminal
state.

The record has no top-level output. Each action's output is in
activities[].result, and a failed action carries activities[].error_code and
activities[].error_message. A workflow that declares output_fields also
returns output_data.

Usage:
    python get_execution_results.py --execution-id <exec_id>
    python get_execution_results.py --execution-id <exec_id> --json
"""

import argparse
import json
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
from auth import get_client  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Terminal statuses of the execution-results API's top-level `status`, matched
# case-insensitively after removing spaces (normalize_status). Live, a run
# ends "Completed" or "Failed", and a canceled run also reads "Failed" here
# (its canceled action carries error_code 499). The docs list the workflow
# statuses as Completed, Failed, In progress, and Action required. "Action
# required" is terminal for polling: it waits on human input and won't
# progress on its own. "Succeeded", "Canceled", and "NonRecoverable" are
# values of the execution search filter and the execution log, kept here in
# case a results record ever reports one.
TERMINAL_STATUSES = {"succeeded", "completed", "failed", "canceled", "nonrecoverable", "actionrequired"}
SUCCESS_STATUSES = {"succeeded", "completed"}


def normalize_status(status):
    """Lower-case a status and drop spaces, so "Action required" and
    "ActionRequired" compare equal."""
    return str(status or "").replace(" ", "").lower()


def summarize(result):
    """Return printable lines for an execution record: each failed action's
    error, and the workflow's output_data when it has any."""
    lines = []
    for act in result.get("activities") or []:
        if act.get("error_code") or act.get("error_message"):
            name = act.get("name") or act.get("node_id") or "?"
            code = act.get("error_code", "")
            lines.append(f"  Failed action: {name} ({act.get('status', '?')}, "
                         f"error {code}): {act.get('error_message', '')}")
    output = result.get("output_data")
    if output:
        lines.append(f"  Output data:\n{json.dumps(output, indent=4)}")
    # A run still in progress, or paused at a human-input step, has no error to
    # find yet, so the debugging hint is only for a failed run.
    if not lines and normalize_status(result.get("status")) == "failed":
        lines.append("  No action reported an error. Run with --json and read "
                     "activities[].status and activities[].result.")
    return lines


def fetch_results(execution_id):
    """
    Fetch the result record for a single execution ID.

    FalconPy returns the standard {body: {resources: [...], errors: [...]}}
    envelope. The execution-results endpoint puts the execution record (status,
    activities, and output_data when declared) in resources[0]. Returns
    (success, message, result_dict).
    """
    try:
        client = get_client()
        resp = client.execution_results(ids=execution_id)
        body = resp["body"]
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg, None

        resources = body.get("resources", [])
        if not resources:
            return False, "No execution record found for that ID", None
        return True, "OK", resources[0]
    except (ConnectionError, RuntimeError, OSError) as exc:
        return False, str(exc), None


def main():
    """CLI entry point for fetching execution results."""
    parser = argparse.ArgumentParser(
        description="Fetch results for a Fusion workflow execution"
    )
    parser.add_argument(
        "--execution-id", required=True, metavar="EXEC_ID",
        help="Workflow execution ID to fetch results for",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Machine-readable JSON output",
    )
    args = parser.parse_args()

    ok, msg, result = fetch_results(args.execution_id)

    if not ok:
        if args.json:
            print(json.dumps({"execution_id": args.execution_id, "error": msg}, indent=2))
        else:
            print(f"\n  Could not fetch results: {msg}\n", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(result, indent=2))
        return

    status = result.get("status", "?")
    print(f"\n  Execution {args.execution_id}")
    print(f"  Status: {status}")
    for line in summarize(result):
        print(line)


if __name__ == "__main__":
    main()
