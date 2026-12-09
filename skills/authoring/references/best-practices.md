# Fusion Workflow Best Practices

Operational guidance from building 30 CrowdStrike Fusion workflows (22 RAN + 8 PHI),
supplemented by official CrowdStrike recommendations.

---

## Workflow design

### Start simple, then iterate
Build the simplest version first (single action, no loops). Validate it works
end-to-end before adding loops, conditions, or error handling.

### Use the loop pattern for bulk operations
For "do X to each item in a list", always use:
```
CreateVariable → Action → UpdateVariable
```
This collects per-iteration results into `WorkflowCustomVariable` and surfaces them
via `output_fields`. See `assets/loop.yaml` template.

### Use sequential loops unless parallelism is safe
Set `sequential: true` in the loop `for` block. Parallel execution (`sequential: false`)
can cause race conditions with rate-limited APIs or stateful operations like containment.

### Fan out independent enrichment in parallel — and gate each on presence
When a workflow enriches several **independent** indicators (a domain, an IP, a
URL, a file hash) there is no data dependency between them, so run them
concurrently instead of chaining one after another. Fan out from the source node
by listing each branch's target directly in its `next:` array (see the "Parallel
fan-out" section in `yaml-schema.md`). Do not invent `default_parallel_*`
pass-through conditions — that synthetic shape crashes the console canvas. A
serial chain (`EnrichDomain → EnrichIP → EnrichHash`) is slower and misrepresents
the intent — if the user asked for "in parallel," a stacked single-column graph
is wrong.

Gate each branch on the indicator actually being present
(`cel_expression: data['...'] != null` or FQL `field:!null`). Without a gate the
workflow calls the enrichment API with an empty value on every run — e.g.
`.../domains/` with no domain — which wastes calls and can error. Enrich only
what the detection actually carries.

### Track results per iteration
Always create a `WorkflowCustomVariable` with enough fields to report success/failure
per item. Include the input value (e.g., `device_id`) so callers can correlate results.

---

## Action selection

### Containment actions
- **Contain device**: look up via `action_search.py --search "contain"`
- **Lift containment**: look up via `action_search.py --search "lift containment"`
- Containment maintains sensor connectivity — the host can still communicate with CrowdStrike

### IOC blocking vs. ThreatGraph lookup
- **Block** actions (hash/IP/domain) add indicators to the CrowdStrike IOC management system
- **Get devices associated with** actions query ThreatGraph for historical connections
- These serve different purposes: blocking prevents future access; ThreatGraph shows past exposure

### RTR (Real Time Response) actions
- RTR actions run commands on endpoints: process listing, file retrieval, memory dump
- They require an active sensor connection — if the host is offline, the action will fail
- Some RTR actions require elevated permissions (e.g., `runscript`, `put`)

### Third-party plugin actions
- Plugin actions (Okta, Entra ID, Mimecast, etc.) require:
  1. The plugin installed in the CrowdStrike Store
  2. A valid `config_id` for the plugin instance
- `config_id` values are **CID-specific** — they won't work across tenants
- Always search for the action via `action_search.py` to confirm availability

---

## version_constraint

### When to use it
- **Always** on `CreateVariable` and `UpdateVariable` (class-based actions)
- **Always** when the action response from `action_search.py --details` includes `class`
- **Every** other action needs one too — it just isn't gated on having a `class`

### The correct value
The value is the tilde range for the major component of the action's declared
`semantic_version`, and `~0` when the action declares none:

```yaml
version_constraint: ~1   # action's semantic_version is 1.x.y
```

So an action at `1.0.4` takes `~1`, one at `0.0.100` (Charlotte AI, most Store
plugins) takes `~0`, and one at `2.3.0` takes `~2`. Do not assume `~1`
everywhere — plenty of actions sit at major version 0. Read the
`semantic_version` from `action_search.py --details`, take its major component,
and prefer a known-good value from a vetted example when you have one, since the
platform is lenient and the vetted value always wins over a guess.

### What happens without it
Import validation fails with an error like:
```
version constraint required for activity class 'CreateVariable'
```

That failure is specific to class-based actions. A non-class action such as Device
Query imports and releases fine without a `version_constraint` — but read the next
section before you decide to leave it off.

### It also decides the shape of the action's output paths
Pinning a version changes how you reference that action's output, and the two
forms are mutually exclusive:

| `version_constraint` | Reference form |
|---|---|
| omitted | `${data['DeviceQuery.Device.query.devices']}` — carries the action's namespace |
| `~1` | `${data['DeviceQuery.devices']}` — node label plus field |

The middle segment is the action's `Namespace` from `action_search.py --details`.
Pin `~1` and keep the long path, and release fails with
`property "..." contains unknown variable "DeviceQuery.Device.query.devices"`.

**So adding a `version_constraint` to Device Query, Get device details, or Event
Query is a two-part edit:** add the pin *and* shorten every `${data['...']}`
reference to that action. Doing only the first produces YAML that imports and then
fails at release. Confirmed against a live tenant for those three.

**It doesn't hold for every action.** The Charlotte AI LLM Completion action keeps
its long path whether pinned to `~0` or unpinned:
`${data['<node>.FaaS.nlpassistantapi.llminvocator_handler.completion']}` released
both ways, and the short `${data['<node>.completion']}` failed release (code 2000).
`action_search.py --details` prints the long form as its `Output path` line when an
action has one. For an action not listed here, keep the path form the shipped
examples use, and check with a release in a test CID before changing it.

---

## YAML authoring gotchas

### Workflow names must be unique per CID
When re-importing a workflow, keep the name and re-import with
`import_workflows.py --replace` (it deletes the same-name definition, then imports),
or delete the existing definition first with `delete_workflow.py`. Don't rename it
to get past the duplicate check: the old definition stays orphaned in the CID.

### PLACEHOLDER markers
Templates use `PLACEHOLDER_*` markers. The `validate.py` pre-flight check catches these.
Replace ALL markers before attempting API validation.

### Quoting in property templates
Property values use `${data['path']}` syntax. Be careful with YAML quoting:
```yaml
# CORRECT — YAML treats this as a plain string
device_id: ${data['device_id']}

# ALSO CORRECT — explicit quoting
device_id: "${data['device_id']}"

# WRONG — single-quoted YAML string eats the single quotes in data['...']
device_id: '${data[''device_id'']}'   # This works but is fragile
```

### Boolean and integer values in UpdateVariable
Set these as bare values (no `${}` wrapping) when they're constants:
```yaml
WorkflowCustomVariable:
    contained: true           # Boolean constant
    count: 0                  # Integer constant
    device_id: ${data['id']}  # Dynamic value
```

### The null/"0" coercion in loops
The workflow engine silently converts null/missing fields to the string `"0"`.
When using custom variables for loop control (pagination), check both:
```
WorkflowCustomVariable.next:!null+WorkflowCustomVariable.next:!'0'
```

---

## Import/export considerations

### Import restrictions
Workflows **cannot** be imported if they use:
- Third-party plugin actions with CID-specific `config_id` values (from a different CID)
- Falcon Foundry template actions
- CID-specific event queries from a different CID

### Export restrictions
Workflows created from Falcon Foundry workflow templates **cannot** be exported.

### Testing before production import
Always validate first:
```bash
python validate.py workflow.yaml
```
This runs both pre-flight checks and API dry-run validation (`validate_only=true`).

---

## Execution and monitoring

### Use mock executions for testing
`POST /workflows/entities/mock-executions/v1` lets you test with fake trigger and
action data without affecting real systems. Use this for event-triggered workflows
that can't be tested with the execute endpoint.

### Poll for results
The execute endpoint returns immediately with an execution ID. To get results:
```bash
python skills/execution/scripts/trigger_workflow.py --id <def_id> --params '{"key":"val"}' --wait --timeout 120
```

### Execution statuses

| Status | Meaning |
|--------|---------|
| `In progress` | Still running |
| `Completed` | Completed successfully (the usual success status) |
| `Succeeded` | Completed successfully |
| `Failed` | One or more actions failed |
| `ActionRequired` | Waiting for human input |
| `Canceled` | Manually canceled |
| `NonRecoverable` | Permanent failure |

### Rate limiting
CrowdStrike API: 6,000 requests/minute per CID. This applies to all workflow API
calls including executions. Bulk operations should use sequential loops to stay within limits.

---

## Working with third-party integrations

### Identifying plugin vs native actions
- **Native actions** have `vendor: "CrowdStrike"` or a namespace like `containment`, `identity_protection.*`, `faas`
- **Plugin actions** have a third-party vendor (Okta, Microsoft, Netskope, etc.) and typically `namespace: "plugin.custom_integration"`
- Use `action_search.py --details <id>` to see the vendor, namespace, and plugin flag
- Use `action_search.py --vendors` to browse all available integrations and their action counts

### Finding config_id for plugin actions
Plugin actions require a `config_id` that identifies the configured integration instance:
1. Go to Falcon console → CrowdStrike Store → find the app (e.g., "Okta")
2. Open the app → Integration settings
3. Copy the config ID for the configured instance
4. Add it to the workflow YAML action properties:
```yaml
properties:
  config_id: "your-config-id-here"
  # ... other action properties
```
- `config_id` values are **CID-specific** — they won't transfer across tenants

### Common integration patterns
- **Okta session revocation**: Search `--vendor "Okta" --search "revoke"` — revoke user sessions during incident response
- **Entra ID group management**: Search `--vendor "Microsoft" --search "group"` — add/remove users from security groups
- **Netskope URL blocking**: Search `--vendor "Netskope" --search "url"` — block malicious URLs in Netskope
- **Zscaler block list**: Search `--vendor "Zscaler" --search "block"` — add IOCs to Zscaler block lists

### has_permission: false
When `action_search.py --details` shows `Permission: NOT AVAILABLE`, it means:
- The CrowdStrike Store app for that vendor is **not installed** in your CID, or
- The app is installed but **not configured** (missing integration settings), or
- Your API client credentials lack the required scope

Install and configure the app in the CrowdStrike Store before using those actions in workflows.

---

## Workflow limits

| Limit | Value |
|-------|-------|
| Loop iterations | 100,000 max |
| Python Script action | 60 s timeout |
| Event Query action | 1,800 s (30 min) timeout |
| HTTP Request action | 30 s default timeout, set per action and per retry |
| API rate limit | 6,000 req/min per CID |
| HTTP action response | 10 MB max, must be JSON object |

The timeouts come from the
[Falcon Fusion actions docs](https://docs.crowdstrike.com/access?ft:originId=p7d19355). The docs give no
overall execution-time cap for a workflow.
