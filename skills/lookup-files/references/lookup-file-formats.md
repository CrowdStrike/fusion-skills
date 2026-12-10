# Lookup File Formats and Limits

The Lookup API accepts two file types: CSV and JSON. The remote name must end in a
lowercase `.csv` or `.json`. Anything else, including `.txt`, `.CSV`, or a name
with no extension, is rejected with `invalid filename extension, supported
options: [.csv .json]` ([Next-Gen SIEM Lookup APIs](https://docs.crowdstrike.com/access?ft:originId=n53826fc)).
`create_lookup.py` and `update_lookup.py` check the name before they upload.

## CSV Format

Lookup files are most commonly uploaded as CSV (comma-separated values).

### Requirements

- **Header row required.** The first row must contain column names. Headers can't be empty and must be unique.
- **At least 2 columns.**
- **Comma-delimited.** Use commas as the field separator.
- **UTF-8 encoding.** Files must be encoded in UTF-8.
- **Consistent columns.** Every row must have the same number of fields. A row that doesn't is rejected with `Inconsistent number of columns in CSV file`.
- **Avoid a BOM.** A UTF-8 byte order mark was accepted and still matched in a live test, but leave it out so the first header is exactly the name you expect.

### Example

```csv
ip,category,source,added_date
10.0.0.1,c2,threat-intel,2026-01-15
192.168.1.100,scanner,internal-scan,2026-02-01
172.16.0.50,malware,external-feed,2026-03-10
```

### Quoting Rules

- Fields containing commas or white space must be enclosed in double quotes: `"New York, NY"`
- Fields containing double quotes must escape them: `"He said ""hello"""`
- Fields containing newlines must be quoted

## JSON Format

Lookup files can also be uploaded as JSON.

### Requirements

- **Valid JSON, as an array of objects or an object of objects.** Both shapes upload.
- **Consistent schema.** Each object should have the same keys.
- **UTF-8 encoding.**

`match()` supports JSON only in "a limited form", and `readFile()` can't read a
JSON lookup ([Lookup Files](https://docs.crowdstrike.com/access?ft:originId=rdb0abf5)).
In a live test, `readFile()` on a `.json` file failed with "is not in a supported
file format", and `update_lookup.py --mode append` or `--mode update` on one failed
with `File must be a CSV file.` Use CSV unless the data is already JSON.

### Examples

An array, where each object is a row. `match()` reads it like a CSV, with the
object keys as columns:

```json
[
  {"ip": "10.0.0.1", "category": "c2", "source": "threat-intel"},
  {"ip": "192.168.1.100", "category": "scanner", "source": "internal-scan"}
]
```

An object, where each key names a row:

```json
{
  "10.0.0.1": {"category": "c2", "source": "threat-intel"},
  "192.168.1.100": {"category": "scanner", "source": "internal-scan"}
}
```

`match()` compares `field=` with the top-level keys, and `column=` doesn't change
that: in a live test, `column=key` and `column=zzz` matched the same row, and with
no `column=` the query didn't fail as it does for a missing CSV header. The key
comes back only under the name you give `column=` and list in `include=`
(`column=ip, include=[ip, category]`). Without that, read it from the event's own
`field=`.

## Limits

| Limit | Value |
|-------|-------|
| File size through the API | CSV 200 MB, JSON 100 MB |
| Update frequency | The API docs say to update a file no more than once per hour |
| Fusion Create and Overwrite lookup file | The docs give 10 MB per uploaded file, about 1 MB of inline text, and at most 5 files in 30 seconds. The action catalog's own field text says 100 MB and 900 KB, so stay under the docs' figures. The catalog gives Save, Append, and Update the same 5-in-30-seconds limit |
| Console editor | Files under 1,000 rows and under 100 MB can be edited in place |

Sources: [Next-Gen SIEM Lookup APIs](https://docs.crowdstrike.com/access?ft:originId=n53826fc),
[Falcon Fusion actions](https://docs.crowdstrike.com/access?ft:originId=p7d19355), and
[Lookup Files](https://docs.crowdstrike.com/access?ft:originId=rdb0abf5).

The 5-files-per-30-seconds limit belongs to the Fusion actions. The API itself
accepted 7 creates in under 10 seconds in a live test, but a rapid burst still
goes against the once-per-hour guidance for any one file.

For a large CSV that changes a few rows at a time, send only those rows:
`update_lookup.py --mode append` adds rows, and `--mode update --key-columns <cols>`
replaces the rows whose key matches and adds the rest. Both use the entries
endpoint (`PATCH /ngsiem-content/entities/lookupfiles-entries/v1`), so the upload
holds the header and the changed rows, not the whole table. The endpoint takes
only CSV lookups, so `update_lookup.py` rejects a `.json` name in these modes.

## File Names

- The name must end in a lowercase `.csv` or `.json`.
- These prefixes are reserved, matched without regard to case, and rejected with
  `requested asset is read-only or reserved`: `aid_`, `cs_lookups_`, `cs_`, `ffc_`,
  and `platform_`.
- Other characters are allowed. A name with a space and parentheses uploaded in a
  live test, but it then has to be quoted everywhere, so stick to letters, digits,
  hyphens, underscores, and dots.
- Fusion lookup actions take names of 5 to 100 characters.
- Use lowercase with hyphens and a descriptive name: `ip-blocklist.csv`,
  `user-risk-scores.csv`. The filename is how CQL queries reference the file.

## Repositories (search domains)

Each lookup file lives in one repository, and `match()` finds it only from a
query that runs in that repository (see the cql-match-function reference). In a
live test with one file in each of `all`, `falcon`, and `third-party`, a query
against `search-all`, `investigate_view`, or `third-party` found only the file in
its own repository, and a query against `base_sensor` found none of them. So
`search-all` doesn't reach a file in `third-party` or `falcon`. The scripts'
`--domain` option names the repository:

| `--domain` | Repository | Notes |
|------------|------------|-------|
| `all` | All (`search-all`) | The default for every script. A query against `search-all`, including a workflow Event Query with `repo_or_view: search-all`, finds files here |
| `falcon` | Falcon (`investigate_view`) | For queries that run against the Falcon repository |
| `third-party` | Third Party | The repository the Fusion lookup actions use in the bundled tutorial playbook. A query has to run against `third-party` to find files here |
| `parsers-repository` | Parser Repository | Files used by log parsers |
| `dashboards` | Dashboards | Read only: `list_lookups.py` and `get_lookup.py` accept it, and the API rejects writes and deletes there |

`list_lookups.py --domain all` lists only the `all` repository's files, not every
repository. A file uploaded with `--domain falcon` doesn't show up there, and
deleting it needs `delete_lookup.py --domain falcon`. To use one file from two
repositories, upload it to each.

## Creating, updating, and labels

- **Creating a name that already exists fails.** `create_lookup.py` exits 1 with
  `asset already exists`, and the existing file is unchanged. Use
  `update_lookup.py` to change it.
- **`update_lookup.py` (replace mode) swaps in the whole file.** Rows missing from
  the new file are gone. Labels set on the file are kept.
- **Fusion workflows can only overwrite lookup files that workflows created**
  ([Falcon Fusion actions](https://docs.crowdstrike.com/access?ft:originId=p7d19355)).
  A file uploaded with these scripts or in the console can't be the target of a
  workflow's Overwrite lookup file action. Let the workflow create the file it
  maintains, or maintain it with these scripts instead.

## Lookup Files from Workflows

These Fusion actions work on lookup files (IDs from the live action catalog):

| Action | `id` | What it does |
|--------|------|--------------|
| Get lookup file metadata | `ace50afa2ea8438162f098b621f790fb` | Reports whether a file exists (`lookup_file_exists`) |
| Create lookup file | `51c4db34ab30465f796d7550f3e3e97b` | Creates a new file |
| Overwrite lookup file | `3fa82584a1c9103b21fb80477102a05b` | Replaces a file's whole content |
| Save lookup file | `5fd1eee8678f5c1aafc4c7f2ed2e549c` | Creates the file, or overwrites it if it exists |
| Append lookup file (CSV only) | `fe8acd4b4b2a30759745b2fcc6335306` | Adds rows |
| Update lookup file (CSV only) | `bd97b8cdd275c4aa09564189f725ae24` | Replaces rows that match on `lookup_file_csv_key_columns` (with `lookup_file_matching_ignore_case`) and adds the rest |
| Delete lookup file | `ec1e4739a14002a587308433614aeebd` | Deletes a file |

Each takes `lookup_file_name` and `lookup_file_repo`. Confirm the IDs and inputs
with the authoring skill's `action_search.py --details <id>` before you author.

CrowdStrike provides a built-in Fusion playbook called **"Introduction to
lookup file actions"** that shows the whole flow. Open it from Create workflow >
Workflow Playbooks in the Falcon console. It:

1. Checks whether a lookup file exists (Get lookup file metadata)
2. Creates the file if it doesn't exist
3. Otherwise overwrites it, appends rows to it, or updates rows by key, depending on the operation you choose
