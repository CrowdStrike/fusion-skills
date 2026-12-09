---
name: charlotte-agent-invocation
description: Automatically invoke a published Charlotte AI (AgentWorks) agent from a Falcon Fusion workflow when a detection fires, passing the detection ID so the agent can triage, correlate, and update cases
source: CrowdStrike Workflow Wednesday "Building an AI Agent with Charlotte AI AgentWorks" (https://www.reddit.com/r/crowdstrike/comments/1uxkatu/20260715_workflow_wednesday_building_an_ai_agent/)
skills: [authoring, deployment]
capabilities: [workflow, charlotte-ai, detection-trigger]
---

## When to Use

User has built and published a Charlotte AI agent in AgentWorks (for example, a
case-triage agent that groups related detections, checks for an existing open case,
and adds an analysis comment) and wants that agent to run automatically whenever a
detection fires, instead of invoking it by hand from the Charlotte AI console.

This use case is the Fusion half of the pattern only. Building, testing, and
publishing the agent happens in Charlotte AI > AgentWorks, not in a workflow. Once
the agent is published, AgentWorks offers a "generate a workflow using this agent"
option that produces the workflow described below; this use case documents how to
review and scope that workflow, and how to author an equivalent one from scratch.

## Pattern

1. **Trigger on the Detection type.** Use a Signal trigger on the `Detection`
   category, which fires for every detection. The generated workflow defaults to
   this broad trigger, so scoping it down is the important step (next).
2. **Scope with a condition on `Product`.** A Detection trigger fires for all
   detection products, so add a condition node whose parameter is `Product` and
   narrow to the detection type(s) the agent is meant to handle. Compare against
   the product's value, not its display string: `EPP` or `NGSIEM` (as
   `skills/authoring/examples/notifications/network-contain-endpoint-on-detection.yaml` does), not
   "EPP Detection" or "NG-SIEM Detection". Without this the agent runs (and spends
   Charlotte AI credits) on every detection in the tenant.
3. **Invoke the agent.** Read the published agent's Agent action with
   `action_search.py --details <id>` first. Each agent defines its own input and
   output schema ([AI Agents](https://docs.crowdstrike.com/access?ft:originId=hc723aa9)),
   so the action's inputs, outputs, and version come from that agent, not from a
   template. For a text agent that takes one prompt, the action looks like this:

   ```yaml
   invoke_agent:
       id: <agent action ID, discovered in this CID>
       name: <agent name, as action_search.py shows it>
       properties:
           input: ${data['Trigger.Detection.DetectionID']}
           credit_limit: 10          # optional Charlotte AI credit ceiling
       version_constraint: ~1        # ~<major> of the agent's semantic_version
       next:
           - print_reply
   ```

   Check these against `--details` for the agent you're invoking:

   - **Inputs.** A text agent takes `input` (string, the prompt or data for the
     agent), not `prompt`, plus an optional `credit_limit` (int, the Charlotte AI
     credit consumption limit). Some agents define their own inputs instead: of
     about 1,017 agent actions in one test CID's catalog, about 68 took custom
     inputs such as `detection_id` or `sha256`.
   - **`version_constraint`.** Use `~<major>` of the agent's `semantic_version`,
     the same rule as every other action. Most agents are at major 1, so `~1`, but
     54 of those 1,017 were at major 2 to 4. Don't carry the LLM Completion
     action's `~0` over to an agent action. An agent republished at a new major
     version needs its constraint raised to match, since agent major versions do
     not update automatically in workflows. (An earlier run reported that `~0` on
     a major-1 agent fails the deploy with `(2018) Action was not found, please
     select a new action.`. The API dry run accepts `~0`, so that failure, if it
     happens, comes at deploy or release. It wasn't reproduced in this review.)
   - **Outputs.** A text agent returns a plain string in `response`, read as
     `${data['<action key>.response']}` (there is also a `_reference_links` array
     of `{display, url}`). There is no `.output` segment and no `cs.json.decode()`
     for a text agent. About 130 agents in that catalog return structured outputs
     instead of `response`, so read their output names from `--details`. A later
     step consumes the output directly, e.g. a Print data action:

   ```yaml
   print_reply:
       id: aadbf530e35fc452a032f5f8acaaac2a
       name: Print data
       properties:
           text_data: ${data['invoke_agent.response']}
       version_constraint: ~1
   ```

   `Trigger.Detection.DetectionID` is the detection ID's path on a Detection
   trigger pinned to `~1`. An unpinned trigger exposes it under
   `Trigger.Category.Investigatable.*` instead, and release rejects the namespace
   the pin doesn't expose (see the namespace table in
   `skills/authoring/references/trigger-types.md`).
4. **Save, publish, and enable.** The agent receives the detection ID, performs its
   analysis, checks for related cases, and either recommends or takes approved
   action per its own instructions.
5. **Validate, then deploy.** Run `validate.py`, then import and release to the CID.

## Key Actions

The Agent action is generated per published AgentWorks agent and is **CID-specific**:
its action ID has the form `<agent UUID without dashes>_<CID>`, so it exists only in
the tenant where the agent was published and will not resolve in another CID.
Discover it with `action_search.py` in the target CID (or
`foundry workflows actions view --name "<agent name>"`), or ask the user which
published agent to invoke. Never fabricate or hardcode an agent action ID, exactly
as with plugin `config_id` values.

| Action | Role | Notes |
|--------|------|-------|
| Agent (published AgentWorks agent) | Invokes the agent with the detection ID | CID-specific ID; discover per tenant or ask the user |

## Gotchas

- **Human-in-the-loop vs. autonomous.** If the agent keeps the "Ask for clarification"
  tool enabled, it pauses for approval before making changes; those approvals surface
  under Charlotte AI > Action requests rather than completing automatically. Decide
  with the user whether the agent should be fully autonomous or gated on approval.
- **Credit consumption.** Each invocation spends Charlotte AI credits. The `Product`
  condition is what keeps an all-detections trigger from draining credits; set a
  per-action credit limit as a second guard.
- **Eligibility.** AgentWorks and Charlotte AI credits require a qualifying Falcon
  license and the Charlotte AI credits opt-in; a workflow that invokes an agent will
  not run usefully in a tenant without them.

## When to Route Elsewhere

Building the agent itself (prompt, tools, guardrails, testing) is Charlotte AI >
AgentWorks console work, not a Fusion workflow. Keep the workflow to the invoke
step. If the agent needs to reach an external system through an on-demand workflow,
that is a separate workflow the agent calls, not part of this trigger-and-invoke
pattern.

If you want the agent and the workflow packaged together and installable across
CIDs, that is a Falcon Foundry app rather than a standalone workflow. An app-scoped
workflow calls its own agent by the portable alias `id: ai_agents.<agent name>`,
which the Foundry API resolves per CID at deploy (see the `crowdstrike-falcon-foundry`
plugin). A standalone Fusion workflow has no app to resolve that alias against, so
it must use the CID-specific agent action ID discovered above — do not use the
`ai_agents.` alias in a standalone workflow.
