"""
Import CrowdStrike Fusion workflow definitions via the API.

Validates first (unless --skip-validate), checks for duplicate names
(unless --skip-duplicate-check), then imports. Accepts YAML/JSON files or a
directory (all *.yaml/*.yml inside it are imported). Prints the workflow
definition ID on success.

Usage:
    python import_workflows.py workflow.yaml                         # Validate + dup check + import
    python import_workflows.py --skip-validate workflow.yaml         # Skip validation
    python import_workflows.py --skip-duplicate-check workflow.yaml  # Skip duplicate check
    python import_workflows.py --replace workflow.yaml               # Iterate: delete same-name def, then re-import
    python import_workflows.py --replace --force-enabled wf.yaml     # Also replace an enabled (running) definition
    python import_workflows.py --replace --discard-draft wf.yaml     # Also drop an unpublished console draft
    python import_workflows.py *.yaml                                # Multiple files
    python import_workflows.py ./workflows/                          # Every YAML in a directory
"""

import argparse
import glob
import json
import sys
import os
import tempfile
from contextlib import nullcontext, redirect_stdout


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
import yaml  # pylint: disable=wrong-import-position
from auth import get_client, raise_if_timed_out, RequestTimedOut  # pylint: disable=wrong-import-position

# The validator lives in the sibling authoring skill. Add its scripts directory
# (../../authoring/scripts) to sys.path so validate_file is importable.
sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.realpath(__file__)),
        "..", "..", "authoring", "scripts",
    ),
)
try:
    from validate import validate_file
except ImportError:
    validate_file = None  # Validation unavailable; --skip-validate is implied.

# query_workflows and export_workflow live alongside this script in deployment/scripts.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from query_workflows import fetch_all_definitions  # pylint: disable=wrong-import-position
from export_workflow import export_definition, export_draft  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

IMPORT_UNKNOWN = "IMPORT UNKNOWN"
REPLACE_UNKNOWN = "REPLACE UNKNOWN"
# Carried in --json output: the request timed out, so the CID's state isn't known.
UNKNOWN_MESSAGES = {
    IMPORT_UNKNOWN: (
        "The import request timed out, so the definition may or may not have been "
        "created. Check with query_workflows.py --check-name before importing again."
    ),
    REPLACE_UNKNOWN: (
        "--replace timed out deleting the existing definition, so it may or may not "
        "still exist, and nothing was imported. Check with query_workflows.py "
        "--check-name before re-running."
    ),
}
REFUSED_ENABLED = "REFUSED (ENABLED)"
REFUSED_DRAFT = "REFUSED (DRAFT)"
# Carried in --json output, so a caller reading only stdout learns why.
REFUSAL_MESSAGES = {
    REFUSED_ENABLED: (
        "--replace did not delete the existing definition because it is enabled. "
        "If it is the definition your own import returned earlier in this session, "
        "re-run with --replace --force-enabled. Otherwise ask the user first: it may "
        "be a production workflow, and the replacement is imported disabled."
    ),
    REFUSED_DRAFT: (
        "--replace did not delete the existing definition because it has an "
        "unpublished draft that differs from the published version, and the "
        "delete would lose it. Export it with export_workflow.py --draft, then "
        "re-run with --replace --discard-draft."
    ),
}


class ReplaceRefused(Exception):
    """--replace stopped before deleting a definition it must not delete."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


def expand_inputs(paths):
    """
    Expand the given paths into a flat list of workflow definition files.

    A directory expands to all *.yaml/*.yml files it directly contains. Plain
    files pass through unchanged. Results are de-duplicated while preserving
    order so the same file is never imported twice.
    """
    files = []
    for path in paths:
        if os.path.isdir(path):
            matched = sorted(
                glob.glob(os.path.join(path, "*.yaml"))
                + glob.glob(os.path.join(path, "*.yml"))
            )
            if not matched:
                print(f"  No *.yaml/*.yml files found in directory: {path}", file=sys.stderr)
            files.extend(matched)
        else:
            files.append(path)

    # De-duplicate while preserving order.
    seen = set()
    unique = []
    for f in files:
        key = os.path.abspath(f)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def extract_name_from_yaml(file_path):
    """Extract the top-level workflow name from a YAML file.

    Parses the YAML rather than matching lines, so quoting and trailing
    comments (``name: "X" # note``) can't produce a name that dodges the
    duplicate check. Returns None if the file is missing, unparseable, or has
    no string ``name``.
    """
    try:
        with open(file_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError):
        return None
    name = data.get("name") if isinstance(data, dict) else None
    return name if isinstance(name, str) else None


def index_by_name(defs):
    """Group definitions by lowercased name: {name_lower: [def, ...]}."""
    index = {}
    for d in defs:
        index.setdefault(d.get("name", "").lower(), []).append(d)
    return index


def check_duplicate(name, existing_names):
    """
    Check if a workflow name already exists (case-insensitive).
    Returns the list of existing definitions with that name (empty if none).
    """
    return existing_names.get(name.lower(), [])


def delete_definition_by_id(wf_id):
    """Delete a definition by ID via the supported delete API.

    Returns (success, message). Used by --replace to remove an existing
    same-name definition before re-importing the corrected YAML, so iterating
    on a workflow yields ONE definition per name instead of a renamed copy per
    attempt. (True update-in-place via the PUT endpoint is not usable — it
    returns an opaque 500 on every payload variant — so delete-then-reimport is
    the supported way to iterate; the tradeoff is a new definition ID each time.)
    Raises RequestTimedOut when the delete request timed out.
    """
    try:
        resp = get_client().delete_definitions(ids=[wf_id])
        raise_if_timed_out(resp)
        status = resp.get("status_code")
        body = resp["body"]
        errors = body.get("errors", [])
        if errors:
            return False, "; ".join(e.get("message", str(e)) for e in errors)
        if status and status >= 400:
            return False, f"API returned status {status}"
        return True, "OK"
    except (ConnectionError, RuntimeError, OSError) as exc:
        return False, str(exc)


def import_file(file_path):
    """
    Import a single definition file. Returns (success, message, workflow_id).

    FalconPy returns the new definition in body["resources"]; the API response
    shape is the standard {body: {resources: [...], errors: [...]}} envelope.
    Raises RequestTimedOut when the import request timed out, since the
    definition may have been created anyway.
    """
    try:
        client = get_client()
        resp = client.import_definition(data_file=file_path)
        raise_if_timed_out(resp)
        status = resp.get("status_code")
        body = resp["body"]
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg, None
        if status and status >= 400:
            return False, f"API returned status {status}", None

        resources = body.get("resources", [])
        wf_id = resources[0].get("id") if resources else None
        # A 200 with no resources / no id means the API accepted the call but
        # created nothing — treat that as a failure, not a silent success with
        # a null ID. Reporting "Imported — ID: None" as success hides a workflow
        # that never actually landed in the CID.
        if not wf_id:
            return False, "import returned no definition ID (workflow not created)", None
        return True, "OK", wf_id
    except (ConnectionError, RuntimeError, OSError) as exc:
        return False, str(exc), None


def is_enabled_now(wf_id):
    """Return the definition's current ``enabled`` flag, read fresh from the API.

    The duplicate index is built once before the batch starts, so a definition
    released since then would look disabled. Fails closed: an unreadable state
    counts as enabled. A definition that is already gone counts as disabled.
    """
    try:
        resp = get_client().search_definitions(filter=f"id:'{wf_id}'")
        if resp.get("status_code", 200) >= 400 or resp["body"].get("errors"):
            return True
        resources = resp["body"].get("resources") or []
        return bool(resources and resources[0].get("enabled"))
    except (ConnectionError, RuntimeError, OSError, KeyError, TypeError):
        return True


def _refuse_enabled(wf_name, enabled_defs):
    """Explain why --replace won't delete these enabled definitions."""
    for d in enabled_defs:
        print(f"    NOT REPLACING: '{wf_name}' (ID: {d.get('id', '?')}) is enabled.")
    print("    --replace would delete it, and the replacement is imported disabled, "
          "so the workflow stops running until someone releases it again. If this is "
          "the definition your own import returned earlier in this session, re-run "
          "with --replace --force-enabled. Otherwise confirm with the user that it is "
          "theirs to replace first: it may be a production workflow.")


def _prepare_name(wf_name, existing_names, replace, force_enabled, discard_draft):
    """Run the duplicate check and, with --replace, delete what it replaces.

    Returns (status, backups): status is None to go ahead with the import, or
    the file's final status (DUPLICATE, REFUSED (...), REPLACE FAILED).
    backups is [(old_id, export), ...] for each definition --replace deleted.
    """
    dups = check_duplicate(wf_name, existing_names)
    exact = [d for d in dups if d.get("name") == wf_name]
    enabled = [d for d in exact if d.get("enabled")]
    if replace and enabled and not force_enabled:
        _refuse_enabled(wf_name, enabled)
        return REFUSED_ENABLED, []
    if dups and replace and len(exact) == len(dups):
        # Iterate in place (YAML-only): delete every existing definition with
        # exactly this name, then re-import the corrected YAML. Yields ONE
        # definition per name instead of a renamed copy per retry. Export each
        # one first: validation can pass and the import still fail server-side,
        # and the backup is how we put the old one back.
        try:
            backups = _delete_for_replace(wf_name, exact, existing_names,
                                          force_enabled, discard_draft)
        except ReplaceRefused as refused:
            return refused.status, []
        except RequestTimedOut:
            return REPLACE_UNKNOWN, []
        return ("REPLACE FAILED", []) if backups is None else (None, backups)
    if dups:
        for d in dups:
            print(f"    DUPLICATE: '{d.get('name', '?')}' already exists (ID: {d.get('id', '?')})")
        if replace:
            print("    Not replacing — an existing name differs only in case, so it "
                  "may be a different workflow. Delete it explicitly with "
                  "delete_workflow.py --id if it should go.")
        else:
            print("    Skipping — re-run with --replace to iterate in place "
                  "(deletes the old definition, then re-imports). Do NOT "
                  "rename the workflow to dodge this check: a renamed copy "
                  "orphans the existing definition and sprawls the CID.")
        return "DUPLICATE", []
    return None, []


def _import_single_file(fp, existing_names, skip_validate, replace=False,
                        force_enabled=False, discard_draft=False):
    """Import a single file with optional duplicate check and validation.
    Returns (basename, status, wf_id)."""
    basename = os.path.basename(fp)
    print(f"\n  {basename}")

    # Validate before the duplicate check so --replace never deletes the
    # existing definition in favor of a replacement that can't be imported.
    if not skip_validate and validate_file is not None:
        passed, messages = validate_file(fp)
        for m in messages:
            print(f"    {m}")
        if not passed:
            return basename, "VALIDATION FAILED", None

    wf_name = extract_name_from_yaml(fp) if existing_names is not None else None
    backups = []  # (old_id, export) for each definition --replace deleted
    if wf_name:
        status, backups = _prepare_name(wf_name, existing_names, replace,
                                        force_enabled, discard_draft)
        if status:
            return basename, status, None

    try:
        ok, msg, wf_id = import_file(fp)
    except RequestTimedOut as exc:
        _report_import_timeout(exc, wf_name or basename, backups)
        return basename, IMPORT_UNKNOWN, None
    if ok:
        print(f"    Imported — ID: {wf_id}")
        if backups:
            replaced = ", ".join(old_id for old_id, _ in backups)
            print(f"    This new definition replaces {replaced}. It is not enabled; "
                  "release it with release_workflow.py before it can run, and "
                  "update anything that referenced the old ID.")
        if wf_name and existing_names is not None:
            # Later files in the same batch must see this name as taken.
            existing_names.setdefault(wf_name.lower(), []).append({"id": wf_id, "name": wf_name})
        return basename, "IMPORTED", wf_id
    _report_import_failure(msg)
    if backups:
        _restore_backups(wf_name, backups, existing_names)
    return basename, "IMPORT FAILED", None


def _delete_for_replace(wf_name, exact, existing_names, force_enabled=False,
                        discard_draft=False):
    """Back up, then delete, every definition --replace is replacing.

    Returns [(old_id, export), ...] for the deleted definitions, or None if the
    replace can't go ahead. Raises ReplaceRefused when a definition has a draft
    the delete would lose, or was released after the duplicate index was built.
    On a partial delete, attempt to restore the deleted copies and keep any
    export whose restore fails for manual recovery.
    """
    exports = _backup_definitions(exact, discard_draft)
    if exports is None:
        return None
    backups = []
    for d, export in zip(exact, exports):
        dup_id = d.get("id", "?")
        if not force_enabled and is_enabled_now(dup_id):
            # Released since the duplicate index was built.
            _refuse_enabled(wf_name, [d])
            _restore_backups(wf_name, backups, existing_names)
            raise ReplaceRefused(REFUSED_ENABLED)
        print(f"    REPLACE: deleting existing '{wf_name}' (ID: {dup_id})")
        try:
            ok, msg = delete_definition_by_id(dup_id)
        except RequestTimedOut as exc:
            path = _save_backup(export)
            print(f"    REPLACE UNKNOWN: deleting {dup_id} timed out ({exc}), so it may "
                  "or may not still exist. Nothing was imported. Check with "
                  f"query_workflows.py --check-name \"{wf_name}\" before re-running. "
                  f"Its export is saved at {path}")
            _restore_backups(wf_name, backups, existing_names)
            raise
        if not ok:
            print(f"    REPLACE FAILED: could not delete existing definition: {msg}")
            _restore_backups(wf_name, backups, existing_names)
            return None
        remaining = [item for item in existing_names[wf_name.lower()] if item.get("id") != dup_id]
        if remaining:
            existing_names[wf_name.lower()] = remaining
        else:
            existing_names.pop(wf_name.lower())
        backups.append((dup_id, export))
    return backups


def _report_import_timeout(exc, wf_name, backups):
    """Explain an import that timed out, and keep (don't restore) what --replace deleted."""
    print(f"    IMPORT UNKNOWN: the import request timed out ({exc}), so the "
          "definition may or may not have been created. Check with "
          f"query_workflows.py --check-name \"{wf_name}\" before importing again.")
    # Restoring now could leave two copies if the import went through.
    for old_id, backup in backups:
        path = _save_backup(backup)
        print(f"    NOT RESTORED: {old_id} was deleted by --replace. If the new "
              f"definition isn't there, re-import its backup from {path}")


def _report_import_failure(msg):
    """Explain a failed import."""
    print(f"    IMPORT FAILED: {msg}")
    # A 500 is server-side and not fixable by editing the YAML or reimporting.
    # Say so explicitly so the caller stops instead of looping.
    if "500" in msg or "Internal Server Error" in msg:
        print("    This is a server-side error, not a YAML problem. Do not retry "
              "or edit the workflow — report the trace_id and stop.")


def _restore_backups(wf_name, backups, existing_names):
    """Restore deleted definitions and index the IDs returned by the API."""
    for old_id, backup in backups:
        restored_id = _restore_backup(backup, old_id)
        if restored_id:
            existing_names.setdefault(wf_name.lower(), []).append({"id": restored_id, "name": wf_name})


def _backup_definitions(defs, discard_draft=False):
    """Export each definition --replace is about to delete. Returns the YAML
    exports, or None (after printing why) if any export fails. Raises
    ReplaceRefused if one has an unpublished draft that differs from its
    published version, unless discard_draft is set.

    The backup is a raw export (sanitize=False). A sanitized export drops
    config_id and config_name, switches authentication_option to CreateNew, and
    empties email to: lists (verified live), so a restore from it would come
    back without its credentials or recipients. The export is the published
    version, so a draft saved in the console (version 0) is checked separately:
    deleting the definition would lose it."""
    backups = []
    for d in defs:
        wf_id = d.get("id", "?")
        try:
            published = export_definition(wf_id, sanitize=False)
            draft = export_draft(wf_id)
        except (ConnectionError, RuntimeError, OSError) as exc:
            print(f"    REPLACE FAILED: could not back up existing definition "
                  f"(ID: {wf_id}) before deleting it: {exc}")
            print("    Nothing was deleted. If that definition is broken and you don't "
                  "need it back, delete it with delete_workflow.py --id, then import "
                  "without --replace.")
            return None
        if draft is not None and draft != published:
            if not discard_draft:
                print(f"    NOT REPLACING: '{d.get('name', '?')}' (ID: {wf_id}) has an "
                      "unpublished draft that differs from its published version. "
                      "Deleting the definition would lose the draft. Nothing was "
                      f"deleted. Save it with export_workflow.py {wf_id} --draft "
                      "--no-sanitize -o draft.yaml, then re-run with --replace "
                      "--discard-draft.")
                raise ReplaceRefused(REFUSED_DRAFT)
            print(f"    DISCARDING the unpublished draft of {wf_id} (--discard-draft).")
        backups.append(published)
    return backups


def _save_backup(backup_yaml):
    """Write an export to a temp file and return its path."""
    with tempfile.NamedTemporaryFile(
        "w", suffix=".yaml", prefix="fusion-replace-backup-", delete=False, encoding="utf-8"
    ) as fh:
        fh.write(backup_yaml)
        return fh.name


def _restore_backup(backup_yaml, old_id):
    """Re-import an exported definition that --replace deleted. The restored
    copy gets a new ID and is not enabled. If the restore fails too, keep the
    export on disk (it is a raw export, so it can hold recipients and
    credential config names; delete it once recovered). Return the new ID, or
    None if restoration failed."""
    path = _save_backup(backup_yaml)
    try:
        ok, msg, wf_id = import_file(path)
    except RequestTimedOut as exc:
        print(f"    RESTORE UNKNOWN: re-importing {old_id} timed out ({exc}), so it may "
              f"or may not be back. Check before re-importing the backup at {path}")
        return None
    if ok:
        os.remove(path)
        print(f"    RESTORED previous version (new ID: {wf_id}, was {old_id}). It is "
              "not enabled; release it with release_workflow.py if it was running.")
        return wf_id
    print(f"    RESTORE FAILED: {msg} — backup saved at {path}")
    return None


def _print_summary(results):
    """Print import summary and return the appropriate exit code."""
    print(f"\n{'─' * 50}")
    imported = [r for r in results if r[1] == "IMPORTED"]
    duplicates = [r for r in results if r[1] == "DUPLICATE"]
    refused = [r for r in results if r[1] in REFUSAL_MESSAGES]
    failed = [r for r in results if "FAILED" in r[1]]
    unknown = [r for r in results if r[1] in UNKNOWN_MESSAGES]

    if imported:
        print(f"  Imported ({len(imported)}):")
        for name, _, wf_id in imported:
            print(f"    {name} → {wf_id}")

    if duplicates:
        print(f"  Skipped — duplicate ({len(duplicates)}):")
        for name, _, _ in duplicates:
            print(f"    {name}")

    if refused:
        print(f"  Not replaced ({len(refused)}):")
        for name, status, _ in refused:
            print(f"    {name}: {status}")

    if failed:
        print(f"  Failed ({len(failed)}):")
        for name, status, _ in failed:
            print(f"    {name}: {status}")

    if unknown:
        print(f"  Unknown — request timed out ({len(unknown)}):")
        for name, status, _ in unknown:
            print(f"    {name}: {status}")

    return 1 if failed or duplicates or refused or unknown else 0


def main():
    """CLI entry point for workflow import."""
    parser = argparse.ArgumentParser(description="Import Fusion workflow definitions")
    parser.add_argument(
        "files", nargs="+", metavar="PATH",
        help="YAML/JSON file(s) or a directory of definitions to import",
    )
    parser.add_argument(
        "--skip-validate", action="store_true",
        help="Skip pre-import validation (NOT recommended — see warning)",
    )
    parser.add_argument("--skip-duplicate-check", action="store_true", help="Skip duplicate name check")
    parser.add_argument("--json", action="store_true", help="Print per-file results as JSON on stdout")
    parser.add_argument(
        "--replace", action="store_true",
        help="If a workflow with the same name exists, delete it then re-import "
             "(iterate in place). Assigns a new definition ID each time. Refuses "
             "an enabled definition unless --force-enabled is also passed.",
    )
    parser.add_argument(
        "--force-enabled", action="store_true",
        help="With --replace, also replace an enabled definition. The replacement "
             "is imported disabled, so release it to resume runs.",
    )
    parser.add_argument(
        "--discard-draft", action="store_true",
        help="With --replace, also replace a definition whose unpublished console "
             "draft differs from its published version. The draft is lost.",
    )
    args = parser.parse_args()

    if (args.force_enabled or args.discard_draft) and not args.replace:
        parser.error("--force-enabled and --discard-draft only apply with --replace")
    if args.replace and args.skip_duplicate_check:
        parser.error("--replace needs the duplicate check to find the definition "
                     "to replace; drop --skip-duplicate-check")

    if args.skip_validate:
        print(
            "  NOTE: --skip-validate bypasses local validation. An invalid workflow "
            "(e.g. a bad trigger type) then gets rejected by the API late, often as "
            "an opaque HTTP 500 that looks like a server problem but is really a "
            "broken definition. Do not use this flag to get past validation; fix the "
            "workflow and let validation run. It is only for a file already validated "
            "separately (as verify-workflows.sh does).",
            file=sys.stderr,
        )

    files = expand_inputs(args.files)
    if not files:
        print("  No definition files to import.", file=sys.stderr)
        sys.exit(1)

    with redirect_stdout(sys.stderr) if args.json else nullcontext():
        existing_names = None
        if not args.skip_duplicate_check:
            print("\n  Checking for duplicate workflow names...")
            try:
                all_defs = fetch_all_definitions()
                existing_names = index_by_name(all_defs)
                print(f"    Found {len(all_defs)} existing workflow(s)")
            except (ConnectionError, RuntimeError, OSError) as exc:
                # Fail closed: importing blind can create a duplicate definition.
                print(f"    ERROR: Could not fetch existing workflows: {exc}", file=sys.stderr)
                print("    Nothing was imported. Fix the connection and re-run, or pass "
                      "--skip-duplicate-check to import without the check.", file=sys.stderr)
                sys.exit(1)

        results = [
            _import_single_file(fp, existing_names, args.skip_validate, args.replace,
                                args.force_enabled, args.discard_draft)
            for fp in files
        ]
        exit_code = _print_summary(results)
    if args.json:
        entries = []
        for name, status, wf_id in results:
            entry = {"file": name, "status": status, "definition_id": wf_id}
            if status in REFUSAL_MESSAGES:
                entry["message"] = REFUSAL_MESSAGES[status]
            elif status in UNKNOWN_MESSAGES:
                entry["message"] = UNKNOWN_MESSAGES[status]
            entries.append(entry)
        print(json.dumps(entries))
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
