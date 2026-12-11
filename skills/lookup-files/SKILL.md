---
name: lookup-files
description: >
  Manage Falcon Next-Gen SIEM lookup files (CSV/JSON) for CQL match() queries.
  TRIGGER when user asks to create, list, update, or delete lookup files,
  or needs help with CQL match() function.
  DO NOT TRIGGER for Fusion workflows, action discovery, or workflow deployment.
  Use the workflows, authoring, or deployment skills.
version: 1.4.0
updated: 2026-10-30
tags: [falcon, ngsiem, siem, lookup-files, cql, threat-hunting]
author: CrowdStrike
license: MIT
compatibility: Claude Code >=1.0
allowed-tools: Bash(cd *), Bash(../../scripts/python.sh:*)
metadata:
  category: data-management
---

# Falcon Next-Gen SIEM Lookup Files

> Your role here is **Falcon Next-Gen SIEM lookup file specialist**.
>
> You manage lookup files that feed CQL match() enrichment. Treat lookup data as security-relevant: validate file contents, check before overwriting, and never expose credentials.
>
> **Required steps:**
> 1. List before creating: run `list_lookups.py --search "<name>"`. Creating a name that already exists fails with `asset already exists`. Change an existing file with `update_lookup.py`.
> 2. Prepare the file with a header row (CSV). The first row defines the `match()` columns.
> 3. Upload to the repository the query will run in, then verify with `get_lookup.py` before using the file in a CQL query.
>
> **Don't:** Replace a file's rows without confirming that's what the user wants (replace mode drops every row not in the new file), update one file more than once an hour, or log credentials.

Lookup files are CSV or JSON reference tables in Falcon Next-Gen SIEM that you query with
the `match()` function in CrowdStrike Query Language (CQL). Common uses: IP blocklists, user
risk scores, asset inventories, and IOC reference tables.

> **Running the scripts.** Run each command from this skill's folder, on one shell line: `cd <dir> && ../../scripts/python.sh scripts/<name>.py`. For `<dir>`, Claude Code uses `"$CLAUDE_PLUGIN_ROOT/skills/lookup-files"`, and Codex, Copilot CLI, Cursor, and Antigravity use the folder they loaded this SKILL.md from (e.g. `~/.agents/skills/lookup-files`). The wrapper bootstraps its own Python venv.

## Prerequisites

- **Python 3.13+** with `crowdstrike-falconpy` installed (`pip install crowdstrike-falconpy`)
- **CrowdStrike API credentials** with the **NGSIEM Lookup Files** scope (read/write)
- Access to a CID with Falcon Next-Gen SIEM enabled

### Required API Scopes

The **NGSIEM Lookup Files** scope, with read and/or write access:

| Use case | Read | Write | Enables |
|----------|:----:|:-----:|---------|
| Browse / download only | Yes | — | List, search, download |
| Full usage | Yes | Yes | Above plus create, update, delete |

### Credentials

`auth.py` resolves credentials from the first source that supplies both an ID
and a secret:

1. Environment variables: `FALCON_CLIENT_ID`, `FALCON_CLIENT_SECRET`, and the
   optional `FALCON_BASE_URL` (for CI and overrides).
2. TOML profile file `~/.cache/crowdstrike-falcon-fusion/credentials.toml`
   (profile chosen by `FALCON_PROFILE` or the file's `default` key).

> Run `/crowdstrike-falcon-fusion:setup` to configure credentials interactively (writes the TOML profile).

The scripts share auth via `common/scripts/auth.py`, which exposes
`get_ngsiem_client()` for Next-Gen SIEM operations. Test credentials:

```bash
../../scripts/python.sh ../../common/scripts/auth.py
```

## Core Workflow

### Step 1: List (check for duplicates)

```bash
../../scripts/python.sh scripts/list_lookups.py --list
../../scripts/python.sh scripts/list_lookups.py --search "blocklist"
```

### Step 2: Prepare the file

CSV needs a header row. The first column is typically the match key:

```csv
ip,category,source,added_date
10.0.0.1,c2,threat-intel,2026-01-15
192.168.1.100,scanner,internal-scan,2026-02-01
```

See `assets/example-ip-blocklist.csv` and `assets/example-user-risk.csv` for reference formats,
and `references/lookup-file-formats.md` for the full format rules.

### Step 3: Upload

```bash
../../scripts/python.sh scripts/create_lookup.py --file blocklist.csv --name "ip-blocklist.csv"
```

The remote name must end in a lowercase `.csv` or `.json` and can't start with a reserved prefix (`aid_`, `cs_`, `cs_lookups_`, `ffc_`, `platform_`). The file goes to the `all` repository (`search-all`). `match()` only finds a file from a query in the same repository, so for a query against the Falcon repository (`investigate_view`), pass `--domain falcon`. To use a file in both, upload it to each.

### Step 4: Verify

```bash
../../scripts/python.sh scripts/get_lookup.py --name "ip-blocklist.csv"  # add --domain if you uploaded with one
../../scripts/python.sh scripts/list_lookups.py --search "blocklist" --json  # lists only --domain (default: all)
```

Two repositories can each hold a file with the same name. Without `--domain`, get,
list, update, and delete all act on the `all` copy.

### Step 5: Use in CQL

Reference the file with the `match()` function (run in Falcon Next-Gen SIEM):

```
match(file="ip-blocklist.csv", column=ip, field=src_ip, include=[category, source])
```

`column=` is a header **in the lookup CSV** (`ip`), and `field=` is the **event
field** (`src_ip`). Swapping them fails the query with `Can't find column`.
`strict` defaults to `true`, so events with no match are dropped. Add
`strict=false` to keep them. Use `mode=cidr` to match IPs against ranges. See
`references/cql-match-function.md` for full syntax and examples.

### Step 6: Update

```bash
# Replace every row (rows missing from the new file are gone)
../../scripts/python.sh scripts/update_lookup.py --name "ip-blocklist.csv" --file updated-blocklist.csv

# Add rows
../../scripts/python.sh scripts/update_lookup.py --name "ip-blocklist.csv" --file new-rows.csv --mode append

# Replace the rows whose key matches, and add the rest
../../scripts/python.sh scripts/update_lookup.py --name "ip-blocklist.csv" --file changed.csv --mode update --key-columns ip
```

Replace mode keeps the file's labels. Append and update send only the rows in
`--file`, so use them for a large table that changes a few rows at a time. They
work on CSV lookups only. Pass
`--ignore-case` with `--mode update` to match keys without regard to case. Pass the
same `--domain` the file was created with.

### Step 7: Delete

```bash
../../scripts/python.sh scripts/delete_lookup.py --name "ip-blocklist.csv" --confirm  # pass the same --domain the file was created with
```

## Lookup Files from Workflows

Fusion has actions to get a lookup file's metadata and to create, overwrite, save,
append to, update, and delete one. The built-in "Introduction to lookup file actions"
playbook checks whether a file exists, then creates it or overwrites, appends, or
updates it. **A workflow can only overwrite a lookup file that a workflow created**,
so a file uploaded with these scripts can't be the target of a workflow's overwrite.
To build such a workflow, use the **workflows** orchestrator skill in this plugin.
`references/lookup-file-formats.md` lists the action IDs. This skill handles the
lookup files themselves, not the workflow that drives them.

## Script Reference

| Script | Purpose | Key flags |
|--------|---------|-----------|
| `list_lookups.py` | List and search lookup files | `--list`, `--search`, `--domain`, `--json` |
| `get_lookup.py` | Download a lookup file | `--name`, `--output`, `--domain` |
| `create_lookup.py` | Upload a new lookup file | `--file`, `--name`, `--domain`, `--json` |
| `update_lookup.py` | Replace, append to, or update rows in a lookup file | `--name`, `--file`, `--mode`, `--key-columns`, `--ignore-case`, `--domain`, `--json` |
| `delete_lookup.py` | Delete a lookup file | `--name`, `--domain`, `--confirm`, `--json` |
| `verify_lookup.py` | Verify a lookup resolves via CQL `match()` (upload, match a known row, delete) | `--file`, `--name`, `--column`, `--keep`, `--json` |

`verify_lookup.py` always adds a unique prefix to the probe's remote name. Use `--name` to change the basename, not to target an existing lookup. With `--keep --json`, the `filename` field reports the actual uploaded name.

All scripts import shared auth from `common/scripts/auth.py` via `get_ngsiem_client()`.
Create/list/get/update/delete need the **NGSIEM Lookup Files** scope (read/write).
`verify_lookup.py` is a maintainer verification tool and additionally needs the
**NGSIEM** scope (read/write) to run the CQL `match()` query. Regular lookup use
does not.

## Common Pitfalls

| Problem | Fix |
|---------|-----|
| CSV header missing | The first row MUST be column names. `match()` references them by name |
| `match()` drops events | `strict` defaults to `true`. Add `strict=false` to keep unmatched events |
| An `include` column is missing | Names are case-sensitive, and a wrong-case `include=` adds nothing without an error. Match the header exactly |
| `Can't find "<file>"` in a query | The file is in a different repository from the query. Upload it with `--domain` set to the query's repository |
| "lookup file not found" on get/update/delete | Confirm the exact filename with `list_lookups.py --search`, and pass the `--domain` it was created in |
| `asset already exists` on create | The name is taken. Use `update_lookup.py`, or pick another name |
| `invalid filename extension` | The remote name must end in a lowercase `.csv` or `.json` |
| `Inconsistent number of columns in CSV file` | Every row needs the header's column count. Ensure UTF-8 and comma delimiters |

## Reading Guide

| Document | When to read |
|----------|--------------|
| `references/cql-match-function.md` | Writing CQL queries that use lookup files |
| `references/lookup-file-formats.md` | Preparing CSV or JSON files, limits, repositories, and the Fusion lookup actions |
