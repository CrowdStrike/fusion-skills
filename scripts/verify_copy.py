"""
Write a copy of a workflow YAML file with a suffix added to its top-level name.

verify-workflows.sh imports this copy instead of the original, so it can never
act on a same-name workflow that already exists in the CID. The name is parsed
with PyYAML, as import_workflows.py does, so quoting, escapes, comments, and
block scalars come out the way the importer will read them. Only the name's own
value is replaced; every other byte of the file is kept.

Usage:
    python verify_copy.py SOURCE DEST SUFFIX   # write the copy
    python verify_copy.py --name SOURCE        # print the name only

Writing a copy prints a JSON object containing both names.
"""

import json
import os
import sys

# Run through the managed venv if PyYAML is missing (see common/scripts/_bootstrap.py).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "common", "scripts"))
import _bootstrap  # pylint: disable=wrong-import-position
_bootstrap.ensure_deps(__file__)
import yaml  # pylint: disable=wrong-import-position


def _name_value_span(text):
    """Return (name, start, end) for the top-level ``name`` scalar in ``text``."""
    try:
        root = yaml.compose(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"not valid YAML: {exc}") from exc
    if isinstance(root, yaml.MappingNode):
        for key, value in root.value:
            if key.value == "name" and isinstance(value, yaml.ScalarNode) and value.tag.endswith(":str"):
                return value.value, value.start_mark.index, value.end_mark.index
    raise ValueError("no top-level string 'name' to rename")


def read_name(source):
    """Return the workflow's top-level name, parsed the way the importer reads it."""
    with open(source, encoding="utf-8") as fh:
        return _name_value_span(fh.read())[0]


def write_copy(source, dest, suffix):
    """Write ``source`` to ``dest`` with ``suffix`` appended to its name.

    Returns (original_name, new_name). Raises ValueError, without writing
    ``dest``, when the file has no top-level string name.
    """
    with open(source, encoding="utf-8") as fh:
        text = fh.read()
    name, start, end = _name_value_span(text)
    new_name = name + suffix
    # A JSON string is a valid double-quoted YAML scalar, with every character
    # (quotes, backslashes, newlines) escaped the way YAML expects.
    # A block scalar's span (``name: >-`` and its indented lines) ends after its
    # last line break; keep that break so the next key stays on its own line.
    old = text[start:end]
    tail = old[len(old.rstrip("\r\n")):]
    copy = text[:start] + json.dumps(new_name, ensure_ascii=False) + tail + text[end:]
    if yaml.safe_load(copy).get("name") != new_name:
        raise ValueError("renamed copy did not parse back to the new name")
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(copy)
    return name, new_name


def main():
    """CLI entry point used by verify-workflows.sh."""
    args = sys.argv[1:]
    if not (len(args) == 3 or (len(args) == 2 and args[0] == "--name")):
        print("Usage: verify_copy.py SOURCE DEST SUFFIX | --name SOURCE", file=sys.stderr)
        sys.exit(2)
    try:
        if args[0] == "--name":
            print(read_name(args[1]))
        else:
            original, deployed = write_copy(*args)
            print(json.dumps({"name": original, "deployed_name": deployed}))
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
