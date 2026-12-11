"""
List and describe CrowdStrike Fusion workflow trigger types.

Queries the API for trigger activities and supplements with a built-in
catalog of trigger type YAML structures.

Usage:
    python trigger_search.py --list                  # Show the built-in trigger types
    python trigger_search.py --type "On demand"      # YAML structure for a type
    python trigger_search.py --events                # All Signal event values (API)
    python trigger_search.py --events detection      # Filter event values by text
    python trigger_search.py --fields Investigatable/EPP  # Payload field paths for a trigger
    python trigger_search.py --list --json           # Machine-readable output
"""

import argparse
import json
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "common", "scripts"))
import _bootstrap  # pylint: disable=wrong-import-position
_bootstrap.ensure_deps(__file__)  # re-exec via managed venv if deps are missing
from auth import get_client  # pylint: disable=wrong-import-position

# Fix Windows console encoding
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── Built-in trigger catalog ────────────────────────────────────────────────
# These document the YAML structure for each trigger type, derived from our
# 30 production workflows and the CrowdStrike API Reference.

TRIGGER_CATALOG = {
    "On demand": {
        "description": (
            "Manually executed via the Falcon console or the Workflow Execution "
            "API. Accepts user-defined input parameters via JSON Schema. "
            "(API-invoked workflows use this same type — 'API' is an execution "
            "method, not a distinct trigger type.)"
        ),
        "yaml_example": """\
trigger:
    next:
        - FirstActionName
    name: On demand
    parameters:
        $schema: https://json-schema.org/draft-07/schema
        properties:
            my_param:
                type: string
                title: My Parameter
                description: Describe this input field.
        required:
            - my_param
        type: object
    type: On demand""",
    },
    "Signal": {
        "description": (
            "Fires automatically when a CrowdStrike event occurs (detection, "
            "case, identity event, etc.). trigger.type is always 'Signal' and the "
            "trigger MUST carry an 'event' field naming the event source "
            "(the trigger category, e.g. 'Investigatable/NGSIEM'). Find event "
            "values with --events, and the payload field paths a trigger delivers "
            "with --fields <category>."
        ),
        "yaml_example": """\
trigger:
    next:
        - FirstActionName
    name: Detection > NG-SIEM Detection   # descriptive event-source label
    event: Investigatable/NGSIEM          # REQUIRED — the trigger category (--events)
    type: Signal                          # always 'Signal' for event triggers
    version_constraint: ~1
    # 'event' identifies the trigger; 'name' is a display label. Omitting
    # 'event' fails import with code 2003 'unknown trigger event named '. Do not
    # add a hex id. The pin picks the field namespace: ~1 exposes
    # Trigger.Detection.* (as --fields prints); unpinned exposes Trigger.Category.*.""",
    },
    "Scheduled": {
        "description": (
            "Runs on a cron-like schedule (e.g., every hour, daily). The trigger "
            "MUST carry 'event: Schedule'. The schedule block's fields are "
            "'time_cycle' (the cron expression) and 'tz' (the timezone), not "
            "'cron'/'timezone', which import but fail at release."
        ),
        "yaml_example": """\
trigger:
    next:
        - FirstActionName
    event: Schedule                 # REQUIRED — the trigger category
    type: Scheduled
    version_constraint: ~1          # the pin console exports carry
    schedule:
        time_cycle: "0 */6 * * *"   # cron expression (every 6 hours)
        start_date: ""              # empty unless bounding the start
        end_date: ""                # empty unless bounding the end
        tz: Etc/UTC                 # timezone
        skip_concurrent: true       # skip a run if the previous one is still going""",
    },
    "Inbound webhook": {
        "description": (
            "Fires when an external system POSTs JSON to a URL that Fusion "
            "generates for the workflow. Use it to drive a workflow from a SIEM, "
            "ticketing system, or threat feed outside Falcon. It has no 'event' "
            "field; instead it carries a 'webhook_config' block (payload schema, "
            "authentication, optional caller-IP allowlist). The URL is generated "
            "server-side and is not part of the exported definition, so create "
            "and manage this trigger in the console."
        ),
        "yaml_example": """\
trigger:
    next:
        - FirstActionName
    name: Inbound webhook
    type: Inbound webhook
    version_constraint: 0.0.2
    webhook_config:
        name: My Webhook
        webhook_schema:
            $schema: https://json-schema.org/draft-07/schema
            type: object
        auth_config:
            auth_type: basic_auth        # basic_auth | hmac | api_key
            basic_auth_config:
                username: <username>
        response_config:
            status_code: 200
        ip_mask: {}                      # optional allowed-caller CIDR ranges""",
    },
}


def search_event_triggers(query=None):
    """
    Fetch Signal event triggers from the Fusion trigger catalog.

    Each Signal trigger's `event:` value is its `category` in the API. Returns a
    list of {name, event, description, version} dicts, optionally filtered to
    those whose name or category contains `query` (case-insensitive).
    """
    try:
        client = get_client()
        triggers = []
        offset = 0
        while True:
            resp = client.search_triggers(offset=offset, limit=100)
            if not isinstance(resp, dict):
                break
            resources = resp.get("body", {}).get("resources", [])
            if not resources:
                break
            for res in resources:
                triggers.append(
                    {
                        "name": res.get("name", ""),
                        "event": res.get("category", ""),
                        "description": res.get("description", ""),
                        "version": res.get("version", ""),
                    }
                )
            if len(resources) < 100:
                break
            offset += 100
    except (ConnectionError, RuntimeError, OSError):
        return []

    if query:
        needle = query.lower()
        triggers = [
            t
            for t in triggers
            if needle in t["name"].lower() or needle in t["event"].lower()
        ]
    triggers.sort(key=lambda t: t["name"])
    return triggers


# Endings that look plural but are singular scalars (Status, Address, Analysis,
# Progress). Used only by the plural-name fallback below.
_SCALAR_PLURAL_SUFFIXES = ("ss", "us", "is")


def _field_is_array(field):
    """Return (is_array, certain) for a trigger/action field object.

    The Fusion action schema (``ActivityExtField``) carries a ``multiple``
    boolean — "Indicates this field is a list" — and populates it. When that
    flag is present it is authoritative: ``certain`` is True. The public
    ``search_triggers`` response (``TriggerExtField``) omits ``multiple``
    entirely, so for trigger fields there is no API signal and we fall back to a
    name heuristic: a leaf whose name is plural (ends in a plain ``s``, not the
    scalar-looking ``ss``/``us``/``is`` endings such as Status/Address/Analysis)
    is treated as a list. A ``bool`` field is never inferred as a list, so
    ``HasNewlyDetectedCredentials`` stays a scalar. ``certain`` is False for the
    heuristic, so callers can label it as inferred. Threading ``multiple``
    through means the annotation becomes exact automatically if the trigger
    endpoint ever exposes the flag.
    """
    if "multiple" in field:
        return bool(field["multiple"]), True
    if field.get("type") == "bool":
        return False, False
    name = field.get("name", "")
    leaf = name.rsplit(".", 1)[-1]
    if len(leaf) > 1 and leaf.endswith("s") and not leaf.endswith(_SCALAR_PLURAL_SUFFIXES):
        return True, False
    return False, False


def _flatten_trigger_fields(fields, prefix=""):
    """Flatten a trigger's fields[] tree into (path, type, display, array) rows.

    Top-level field `name` values are already fully-qualified dotted paths
    (e.g. ``Trigger.Detection.DetectionID``). A field with children has catalog
    type ``complex`` and is a list of objects (``Trigger.Detection.MitreAttack``
    holds ``Tactic`` and ``Technique``). Release rejects a dotted path into one
    (``Trigger.Detection.MitreAttack.Tactic``), so it's emitted as one row with
    marker "objects" and its child keys in the display column. The fourth
    element is otherwise "list" for a confirmed list (API `multiple` flag),
    "list?" when inferred from a plural name, or "" for a scalar.
    """
    rows = []
    for field in fields or []:
        name = field.get("name", "")
        path = f"{prefix}.{name}" if prefix else name
        children = field.get("fields")
        if children:
            keys = ", ".join(c.get("name", "") for c in children)
            rows.append((path, field.get("type") or "complex", f"list of {{{keys}}}", "objects"))
        else:
            is_array, certain = _field_is_array(field)
            marker = ("list" if certain else "list?") if is_array else ""
            rows.append((path, field.get("type", ""), field.get("display", ""), marker))
    return rows


def search_trigger_fields(category):
    """Return the payload field paths a trigger delivers, for a given category.

    `category` is a Signal `event:` value (e.g. ``Investigatable/EPP``). Returns
    a list of {path, type, display} dicts describing every leaf field in the
    trigger payload — the exact ``${data['Trigger....']}`` references available
    to downstream actions. Returns an empty list if the category is unknown.
    """
    try:
        client = get_client()
        resp = client.search_triggers(filter=f"category:'{category}'")
        if not isinstance(resp, dict):
            return []
        resources = resp.get("body", {}).get("resources", [])
    except (ConnectionError, RuntimeError, OSError):
        return []

    if not resources:
        return []
    rows = _flatten_trigger_fields(resources[0].get("fields", []))
    rows.sort(key=lambda r: r[0])
    return [
        {"path": p, "type": t, "display": d, "array": marker}
        for p, t, d, marker in rows
    ]


# Fields the trigger API advertises but release can't use as printed. Keyed by
# category. NG-SIEM Description is rejected as an unknown variable (confirmed
# live). validate.py carries the matching guards
# (NGSIEM_REJECTED_TRIGGER_FIELDS, RECON_REJECTED_EDR_FIELDS).
# Other list-of-object fields such as MitreAttack are printed as lists to map,
# not dotted paths, so they aren't listed here. Recon EDRs is listed because
# mapping it doesn't help: its dotted subpaths (EDRs.Email, EDRs.HostName) are
# rejected at release, and its records are partial or missing on many
# notifications, so read them with the Get exposed data records action.
RELEASE_REJECTED_FIELDS = {
    "Investigatable/NGSIEM": frozenset({
        "Trigger.Detection.Description",
    }),
    "ReconNotification": frozenset({
        "Trigger.ReconNotification.EDRs",
    }),
}

# Why each category's listed field isn't usable, and where to get the data.
SEVERITY_DISPLAY_HINT = (
    "Display text only. Branch on the numeric Severity field instead "
    "(1-5: >= 4 is High or Critical, == 3 is Medium)."
)

RELEASE_REJECTED_HINTS = {
    "Investigatable/NGSIEM": (
        "NOT release-valid: advertised here but release rejects it as an "
        "unknown variable. Hydrate this from the detection instead."
    ),
    "ReconNotification": (
        "Unreliable: its records are partial or missing on many notifications, "
        "and dotted subpaths such as .EDRs.Email are rejected at release. Use "
        "the Get exposed data records from a Recon notification action instead."
    ),
}


def _print_fields(category, as_json):
    """Print the payload field paths for a trigger category (from the API)."""
    fields = search_trigger_fields(category)
    if as_json:
        print(json.dumps(fields, indent=2))
        return
    if not fields:
        print(
            f"No fields found for category '{category}'. Check the value with "
            "--events, or verify credentials."
        )
        return
    print(f"\nPayload fields for '{category}' ({len(fields)}):\n")
    print("  Reference any of these downstream as ${data['<path>']}. These are the")
    print("  paths of a trigger pinned to version_constraint ~1; an unpinned trigger")
    print("  exposes the same data under Trigger.Category.* instead.")
    print(
        "  Fields marked (list of objects) can't be read with a dotted path: map\n"
        "  them, e.g. data['<path>'].map(x, x.<key>) or .exists(x, x.<key> == '...').\n"
    )
    print(
        "  Fields marked (list) or (list?) are multivalued: gate with "
        ".size() > 0 (not != ''),\n  and index an element with [0] "
        "(e.g. for a URL or variable). '?' = inferred from a plural name;\n"
        "  the trigger API omits an explicit array flag.\n"
    )
    rejected = RELEASE_REJECTED_FIELDS.get(category, frozenset())
    hint = RELEASE_REJECTED_HINTS.get(category, "")
    for field in fields:
        print(f"  ${{data['{field['path']}']}}")
        array_note = {
            "list": "  (list)",
            "list?": "  (list?)",
            "objects": "  (list of objects)",
        }.get(field.get("array", ""), "")
        meta = field["type"] + (f" — {field['display']}" if field["display"] else "")
        line = (meta.strip() + array_note).strip()
        if line:
            print(f"      {line}")
        if field["path"] in rejected:
            print(f"      {hint}")
        if field["path"].endswith(".SeverityDisplayName"):
            print(f"      {SEVERITY_DISPLAY_HINT}")
    print()


def list_all_triggers():
    """Return the built-in catalog of trigger types."""
    return {name: info.copy() for name, info in TRIGGER_CATALOG.items()}


def _print_events(query, as_json):
    """Print Signal event sources (name -> event value) from the API."""
    events = search_event_triggers(query or None)
    if as_json:
        print(json.dumps(events, indent=2))
    elif not events:
        print("No event triggers found (check credentials or QUERY filter).")
    else:
        print(f"\nSignal event sources ({len(events)}):\n")
        print("  Set trigger.event to the value shown; keep trigger.type: Signal.\n")
        for trigger in events:
            print(f"  {trigger['name']}")
            print(f"    event: {trigger['event']}")
        print()


def _print_list(triggers, as_json):
    """Print the built-in trigger type catalog."""
    if as_json:
        out = {name: {"description": info.get("description", "")} for name, info in triggers.items()}
        print(json.dumps(out, indent=2))
        return
    print(f"\nTrigger types ({len(triggers)}):\n")
    for name, info in triggers.items():
        desc = info.get("description", "")
        print(f"  {name}")
        if desc:
            print(f"    {desc[:120]}")
        print()


def _print_type(triggers, type_name, as_json):
    """Print the YAML structure for a single trigger type (case-insensitive)."""
    match = next(
        ((name, info) for name, info in triggers.items() if name.lower() == type_name.lower()),
        None,
    )
    if not match:
        print(f"Unknown trigger type '{type_name}'.")
        print(f"Available: {', '.join(triggers.keys())}")
        sys.exit(1)

    name, info = match
    if as_json:
        print(json.dumps({name: info}, indent=2))
        return
    print(f"\nTrigger type: {name}")
    print(f"  {info.get('description', '')}\n")
    example = info.get("yaml_example")
    if example:
        print("YAML structure:")
        print(example)
    else:
        print("  (No YAML example available — use the exported structure from an existing workflow)")
    print()


def main():
    """CLI entry point for trigger search."""
    parser = argparse.ArgumentParser(description="List CrowdStrike Fusion trigger types")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", "-l", action="store_true", help="List all trigger types")
    group.add_argument("--type", "-t", metavar="NAME", help="Show YAML structure for a trigger type")
    group.add_argument(
        "--events",
        "-e",
        "--search",
        "-s",
        nargs="?",
        const="",
        metavar="QUERY",
        help="List Signal event sources (name -> event value) from the API, "
        "optionally filtered by QUERY (e.g. --events detection). --search/-s is "
        "an alias, mirroring action_search.py.",
    )
    group.add_argument(
        "--fields",
        "-f",
        metavar="CATEGORY",
        help="List the payload field paths a trigger delivers, for a Signal "
        "category (e.g. --fields Investigatable/EPP). Prints ready-to-use "
        "${data['Trigger....']} references so you never guess a field path.",
    )
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    args = parser.parse_args()

    if args.events is not None:
        _print_events(args.events, args.json)
    elif args.fields:
        _print_fields(args.fields, args.json)
    elif args.list:
        _print_list(list_all_triggers(), args.json)
    elif args.type:
        _print_type(list_all_triggers(), args.type, args.json)


if __name__ == "__main__":
    main()
