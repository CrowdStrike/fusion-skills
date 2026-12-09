# CLAUDE.md

@AGENTS.md

The rest of this file covers what only applies to Claude Code.

## Plugin hooks

The plugin's hooks run automatically:

- **SessionStart**: `bootstrap.sh` builds or refreshes the plugin's Python venv at `~/.cache/claude-code-fusion/venv`
- **UserPromptSubmit**: `fusion-skill-router.sh` detects Falcon Fusion workflow intent and adds context steering toward the `workflows` orchestrator skill
- **PreToolUse**: `fusion-skill-router.sh` adds one reminder per detected prompt to invoke the `workflows` skill, and stops once a skill is invoked
- **PreToolUse (Skill)**: `fusion-foundry-bridge.sh` advises routing between `crowdstrike-falcon-fusion` (standalone workflows) and `crowdstrike-falcon-foundry` (Foundry apps)

All of them are advisory: they always exit 0 and never block a prompt, a tool call, or a skill invocation.
