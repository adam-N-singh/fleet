---
description: Show what each harness (Codex, Grok, Claude, others) offers right now
argument-hint: [harness | --all] [--refresh] [--forget <model>]
---

Run `fleet-run.cmd inspect --all` (or `fleet-run.cmd inspect <harness>` for one
harness) from `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/`, and
summarize the result for the user: models with their reasoning efforts, tool,
skill, MCP, plugin and hook counts, login state and quota. Add `--refresh` when
the user changed logins, plugins or plan (snapshots are cached for 24 hours; a
refresh also forgets the models a worker found outside the plan). Models marked
`(not in plan)` failed a worker on the user's plan and are refused for 7 days;
after the user buys credits, `fleet-run.cmd inspect <harness> --forget <model>`
forgets one of them.
