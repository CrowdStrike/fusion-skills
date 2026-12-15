# Fusion Workflow Trigger Types

All trigger types available for CrowdStrike Fusion workflows.
Sourced from the API Reference PDF, web docs, and our production workflows.

---

## On demand

Manually executed via the Falcon console or the Execute API endpoint.
Accepts user-defined input parameters via JSON Schema.

**FQL trigger.type value**: `On demand`

```yaml
trigger:
    next:
        - FirstAction
    name: On demand
    parameters:
        $schema: https://json-schema.org/draft-07/schema
        properties:
            device_id:
                type: string
                title: Device ID
                description: The CrowdStrike device/host ID.
        required:
            - device_id
        type: object
    type: On demand
```

**All 30 of our production workflows use this type.** It's the most common trigger for
automation that's called programmatically or from the Falcon UI.

Read an On demand parameter with no prefix: `${data['device_id']}`. An On demand
trigger has no `Trigger.Category` (release rejects it), but the common trigger
fields such as `${data['Trigger.ObservedTime']}` resolve (both confirmed live).

### Parameter schema features

- Uses JSON Schema draft-07
- Supports `string`, `integer`, `boolean`, `array`, `object` types
- Arrays use `items` (can be simple types or nested objects)
- Objects use nested `properties`
- `enum` creates a dropdown in the Falcon UI
- `minItems` enforces minimum array length
- `title` and `description` appear as labels/help text in the UI
- `format` can hint at input formatting (e.g., `yyyy-MM-dd'T'HH:mm:ssZ`)
- `default` sets a default value

---

## Event (Signal)

Fires automatically when a CrowdStrike event occurs. Different event types provide
different trigger data payloads.

**A Signal (event) trigger's `trigger.type` is `Signal`, and it MUST carry an
`event:` field** that names the event source (e.g. `event: Investigatable/NGSIEM`).
This is the field the import API resolves; omitting it fails import with
`code 2003: "unknown trigger event named "`. The same `event:` requirement applies
to Scheduled triggers (`event: Schedule`) — see the Scheduled section below. The
`event:` value is the trigger's
**category** as returned by `trigger_search.py` / the `search_triggers` API. The
canonical shape:

```yaml
trigger:
    next:
        - FirstAction
    name: Detection > NG-SIEM Detection   # descriptive event-source label
    event: Investigatable/NGSIEM          # REQUIRED — the trigger category
    type: Signal                          # always "Signal" for event triggers
    version_constraint: ~1
```

### The trigger's `version_constraint` picks the field namespace

A Signal trigger's pin decides where its payload fields live, the same way an
action's pin decides its output paths. Confirmed live on the NG-SIEM, EPP,
Identity, Zero Trust, Case, Workflow execution, Audit event, Phishing email, and
Host state triggers:

| Trigger pin | Field namespace | Example |
|-------------|-----------------|---------|
| unpinned, or `~0` | `Trigger.Category.<...>` | `Trigger.Category.Investigatable.Severity`, `Trigger.Category.ZeroTrust.EventType.HostScoreChange.OverallScore` |
| `~1` | the event's own namespace | `Trigger.Detection.Severity`, `Trigger.ZeroTrust.HostScoreChange.OverallScore`, `Trigger.Case.ID` |

Reading the other namespace imports and passes the API dry run, then release
fails with "Workflow has validation errors and cannot be enabled" (or "unknown
variable"). `trigger_search.py --fields` prints the `~1` paths, so **pin the
trigger with the `version_constraint` in the table below and use the paths
`--fields` lists**. An unpinned trigger that reads only `Trigger.Category.*` is
also valid (several Content Library exports use that form), but don't mix the
two. Unpinned or `~0`, every other namespace fails release, including the
event's own (`Trigger.ZeroTrust.*`, `Trigger.Case.*`). The eight fields common to
every trigger resolve either way: `Trigger.ID`, `Trigger.Category`, `Trigger.CID`,
`Trigger.Name`, `Trigger.SourceEventID`, `Trigger.SourceEventURL`,
`Trigger.SpecVersion`, and `Trigger.ObservedTime`. `validate.py` flags a read in
a namespace the pin doesn't expose.

The `event:` field identifies a Signal trigger. Its `name:` is a display label
only: a made-up name imports and releases. Do NOT add an `id:` to a Signal
trigger. Exported workflows carry no trigger id, and import doesn't need one.

### Common Signal `event:` values (verified against `search_triggers`)

| Event source (`name`) | `event:` (category) | `version_constraint` |
|-----------------------|---------------------|----------------------|
| `Detection` (EPP) | `Investigatable` | `~1` |
| `Detection > NG-SIEM Detection` | `Investigatable/NGSIEM` | `~1` |
| `Detection > Identity Detection` | `Investigatable/IDP` | `~1` |
| `Phishing email > Microsoft 365 microsoft o365` | `PhishingEmail/MicrosoftO365` | `~1` |
| `Receive email` | `MonitoredEmail` | `~1` |
| `Zero Trust Assessment > Host assessment change` | `ZeroTrust/HostScoreChange` | `~1` |
| `Case` | `Case` | `~1` |
| `Case > Case Created` | `Case/Created` | `~1` |
| `Audit event` | `FalconAudit` | `~1` |
| `Recon notification` | `ReconNotification` | `~1` |
| `Workflow execution` | `WorkflowExecution` | `~1` |

For an event source not in this table, discover its `event:` (category) with
`trigger_search.py` rather than guessing.

The Identity Detection trigger reads `Trigger.Detection.*` (the `--fields` list)
only when pinned to `~1`. The shipped
`identity-response/identity-detection-auto-resolution.yaml` pairs `~0` with
`Trigger.Category.Investigatable.*`, which is the valid unpinned form.

### Detection (EPP)

```yaml
trigger:
    next:
        - FirstAction
    name: Detection > EPP Detection
    event: Investigatable/EPP
    type: Signal
    version_constraint: ~1
```

EPP detection payload fields live under the **`Trigger.Detection.EPP.*`** namespace
(release-verified). Discover the full set — 90+ paths — with
`trigger_search.py --fields Investigatable/EPP`; do NOT guess. Common ones:

- `${data['Trigger.Detection.EPP.Process.SHA256']}` — offending process hash
  (the enrichment target; also `.MD5`). Parent/grandparent hashes live at
  `Trigger.Detection.EPP.ParentProcess.SHA256` and `.GrandParentProcess.SHA256`.
- `${data['Trigger.Detection.EPP.Behavior.IOCValue']}` + `.IOCType` — the IOC and its type.
- `${data['Trigger.Detection.EPP.Sensor.Hostname']}` / `.SensorID` / `.ExternalIP` / `.LocalIP`.
- `${data['Trigger.Detection.DetectionID']}`, `${data['Trigger.Detection.Name']}`,
  `${data['Trigger.Detection.SeverityDisplayName']}`.

These are the `~1` paths. With the trigger pinned to `~1`,
`Trigger.Category.Investigatable.*` is rejected at release as "unknown variable"
(an unpinned trigger is the reverse; see the namespace table above). Enrich
indicators straight from the trigger payload (e.g. send `Process.SHA256` to
VirusTotal); you do not need an Event Query to hydrate the detection.

**Severity is an integer (1-5) at `Trigger.Detection.Severity`, not a string.** Use numeric comparison in CEL conditions:

| Value | Display Name |
|-------|-------------|
| 1 | Informational |
| 2 | Low |
| 3 | Medium |
| 4 | High |
| 5 | Critical |

```yaml
# Correct: numeric comparison on the release-verified path
cel_expression: "data['Trigger.Detection.Severity'] != null && data['Trigger.Detection.Severity'] >= 4"

# Wrong: string comparison (field is numeric, not a string)
cel_expression: "data['Trigger.Detection.Severity'] == 'Critical'"
```

When a request names more than two tiers ("Critical or High", "Medium", "Low"), give each tier its own path by chaining conditions through `else`. A single `>= 4` check with one else branch sends Medium down the Low path, and a `== 3` check with no else drops severity 1 and 2. End the chain with an `else` so Low and Informational still get handled:

```yaml
conditions:
  severity_high_or_critical:
    next:
      - HighPath
    cel_expression: data['Trigger.Detection.Severity'] >= 4
    else:
      - severity_medium
  severity_medium:
    next:
      - MediumPath
    cel_expression: data['Trigger.Detection.Severity'] == 3
    else:
      - LowPath
```

To give a case the detection's severity, pass `Trigger.Detection.Severity` straight to Create a new Case's `severity_level`. Both use the same 1-5 scale, so no mapping is needed: checked live, 1-5 each created a case with that `severity_level` (and a `severity` score of 10, 30, 50, 70, or 90). Any other value fails the case step with a 400 and the run ends `Failed`, so set a fixed value instead when the severity comes from somewhere that isn't 1-5.

#### NG-SIEM detection (`event: Investigatable/NGSIEM`)

The NG-SIEM trigger follows the same pin rule as EPP. Pinned to `~1` (the table
above), its fields are the detection's own metadata under `Trigger.Detection.*`.
Unpinned, the same data is under `Trigger.Category.Investigatable.*`. Release
rejects the namespace the pin doesn't expose (confirmed live both ways):

| Field | Unpinned or `~0` | `~1` (release-verified) |
|-------|------------------|-------------------------|
| Detection ID | `Trigger.Category.Investigatable.InvestigatableID` | `Trigger.Detection.DetectionID` |
| Severity | `Trigger.Category.Investigatable.Severity` (int 1-5) | `Trigger.Detection.SeverityDisplayName` (string) |
| Name | (not checked) | `Trigger.Detection.Name` |
| Source URL | `Trigger.SourceEventURL` | `Trigger.SourceEventURL` (verified in shipped `ngsiem/close-duplicate-detections.yaml`) |

**Bare `${Trigger.X.Y}` vs `${data['Trigger.X.Y']}`.** Prefer the **`data['...']`
form inside string interpolation** (email `subject`/`body`, Charlotte AI
`user_prompt`, comment text, any property whose value is a longer string):
`${data['Trigger.Detection.DetectionID']}`. It's the form `validate.py` and the
null-safe `data[?'...']` variant expect. The **bare `${Trigger.X.Y}`** form is common
in console exports for **dedicated ID property fields** where the whole value is
that one variable (e.g. `investigatable_id: ${Trigger.Detection.DetectionID}`).
Both forms released inside an interpolated string in live probes (NG-SIEM `~1`
and On demand), so for a scalar the choice is about consistency, not release. A
list of objects is the exception: call a method on it only in the `data['...']`
form. The shipped
`close-duplicate-detections.yaml` uses both: bare for `investigatable_id:`,
`data['...']`-wrapped for interpolated `detection_id:`.

**Some NG-SIEM indicators ARE on the trigger: the ones `trigger_search.py
--fields Investigatable/NGSIEM` lists. Read those from the trigger directly (with
the trigger pinned to `~1`); use an Event Query only for fields not in that
list.** The rule is the `--fields` output:

- A scalar path it lists resolves at release, unless `--fields` marks it **NOT
  release-valid** (`Trigger.Detection.Description` is advertised but rejected).
- A field marked **(list of objects)** holds a list, and release rejects a dotted
  path into it. `Trigger.Detection.MitreAttack` is a list of `{Tactic, Technique}`
  objects, so MITRE data is on the NG-SIEM payload, but you read it with a list
  function: `data['Trigger.Detection.MitreAttack'].map(m, m.Tactic)` or
  `data['Trigger.Detection.MitreAttack'].exists(m, m.Tactic == 'Persistence')`.
  The same goes for `Trigger.Case.Alerts`, `Process.AssociatedFiles`, and the
  other list-of-object fields on other triggers: `Trigger.Case.Alerts.ID` and
  `Trigger.Detection.EPP.Process.AssociatedFiles.SHA256` fail release, and
  `data['Trigger.Case.Alerts'].map(a, a.ID)` passes. Keep the `data['...']`
  wrapper: the bare `${Trigger.Case.Alerts.map(a, a.ID)}` and
  `${Trigger.Case.Alerts.size()}` forms fail release. `validate.py` flags both
  the dotted and the bare form.
- A path it does not list is rejected.

Confirmed live with two release probes of identical shape (only the field name
changed):

- `Trigger.Detection.NGSIEM.SourceIPs` (in the `--fields` list) — **released.**
- `Trigger.Detection.NGSIEM.RemoteIP` (NOT in the list) — **release rejected it**:
  `property "HTTP Transaction" contains unknown variable
  "Trigger.Detection.NGSIEM.RemoteIP"`.

So do NOT guess indicator field names (the singular `RemoteIP` is a natural
guess and it fails). Run `--fields` and use exactly what it returns.

**The NG-SIEM indicator fields are multivalued (arrays).** `SourceIPs`,
`DestinationIPs`, `SourceHosts`, `DestinationHosts`, `HostNames`, `UserNames`,
`SourceProducts`, `SourceVendors` are all lists — `--fields` marks them
`(list?)`. Gate presence with `.size() > 0` (NOT `!= ''`, which release rejects
with `found no matching overload for '_!=_' applied to '(list(string), string)'`)
and index the first element with `[0]` when a scalar is needed (a URL segment, a
variable value):

```yaml
# CORRECT — plural indicator field is on the trigger and is an array
cel_expression: "data['Trigger.Detection.NGSIEM.SourceIPs'] != null && data['Trigger.Detection.NGSIEM.SourceIPs'].size() > 0"
request_url: "https://www.virustotal.com/api/v3/ip_addresses/${data['Trigger.Detection.NGSIEM.SourceIPs'][0]}"

# WRONG — comparing a list to a string; release rejects the CEL type
cel_expression: "data['Trigger.Detection.NGSIEM.SourceIPs'] != ''"

# WRONG — singular RemoteIP is not a trigger field; release rejects it
request_url: "https://www.virustotal.com/api/v3/ip_addresses/${data['Trigger.Detection.NGSIEM.RemoteIP']}"
```

> **Why the array flag isn't obvious:** the public `search_triggers` API returns
> only `name`/`display`/`type` for a trigger field — no array marker (the
> action-side `ActivityExtField` schema has a `multiple` boolean, but
> `TriggerExtField` omits it). `--fields` therefore infers "list" from the plural
> field name, shown as `(list?)`. Trust it: the plural NG-SIEM fields are arrays.

**For indicators genuinely NOT on the trigger** (anything `--fields` doesn't
list), hydrate with an Event Query and read from its `results` array:
`${data['HydrateDetection.results'][0].<Field>}`. See
`event-query-action.md` for that pattern. **Do NOT route query results
through an inline Python extractor** (`cs.json.decode(data['<Python>.output_stdout'])`)
— that form does not resolve at release. Read `results[0].<Field>` directly.

**Event Query hydration works for all NG-SIEM detection types** — match the
composite `DetectionID` against `Ngsiem.alert.id` (not `Ngsiem.detection.id`).
For **correlation-rule detections** the same `Ngsiem.alert.id = ?DetectionID`
query works, but it returns **multiple records** (the underlying events plus a
correlation "meta-event" that only signals the rule fired), so `results[0]` is
non-deterministic without a filter. Drop the meta-event and keep the real events
with `| xdr_type != correlation-rule-detection | report_name != *`, or project
named columns with `table([field1, field2, ...])`. Event Query is how you reach
the event-level detail that composed the detection; a **Get Detection Details**
action (or an HTTP Request to `/alerts/entities/alerts/v2` passing the composite
`DetectionID` as `composite_id`) returns the detection object instead — use it when
the object's summary fields are all you need. See
`event-query-vs-api.md`.

**Not every `Trigger.Detection.*` field resolves on the NG-SIEM trigger.**
`${Trigger.Detection.Product}` and `${Trigger.Detection.Description}` are available
on the **base `event: Investigatable`** trigger (the multi-product Detection trigger
— see `notifications/network-contain-endpoint-on-detection.yaml`, which branches on
`data['Trigger.Detection.Product'] == 'NGSIEM'`), but **release rejects them on the
dedicated `event: Investigatable/NGSIEM` trigger** with `property "…" contains
unknown variable "Trigger.Detection.Product"`. On the NG-SIEM trigger the product is
fixed (`NGSIEM`), so use a static string instead of the variable. Confirm exact
fields for your detection with a `trigger_search.py --events` lookup or a real
console export before relying on them.

### Case

Fires on case lifecycle events. **Cases are the current model for grouping and
tracking detections** — endpoint detection handling moved from incidents to cases,
so prefer a `Case` trigger over a legacy incident trigger for new workflows. The
`Case` family covers creation, status changes, and updates:

```yaml
trigger:
    next:
        - FirstAction
    name: Case > Case Created
    event: Case/Created
    type: Signal
    version_constraint: ~1
```

Other common case events (discover the full list with `trigger_search.py`):
`Case` (`Case`), `Case > Case Status Changed` (`Case/StatusChanged`),
`Case > Case Updated` (`Case/Updated`).

**Legacy incident triggers.** There is no plain first-class "Incident" detection
trigger. What remains is specialized: `CrowdScore incident` (`Incident`),
`Detection > NG-SIEM Incident` (`Investigatable/XDR`), and audit-only
`Audit event > Incident` (`FalconAudit/Incident`). Use `Case` for new work unless
you specifically need one of these.

### Zero Trust score change

```yaml
trigger:
    next:
        - FirstAction
    name: Zero Trust Assessment > Host assessment change
    event: ZeroTrust/HostScoreChange
    type: Signal
    version_constraint: ~1
```

Pinned to `~1` as above, read the score as
`${data['Trigger.ZeroTrust.HostScoreChange.OverallScore']}`. An unpinned trigger
exposes it as `${data['Trigger.Category.ZeroTrust.EventType.HostScoreChange.OverallScore']}`
instead (the form the Fusion SOAR Workflow APIs page shows). Mixing them fails
release (confirmed live).

### Audit event

Fires when a user performs actions in the Falcon console (incident updates,
detection changes, policy modifications).

```yaml
trigger:
    next:
        - FirstAction
    name: Audit event
    event: FalconAudit
    type: Signal
    version_constraint: ~1
```

### Recon notification

Fires when an item matches a Falcon Intelligence Recon monitoring rule (exposed
credentials, typosquatting domains, and so on). Release fails with `missing
required subscription to use trigger 'Recon notification'` on a CID without a
Recon subscription.

```yaml
trigger:
    next:
        - GetExposedDataRecords
    name: Recon notification
    event: ReconNotification
    type: Signal
    version_constraint: ~1
```

**Use `~1`, not `~0`.** Both import, but with `~0` release rejects every
`Trigger.ReconNotification.*` field as an unknown variable. `~2` fails import
with `trigger not found`.

**Use the base `ReconNotification` event for new workflows**, not the
`Recon notification > Recon notification creation`
(`ReconNotification/ReconNotificationCreation`) or
`Recon notification > Recon notification update`
(`ReconNotification/ReconNotificationUpdate`) sub-triggers.

Fields that release resolves on the base trigger include
`Trigger.ReconNotification.NotificationId`, `.MonitoringRuleName`, `.Priority`,
`.NotificationDate`, `.Topic`, `.Type`, `.Domain`, and
`.HasNewlyDetectedCredentials` (a `bool`). Run
`trigger_search.py --fields ReconNotification` for the full list.

**Don't read exposed data records from the trigger.** The trigger's `EDRs` is
a partial view of the notification. In the execution history of an
exposed-credentials workflow, `EDRs` was missing from the payload entirely in 10
of 40 runs, even with `HasNewlyDetectedCredentials` set to `true`. When it was
present, it often held fewer records than the action below returned for the
same notification, such as 3 instead of 20. `EDRs` is also a list of records
(each with `Email` and `HostName` keys), so `--fields` prints it as a list of
objects, and release rejects the dotted `Trigger.ReconNotification.EDRs.Email`
and `.EDRs.HostName` as unknown variables. `validate.py` flags a workflow that
uses them.

Get the full set with the **Get exposed data records from a Recon notification**
action instead. It's paginated: each call returns up to 500 records plus a
`scroll_token`. The first call returns a token even when it already holds every
record, so pass the token back in as the `scroll_token` property and call it
again. The call after the last
page returns no records and no `scroll_token`. Stop there: calling again with
the empty token starts over from the first page.

```yaml
GetExposedDataRecords:
    id: 90bf52fbdab54d9abb6832da7e2087a7_2bb508fe0b8c5f4cc1f193fadbae3820
    name: Get exposed data records from a Recon notification
    next:
        - NextAction
    properties:
        id: ${Trigger.ReconNotification.NotificationId}
    version_constraint: ~0
```

Its outputs are `${data['GetExposedDataRecords.reconExposedDataRecords']}`, a
list of records, and `${data['GetExposedDataRecords.scroll_token']}` for the
next page. Record fields include `login_id`, `email`, `domain`,
`credentials_domain`, `credential_status` (`newly_reported` or
`previously_reported`), `file_name`, `hash_type`, and `password`. Not every
record has `email`, and empty fields usually hold `-` rather than an empty
string. Records can carry a plaintext `password`, so leave it out of emails,
tickets, and logs unless you mean to send it. The action needs the same Recon
subscription as the trigger. CrowdStrike's out-of-the-box Recon playbooks, such
as **Send email with new exposed credentials list**, use this action, so start
from one of them when you can.

---

## Scheduled

Runs on a cron-like schedule.

**FQL trigger.type value**: `Scheduled`

Like a Signal trigger, a Scheduled trigger MUST carry an `event:` field naming its
category, which is `Schedule`. Omitting it fails import with
`code 2003: "unknown trigger event named "`. The schedule itself goes in a
`schedule:` block whose fields are **`time_cycle`** (the cron expression) and
**`tz`** (the timezone) — NOT `cron:`/`timezone:`. Those wrong names import but
fail at release with "missing timer_event_definition or schedule parameters for
trigger". Include `start_date`/`end_date` (empty strings unless bounding the
window) and `skip_concurrent`.

```yaml
trigger:
    next:
        - FirstAction
    event: Schedule            # REQUIRED — the trigger category
    type: Scheduled
    version_constraint: ~1
    schedule:
        time_cycle: "0 */6 * * *"   # cron expression — the field is time_cycle
        start_date: ""              # "" or MM-DD-YYYY, e.g. "10-23-2026"
        end_date: ""                # "" or MM-DD-YYYY
        tz: Etc/UTC                 # timezone — the field is tz, not timezone
        skip_concurrent: true       # skip a run if the previous one is still going
```

A standalone Scheduled workflow needs the `schedule:` block. Without it, the
workflow imports but has validation errors and won't release (confirmed live).
Foundry sample apps ship an `event: Schedule` trigger with no block, but that's an
app template, not a standalone workflow.

- **Dates.** `start_date` and `end_date` are `""` or `MM-DD-YYYY`, the form console
  exports write. An ISO date such as `"2027-01-01"` fails release. The docs say to
  remove an `end_date` line that's in the past before importing, or the import can
  fail ([Manage Workflows](https://docs.crowdstrike.com/access?ft:originId=bb70fd80)).
- **Pin.** Give the trigger `version_constraint: ~1`, as most Scheduled exports do. A live probe released both an unpinned and a `~1` Scheduled trigger reading `Trigger.ObservedTime`, so the pin is for consistency with exports, not a release requirement.
- **Frequency.** The console's shortest interval is **Minutes**, which offers every
  1 to 30 minutes and turns off **Skip if a previous execution is still in
  progress** ([Manage Workflows](https://docs.crowdstrike.com/access?ft:originId=bb70fd80)).
  A `*/15 * * * *` cron imported in a live probe. What a console Minutes schedule
  exports as is unconfirmed.

**Warning**: Disable scheduled workflows after testing to avoid rate limiting.

---

## API invocation (uses the On demand type)

A workflow triggered exclusively via the CrowdStrike Workflow Execution API.
"API" is an **execution method**, not a distinct trigger type — the workflow
still declares `type: On demand`. It behaves like On demand but is typically not
surfaced in the Falcon console trigger dropdown.

**FQL trigger.type value**: `On demand`

```yaml
trigger:
    next:
        - FirstAction
    name: On demand
    parameters:
        $schema: https://json-schema.org/draft-07/schema
        properties:
            input_data:
                type: string
        required:
            - input_data
        type: object
    type: On demand
```

---

## Calling one workflow from another

To build a child workflow that another workflow calls, give the child an
**On demand** trigger with the parameters it needs. Fusion makes each On demand
workflow available as an action, and the parent calls it like any other action,
passing those parameters ([Triggers](https://docs.crowdstrike.com/access?ft:originId=z19234b1),
[Actions](https://docs.crowdstrike.com/access?ft:originId=p7d19355)).

**Don't use `type: SubModel`.** `SubModel` is the loop-internal trigger in the
JSON model (see `json-structure.md`), not a workflow trigger. A workflow with
`type: SubModel` imports and passes the dry run, then fails release (confirmed
live). None of the 1,185 workflows in the test CID use it. `validate.py` rejects
it.

## Workflow execution (Signal)

To react when other workflows run or fail (for example, to alert on failures),
use the **Workflow execution** Signal trigger. Its fields are under
`Trigger.WorkflowExecution.*` when pinned to `~1` (confirmed live). Run
`trigger_search.py --fields WorkflowExecution` for the list.

```yaml
trigger:
    next:
        - FirstAction
    name: Workflow execution
    event: WorkflowExecution
    type: Signal
    version_constraint: ~1
```

---

## Inbound webhook

Started when an external system POSTs JSON to a URL that Fusion generates for the
workflow. Use it to drive a workflow from a SIEM, ticketing system, or threat feed
outside Falcon. It is the structural odd one out among trigger types: no `event:`
field, and a `webhook_config` block instead.

**FQL trigger.type value**: `Inbound webhook`

Create it in the console — the URL is generated there and is **not** part of the
exported/importable definition. A console export looks like this:

```yaml
trigger:
    next:
        - FirstAction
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
        ip_mask: {}                      # optional allowed-caller CIDR ranges
```

Limits and notes: authentication is required (Basic, HMAC, or API key); a workflow
can have only one webhook trigger; the payload must be raw JSON up to 1 MB; failed
requests are not retried. Read the payload downstream under
`Trigger.InboundWebhook.Data`: `${data['Trigger.InboundWebhook.Data']}` for the
whole body, or `${data['Trigger.InboundWebhook.Data.report_id']}` for one field.
This path comes from the six webhook workflows in the test CID that read the
payload, all of which use it. It wasn't checked with a new webhook.

---

## Execution notes

- **On demand** workflows can be executed via:
  - Falcon console → Workflow → Run
  - `POST /workflows/entities/execute/v1` with `definition_id` or `name`
  - Another workflow, which calls it as an action

- **Event triggers** fire automatically — no manual execution needed.
  They cannot be tested with the execute endpoint; use mock executions instead.

- **Deduplication**: The `key` parameter on the execute endpoint prevents
  duplicate executions. If omitted, every call gets a unique UUID.

- **`${Workflow.Execution.Time}`** is available in all trigger types.
