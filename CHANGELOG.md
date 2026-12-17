# Changelog

This file tracks releases of the fleet plugin, which turns coding agents into supervisors of multi-provider AI coding worker fleets.

## [v0.9.0] - 2026-12-17

- Antigravity live workers (`"live": true` on an `antigravity` provider): fleet runs `agy acp` (tested on agy 1.5.32) in private mode, with model and thought level chosen per task and changeable with `fleet_set` (after a model change, the effort you chose is re-applied if the new model takes it; otherwise it is dropped and agy picks one the model takes; either way `fleet_who` shows the model and effort the session runs). You can message, steer (a second prompt) and interrupt it, and it can message back; permission requests are answered allow-once. A running worker can't be joined: after `fleet_handoff`, pick it up with `agy --conversation <id>` from the worker's folder (the Antigravity desktop app keeps its own conversations and doesn't see CLI ones). Workers load your own `agy` MCP servers and hooks, and start warns on an MCP server named `fleet`. Upgrading: add `"live": true` to your `antigravity` entry or run `/fleet-init`
- `fleet inspect antigravity` reports models with their per-model thought levels (Orchestrator models take none), the plan, quota by model group and your `agy` MCP servers, and `fleet recommend` offers Antigravity pairs. It uses no quota, but each inspect (cached about a day, also when only `agy usage` or `agy mcp list` failed: the error is shown) opens one `agy acp` session without a prompt that `agy` saves as an untitled conversation in `agy conversations list` (a global list); inspect then deletes that one conversation by id (`agy conversations clean -y <id>`), and says so in an error line if it can't. An `agy` older than 1.5, or one whose `agy acp` exits or doesn't answer, is reported as needing agy 1.5+ (tested on 1.5.32). `fleet inspect --all` lists Antigravity only when a registry provider uses the `antigravity` adapter; before that, run `fleet-run.cmd inspect antigravity --refresh`
- Efforts are checked per model for every harness: an effort you type that the model doesn't take is an error that lists what it does take, while one that came from the registry (`default_effort`, `effort_by_task_type`) is dropped for that start with a warning, so one provider-wide default stays usable across a model list
- The live path in `fleet-dispatch.sh` no longer needs the CLI on the shell's PATH: fleet finds `agy` in `%LOCALAPPDATA%\agy\bin` on Windows when PATH doesn't have it yet, and `FLEET_CLI_<NAME>` still wins. `AGY_CLI_DISABLE_AUTO_UPDATE=true` is set for fleet's own `agy` processes. A missing CLI is still `PROVIDER_UNAVAILABLE` (exit 3) for a supervisor, but `fleet.py start` checks the caller first: a live dispatch from a caller that isn't a supervisor now gets its identity error (exit 2) before the CLI check
- An effort-only `fleet_set` is checked against the model the worker runs: on a worker whose current model the plan excludes (Grok), it is now refused as not in the plan
- The one-shot Antigravity adapter passes the effort as `--effort` (needs agy 1.5.x, tested on 1.5.32; unlike a live worker's, it is not checked against the model's thought levels); its notes are corrected for agy 1.5 (it still prints plain text and has no resume; use a live worker to steer or resume)

## [v0.8.0] - 2026-12-09

- Live workers (opt-in per provider): with `"live": true` in the registry, Codex and Grok Build run as live sessions (a detached pilot per worker) that the supervisor can message, steer and wake, and that you can watch and join in the vendor's own app; falls back to a private, resumable session when the shared one is not available. Upgrading: an existing registry has no `live` field, and an unset `live` means one-shot, so nothing changes until you run `/fleet-init` or add `"live": true` to the codex or grok entry
- Fleet MCP server (declared inline in plugin.json) and a file message bus outside the repo; workers get four messaging tools and can never start, stop or steer workers
- Plugin hooks push worker messages to Claude Code after tool calls and on each prompt; Monitor on watch wakes it while idle; a fit-check reminder fires before implementation subagents
- Model and effort selection (your words, then registry, then CLI default) validated against what the harness reports; fleet inspect and fleet recommend gather capability and track-record evidence for a fit check across harness+model pairs
- Launcher finds a working Python (and caches it in ~/.fleet/python-path), fixing the Windows Store python3 stub for the fleet scripts, the MCP server and the hooks
- Opt-in Codex MCP install (install.sh --codex-mcp, install.ps1 -CodexMcp); /fleet-init, /dispatch and /fleet-status learn live workers, models and effort
- Deprecate the cursor adapter (Grok Build is now Cursor's CLI; use grok); registry.py list marks it DEPRECATED, and it keeps working for installs that still have cursor-agent
- SKILL.md no longer says --effort is codex only

## [v0.7.0] - 2026-08-03

- Measure the supervisor's own token usage instead of assuming it
- State the savings valuation basis in the ledger output
- Report realized savings from researched rates instead of guesses
- Add demo section with a real recorded session in README
- Match release asset filename in README

## [v0.6.3] - 2026-07-29

- Surface existing configuration before acting on it
- Note failure-path verification and the v0.6.2 phantom-status fix in the live-verified callout

## [v0.6.2] - 2026-07-28

- Fix bare 401/429 responses in adapter patterns that misclassify failures as auth/rate errors
- Drop duplicate version from marketplace listing, making plugin.json the single source of truth
- Pin marketplace listing version to 0.6.1
- Improves classification of HTTP response codes for better error handling

## [v0.6.1] - 2026-07-28

- Note live-verified adapters including codex, copilot, claude, and opencode

## [v0.6.0] - 2026-07-28

- Initial public release of the fleet multi-provider AI coding worker supervisor