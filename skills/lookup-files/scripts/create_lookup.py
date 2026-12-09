"""
Upload a new CrowdStrike Falcon Next-Gen SIEM lookup file.

Usage:
    python create_lookup.py --file data.csv                         # Upload (filename from path)
    python create_lookup.py --file data.csv --name "blocklist.csv"  # Custom remote name
    python create_lookup.py --file data.csv --domain falcon         # Upload to the Falcon repository
    python create_lookup.py --file data.csv --json                  # Machine-readable

The file goes to the "all" repository (search-all) unless --domain names another
one. match() only finds a lookup file in the repository or view the query runs
in, so upload it where the query that uses it runs: "all" for a search-all query,
"falcon" for a query against the Falcon repository (investigate_view). To use a
file in more than one place, upload it to each.

Creating a name that already exists fails with "asset already exists" and leaves
the existing file unchanged. Use update_lookup.py to replace its content.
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

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Repositories to write to. The create and update endpoints also accept
# falcon-for-it, but the delete endpoint doesn't, so a file written there
# couldn't be removed with delete_lookup.py.
WRITE_DOMAIN_CHOICES = ["all", "falcon", "third-party", "parsers-repository"]

# The API accepts only these extensions, lowercase ("invalid filename
# extension, supported options: [.csv .json]").
ALLOWED_EXTENSIONS = (".csv", ".json")

# Reserved name prefixes, matched case-insensitively. The API rejects them
# ("requested asset is read-only or reserved").
RESERVED_PREFIXES = ("aid_", "cs_lookups_", "cs_", "ffc_", "platform_")


def validate_file(file_path):
    """Validate the local file before upload. Returns (ok, message)."""
    if not os.path.isfile(file_path):
        return False, f"File not found: {file_path}"
    return True, "OK"


def validate_remote_name(filename):
    """Check the remote lookup name against the API's rules. Returns (ok, message).

    The remote name, not the local path, decides the file type: it must end in
    a lowercase .csv or .json and must not start with a reserved prefix.
    """
    base = os.path.basename(filename)
    if base != filename:
        return False, f"Lookup name '{filename}' must not contain a path"
    if not base.endswith(ALLOWED_EXTENSIONS):
        return False, (
            f"Lookup name '{filename}' must end in .csv or .json (lowercase); "
            "the API rejects any other extension"
        )
    lowered = base.lower()
    for prefix in RESERVED_PREFIXES:
        if lowered.startswith(prefix):
            return False, f"Lookup name '{filename}' starts with the reserved prefix '{prefix}'"
    return True, "OK"


def create_lookup(file_path, filename=None, search_domain="all"):
    """
    Upload a new lookup file to search_domain. Returns (success, message).

    The default "all" repository is where search-all queries look. A query in
    another repository or view finds only files uploaded there.
    """
    if filename is None:
        filename = os.path.basename(file_path)

    client = get_ngsiem_client()
    with open(file_path, "rb") as f:
        resp = client.create_lookup_file(
            filename=filename, file=f.read(), search_domain=search_domain,
        )

    body = resp["body"] if isinstance(resp, dict) else resp
    if isinstance(body, dict):
        errors = body.get("errors", [])
        if errors:
            msg = "; ".join(e.get("message", str(e)) for e in errors)
            return False, msg

    status_code = resp.get("status_code", 0) if isinstance(resp, dict) else 0
    if status_code not in (200, 201):
        return False, f"API returned status {status_code}"

    return True, f"Lookup file '{filename}' created successfully"


def main():
    """CLI entry point for creating a lookup file."""
    parser = argparse.ArgumentParser(
        description="Upload a new Falcon Next-Gen SIEM lookup file"
    )
    parser.add_argument(
        "--file", "-f", required=True, metavar="FILE",
        help="Local file to upload"
    )
    parser.add_argument(
        "--name", "-n", metavar="FILENAME",
        help="Remote filename ending in .csv or .json (defaults to the local filename)"
    )
    parser.add_argument(
        "--domain", "-d", choices=WRITE_DOMAIN_CHOICES, default="all",
        help="Repository to upload to (default: all, which search-all queries use). "
             "match() only finds the file from a query in the same repository"
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Machine-readable JSON output"
    )
    args = parser.parse_args()

    remote_name = args.name or os.path.basename(args.file)
    ok, msg = validate_file(args.file)
    if ok:
        ok, msg = validate_remote_name(remote_name)
    if not ok:
        if args.json:
            print(json.dumps({"success": False, "error": msg}, indent=2))
        else:
            print(f"  ERROR: {msg}", file=sys.stderr)
        sys.exit(1)

    success, message = create_lookup(args.file, filename=remote_name, search_domain=args.domain)

    if args.json:
        print(json.dumps({
            "success": success,
            "filename": remote_name,
            "domain": args.domain,
            "message": message,
        }, indent=2))
    else:
        if success:
            print(f"\n  {message}")
            print(f"    Filename : {remote_name}")
            print(f"    Domain   : {args.domain}\n")
        else:
            print(f"  FAILED: {message}", file=sys.stderr)

    if not success:
        sys.exit(1)


if __name__ == "__main__":
    main()
