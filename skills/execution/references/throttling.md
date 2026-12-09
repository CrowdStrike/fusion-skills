# Throttled workflow executions

When a workflow looks stuck — an action sitting "in progress" far longer than it
should — the cause is often **throttling**, not a failure. Falcon Fusion SOAR
deliberately paces an action when its execution volume exceeds a limit within a
time window: rather than failing, the action is queued and retried automatically
until it can proceed. This reference explains what you're seeing and when it
warrants action.

> Sourced from the Execution Monitoring page of the Falcon docs
> (https://docs.crowdstrike.com/access?ft:originId=z9a11c10) and the CrowdStrike
> Fusion product team's throttling notes. The console-visibility details (node
> state, metadata panel) describe the execution-detail UI; confirm the exact
> styling against your console, since UI can change.

## What throttling is

Throttling is **volume-based pacing**, applied per action:

- Each action has a limit on how many executions it can perform within a time
  window. Executions under the limit are never throttled; executions beyond it
  are queued and retried.
- **It retries automatically, with no manual step.** A throttled action is
  retried once capacity is available. The docs give no fixed retry interval or
  retry count. While it's throttled, its action timeout is extended up to
  **6 hours**.
- **After 6 hours it fails.** An action that still can't get capacity within 6
  hours fails with **"Action throttled and expired."** That one needs a manual
  retry. The docs say this typically follows sustained, extreme overload, such
  as a workflow that triggers itself in a loop, or a very high-volume trigger
  fanning out into an expensive action.
- **Sustained overload lowers priority.** When a workflow keeps generating far
  more requests than its limit allows, its throttled actions move to a
  lower-priority retry path. They still run, but are retried less aggressively.
- The docs don't say whether the limit is per workflow or shared across the CID.
  The Execution Monitoring dashboard's **Throttling (informational)** section
  lists throttled activities and workflows.

Throttling is **not an error** and does not mean a workflow is broken. It is the
platform staying within a volume limit.

## Recognizing it in the console

Throttling is surfaced on the **execution detail** view (open an execution from
the execution log), not the execution list:

- **On the execution graph**, a throttled action's node is visually distinct from
  a normal "in progress" node: an amber/yellow outline, a clock icon in place of
  the usual status icon, and a **"Throttled"** label.
- **In the action detail panel** (left side, always open), the action's status
  reads **"Throttled"** with a clock icon, and a throttle metadata block appears:

  | Field | Meaning |
  |-------|---------|
  | Throttled start time | When this action first began being throttled |
  | Rate limit | The volume limit being applied (e.g. `4/min`) |
  | Throttled count | How many times it has been queued/retried so far |
  | Last throttled time | Most recent time it was throttled |

  *Throttled start time* and *Rate limit* appear as soon as throttling begins.
  *Throttled count* and *Last throttled time* may read **"— updates on
  completion"** while the action is still running — they finalize once it stops
  retrying, and are not expected to update live. The metadata block stays visible
  after the action completes, as a record of why the run took longer.

"Throttled" is a **temporary, non-terminal state** like "in progress" — the
action is still active and keeps retrying. Only the 6-hour timeout makes it stop.

### Execution-level status

`Throttled` is an **action** status only. The workflow statuses in the docs are
Completed, Failed, In progress, and Action required, so a run whose action is
throttled still reads `In progress` from `get_execution_results.py` and
`monitor_execution.py`. To see the throttle, read the action's own status in
`activities[].status` (`--json`), or query the execution log: `status=Throttled`
appears on `details` records (one per action), never on `summary` records. See
`execution-log-queries.md`.

## When to act

- **Infrequent throttling is expected** and not a concern — a normal spike in
  execution volume. No action needed; it clears itself.
- **Sustained, continuous throttling** over a long period is more likely a
  workflow-design signal: the workflow is generating more volume than intended —
  a trigger firing too fast, or a loop without pacing. Consider:
  - spreading out execution timing,
  - batching calls,
  - using a slower trigger,
  - splitting the workflow,
  - or, where you control the pacing deliberately, a **Rate Limit** action
    (see `../authoring/references/deduplicate-ratelimit.md`) to smooth volume at
    the source.

## Debugging checklist

1. A workflow "stuck" in progress? Open the execution detail and check whether any
   node shows the **Throttled** state before assuming a hang or failure.
2. Read the throttle metadata block (rate limit, throttled count) to see how hard
   the action is being paced.
3. One-off throttling → let it retry; it resolves automatically.
4. Repeated throttling across many runs → treat it as a design issue and pace the
   source (see "When to act").
5. An action that failed with **"Action throttled and expired"** hit the 6-hour
   limit and needs a **manual retry**. It will not resume on its own.
