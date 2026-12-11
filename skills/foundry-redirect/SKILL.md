---
name: foundry-redirect
description: >
  TRIGGER when the user asks to "build a Foundry app", "create a Foundry app",
  mentions manifest.yml, or needs a UI page/extension, serverless function,
  collection, or a Foundry API integration (an OpenAPI spec that shares a third-party
  API's operations, such as Okta, ServiceNow, or Jira, as reusable Falcon Fusion actions) built.
  DO NOT TRIGGER for a standalone Falcon Fusion workflow that only wires together existing
  actions, or that calls a third-party API directly with a Cloud HTTP Request. This skill declines Foundry-app requests and points to
  the crowdstrike-falcon-foundry plugin, so the redirect works even without plugin
  hooks. It yields to the real Foundry plugin when that plugin is also installed.
version: 1.4.0
updated: 2026-10-30
tags: [fusion, foundry, redirect, routing]
author: CrowdStrike
license: MIT
compatibility: Claude Code >=1.0
metadata:
  category: routing
---

# Falcon Foundry Redirect

If this skill triggered, the request is a **Falcon Foundry app**, not a standalone
Falcon Fusion workflow. It belongs to the sibling Falcon Foundry plugin. The
`fusion-skills` plugin builds Fusion workflows only.

Why this skill exists: the `workflows` orchestrator declines Foundry-app requests too,
but its description matches *Fusion workflow* language, so a "build a Foundry app"
prompt never loads it. On Claude Code, Codex, Copilot CLI, and Cursor a hook covers that gap. On
assistants that do not load plugin hooks, this skill's description matches Foundry-app
language directly and makes the redirect reachable.

## What to do

Do NOT author workflow YAML. Do NOT scaffold an app yourself. Respond with all three:

1. State plainly that this request needs a Falcon Foundry app, not a standalone Fusion workflow.
2. Name the plugin: **`crowdstrike-falcon-foundry`**.
3. How to install it: `/plugin install crowdstrike-falcon-foundry` in Claude Code, `/plugins` in Codex, `copilot plugin install CrowdStrike/foundry-skills` in Copilot CLI, `/add-plugin crowdstrike-falcon-foundry` in Cursor, or clone https://github.com/CrowdStrike/foundry-skills.

## When both plugins are installed

If `crowdstrike-falcon-foundry` is present, its own `development-workflow` skill matches
Foundry-app requests directly and handles them. It's a stronger match than this one, so the
agent picks it and this redirect never fires. That is correct. This skill is the safety
net for when the Foundry plugin is absent, not a competitor with it when present.

## Foundry app vs. standalone workflow

| Signal in the request | Route |
|---|---|
| "Foundry app", `manifest.yml`, a UI page/extension, serverless function, collection, or a Foundry API integration (an OpenAPI spec whose operations become reusable Fusion actions) | **Here**. Redirect to foundry-skills |
| A trigger plus existing Fusion actions only (no UI, function, collection, or API integration) | **`workflows`**. Handle it as a standalone workflow |
| Call a third-party API such as ServiceNow, Okta, or Jira from one workflow | **`workflows`**. A Cloud HTTP Request calls it with a credential set up in the console, no app needed. Redirect only when the user wants those operations as reusable actions for many workflows |
| "a workflow inside a Foundry app" | **Here**. The app owns the workflow, and Foundry scaffolds it |
| Fetch/summarize a population of alerts/detections the workflow doesn't already hold | **`workflows`**. A standalone CrowdStrike HTTP Request handles this without an app |
| Distribute it to other customers or CIDs as an installable (or certified) app | **Here**. A standalone workflow only moves by export/import, and its credential configs are CID-specific and don't travel. In a Foundry app, a FalconPy function (e.g. `Alerts`) authenticates automatically with the API scopes the app declares in `manifest.yml`, so the app works in each CID that installs it. Say this when you redirect. |
