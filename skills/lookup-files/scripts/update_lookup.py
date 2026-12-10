"""
Replace or change the rows of an existing CrowdStrike Falcon Next-Gen SIEM lookup file.

Usage:
    python update_lookup.py --name "blocklist.csv" --file updated-data.csv          # replace every row
    python update_lookup.py --name "blocklist.csv" --file new-rows.csv --mode append
    python update_lookup.py --name "blocklist.csv" --file changed.csv --mode update --key-columns ip
    python update_lookup.py --name "blocklist.csv" --file updated-data.csv --json

Modes:
    replace (default)  The file's content becomes --file. Rows not in --file are gone.
    append             The rows in --file are added after the existing rows.
    update             Rows in --file whose --key-columns match an existing row replace
                       that row. Rows with no match are added. Pass --ignore-case to
                       match keys without regard to case.

append and update use the entries endpoint (PATCH .../lookupfiles-entries/v1), so
--file only needs the header and the rows that change. That endpoint takes CSV
lookups only (a .json name fails with "File must be a CSV file."), so these modes
reject a name that doesn't end in .csv. The file must already exist in --domain
(default: all, the repository create_lookup.py uploads to).
"""

import argparse
import json
import sys
import os

# Import shared auth from the plugin-level common/scripts directory. Anchoring
# to this file's own location (not the cwd) makes the import work regardless of
# where the script is launched from.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "common", "scripts"))
import _bootstrap  # pylint: disable=wrong-import-position
_bootstrap.ensure_deps(__file__)  # re-exec via managed venv if deps are missing
from auth import get_ngsiem_client  # pylint: disable=wrong-import-position

# Share the name and domain rules with create_lookup.py.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from create_lookup import (  # pylint: disable=wrong-import-position
    WRITE_DOMAIN_CHOICES,
    validate_file,
    validate_remote_name,
)

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MODE_CHOICES = ["replace", "append", "update"]


def _result(resp, filename, verb):
    """Turn a FalconPy response into (success, message)."""
    body = resp["body"] if isinstance(resp, dict) else resp
    if isinstance(body, dict):
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg

    status_code = resp.get("status_code", 0) if isinstance(resp, dict) else 0
    if status_code not in (200, 201):
        return False, f"API returned status {status_code}"

    return True, f"Lookup file '{filename}' {verb} successfully"


def update_lookup(file_path, filename, search_domain="all"):
    """
    Replace the whole content of a lookup file. Returns (success, message).

    Labels set on the file are kept. Rows that aren't in file_path are removed.
    """
    client = get_ngsiem_client()
    with open(file_path, "rb") as f:
        resp = client.update_lookup_file(
            filename=filename, file=f.read(), search_domain=search_domain,
        )
    return _result(resp, filename, "updated")


def update_entries(file_path, filename, mode, key_columns=None, ignore_case=False,
                   search_domain="all"):
    """
    Append rows to a lookup file, or update rows by key. Returns (success, message).

    mode is "append" or "update". In update mode, key_columns (a list of column
    names) picks the existing row each new row replaces, and ignore_case matches
    keys without regard to case. The API requires both in update mode.
    """
    if mode not in ("append", "update"):
        return False, f"Unknown entries mode '{mode}' (expected append or update)"
    if mode == "update" and not key_columns:
        return False, "Update mode needs --key-columns to match existing rows"

    kwargs = {
        "filename": filename,
        "update_mode": mode,
        "search_domain": search_domain,
    }
    if mode == "update":
        kwargs["key_columns"] = ",".join(key_columns)
        kwargs["ignore_case"] = "true" if ignore_case else "false"

    client = get_ngsiem_client()
    with open(file_path, "rb") as f:
        resp = client.update_lookup_file_entries(file=f.read(), **kwargs)
    verb = "appended" if mode == "append" else "updated by key"
    return _result(resp, filename, verb)


def check_args(mode, key_columns, ignore_case, filename):
    """Check the mode and key options against each other. Returns (ok, message)."""
    if mode == "update" and not key_columns:
        return False, "--mode update needs --key-columns"
    if mode != "update" and (key_columns or ignore_case):
        return False, "--key-columns and --ignore-case apply only to --mode update"
    if mode in ("append", "update") and not filename.endswith(".csv"):
        return False, (
            f"--mode {mode} works on CSV lookups only. The entries endpoint "
            f"rejects '{filename}' with 'File must be a CSV file.'"
        )
    return True, "OK"


def main():
    """CLI entry point for updating a lookup file."""
    parser = argparse.ArgumentParser(
        description="Replace, append to, or update rows in a Falcon Next-Gen SIEM lookup file"
    )
    parser.add_argument(
        "--name", "-n", required=True, metavar="FILENAME",
        help="Remote filename to update"
    )
    parser.add_argument(
        "--file", "-f", required=True, metavar="FILE",
        help="Local file with the new content or rows"
    )
    parser.add_argument(
        "--mode", "-m", choices=MODE_CHOICES, default="replace",
        help="replace (default) swaps in the whole file; append adds rows; "
             "update replaces rows that match on --key-columns and adds the rest"
    )
    parser.add_argument(
        "--key-columns", metavar="COLS",
        help="Comma-separated key columns for --mode update (e.g. ip or user,domain)"
    )
    parser.add_argument(
        "--ignore-case", action="store_true",
        help="With --mode update, match keys without regard to case"
    )
    parser.add_argument(
        "--domain", "-d", choices=WRITE_DOMAIN_CHOICES, default="all",
        help="Repository the file is in (default: all)"
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Machine-readable JSON output"
    )
    args = parser.parse_args()

    key_columns = [c.strip() for c in (args.key_columns or "").split(",") if c.strip()]
    # The name check runs first, so a name like blocklist.CSV gets the
    # extension error, not the CSV-only mode error.
    ok, msg = validate_remote_name(args.name)
    if ok:
        ok, msg = check_args(args.mode, key_columns, args.ignore_case, args.name)
    if ok:
        ok, msg = validate_file(args.file)
    if not ok:
        if args.json:
            print(json.dumps({"success": False, "error": msg}, indent=2))
        else:
            print(f"  ERROR: {msg}", file=sys.stderr)
        sys.exit(1)

    if args.mode == "replace":
        success, message = update_lookup(args.file, filename=args.name, search_domain=args.domain)
    else:
        success, message = update_entries(
            args.file, args.name, args.mode, key_columns=key_columns,
            ignore_case=args.ignore_case, search_domain=args.domain,
        )

    if args.json:
        print(json.dumps({
            "success": success,
            "filename": args.name,
            "mode": args.mode,
            "domain": args.domain,
            "message": message,
        }, indent=2))
    else:
        if success:
            print(f"\n  {message}")
            print(f"    Filename : {args.name}")
            print(f"    Mode     : {args.mode}\n")
        else:
            print(f"  FAILED: {message}", file=sys.stderr)

    if not success:
        sys.exit(1)


if __name__ == "__main__":
    main()
