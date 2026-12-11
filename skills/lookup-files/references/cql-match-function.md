# CQL match() Function Reference

The `match()` function in CrowdStrike Query Language (CQL) lets you enrich event
data by joining it with lookup files stored in Falcon Next-Gen SIEM.

## Basic Syntax

```
match(file="<filename>", column=<key_column>, field=<event_field>, include=[<col>, <col>])
```

| Parameter | Description |
|-----------|-------------|
| `file` | Name of the lookup file (as uploaded via `create_lookup.py`) |
| `field` | The **event field** whose value is matched against the key column (e.g. `RemoteIP`) |
| `column` | Column **in the lookup file** to match against (a CSV header, e.g. `ip`). Optional: it defaults to the name in `field`, so leave it out only when the header and the event field have the same name. If they differ, the query fails |
| `include` | Column(s) from the lookup file to add to the event. One name, or a list: `include=[category, source]`. Optional: leave it out to add every column except the key |
| `strict` | Defaults to `true`: events with no match are dropped. Set `strict=false` to keep unmatched events |
| `mode` | How the event value is compared with the key: `string` (exact, the default), `glob` (the key column holds glob patterns such as `*.example.com`), or `cidr` (the key column holds CIDR ranges such as `10.0.0.0/8`) |
| `ignoreCase` | `true` to compare without regard to case. This applies in `glob` mode too: `www.Example.com` matched `*.example.com` only with `ignoreCase=true` |
| `nrows` | How many matching rows to return per event. Defaults to 1 (in a live test with two rows for the same key, the one returned was the later row). `nrows=max` returns every match, one event per row |

These were checked live in Falcon Next-Gen SIEM:

- **`strict` defaults to `true`.** From two events where one matched, `match()` with no `strict` returned 1 event and `strict=false` returned 2. A query meant to enrich every event, matched or not, must pass `strict=false`.
- **`mode=cidr` matches an IP against ranges.** `10.1.2.3` matched rows for `10.0.0.0/8` and `10.1.0.0/16`. Use it for a network blocklist instead of listing every address. `mode=inner` and similar SQL- or Splunk-style values are rejected: the server lists `string`, `glob`, and `cidr` as the supported values.
- **`include=` is one argument.** Repeating it (`include=a, include=b`) fails the whole query with `The argument, 'include', is provided more than once. (Error: DuplicatedFunctionArgument)`. Use the list form.
- **There is no `dataset=`, `type=`, or `output=`.** Name the file with `file=`, and pick columns with `include=`.

**Do not swap `column` and `field`.** `column=` must be a real header in the lookup
file, and `field=` is the event field. Putting the event field name in `column=`
(e.g. `column=RemoteIP` when the lookup's header is `ip`) fails the query with
`Can't find column "RemoteIP" in the table.` Column names are case-sensitive, so
`column=IP` against a header of `ip` fails the same way. Read the headers with
`get_lookup.py` and use one of them for `column=`.

**A wrong-case `include=` fails silently.** `include=Category` against a header of
`category` adds nothing and raises no error, so the field you expect is simply
missing downstream.

**What a match adds to the event (verified live).** Without `include=`, a match adds every lookup column except the key column, so `include=` narrows the output rather than enabling it. With `include=[category, source]`, only those columns are added. The key column is added only when you name it in `include=` (`include=[ip, category]`). Otherwise read the matched value from the event's own `field=` (e.g. `RemoteIP`), which equals the key in `string` mode. In `glob` or `cidr` mode the key is the pattern or range, so name it in `include=` if a later step needs it.

## Where the lookup file must be

`match()` finds a lookup file only in the repository or view the query runs in.
`create_lookup.py` uploads to the `all` repository (`search-all`) unless you pass
`--domain`, so a query against `search-all` finds it. A query against the Falcon
repository (`investigate_view`) doesn't: it returns `Can't find "<file>"`. The
reverse also holds, and `search-all` doesn't reach a file in `third-party` either.
In a live test with one file in each of `all`, `falcon`, and `third-party`, a query
against `search-all`, `investigate_view`, or `third-party` found only its own
repository's file, and `base_sensor` found none. An Event Query in a workflow follows
the same rule: with `repo_or_view: search-all`, it finds a file uploaded to `all`,
and a Fusion lookup action with `lookup_file_repo: third-party` needs a query against
`third-party`. To use the same file
from both places, upload it to each
(`create_lookup.py --domain falcon` for the Falcon repository). The docs say the
same: "To use a lookup file across multiple views, you have to upload it to each
view" ([Lookup Files](https://docs.crowdstrike.com/access?ft:originId=rdb0abf5)).

`readFile()` reads CSV lookups only. On a `.json` file it fails with "is not in a
supported file format".

## Examples

### IP Blocklist Matching

Given a lookup file `ip-blocklist.csv`:
```csv
ip,category,source
10.0.0.1,c2,threat-intel
192.168.1.100,scanner,internal-scan
```

Add the blocklist columns to matching events, and drop the rest:
```
match(file="ip-blocklist.csv", column=ip, field=src_ip, include=[category, source])
```

### Keep Unmatched Events

Use `strict=false` to keep every event and add the columns only where there's a match:
```
match(file="ip-blocklist.csv", column=ip, field=src_ip, include=category, strict=false)
```

### Network Ranges (CIDR)

Given `internal-networks.csv` with ranges in its key column:
```csv
cidr,site
10.0.0.0/8,corporate
192.168.10.0/24,lab
```

Tag each event with the site its address belongs to:
```
match(file="internal-networks.csv", column=cidr, field=src_ip, mode=cidr, include=site)
```

### User Risk Score Enrichment

Given a lookup file `user-risk.csv`:
```csv
username,risk_score,department
jdoe,85,engineering
asmith,45,finance
```

Enrich authentication events with risk scores, matching user names in any case:
```
match(file="user-risk.csv", column=username, field=UserName, include=[risk_score, department], ignoreCase=true)
| risk_score > 70
```

### Asset Inventory Lookup

Given `asset-inventory.csv`:
```csv
hostname,owner,criticality,location
srv-web-01,platform-team,high,us-east
srv-db-01,data-team,critical,us-west
```

Enrich host events:
```
match(file="asset-inventory.csv", column=hostname, field=ComputerName, include=[owner, criticality])
| criticality="critical"
```

## Common Gotchas

| Issue | Fix |
|-------|-----|
| Unmatched events disappear | `strict` defaults to `true`. Add `strict=false` to keep them |
| `Can't find column "<name>" in the table.` | `column=` must be a lookup-file header in the same case, not the event field. Use `field=` for the event field |
| An `include` column is missing from results | Each name must match a header in the CSV exactly, case included. A wrong-case name adds nothing and raises no error |
| `The argument, 'include', is provided more than once.` | Use one `include=[a, b]` instead of repeating `include=` |
| `Can't find "<file>"` | The file isn't in the repository the query runs in. Upload it there, or run the query against the repository it's in (see Where the lookup file must be) |
| An IP doesn't match a range in the file | The default `mode=string` compares exact strings. Use `mode=cidr` for ranges, or `mode=glob` for wildcard patterns |
| Only one row comes back for a key with several | `nrows` defaults to 1. Use `nrows=max` to get every matching row |
| Performance degradation | Large lookup files (>100K rows) may slow queries. Consider filtering |
