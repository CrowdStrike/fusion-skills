---
name: lookup-file-management
description: Manage Next-Gen SIEM lookup files from inside a Falcon Fusion workflow (check metadata, then create-if-absent or overwrite/append/update) so a scheduled or email-driven job keeps a reference table current
source: https://www.reddit.com/r/crowdstrike/comments/1u2eg8d/workflow_wednesday_building_dynamic_lookup_files/
example: skills/authoring/examples/tutorials/intro-lookup-file-actions.yaml, skills/authoring/examples/tutorials/intro-receive-email-trigger.yaml
skills: [authoring, deployment, lookup-files]
capabilities: [workflow, lookup-file]
---

## When to Use

User wants a workflow that maintains a Next-Gen SIEM lookup file as a side effect of running,
creating the file the first time and overwriting, appending, or updating it on later runs. The
canonical shape is a metadata check followed by a branch: if the file does not exist, create it;
if it does, overwrite/append/update. This is grounded in two Content Library tutorial playbooks:

- **Primary reference:** `skills/authoring/examples/tutorials/intro-lookup-file-actions.yaml`
  (On demand trigger, then `Get lookup file metadata` → conditions on `lookup_file_exists` and the
  chosen `operation` → create / overwrite / append / update). Read this for the full structure.
- **Email-driven variation:** `skills/authoring/examples/tutorials/intro-receive-email-trigger.yaml`
  creates a lookup file from a `.csv` email attachment via a Signal trigger (`event: MonitoredEmail`),
  gating on the attachment name ending in `.csv`.

**Real-world corroboration:** the "Building Dynamic Lookup Files" Workflow Wednesday post shows
the same metadata-check-then-branch pattern driven by a **Scheduled** trigger: pull Tor relay IPs
with a Cloud HTTP Request, then `Get lookup file metadata` → condition `lookup_file_exists == false`
→ `Create lookup file`, else `Overwrite lookup file`. Swap the On demand trigger in the primary
example for a Scheduled trigger to build it. The Key Actions table says where each ID comes from.

**Only workflow-created files.** A workflow can only overwrite a lookup file that a workflow
created ([Falcon Fusion actions](https://docs.crowdstrike.com/access?ft:originId=p7d19355)). A file
uploaded with the lookup-files scripts or in the console can't be the target, so let the workflow
create the file it maintains, as the metadata-check-then-create branch below does.

## Pattern

1. **Trigger.** The primary example uses an On demand trigger taking `filename` (must end in `.csv`)
   and an `operation` enum (`overwrite`/`append`/`update`). For the WW scenario use a Scheduled
   trigger. For the attachment case, use a `Receive email` Signal trigger (`event: MonitoredEmail`,
   `version_constraint: ~1`).
2. **Check existence.** Call `Get lookup file metadata` (`lookup_file_repo: third-party`). It exposes
   `lookup_file_exists` and `lookup_file_name` for downstream references like
   `${data['GetLookupFileMetadata.lookup_file_name']}`.
3. **Branch on existence + operation.** Conditions gate on `GetLookupFileMetadata.lookup_file_exists`
   (`:false` vs `:true`) combined with the requested `operation` (e.g.
   `lookup_file_exists:true+operation:'overwrite'`).
4. **Write the file.** Route to the matching action: create when absent, and otherwise overwrite, append,
   or update. `update` uses `lookup_file_csv_key_columns` (e.g. `Employee_ID`) to match rows.
   Content is passed as `lookup_file_content_text` (`content_type: text`) or, for the attachment case,
   `lookup_file_content_file` with `content_type: file`.
5. **Validate, then deploy.** Run `validate.py`, then import and release to the CID.

## Key Actions

The first five rows and Print data are copied from `intro-lookup-file-actions.yaml`
(create-from-attachment and Print data are also confirmed in `intro-receive-email-trigger.yaml`).
Save and Delete come from the live catalog, as the note below the table says. Note the same
action ID covers a few named variants (e.g. append CSV-only and append-to-existing share one ID).

| Action | `id` | version_constraint |
|--------|------|--------------------|
| Get lookup file metadata | `ace50afa2ea8438162f098b621f790fb` | `~1` |
| Create a new lookup file | `51c4db34ab30465f796d7550f3e3e97b` | `~1` |
| Overwrite lookup file | `3fa82584a1c9103b21fb80477102a05b` | `~1` |
| Append lookup file | `fe8acd4b4b2a30759745b2fcc6335306` | `~1` |
| Update lookup file (CSV, keyed) | `bd97b8cdd275c4aa09564189f725ae24` | `~1` |
| Save lookup file (create or overwrite) | `5fd1eee8678f5c1aafc4c7f2ed2e549c` | `~1` |
| Delete lookup file | `ec1e4739a14002a587308433614aeebd` | `~1` |
| Print data | `aadbf530e35fc452a032f5f8acaaac2a` | `~1` |

Save lookup file and Delete lookup file aren't in the example YAML. Their IDs come from the live
action catalog (`action_search.py --search "lookup file"`), where both are at `1.0.2`. Save lookup
file replaces the metadata check and the create/overwrite branch with one step when you only ever
overwrite. The Fusion docs limit Create and Overwrite to 5 files in 30 seconds, an uploaded file of
up to 10 MB, and about 1 MB of inline text. The catalog descriptions of Save, Append, and Update
give the same 5-in-30-seconds limit.

The Receive email trigger uses `event: MonitoredEmail`, `type: Signal`, `version_constraint: ~1`,
and requires the O365 Monitored Mailbox app from the CrowdStrike Store. The Scheduled/Cloud HTTP
pieces of the WW variation are not in these two example YAMLs. Discover the HTTP action ID with
`action_search.py` and confirm its `config_id` in the target CID. Never invent one.

## When to Route Elsewhere

This keeps lookup-file maintenance inside the workflow. When you need to create, inspect, or refresh
lookup files outside a workflow (from the CLI, in bulk, or during development), use the **lookup-files**
skill's scripts directly. To *query* the file in CQL for detection enrichment, see the
`lookup-enrichment` use-case and the `match()` reference, and run the query against the
repository the workflow wrote to. `match()` finds a file only from that repository, so a file this
pattern writes to `third-party` needs a query against `third-party` (an Event Query with
`repo_or_view: third-party`), not `search-all`. To query from `search-all`, set
`lookup_file_repo: search-all` on every lookup action instead.
