---
description: Show what each harness (Codex, Grok, Claude, others) offers right now
argument-hint: [harness | --all] [--refresh]
---

Run `fleet-run.cmd inspect --all` (or `fleet-run.cmd inspect <harness>` for one
harness) from `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/`, and
summarize the result for the user: models with their reasoning efforts, tool,
skill, MCP, plugin and hook counts, login state and quota. Add `--refresh` when
the user changed logins or plugins (snapshots are cached for 24 hours).
