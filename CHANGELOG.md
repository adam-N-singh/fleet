# Changelog

This file tracks releases of the fleet plugin, which turns coding agents into supervisors of multi-provider AI coding worker fleets.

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