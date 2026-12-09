---
name: lookup-enrichment
description: Create and use lookup tables with third-party data for automated detection enrichment in Next-Gen SIEM
source: https://www.crowdstrike.com/tech-hub/ng-siem/falcon-next-gen-siem-creating-a-lookup-table-with-3rd-party-data-for-automated-enrichment/
skills: [authoring, lookup-files]
capabilities: [workflow, lookup-file, enrichment]
---

## When to Use

User wants to enrich detections or events with third-party context held in a reference table:
IP reputation, user risk scores, asset metadata, or an IOC list. A lookup file stores the
reference data in Falcon Next-Gen SIEM, and a CQL `match()` query joins it onto live events so
each detection carries the extra context automatically.

## Pattern

1. **Create the lookup file.** Use the **lookup-files** skill to upload a CSV with a header row
   whose first column is the match key (e.g. `ip,reputation,source`). List first
   (`list_lookups.py --search`), since creating a name that already exists fails. Then run
   `create_lookup.py`. It uploads to the `all` repository (`search-all`), and `match()` only
   finds a file from a query in the same repository, so run the query against `search-all`
   (an Event Query with `repo_or_view: search-all`), or upload with `--domain falcon` for a
   query against the Falcon repository.
2. **Verify it landed.** `get_lookup.py --name "<file>.csv"` confirms the content before any
   query depends on it.
3. **Enrich with `match()`.** In a CQL query (Next-Gen SIEM search or an Event Query action in a
   workflow), join the lookup onto events:
   ```
   match(file="ip-reputation.csv", column=ip, field=src_ip, include=reputation, strict=false)
   ```
   The matched columns appear as new fields on each event. `strict` defaults to `true`, which
   drops events with no match, so pass `strict=false` when the workflow should see every event.
4. **Act on the enriched data.** In a workflow, branch on the enriched field with a CEL
   condition (e.g. notify or contain when `reputation == "malicious"`).
5. **Keep the table fresh.** Run `update_lookup.py` to refresh third-party data: the default
   mode replaces every row, and `--mode update --key-columns ip` changes only the rows you send.
   The same filename keeps existing `match()` queries working. The API docs say to update a file
   no more than once an hour. If a workflow should refresh the file instead, let the workflow
   create it too: a workflow can only overwrite a lookup file that a workflow created.

## Key Actions

| Step | Tool / Action | Purpose |
|------|---------------|---------|
| Upload reference data | `create_lookup.py` (lookup-files skill) | Stores the third-party table in the `all` repository, or the one `--domain` names |
| Verify | `get_lookup.py` | Confirms content before queries depend on it |
| Join onto events | CQL `match()` | Enriches events with lookup columns |
| Branch on enrichment | Condition (CEL gateway) | Routes the workflow on the enriched field |
| Refresh | `update_lookup.py` | Updates data without breaking `match()` references |

**How they work together:** the lookup-files skill owns the *file* (create, verify, refresh);
the workflow (authoring skill) owns the *query and the response*. `match()` is the seam between
them. Column names are case-sensitive and must match the CSV header exactly. See
`skills/lookup-files/references/cql-match-function.md` for full `match()` syntax.

## When to Route Elsewhere

Stay here for reference-table enrichment driven by `match()`. For live, per-event API lookups
(calling an external reputation API at detection time) use the **http-actions** pattern instead.
If the enrichment needs a custom UI or a serverless function to transform results, route to
foundry-skills (`crowdstrike-falcon-foundry`).
