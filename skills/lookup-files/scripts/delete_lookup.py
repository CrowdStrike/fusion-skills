"""
Delete a CrowdStrike Falcon Next-Gen SIEM lookup file.

Usage:
    python delete_lookup.py --name "blocklist.csv"                  # Interactive confirmation
    python delete_lookup.py --name "blocklist.csv" --confirm        # Skip confirmation
    python delete_lookup.py --name "blocklist.csv" --confirm --json # Machine-readable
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
from auth import get_ngsiem_client, raise_if_timed_out, RequestTimedOut  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# The delete endpoint rejects "dashboards" ("operation not supported on
# requested view or repository"), so it isn't offered here.
DOMAIN_CHOICES = ["all", "falcon", "third-party", "parsers-repository"]


def delete_lookup(filename, search_domain="all"):
    """
    Delete a lookup file. Returns (success, message).

    Raises RequestTimedOut when the delete request timed out, since the file
    may have been deleted anyway.
    """
    client = get_ngsiem_client()
    resp = client.delete_lookup_file(filename=filename, search_domain=search_domain)
    raise_if_timed_out(resp)

    body = resp["body"] if isinstance(resp, dict) else resp
    if isinstance(body, dict):
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg

    status_code = resp.get("status_code", 0) if isinstance(resp, dict) else 0
    if status_code not in (200, 201, 204):
        return False, f"API returned status {status_code}"

    return True, f"Lookup file '{filename}' deleted successfully"


def main():
    """CLI entry point for deleting a lookup file."""
    parser = argparse.ArgumentParser(
        description="Delete a Falcon Next-Gen SIEM lookup file"
    )
    parser.add_argument(
        "--name", "-n", required=True, metavar="FILENAME",
        help="Lookup file name to delete"
    )
    parser.add_argument(
        "--domain", "-d", choices=DOMAIN_CHOICES, default="all",
        help="Repository to delete from (default: all, where create_lookup.py "
             "uploads unless given --domain). A file in another repository is "
             "found only by naming that repository"
    )
    parser.add_argument(
        "--confirm", action="store_true",
        help="Skip interactive confirmation"
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Machine-readable JSON output"
    )
    args = parser.parse_args()

    # In JSON mode, require --confirm (non-interactive)
    if args.json and not args.confirm:
        print(json.dumps({
            "success": False,
            "error": "--confirm is required with --json (non-interactive mode)",
        }, indent=2))
        sys.exit(1)

    # Interactive confirmation
    if not args.confirm:
        answer = input(f"  Delete lookup file '{args.name}'? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("  Cancelled.")
            sys.exit(0)

    unknown = False
    try:
        success, message = delete_lookup(args.name, search_domain=args.domain)
    except RequestTimedOut:
        success, unknown = False, True
        message = (f"the delete request for '{args.name}' timed out, so it may or may "
                   "not be deleted. Check with list_lookups.py --search before "
                   "deleting again.")

    if args.json:
        result = {
            "success": success,
            "filename": args.name,
            "domain": args.domain,
            "message": message,
        }
        if unknown:
            result["status"] = "unknown"
        print(json.dumps(result, indent=2))
    elif unknown:
        print(f"  UNKNOWN: {message}", file=sys.stderr)
    elif success:
        print(f"\n  {message}\n")
    else:
        print(f"  FAILED: {message}", file=sys.stderr)

    if not success:
        sys.exit(1)


if __name__ == "__main__":
    main()
