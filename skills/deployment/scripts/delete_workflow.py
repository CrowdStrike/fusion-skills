"""
Delete a CrowdStrike Fusion workflow definition.

Removes a workflow definition from the CID via the Workflows delete endpoint
(FalconPy ``delete_definitions`` / ``WorkflowDefinitionsDelete``). Use this to
clean up test, duplicate, or throwaway workflows. Deletion is permanent.

This is the supported removal path — a clean delete of a whole definition. It is
NOT a way to hand-patch a broken release: never reach for the raw
``update_definition`` API to edit a deployed workflow in place. To change a
workflow, fix the source YAML and re-import.

Usage:
    python delete_workflow.py --id <def_id>              # Delete by definition ID
    python delete_workflow.py --id <id1> --id <id2>      # Delete several by ID
    python delete_workflow.py --name "My Workflow"       # Delete by exact name
    python delete_workflow.py --id <def_id> --json --yes # Machine-readable (--json needs --yes)
    python delete_workflow.py --name "Probe" --yes       # Skip the confirmation prompt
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
from auth import get_client, raise_for_api_error, raise_if_timed_out, RequestTimedOut  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def resolve_names_to_ids(names):
    """Resolve exact workflow names to definition IDs.

    Returns (id_map, missing) where id_map is {name: [ids]} for names that
    matched at least one definition, and missing is the list of names with no
    match. Name matching is exact, including case: "Probe" and "probe" may be
    different workflows, and a delete should never take out the wrong one.
    """
    client = get_client()
    all_defs = []
    offset = 0
    limit = 100
    while True:
        resp = client.search_definitions(limit=limit, offset=offset)
        raise_for_api_error(resp, "Listing workflow definitions")
        resources = resp["body"].get("resources", [])
        if not resources:
            break
        all_defs.extend(resources)
        meta = resp["body"].get("meta", {}).get("pagination", {})
        offset += len(resources)
        if offset >= meta.get("total", 0):
            break

    id_map = {}
    missing = []
    for name in names:
        matches = [d.get("id") for d in all_defs if d.get("name") == name]
        if matches:
            id_map[name] = matches
        else:
            missing.append(name)
    return id_map, missing


TIMEOUT_MESSAGE = (
    "the delete request timed out for {ids}, so they may or may not be deleted. "
    "Check with query_workflows.py --search before deleting again."
)


def delete_definitions(ids):
    """Delete workflow definitions by ID.

    Calls the Workflows delete endpoint. FalconPy returns the standard
    {body: {resources: [...], errors: [...]}} envelope. On success ``resources``
    lists the deleted IDs. On an error the API deletes nothing, even though
    ``resources`` still echoes every requested ID (verified live: one stale ID
    fails the whole batch with a 404 "definition with id ... not found", and
    the other IDs survive), so a failed call returns an empty list. Returns
    (success, message, deleted_ids, errors), where errors is the API's error
    list (or a synthesized one for a transport failure). Raises RequestTimedOut
    when the delete request timed out, since the delete may have gone through.
    """
    try:
        client = get_client()
        resp = client.delete_definitions(ids=ids)
        raise_if_timed_out(resp)
        status = resp.get("status_code")
        body = resp["body"]
        errors = body.get("errors") or []
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg, [], errors
        if status and status >= 400:
            msg = f"API returned status {status}"
            return False, msg, [], [{"code": status, "message": msg}]
        return True, "OK", body.get("resources") or [], []
    except (ConnectionError, RuntimeError, OSError) as exc:
        return False, str(exc), [], [{"message": str(exc)}]


def only_not_found(errors):
    """True when every batch error is the API's "definition ... not found"."""
    return bool(errors) and all(
        e.get("code") == 404 and "not found" in str(e.get("message", "")).lower()
        for e in errors
    )


def delete_each(ids):
    """Delete IDs one at a time, so one stale ID doesn't block the rest.

    Returns (deleted_ids, failures, unknown) where failures is
    [(id, message), ...] and unknown lists the IDs whose delete request timed
    out. An ID counts as deleted only when the API's resources confirm it.
    """
    deleted, failures, unknown = [], [], []
    for def_id in ids:
        try:
            ok, msg, resources, _ = delete_definitions([def_id])
        except RequestTimedOut:
            unknown.append(def_id)
            continue
        if ok:
            deleted.extend(resources)
        else:
            failures.append((def_id, msg))
    return deleted, failures, unknown


def _delete_batch(ids):
    """Delete ids in one call. Returns delete_definitions' result plus the IDs
    whose outcome is unknown (all of them when the request timed out)."""
    try:
        return (*delete_definitions(ids), [])
    except RequestTimedOut:
        return False, "", [], [], list(ids)


def _gather_ids(args):
    """Resolve the --id/--name arguments to a de-duplicated list of IDs.

    Returns (ids, missing_names). Exits with an error if nothing resolves.
    """
    ids = list(args.id or [])
    missing = []
    if args.name:
        id_map, missing = resolve_names_to_ids(args.name)
        for matched in id_map.values():
            ids.extend(matched)
    # De-duplicate while preserving order.
    seen = set()
    unique = [i for i in ids if i and not (i in seen or seen.add(i))]
    return unique, missing


def _resolve_or_exit(args):
    """Resolve --id/--name to IDs; exit 1 on an API error or when nothing matches."""
    try:
        ids, missing = _gather_ids(args)
    except (ConnectionError, RuntimeError, OSError) as exc:
        if args.json:
            print(json.dumps({"deleted": [], "success": False, "message": str(exc)}, indent=2))
        else:
            print(f"\n  ERROR: {exc}\n", file=sys.stderr)
        sys.exit(1)

    if not ids:
        msg = "No matching workflow definitions found"
        if args.json:
            print(json.dumps({"deleted": [], "missing": missing, "message": msg}, indent=2))
        else:
            print(f"\n  {msg}.\n", file=sys.stderr)
            for name in missing:
                print(f"    no match: {name}", file=sys.stderr)
        sys.exit(1)
    return ids, missing


def _confirm_or_exit(ids):
    """Prompt before a permanent delete; exit 1 unless the user types 'delete'."""
    print(f"\n  About to permanently delete {len(ids)} workflow definition(s):")
    for i in ids:
        print(f"    {i}")
    answer = input("\n  Type 'delete' to confirm: ").strip().lower()
    if answer != "delete":
        print("  Aborted.\n", file=sys.stderr)
        sys.exit(1)


def main():
    """CLI entry point for workflow deletion."""
    parser = argparse.ArgumentParser(
        description="Delete a Fusion workflow definition (permanent)"
    )
    parser.add_argument(
        "--id", action="append", metavar="DEF_ID",
        help="Workflow definition ID to delete (repeatable)",
    )
    parser.add_argument(
        "--name", action="append", metavar="NAME",
        help="Exact workflow name to delete (repeatable, resolved to ID)",
    )
    parser.add_argument(
        "--yes", "-y", action="store_true",
        help="Skip the confirmation prompt (for scripted cleanup)",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Machine-readable JSON output",
    )
    args = parser.parse_args()

    if not args.id and not args.name:
        parser.error("provide at least one --id or --name")

    suppress = args.yes or os.environ.get("FUSION_SKILLS_SUPPRESS_CONFIRM") == "1"
    if args.json and not suppress:
        # --json can't prompt, and must not turn into "delete without asking".
        print(json.dumps({
            "deleted": [], "success": False,
            "message": "--json requires --yes to confirm a permanent delete",
        }, indent=2))
        sys.exit(1)

    ids, missing = _resolve_or_exit(args)

    # Confirm before a permanent delete unless suppressed (scripts pass --yes,
    # tests set the env var used by import's confirm suppression).
    if not suppress:
        _confirm_or_exit(ids)

    ok, msg, deleted, errors, unknown = _delete_batch(ids)
    failures = []
    batch_error = None
    if not ok and not unknown and len(ids) > 1 and only_not_found(errors):
        # One stale ID makes the API reject the whole batch and delete nothing,
        # so retry each ID on its own and report exactly which ones went.
        deleted, failures, unknown = delete_each(ids)
        ok = not failures and not unknown
        msg = "OK" if ok else "; ".join(f"{i}: {m}" for i, m in failures)
    elif not ok and not unknown:
        # Any other error (auth, rate limit, transport) would fail per ID too,
        # so report it once rather than retrying every ID.
        failures = [(i, msg) for i in ids]
        batch_error = msg if len(ids) > 1 else None

    if unknown:
        msg = TIMEOUT_MESSAGE.format(ids=", ".join(unknown))
    if args.json:
        print(json.dumps({
            "requested": ids,
            "deleted": deleted,
            "failed": [{"id": i, "message": m} for i, m in failures],
            "unknown": unknown,
            "missing": missing,
            "success": ok,
            "message": msg,
        }, indent=2))
        sys.exit(0 if ok else 1)

    if deleted or ok:
        # Report what the API deleted, not the request size.
        print(f"\n  Deleted {len(deleted)} workflow definition(s).\n")
        if len(deleted) < len(ids) - len(failures) - len(unknown):
            print(f"    (the API confirmed {len(deleted)} of {len(ids)} requested ID(s))")
        for name in missing:
            print(f"    (no match, skipped: {name})")
    if batch_error is not None:
        print(f"\n  DELETE FAILED for all {len(ids)} ID(s), nothing deleted: {batch_error}",
              file=sys.stderr)
    else:
        for def_id, fail_msg in failures:
            print(f"\n  DELETE FAILED for {def_id}: {fail_msg}", file=sys.stderr)
    if unknown:
        print(f"\n  DELETE UNKNOWN: {msg}", file=sys.stderr)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
