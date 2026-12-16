# Antigravity as a live fleet worker

**Status:** draft for approval. It extends
[the live-fleet design](2026-12-09-live-fleet-design.md); read that first.
Evidence is in [the spike findings](2026-12-16-antigravity-live-spike-findings.md).

## Intent

The user now has a Google Antigravity subscription (Google AI Pro). They want
Antigravity to be a fleet worker on equal terms with Codex and Grok Build:
- Claude starts it with a chosen model and effort.
- Claude can message it, steer it mid-task and interrupt it.
- The worker can message back.
- `fleet inspect` and `fleet recommend` know its models, efforts and quota.

They also asked whether the work could make a running worker visible in the
Antigravity desktop app, so they could interact with it there. That was
investigated, and it is deferred (see "Desktop app").

## Goals

- **The adapter goes live.** `"live": true` on an `antigravity` provider starts
  a live worker through `agy acp`. It gets the same lifecycle, states, bus,
  messaging tools, hooks, status, watch, handoff and stop as Codex and Grok.
- **Model and effort per task.** The effort is Antigravity's `thought_level`.
  Both are checked against what the inspection reports for that model, and
  both can be changed mid-session with `fleet_set`.
- **Inspect reports Antigravity** without spending quota:
  - models, with efforts and the default for each;
  - plan tier;
  - quota by group;
  - MCP servers.
- **The fit check offers Antigravity.** `fleet recommend` lists Antigravity
  harness+model pairs, Claude models run through Antigravity included.
- **The one-shot adapter's stale notes get corrected.** It also starts passing
  the effort.

## Non-goals

- **Live join, in any form.** That covers the desktop app, a second `agy`
  process and Remote Control. The spike showed the app can't see CLI
  conversations. A second process writing into the conversation is invisible
  to fleet and corrupts its history.
- **A desktop-app worker** driven through `agentapi`. That is a possible later
  project; see "Desktop app".
- **Antigravity as a supervisor,** and fleet's MCP server inside your own,
  non-worker `agy` sessions.
- **Per-group cooldowns.** Antigravity's quota is split into a Gemini group and
  a Claude/GPT group, but a cooldown stays per provider, as today.

## Anti-goals

- **Claiming visibility that isn't there.** The WATCH line and the docs must
  say the worker can't be joined live and must not be opened while it runs.
- **Littering the user's Antigravity history.** Inspect's probe sessions must
  not show up in the user's projects.
- **A Grok regression.** Any code shared with the Grok driver moves without
  changing what it does, and Grok's tests pass unchanged.
- **Broader permissions than Codex and Grok get.** Each request is answered
  allow-once, never allow-always.

## Constraints

- **`agy`:** tested on 1.5.32. Use `agy acp` (ACP protocol version 1, newline
  JSON-RPC on stdio). Fail clearly when `agy acp` is missing.
- **Python:** the standard library only, as for the rest of `fleetlib`.
- **Windows first,** with POSIX kept working. CI runs both.
- **Finding the binary.** The installer puts `agy.exe` in
  `%LOCALAPPDATA%\agy\bin` and adds that folder to the user PATH. Processes
  started earlier, such as the Claude desktop app and its pilots, don't see the
  new PATH. So `cli_argv("agy")` falls back to that folder when `agy` isn't on
  PATH, and `FLEET_CLI_AGY` still wins. The POSIX installer's default folder
  is the builder's to check.
- **No secrets in tests or docs.** Fixtures and docs are scrubbed of emails,
  tokens and home paths (`<HOME>`).

## Approaches considered

1. **CLI over ACP (`agy acp`), as with Grok. Chosen by the user.** It is
   documented, it reuses fleet's ACP experience, and it gives steering,
   messaging, model and effort.
2. **Desktop app via `agentapi`. Deferred, see below.** The conversations
   would show in the app. But the interface is undocumented, fleet can't read
   turn state or messages through it, and it needs the app running.
3. **Headless `agy -p --input-format stream-json` held open. Dropped.** It
   gives multi-turn but no cancel and no mid-turn steer, so it is weaker than
   ACP for the same work.
4. **Pointing `agy acp --app-data-dir` at the desktop app's data. Rejected.**
   The two use different storage formats (`.db` and `.pb`), and it risks the
   app's own data while the app runs.

## Decided with the user

- **Build the CLI-over-ACP worker now.**
- **Look into the desktop app,** particularly whether they could interact with a
  worker there. Result: not through the CLI. See "Desktop app" for what it
  would take.

## Design

### Driver: `drivers/antigravity.py`

`AntigravityDriver(ProcessDriver)` drives one `agy acp` session. Its shape
follows `GrokDriver`, but it is simpler: Antigravity has no shared service, no
queue announcements and no prompt ids.

- **Spawn.**
  - Command: `cli_argv("agy") + ["acp"]` in the worker's cwd.
  - Environment: `worker_env(...)` plus `AGY_CLI_DISABLE_AUTO_UPDATE=true`, so
    the binary doesn't self-update under a running worker.
  - Mode is always `private`.
- **Open.**
  - `initialize`, using the same payload as Grok.
  - Then `session/new` with `{cwd, mcpServers: [fleet entry]}`. When resuming,
    `session/resume` with `{sessionId, cwd, mcpServers}` instead. The fleet
    entry is the same name/value env list as Grok's.
  - Then apply the model, then the effort, with `session/set_config_option`
    (configId `model`, then `thought_level`).
  - Model and effort are applied again after a resume, because the spike
    suggests they don't survive it.
  - Note `configOptions` to learn the current model and effort and the
    display names.
- **The session event.**
  - Mode `private`.
  - WATCH line: `fleet-run.cmd watch <name>; after fleet_handoff: agy
    --conversation <id> (from <cwd>). Don't open it while fleet runs it.`
- **Turns.** A driver turn is every prompt this driver sent until the last of
  them returns, the same rule as Grok's.
  - `steer` sends one more `session/prompt`. Antigravity then ends the running
    prompt at once with `end_turn` and carries on in the new one.
  - The first prompt's return must not complete the driver turn while
    another prompt is outstanding.
  - One `turn_completed` follows when none is outstanding. It carries the last
    message and status `interrupted` if the last stop reason was `cancelled`.
- **Events.**
  - `agent_message_chunk` text is grouped into one `agent_message` per
    `messageId`. A message is flushed when the message id changes, on a tool
    call or thought, and at the end of the turn.
  - Tool calls produce one `tool` event each, when they reach completed or
    failed.
  - Usage comes from each prompt's result (`thoughtTokens` →
    `reasoning_output_tokens`), summed per turn, with session totals emitted as
    `usage`.
  - `session_info_update` titles may be recorded; that is the builder's call.
- **interrupt** sends `session/cancel`.
- **set_model** applies the model and/or effort at once. Antigravity resets
  `thought_level` to the new model's default when the model changes (spike:
  each model reported its own current level after the switch). So after a
  model change the driver re-applies the worker's effort if the new model
  takes it. Otherwise it drops the effort and emits a system event saying so.
- **Ids.** The ACP `sessionId` is the conversation id that
  `agy --conversation <id>` and `agy conversations list` use. The spike's
  headless run returned the same id. A conversation that fleet closed opened
  cleanly in a fresh process. `fleet_handoff` ends the pilot, and with it the
  session (`session/close`), before the join hint applies.
- **close** sends `session/close`, then ends the process.
- **Permissions.** Each `session/request_permission` is answered with its
  allow_once option and emits a system event, exactly as Grok's are. No
  `--dangerously-skip-permissions`: answering each request keeps a record of
  every call, which the flag would not.
- **Other agent requests** (`fs/*`, `terminal/*`) are refused. The client
  capabilities say fleet offers neither, the same as Grok.
- **Errors.**
  - Classified by text, as Grok's are: rate (quota, limit, 429, exhausted),
    auth (-32000 "Authentication required", sign in) or other.
  - -32602 "Unknown model ID" is `other`. Validation should catch it before it
    happens.
  - Real quota and auth error texts weren't seen in the spike. The live check
    must try to capture one.
  - On this plan an unavailable model is simply missing from the list. So
    Grok's "not in plan" probe and exclusion records aren't needed here, and
    the inspected list does the job.

### Shared ACP code

Move the parts that are plain ACP from `drivers/grok.py` into `drivers/acp.py`:
- the initialize payload;
- the permission answer;
- error text classification;
- applying config options and noting them, with the effort's config id as a
  parameter (`reasoning_effort` for Grok, `thought_level` for Antigravity);
- usage mapping, with the key table as a parameter.

`GrokDriver` changes only to import what moved, and its tests must pass
untouched. If a piece can't move without changing Grok's behaviour, it stays
duplicated.

### Inspect: `_inspect_antigravity`

None of these sources sends a prompt, so none uses quota:
- **Version:** `agy --version`.
- **Models and efforts.** An `agy acp` session opened in a fleet-owned scratch
  folder under `~/.fleet`, so it never lands in the user's projects.
  - Models come from the `model` config option.
  - Each model's efforts and default effort come either from setting it and
    reading `thought_level`, or from the `<model>-<level>` ids in
    `availableModels`; the builder picks.
  - The default model is the option's current value.
  - The session is closed after. If an unprompted session turns out to be
    saved, inspect removes it or confines it to that scratch folder.
- **Auth and plan:** logged in if `session/new` succeeds; the plan from
  `_meta.antigravity.tier.name`.
- **Quota:** `agy usage --json`, giving each group's buckets with the remaining
  fraction and reset time.
  - Each group's description names its models by display name: "Models within
    this group: Gemini 4 Neon, …, Orchestrator (Argon)" and "Claude Opus 5.5,
    Claude Sonnet 5.5".
  - Inspect maps each model to its group through the `model` option's display
    names, so recommend can show the quota of the chosen model's group.
  - A model no group names gets the provider-level view only.
- **Models that take no effort.** An Orchestrator's snapshot entry says so
  explicitly (for example `no_effort: true`). That is distinct from an empty
  `efforts` list, which today means "unknown, don't check". Codex and Grok
  entries are unchanged.
- **MCP servers:** `agy mcp list`.
- **Big three:** `antigravity` joins `BIG_THREE` (deep inspection) and
  `NATIVE_HARNESSES` (recommend).

### Wiring

- **pilot.py:** `LIVE_ADAPTERS` gains `antigravity`, and the driver factory
  gains its branch.
- **selection:** validates the model and effort against the per-model efforts.
  - **An effort the user typed** that the model doesn't take is an error. That
    includes any effort for an Orchestrator, and `xhigh` for Carbon or Claude.
    The error names the efforts that model does take, or the models that take
    one.
  - **An effort that came from the registry** (`effort_by_task_type`, then
    `default_effort`) that the chosen model doesn't take is dropped for that
    start, with a warning, and the model's own default applies.
  - So one provider-wide `default_effort` stays usable across the whole model
    list.
- **The user's own `agy` config loads into workers,** as it does into any
  `agy` session.
  - On this machine that is one MCP server (`figma-dev-mode-mcp-server`) and
    the hooks in `<HOME>\.gemini\config\hooks.json`, which come from another
    tool (Orca).
  - Fleet doesn't isolate workers from them. That matches Codex and Grok, whose
    user config also loads, and it is a non-goal here.
  - Fleet's injected server is named `fleet`. If the user's `agy mcp list`
    already has a `fleet`, the worker start warns. The live check confirms
    there is no clash.
  - Inside a worker, `FLEET_ROLE=worker` (from `worker_env`) keeps fleet's own
    hooks and server in the worker role, as for Grok.
- **registry and docs:**
  - `providers.example.json`'s `antigravity` entry gets `"live": true` and a
    `default_effort`.
  - `registry.py` accepts it.
  - `/fleet-init` offers it like Codex and Grok, asking for the default effort
    and never picking one.
  - SKILL.md, the README live-workers section and its table, the
    providers guide, and the CHANGELOG are updated.
- **One-shot adapter (`antigravity.sh`):**
  - Correct the stale notes: `--output-format json|stream-json` and
    `--conversation <id>` now exist.
  - Pass `--effort`.
  - Whether to also adopt JSON output and resume is the builder's call. It is
    in scope only if it is small.
- **Your registry:** adding an `antigravity` entry to `~/.fleet/providers.json`
  is shown as a diff and written only on the user's yes.

### Desktop app (investigated, deferred)

What the spike showed:
- **The app keeps its own conversations,** in `.gemini\antigravity`.
- **It doesn't know CLI conversations.**
- **`agentapi` can start and message app conversations from outside,** using
  the address and CSRF token the app writes to its hub file. But it returns
  only static metadata.

A desktop-app worker would therefore have four problems:
- Fleet could start it and send it messages, but could not see its turns,
  tell when it is idle, interrupt it, or switch its model after the start.
- Its messaging tools would have to go into the app's MCP config, which all
  app conversations share.
- Everything would rest on an undocumented interface that changes between app
  versions.
- It would need the app running.

The honest next step, if the user wants it, is a separate focused spike on the
app's local server API, which would show whether turn state and messages can
be read at all. Only then can a design follow. Remote Control (browser, not
the app) is a second untested option. It needs a background service
registered on their account, so it waits for their go-ahead.

## Unknowns to settle during the build

1. Quota-exhausted and expired-auth error texts, for classification.
2. Whether an unprompted `session/new` is saved to history (inspect hygiene).
3. Whether model and effort survive `session/resume`. Re-applying them is
   correct either way.
4. Where the POSIX installer puts `agy`, for the PATH fallback.
5. Whether `agy` self-updates while `AGY_CLI_DISABLE_AUTO_UPDATE` is set. It
   should not.

## Testing

- **Fake `agy acp`.** A scripted fake agent like the fake Grok agent, built
  from the spike's recorded behaviour, with scrubbed fixtures. It covers:
  - `initialize` and `session/new` with `configOptions`;
  - permission requests;
  - updates with `messageId`;
  - steer, where the first prompt returns `end_turn` when the second arrives;
  - cancel → `cancelled`;
  - resume;
  - unknown model → -32602.
- **Driver tests,** mirroring Grok's:
  - start with model and effort;
  - steer that completes once;
  - interrupt;
  - set_model;
  - permission allow-once;
  - resume re-applying the config;
  - usage mapping;
  - death and close.
- **Shared ACP move.** Grok's driver tests pass unchanged.
- **Inspector tests** from recorded `session/new` and `usage --json` fixtures.
- **Selection and dispatch tests:** per-model efforts, an effort given for an
  Orchestrator, and `LIVE_ADAPTERS`.
- **Live check on this machine (Pro plan),** recorded in the README callout:
  - start with model and effort, on a Gemini model and on Claude via
    Antigravity;
  - messages both ways;
  - a mid-turn steer;
  - interrupt;
  - `fleet_set`;
  - `fleet_handoff`, then `agy --conversation <id>`;
  - an Antigravity↔Codex `fleet_ask`.

## Left to the builder

- Exactly where the shared-ACP boundary falls.
- How inspect derives efforts.
- The event format name.
- Whether `session_info_update` titles are recorded.
- How much of the one-shot adapter to modernize.

## Calls I made (please check)

- Private mode only, with no live join.
- Permission requests are answered allow-once rather than with
  `--dangerously-skip-permissions`.
- `AGY_CLI_DISABLE_AUTO_UPDATE=true` is set for worker and inspect processes
  only.
- Cooldowns stay per provider, even though quota is per group. Recommend
  still shows each model's group quota.
- A registry-default effort that the chosen model doesn't take is dropped with
  a warning; an effort you typed is checked strictly.
- After a model switch, the effort is re-applied if the new model takes it;
  otherwise it is dropped and reported.
- Workers load your own `agy` MCP servers and hooks, unisolated, as Codex and
  Grok workers load theirs.
- Inspect's probe session runs in a fleet scratch folder.
- The shared ACP helpers are pure moves, and Grok is unchanged.
- The desktop-app worker is deferred to its own spike.
