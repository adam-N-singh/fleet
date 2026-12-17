---
description: Set up or refresh the fleet provider registry (interview + current model/pricing research)
argument-hint: [refresh]
---

Build or refresh the user's fleet provider registry. The finished artifact is
`.fleet/providers.json` (project-level) or `~/.fleet/providers.json`
(user-level — ask which they want; user-level is the right default for a
personal fleet used across projects).

Read first:
- `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/references/providers-guide.md` (schema)
- `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/config/providers.example.json` (shape)
- If a registry already exists (`python3 ${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/registry.py path`),
  load it — this is a refresh, preserve the user's strengths/weaknesses notes
  and routing order unless they say otherwise.

Then:

0. **If a registry already exists, show it and get direction before asking
   anything else.** Present the current setup in a compact summary — each
   provider with its access mode, default model, trust level, and the user's
   own notes, plus the routing order — and ask whether they want to (a) keep
   it unchanged (stop here), (b) adjust specific entries, or (c) redo the full
   interview. Never ask reconfiguration questions the existing registry
   already answers unless the user chose the full redo; for (b), touch only
   the entries they named and preserve everything else verbatim.

1. **Interview the user** about what they actually have. For each candidate:
   which CLIs are installed (`codex`, `agy` (Antigravity), `gemini`,
   `grok` (Grok Build), `cursor-agent`, `copilot`, `qwen`, `droid`, `amp`,
   `claude`, `opencode` — verify with `command -v`; note Gemini CLI was
   retired 2026-06-18 except for enterprise Gemini Code Assist licenses, so
   steer most users to `antigravity`), how they pay (subscription plan, API
   key, free tier, local),
   and for OpenCode-routed providers, which are authenticated
   (`opencode auth list`) and what local servers exist (LM Studio / Ollama).
   Do not add providers the user doesn't have access to — an aspirational
   registry causes failed dispatches, not capability.

   **Inspect what is really installed.** Run
   `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-run.cmd inspect --all --refresh`
   (it works from bash and cmd.exe) and summarize the result for the user:
   per harness, the models with their reasoning efforts, the tool, skill, MCP,
   plugin and hook counts, and login state and quota. Use it to ground the
   interview below: offer only models and efforts the inspection shows, and
   flag any harness that is not logged in. If a harness cannot be inspected,
   say so and carry on without that data; do not invent it.

   `inspect --all` lists Antigravity only when a registry provider already uses
   the `antigravity` adapter, and a registry that has none yet is the usual case
   here. So when `agy` is installed (`command -v agy`; on Windows it may be in
   `%LOCALAPPDATA%\agy\bin` even when the shell's PATH doesn't have it yet),
   also run
   `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-run.cmd inspect antigravity --refresh`
   and include its models, thought levels, plan and quota in the summary. Tell
   the user that each Antigravity inspect opens one session without a prompt
   (no quota is used), which `agy` saves as an untitled conversation in `agy
   conversations list`; inspect deletes that one conversation when it is done
   (an error line says if it couldn't).

   **Live workers.** Codex, Grok and Antigravity can run as *live* workers that
   Claude Code can steer and message. For these three adapters:
   - Set `"live": true` on the `codex` provider entry (when the user has
     Codex).
   - If the `grok` CLI is present (`command -v grok`) and the registry has no
     `grok` entry yet, add one with `"adapter": "grok"` and `"live": true`,
     modelled on the `grok` entry in `providers.example.json`. Leave its
     `enabled` to what the user wants; do not enable what they have no login
     for.
   - Likewise, if `agy` is present and the registry has no `antigravity` entry
     yet, add one with `"adapter": "antigravity"` and `"live": true`, modelled
     on the `antigravity` entry in `providers.example.json` (an entry that
     already exists just gets `"live": true`). Its efforts are
     per-model thought levels (an Orchestrator model takes none), so take the
     `default_effort` choices from the Antigravity inspection and leave it empty
     if the user doesn't want one; a registry effort that the chosen model lacks
     is dropped with a warning at start, never an error.
   - For each live provider, **ask the user** for its `default_effort` (one of
     the efforts the inspection listed for its model, or empty for the CLI's
     default), and offer, as optional, an `effort_by_task_type` map (for
     example `{"review": "high", "mechanical": "low"}`). Never pick an effort
     for them. For Antigravity, offer the levels the inspection lists, not a
     list of your own.

2. **Research current facts with web search.** For each provider the user has:
   current model names, per-token pricing for API access, context windows, and
   any notable recent strengths/weaknesses. Model names and prices change
   monthly — never write these from memory. Date-stamp findings in each
   provider's `notes` field (e.g. "pricing verified 2026-07").
   For each live provider, also research benchmark evidence for the models the
   user will use and record it in that provider's `benchmarks` list as objects
   `{"model": "...", "note": "...", "source": "<url>", "date": "YYYY-MM-DD"}`
   (all four are strings and `date` must be an ISO date: today's date for what
   you just read). Cite only what you actually found; skip a model rather than
   fill the field from memory. The fit-check (`fleet.py recommend`) shows these
   entries with their dates, so stale ones are visible.
   Also research the **supervisor's own model rates** — the current API list
   price of the model this session runs on, including cache read/write rates —
   and record them in the top-level `supervisor` block (see
   providers-guide.md). These rates price the
   counterfactual in pre-dispatch spend ballparks and the ledger's
   realized-savings figures; without researched numbers those estimates run on
   memory, which is exactly what this step exists to prevent. If the user is
   on a flat-rate plan, use the API list price for the same model — the market
   value of the quota delegation preserves.

3. **Draft the registry** with honest strengths/weaknesses (mark unverified
   claims as such), sensible `max_workers` (1 for local, 2 elsewhere), `trust`
   levels (`restricted` for small local models), and a cheapest-first
   `routing.prefer_order`. Costs: `flat` for subscriptions/free tiers,
   `per_token` with researched prices for API, `free` for local.

   Ask the user whether the **Claude subagent models** they delegate to
   (the cheaper models you can hand work to inside Claude Code, e.g. haiku or
   sonnet) should be listed in `supervisor.subagent_models` (a list of model
   name strings, inside the top-level `supervisor` block). Add the field only
   if they say yes, with the names they give.

4. **Show the draft to the user for correction before writing the file, and
   write nothing until they say yes.** This covers every registry change: new
   entries, `live`, `default_effort`, `effort_by_task_type`, `benchmarks` and
   `supervisor.subagent_models`, as well as edits to existing entries. Show a
   concise diff or summary of exactly what will change and ask for approval;
   if they decline or correct something, revise and ask again. Their lived
   experience of these models outranks anything you researched.
   After writing, run
   `python3 ${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/registry.py validate`
   and fix any problems.

5. Remind the user of per-CLI setup the registry can't do for them: `codex
   login`, Antigravity's `agy` Google login (or `GEMINI_API_KEY` /
   `ANTIGRAVITY_API_KEY`), gemini auth (enterprise only), `grok login`
   (needs SuperGrok / X Premium+), `cursor-agent login` or `CURSOR_API_KEY`,
   `copilot` login or `GH_TOKEN`, qwen API key or Coding Plan,
   `FACTORY_API_KEY` (droid), `amp login` or `AMP_API_KEY`, `opencode auth
   login` per provider, OpenCode
   permissions config for unattended runs, and LM Studio's local server if
   used (see the plugin README's per-provider setup section).
