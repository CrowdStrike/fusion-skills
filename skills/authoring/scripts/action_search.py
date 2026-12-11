"""
Search and inspect CrowdStrike Fusion workflow actions via the live API.

Usage:
    python action_search.py --search "contain"        # Search by name
    python action_search.py --details <action_id>     # Full schema for one action
    python action_search.py --list --limit 50         # Browse paginated
    python action_search.py --vendors                 # List all vendors/integrations
    python action_search.py --vendor "Okta" --list    # Filter to a specific vendor
    python action_search.py --use-case "Identity"     # Filter by use case
    python action_search.py --search "contain" --json # Machine-readable output
    python action_search.py --clear-cache             # Clear the local action cache
"""

import argparse
import hashlib
import json
import sys
import os
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "common", "scripts"))
import _bootstrap  # pylint: disable=wrong-import-position
_bootstrap.ensure_deps(__file__)  # re-exec via managed venv if deps are missing
from auth import get_client, get_credentials  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Cache settings — full catalog is cached locally to avoid repeated full scans.
# The cache is only used for operations that must scan all actions (--vendors,
# --use-case).  Targeted searches use server-side FQL filtering and skip the cache.
#
# Freshness is based on the cache FILE's modification time, not a timestamp
# embedded in the JSON, so a stale cache auto-refreshes on the next scan.
# This prevents a long-lived snapshot from hiding newly shipped action types
# (e.g. Inline.Python, Event Query).  Use --clear-cache to force a refresh.
#
# The catalog differs between CIDs (Store plugins, Foundry app actions, and
# on-demand workflows exist only where they're installed), so each cache records
# a hash of the API host and client ID that filled it. A run with other
# credentials treats it as a miss and refetches instead of reading another CID's
# catalog.
_CACHE_DIR = os.path.dirname(os.path.realpath(__file__))
_CACHE_FILE = os.path.join(_CACHE_DIR, ".action_cache.json")
_CACHE_TTL = 3600  # 1 hour

# The CrowdStrike HTTP Request takes only UseExisting or CreateNew, unlike a
# vendor HTTP template (validate.py enforces this by the same id).
CROWDSTRIKE_HTTP_REQUEST_ID = "ad9b77de3da84531b79740e5b4076571"


# ── Server-side FQL filtering ──────────────────────────────────────────────
# The Combined Activities endpoint supports FQL `filter` with these fields:
#   name:'keyword'          — substring match on action name
#   vendor:'VendorName'     — exact vendor match
# Combined with `+`:  vendor:'CrowdStrike'+name:'email'


def _fql_quote(value):
    """Escape a user-supplied value for safe interpolation inside an FQL
    single-quoted string literal.

    FQL string literals are wrapped in single quotes, so a raw quote or
    backslash in user input could break out of the literal or alter the filter.
    Escape backslashes first, then single quotes, so the value is treated as
    literal text. This is read-only search, but unescaped interpolation is an
    injection-class pattern worth closing.
    """
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _usable_body(resp):
    """Return the response body if it carries usable resources, else None.

    The search_activities API returns a top-level 404 when the result set
    includes an action whose backing artifact is missing (an orphaned catalog
    entry), even though it still returns every action it could resolve. Keying
    success off the aggregate status_code therefore throws away valid data and
    makes common searches (email, query event, LLM) look like connection
    failures. Treat any response that carries resources as usable, regardless of
    the aggregate status; only a non-200 with no resources is a real failure.
    """
    body = resp.get("body") or {}
    if resp.get("status_code") == 200:
        return body
    if body.get("resources"):
        return body  # partial failure (e.g. orphaned artifact) — data still usable
    return None


def _raise_if_hard_failure(resp):
    """Raise RuntimeError for auth, rate-limit, and server errors.

    A 404 with no resources can just mean "no such action" (see _usable_body),
    but a 401/403/429/5xx means the answer is unknown. Reporting it as "no
    actions found" would steer the agent toward "that action doesn't exist".
    """
    status = resp.get("status_code")
    if isinstance(status, int) and (status in (401, 403, 429) or status >= 500):
        errors = (resp.get("body") or {}).get("errors") or []
        detail = "; ".join(e.get("message", str(e)) for e in errors if isinstance(e, dict))
        raise RuntimeError(f"Action catalog request failed (HTTP {status}){': ' + detail if detail else ''}")


def _fql_search(query, vendor_filter=None, limit=200):
    """Search actions using server-side FQL filter.  Returns (results, total).

    Falls back to None on FQL error so the caller can retry client-side.
    """
    parts = []
    if vendor_filter:
        parts.append(f"vendor:'{_fql_quote(vendor_filter)}'")
    if query:
        # The name filter matches only a lowercase term (live: name:'HTTP'
        # finds 0, name:'http' finds 18), so lowercase it.
        parts.append(f"name:'{_fql_quote(query.lower())}'")
    fql = "+".join(parts)

    client = get_client()
    results = []
    offset = 0
    total = None
    while True:
        try:
            resp = client.search_activities(filter=fql, limit=limit, offset=offset)
            body = _usable_body(resp)
            if body is None:
                return None
        except (ConnectionError, RuntimeError, OSError):
            return None  # FQL not supported / transient error — caller retries
        resources = body.get("resources", [])
        if not resources:
            break
        if total is None:
            total = body.get("meta", {}).get("pagination", {}).get("total", 0)
        results.extend(resources)
        offset += len(resources)
        if offset >= total:
            break
    return results


def _fql_vendor(vendor, limit=200):
    """Return all actions for a vendor using server-side FQL filter."""
    return _fql_search(query=None, vendor_filter=vendor, limit=limit)


# ── Local cache for full-catalog operations ────────────────────────────────


def _cache_owner():
    """Return a hash identifying the credentials the catalog is fetched with.

    Hashing keeps the client ID out of the cache file, which sits next to the
    script and outlives the session.
    """
    client_id, _secret, base_url = get_credentials()
    return hashlib.sha256(f"{base_url}|{client_id}".encode("utf-8")).hexdigest()


def _cache_age_seconds():
    """Return the cache file's age in seconds from its mtime, or None if absent."""
    if not os.path.isfile(_CACHE_FILE):
        return None
    try:
        return time.time() - os.path.getmtime(_CACHE_FILE)
    except OSError:
        return None


def _progress(*args, **kwargs):
    """Print a progress or cache notice to stderr, so --json stdout stays one document."""
    print(*args, file=sys.stderr, **kwargs)


def _load_cache(progress=False):
    """Load the cached catalog if it exists and is fresher than the TTL.

    Freshness is based on the cache file's modification time. A cache at or
    past _CACHE_TTL (1 hour) is treated as stale: this returns None so the
    caller re-fetches the live catalog, and prints an auto-refresh notice when
    progress is on. A cache filled with other credentials (another profile or
    CID), or written before caches recorded their owner, is also a miss.
    Returns the cached resources list, or None when the cache is absent, stale,
    unreadable, or belongs to other credentials.
    """
    age = _cache_age_seconds()
    if age is None:
        return None
    if age >= _CACHE_TTL:
        if progress:
            _progress(
                f"  Local action cache is {age / 3600:.1f} hours old "
                f"(TTL 1 hour) — auto-refreshing from API..."
            )
        return None
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("owner") != _cache_owner():
            if progress:
                print("  Local action cache belongs to other credentials — fetching this CID's catalog...",
                      file=sys.stderr)
            return None
        return data["resources"]
    except (json.JSONDecodeError, KeyError, OSError, AttributeError):
        return None


def _save_cache(resources):
    """Persist catalog to local cache file."""
    try:
        with open(_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "owner": _cache_owner(), "resources": resources}, f)
    except OSError:
        pass  # non-fatal — next run will just re-fetch


def _clear_cache():
    """Delete the local cache file."""
    try:
        os.remove(_CACHE_FILE)
        return True
    except FileNotFoundError:
        return False


def _fetch_page_with_retry(client, offset, max_retries=3, progress=False):
    """Fetch a single page of activities with retry logic. Returns body dict or None."""
    for attempt in range(1, max_retries + 1):
        try:
            resp = client.search_activities(limit=200, offset=offset)
            body = _usable_body(resp)
            if body is None:
                raise RuntimeError(f"API returned {resp['status_code']} with no resources")
            return body
        except (ConnectionError, RuntimeError, OSError):
            if attempt < max_retries:
                if progress:
                    _progress(f"\n  Connection error, retrying ({attempt}/{max_retries})...", flush=True)
                time.sleep(2 * attempt)
            else:
                if progress:
                    _progress(f"\n  Failed after {max_retries} retries at offset {offset}.")
                return None
    return None


def _paginate_all(progress=False):
    """Return the full action catalog, using cache when available."""
    cached = _load_cache(progress=progress)
    if cached is not None:
        if progress:
            age = _cache_age_seconds() or 0
            _progress(f"  Using cached catalog ({len(cached)} actions, {age / 3600:.1f} hr old)")
        return cached

    client = get_client()
    resources = []
    offset = 0
    total = None
    while True:
        body = _fetch_page_with_retry(client, offset, progress=progress)
        if body is None and not resources:
            raise RuntimeError(
                "Could not fetch the action catalog (check credentials and the "
                "Workflow API scope with: python common/scripts/auth.py)"
            )
        if body is None:
            # A page fetch failed mid-scan. Return whatever we gathered for THIS
            # run's immediate use, but do NOT persist it — a truncated cache with
            # a fresh mtime would silently serve incomplete results for the full
            # TTL, the exact failure the cache is meant to prevent.
            if progress and resources:
                _progress(
                    f"\n  WARNING: scan incomplete ({len(resources)} actions fetched "
                    f"before the error) — results not cached.",
                    flush=True,
                )
            return resources
        page = body.get("resources", [])
        if not page:
            break
        if total is None:
            total = body.get("meta", {}).get("pagination", {}).get("total", 0)
        resources.extend(page)
        offset += len(page)
        if progress and total:
            _progress(f"\r  Scanning actions... ({min(offset, total)}/{total})", end="", flush=True)
        if offset >= total:
            break
    if progress:
        _progress()

    # Only reached when pagination completed (no mid-scan failure), so the
    # catalog is whole and safe to cache.
    _save_cache(resources)
    return resources


# ── Search / filter helpers ────────────────────────────────────────────────


def list_vendors():
    """Aggregate all actions by vendor. Returns {vendor: {count, use_cases, has_permission}}."""
    vendors = {}
    for r in _paginate_all(progress=True):
        v = r.get("vendor", "Unknown")
        if v not in vendors:
            vendors[v] = {"count": 0, "use_cases": set(), "has_permission": True}
        vendors[v]["count"] += 1
        for uc in r.get("use_cases", []):
            vendors[v]["use_cases"].add(uc)
        if not r.get("has_permission", True):
            vendors[v]["has_permission"] = False
    return vendors


def _client_side_search(query, vendor_filter=None):
    """Scan the cached catalog for actions matching *query* (substring, case-insensitive)."""
    all_actions = _paginate_all(progress=True)
    out = []
    ql = query.lower()
    for r in all_actions:
        if vendor_filter and r.get("vendor", "").lower() != vendor_filter.lower():
            continue
        if ql in r.get("name", "").lower():
            out.append(r)
    return out


# Queries that name an action family by its namespace rather than its action
# names. The Real Time Response actions are called "Retrieve running processes",
# "Get file", and so on, so a name search for "RTR" finds only the CrowdStrike
# Test fixture. FQL can't filter on namespace (live: "namespace is an unknown
# property"), so these scan the cached catalog instead.
_NAMESPACE_ALIASES = {
    "rtr": "rtr.",
    "real time response": "rtr.",
    "real-time response": "rtr.",
}
TEST_VENDOR = "CrowdStrike Test"


def _namespace_for(query):
    """Return the namespace prefix a query names, or None."""
    return _NAMESPACE_ALIASES.get(" ".join(query.lower().split()))


def _namespace_search(prefix, vendor_filter=None):
    """Return catalog actions whose namespace starts with *prefix*, real ones first."""
    out = [r for r in _paginate_all(progress=True)
           if (r.get("namespace") or "").startswith(prefix)
           and (not vendor_filter or r.get("vendor", "").lower() == vendor_filter.lower())]
    # Built-in commands first (Retrieve running processes, Get file, ...), then
    # the CID's custom scripts, then any test fixture.
    return sorted(out, key=lambda r: (
        r.get("vendor") == TEST_VENDOR,
        (r.get("namespace") or "").endswith(".custom_script"),
        r.get("name", ""),
    ))


def search_actions(query, vendor_filter=None):
    """Search activities by name.  Uses FQL server-side filter first, then
    falls back to a smart client-side filter.

    FQL handles single-word queries well but returns 0 for multi-word
    substrings (e.g. "detection details").  For multi-word queries we:
      1. FQL-search the longest single word (returns a small result set fast)
      2. Client-side filter that small set for the full multi-word query
    This avoids the slow full-catalog scan entirely.
    """
    namespace = _namespace_for(query)
    if namespace:
        return _namespace_search(namespace, vendor_filter=vendor_filter)

    # Fast path — server-side FQL with the full query
    results = _fql_search(query, vendor_filter=vendor_filter)
    if results is not None and len(results) > 0:
        return results

    # FQL returned 0 or failed.  For multi-word queries, narrow via the
    # longest single word, then filter client-side on that small set.
    words = query.split()
    if len(words) > 1:
        longest = max(words, key=len)
        fql_results = _fql_search(longest, vendor_filter=vendor_filter)
        if fql_results is not None and len(fql_results) > 0:
            ql = query.lower()
            return [r for r in fql_results if ql in r.get("name", "").lower()]

    # Last resort — full catalog scan (single-word query that FQL missed,
    # or FQL error).  Uses cache if available.
    return _client_side_search(query, vendor_filter=vendor_filter)


def search_by_vendor(vendor):
    """Return all actions for a specific vendor."""
    # Fast path: server-side FQL. Its vendor match is case-sensitive (live:
    # vendor:'okta' finds 0, vendor:'Okta' finds 32), so an empty result falls
    # through to the case-insensitive client-side scan.
    results = _fql_vendor(vendor)
    if results:
        return results

    # Fallback: client-side scan, ignoring case
    return [r for r in _paginate_all(progress=True)
            if r.get("vendor", "").lower() == vendor.lower()]


def search_by_use_case(use_case):
    """Return all actions matching a use case substring (client-side, uses cache)."""
    ucl = use_case.lower()
    results = []
    for r in _paginate_all(progress=True):
        for uc in r.get("use_cases", []):
            if ucl in uc.lower():
                results.append(r)
                break
    return results


def list_actions(limit=25, offset=0, vendor_filter=None):
    """List activities with pagination."""
    if vendor_filter:
        all_for_vendor = search_by_vendor(vendor_filter)
        page = all_for_vendor[offset:offset + limit]
        return page, len(all_for_vendor)
    client = get_client()
    resp = client.search_activities(limit=limit, offset=offset)
    _raise_if_hard_failure(resp)
    body = _usable_body(resp) or {}
    resources = body.get("resources", [])
    total = body.get("meta", {}).get("pagination", {}).get("total", 0)
    return resources, total


def get_action_details(action_id):
    """Get full details for a specific action by ID."""
    client = get_client()
    resp = client.search_activities(filter=f"id:'{_fql_quote(action_id)}'")
    _raise_if_hard_failure(resp)
    body = _usable_body(resp) or {}
    resources = body.get("resources", [])
    return resources[0] if resources else None


# ── Formatting ─────────────────────────────────────────────────────────────


def format_action_summary(action):
    """Format an action for human display."""
    aid = action.get("id", "?")
    name = action.get("name", "?")
    desc = action.get("description", "")
    category = action.get("category", "")
    vendor = action.get("vendor", "")
    vendor_tag = f" [{vendor}]" if vendor and vendor != "CrowdStrike" else ""
    if vendor == TEST_VENDOR:
        vendor_tag += " (test fixture: fails release, don't use)"
    lines = [f"  {name}{vendor_tag}"]
    lines.append(f"    ID       : {aid}")
    if category:
        lines.append(f"    Category : {category}")
    if desc:
        lines.append(f"    Desc     : {desc[:120]}")
    return "\n".join(lines)


def _format_fields(title, fields):
    """Format the catalog's input_fields/output_fields list for --details.

    Each field is {name, display, type, multiple?, description?, source?}.
    A strict source lists the only values the field accepts.
    """
    if not fields:
        return []
    lines = [f"\n  {title} ({len(fields)}):"]
    for field in fields:
        ftype = (field.get("type") or "?") + ("[]" if field.get("multiple") else "")
        display = field.get("display", "")
        lines.append(f"    {field.get('name', '?')} [{ftype}]"
                     + (f"  {display}" if display else ""))
        desc = field.get("description", "")
        if desc:
            lines.append(f"      {desc[:120]}")
        source = field.get("source") or {}
        options = [o.get("id", o.get("name", "")) for o in source.get("options", []) or []]
        if options:
            kind = "one of" if source.get("strict") else "e.g."
            shown = ", ".join(str(o) for o in options[:12])
            more = f", ... ({len(options)} total)" if len(options) > 12 else ""
            lines.append(f"      {kind}: {shown}{more}")
    return lines


def format_action_details(action):
    """Format full action details including input fields."""
    lines = []
    lines.append(f"  Name        : {action.get('name', '?')}")
    lines.append(f"  ID          : {action.get('id', '?')}")
    lines.append(f"  Category    : {action.get('category', '')}")
    lines.append(f"  Description : {action.get('description', '')}")

    vendor = action.get("vendor", "")
    ns = action.get("namespace", "")
    use_cases = action.get("use_cases", [])
    has_perm = action.get("has_permission", True)
    # A vendor HTTP template is an Inline.HTTPRequest action, so it takes a
    # console credential (authentication_option), not a plugin config_id.
    is_http = action.get("class") == "Inline.HTTPRequest"
    is_plugin = not is_http and ("plugin" in ns or vendor not in ("CrowdStrike", "Unknown", ""))

    lines.append(f"  Vendor      : {vendor}")
    if use_cases:
        lines.append(f"  Use cases   : {', '.join(use_cases)}")
    if ns:
        lines.append(f"  Namespace   : {ns}")
    legacy_ns = action.get("legacy_namespace", "")
    if legacy_ns:
        # Unpinned output paths use this segment, e.g. the Charlotte AI LLM's
        # <node>.FaaS.nlpassistantapi.llminvocator_handler.completion.
        lines.append(f"  Output path : <node>.{legacy_ns}.<field>")
    if not has_perm:
        lines.append("  Permission  : NOT AVAILABLE (install app from CrowdStrike Store)")
    if is_plugin:
        lines.append("  Plugin      : Yes \u2014 requires config_id in workflow YAML")

    if is_http and action.get("id") == CROWDSTRIKE_HTTP_REQUEST_ID:
        lines.append("  HTTP        : Inline.HTTPRequest. Needs authentication_option "
                     "UseExisting (with the saved credential's config_id and "
                     "config_name) or CreateNew (see references/http-actions.md)")
    elif is_http:
        lines.append("  HTTP        : Inline.HTTPRequest. Set authentication_option "
                     "(see references/http-actions.md); no plugin config_id")

    lines.extend(_format_fields("Input fields", action.get("input_fields")))
    lines.extend(_format_fields("Output fields", action.get("output_fields")))

    # Every action needs a version_constraint in its workflow YAML, so derive
    # and print one for EVERY action — not just class-based ones. The value
    # pins against the action's declared semantic_version using its MAJOR
    # component:
    #   sem 0.0.100 -> ~0, sem 1.0.4 -> ~1, sem 2.3.0 -> ~2, no sem -> ~0.
    # Deriving from the real field avoids the common ~1 assumption the
    # authoring docs warn against. The Class line prints only when a class
    # exists.
    cls = action.get("class", "")
    if cls:
        lines.append(f"\n  Class              : {cls}")

    sem = action.get("semantic_version")
    constraint = f"~{str(sem).split('.', maxsplit=1)[0]}" if sem else "~0"
    if sem:
        note = f"(action declares semantic_version: {sem})"
    else:
        note = "(action declares no semantic_version)"
    # Ensure a blank line before the constraint when there's no Class line above.
    prefix = "" if cls else "\n"
    lines.append(f"{prefix}  version_constraint : {constraint}  {note}")

    return "\n".join(lines)


def format_vendors_table(vendors):
    """Format the vendors listing as a table."""
    total_actions = sum(v["count"] for v in vendors.values())
    total_vendors = len(vendors)
    lines = []
    lines.append(f"\nAvailable integrations ({total_vendors} vendors, {total_actions} actions):\n")
    lines.append(f"  {'Vendor':<35} {'Actions':>7}  Use Cases")
    _rule = "\u2500" * 75
    lines.append(f"  {_rule}")

    # Sort by action count descending
    for name, info in sorted(vendors.items(), key=lambda x: x[1]["count"], reverse=True):
        use_cases_str = ", ".join(sorted(info["use_cases"])) if info["use_cases"] else ""
        perm_flag = "" if info["has_permission"] else " *"
        lines.append(f"  {name:<35} {info['count']:>7}  {use_cases_str}{perm_flag}")

    lines.append("")
    lines.append('Use --vendor "NAME" to see all actions for a specific vendor.')
    lines.append("* = not all actions available (app may need installation)")
    return "\n".join(lines)


# ── CLI handlers ──────────────────────────────────────────────────────────


def _print_results(results, label, as_json=False):
    """Print a list of action results in summary or JSON format."""
    if as_json:
        print(json.dumps(results, indent=2))
    elif not results:
        print(f"No actions matching {label}.")
        print("  Try a shorter or broader search term "
              "(e.g. 'email' instead of 'send email to user').")
    else:
        print(f"\nFound {len(results)} action(s) matching {label}:\n")
        for r in results:
            print(format_action_summary(r))
            print()


def _print_paginated(items, total, offset, as_json=False):
    """Print a paginated list of actions."""
    if as_json:
        print(json.dumps({"resources": items, "total": total}, indent=2))
    else:
        print(f"\nActions (showing {len(items)} of {total}):\n")
        for a in items:
            print(format_action_summary(a))
            print()
        if offset + len(items) < total:
            print(f"  ... use --offset {offset + len(items)} to see more")


def _handle_vendors(args):
    """Handle --vendors command."""
    vendors = list_vendors()
    if args.use_case:
        vendors = {
            name: info for name, info in vendors.items()
            if any(args.use_case.lower() in uc.lower() for uc in info["use_cases"])
        }
    if args.json:
        out = {k: {"count": v["count"], "use_cases": sorted(v["use_cases"]),
                    "has_permission": v["has_permission"]} for k, v in vendors.items()}
        print(json.dumps(out, indent=2))
    else:
        print(format_vendors_table(vendors))


def _handle_search(args):
    """Handle --search command."""
    results = search_actions(args.search, vendor_filter=args.vendor)
    if args.use_case:
        results = [r for r in results if any(
            args.use_case.lower() in uc.lower() for uc in r.get("use_cases", [])
        )]
    _print_results(results, f"'{args.search}'", as_json=args.json)


def _handle_details(args):
    """Handle --details command."""
    action = get_action_details(args.details)
    if args.json:
        print(json.dumps(action, indent=2))
        if not action:
            sys.exit(1)
    elif not action:
        print(f"Action '{args.details}' not found.")
        sys.exit(1)
    else:
        print("\nAction details:\n")
        print(format_action_details(action))
        print()


def _handle_list(args):
    """Handle --list command."""
    if args.use_case:
        results = search_by_use_case(args.use_case)
        if args.vendor:
            results = [r for r in results if r.get("vendor", "").lower() == args.vendor.lower()]
        page = results[args.offset:args.offset + args.limit]
        _print_paginated(page, len(results), args.offset, as_json=args.json)
    else:
        actions, total = list_actions(limit=args.limit, offset=args.offset,
                                      vendor_filter=args.vendor)
        _print_paginated(actions, total, args.offset, as_json=args.json)


def _handle_use_case(args):
    """Handle --use-case (standalone) command."""
    results = search_by_use_case(args.use_case)
    if args.vendor:
        results = [r for r in results if r.get("vendor", "").lower() == args.vendor.lower()]
    _print_results(results, f"use case '{args.use_case}'", as_json=args.json)


def _handle_vendor(args):
    """Handle --vendor (standalone) command."""
    results = search_by_vendor(args.vendor)
    _print_results(results, f"vendor '{args.vendor}'", as_json=args.json)


# ── CLI ────────────────────────────────────────────────────────────────────


def main():
    """CLI entry point for action search."""
    parser = argparse.ArgumentParser(description="Search CrowdStrike Fusion actions")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--search", "-s", metavar="QUERY", help="Search actions by name")
    group.add_argument("--details", "-d", metavar="ID", help="Show full details for an action ID")
    group.add_argument("--list", "-l", action="store_true", help="List actions (paginated)")
    group.add_argument("--vendors", action="store_true", help="List all available vendors/integrations")
    group.add_argument("--clear-cache", action="store_true", help="Clear the local action cache")
    parser.add_argument("--vendor", metavar="NAME", help="Filter to a specific vendor")
    parser.add_argument("--use-case", metavar="TERM", help="Filter by use case")
    parser.add_argument("--limit", type=int, default=25, help="Results per page (default: 25)")
    parser.add_argument("--offset", type=int, default=0, help="Pagination offset")
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    args = parser.parse_args()

    if not any([args.search, args.details, args.list, args.vendors, args.vendor,
                args.use_case, args.clear_cache]):
        parser.error("one of --search, --details, --list, --vendors, --vendor, "
                     "--use-case, or --clear-cache is required")

    try:
        _dispatch(args)
    except (ConnectionError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


def _dispatch(args):
    """Run the selected action-search command."""
    if args.clear_cache:
        print("Cache cleared." if _clear_cache() else "No cache file found.")
    elif args.vendors:
        _handle_vendors(args)
    elif args.use_case and not args.search and not args.list:
        _handle_use_case(args)
    elif args.vendor and not args.search and not args.list:
        _handle_vendor(args)
    elif args.search:
        _handle_search(args)
    elif args.details:
        _handle_details(args)
    elif args.list:
        _handle_list(args)


if __name__ == "__main__":
    main()
