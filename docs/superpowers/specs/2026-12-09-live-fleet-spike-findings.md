# Live fleet: spike findings

Recorded on this machine (Windows 11, Codex CLI 0.165.0, ChatGPT Plus login; Grok Build 2.0.15)
on 2026-12-09, before building on the spec's unknowns. Fixtures live in `tests/fixtures/codex_app/`
and `tests/fixtures/grok/`. They were recorded by `tests/tools/probe_codex_app.py` and
`tests/tools/probe_grok_acp.py`, and scrubbed: no emails, tokens, account ids or home paths
(home → `<HOME>`). `config_read.json` and `mcp_status.json` are cut down to the fields inspection
reads (see `shrink()` in the probe). Grok fixtures also drop machine identifiers and the list of MCP namespaces the user has connected.

## Codex app-server

### Unknowns

| # | Answer | Evidence | Consequence |
|---|---|---|---|
| 1 | **Yes.** `codex app-server daemon start` runs on Windows. `codex app-server proxy` connects to it, and a proxy client can start, steer and interrupt threads. A second proxy client can `thread/resume` the same thread, start a turn in it, and the first client receives every notification of that turn. `thread/loaded/list` lists fleet threads, and it is the daemon list that `codex agents` and the Codex app browse. | `initialize.json`, `turn_*.jsonl`, `thread_loaded_list.json`, `thread_resume.json`, `other_client_turn.jsonl` | Task 9 shared mode is the default and private mode is the fallback. The proxy speaks **WebSocket over stdio**, not line JSON (ruling R10). Seeing the thread in the Codex app is checked by the user in Task 18. |
| 5 | **Yes.** `thread/start` `config.mcp_servers.<name>` = `{command, args, env}` injects a stdio MCP server for that thread only. The server process gets the `env` given there, so the worker-side server sees `FLEET_AGENT` and `FLEET_ROLE` of that worker. **But** with `approvalPolicy: "never"`, every MCP tool call is declined ("MCP tool call requires approval, but approval policy is never") unless the server entry also carries `default_tools_approval_mode: "approve"`. | `thread_start.json`, `turn_simple.jsonl` (call completes, returns `{"FLEET_AGENT": "probe-1", "FLEET_ROLE": "worker"}`), `turn_mcp_needs_approval.jsonl` (same call declined) | Task 9 injects the fleet server with `default_tools_approval_mode: "approve"` (ruling R12). That approves only the fleet's own messaging tools; sandbox and approval policy stay `workspace-write` / `never`. |
| 7 | **Yes, for app-server clients.** A turn started by another client on the same thread reaches our client as the full notification stream, `turn/started` through `turn/completed`. `codex queue --thread <id> --message …` printed "Queued message …", but it produced no notification on our client and started no turn while the thread sat idle. | `other_client_turn.jsonl` | Task 9 emits `user_turn` for turns it didn't start. Fleet never uses `codex queue` (ruling R14): delivery is `turn/steer` into a running turn, or `turn/start` when idle. |

### Protocol shapes (as recorded)

- **Handshake.**
  - Client sends `initialize` `{clientInfo: {name, version}}`. The result is `{userAgent, codexHome, platformFamily, platformOs}`.
  - Client then sends the `initialized` notification.
  - Proxy mode first does an HTTP Upgrade over stdio (`101`, `x-codex-websocket-max-unfragmented-message-bytes: 16777216`). After that every JSON-RPC message is one text frame; client frames are masked.
- **`thread/start`.**
  - Params: `{cwd, sandbox: "workspace-write", approvalPolicy: "never", model?, config: {mcp_servers: {...}}}`.
  - Result: `{thread: {id, …}}`.
  - Threads stay loaded in the daemon after our client disconnects; that is what keeps them in the app's list. The probe archives its own threads (`thread/archive`, reversible).
- **`turn/start`.**
  - Params: `{threadId, input: [{type: "text", text}], model?, effort?}`.
  - The result already carries `turn.id` (status `inProgress`), so there is no need to wait for `turn/started`.
  - `model` and `effort` apply per turn.
- **Turn lifecycle notifications.**
  - `thread/status/changed` goes `active`, then `idle`, or `systemError`.
  - `turn/started`, `item/started` / `item/completed` (types `userMessage`, `agentMessage`, `mcpToolCall`, `commandExecution`, `reasoning`, …), `item/agentMessage/delta`.
  - `turn/completed` carries `turn.status` ∈ `completed | failed | interrupted`, plus `turn.items` (the final `agentMessage` text is there) and `turn.error`.
  - Also seen: `mcpServer/startupStatus/updated` (per server: `ready`/`failed`), `warning`, `hook/started` / `hook/completed` (the user's own Codex hooks run on worker turns).
- **`turn/steer`.**
  - Params: `{threadId, expectedTurnId, input}`. The result is `{turnId}`.
  - The steered text shows up as a new `userMessage` item in the running turn, and the model acts on it (`turn_steer.jsonl`: it replies `STEERED`).
  - On a finished turn, the error is JSON-RPC `-32600` `"no active turn to steer"`. Task 9 maps any `-32600` from `turn/steer` to `steer() → False`.
- **`turn/interrupt`.** Params: `{threadId, turnId}`. The result is `{}`, and the turn then completes with `status: "interrupted"`.
- **Errors.**
  - The server sends an `error` notification `{error: {message, codexErrorInfo, additionalDetails}, willRetry, threadId, turnId}`, then `turn/completed` with `status: "failed"`.
  - `codexErrorInfo` values come from the schema: `usageLimitExceeded`, `rateLimitExceeded`, `sessionBudgetExceeded`, `unauthorized`, `modelNotFound`, `contextWindowExceeded`, `serverOverloaded`, `internalServerError`, `badRequest`, `sandboxError`, `other`. There are also object forms such as `{httpConnectionFailed: {httpStatusCode}}`.
  - Task 9 classifies them (ruling R13): `usageLimitExceeded`, `rateLimitExceeded` and `sessionBudgetExceeded` → `rate`; `unauthorized` → `auth`; everything else → `other`. The raw value goes in `data.code`.
  - It acts only on the failed `turn/completed`. An `error` with `willRetry: true` is informational.
  - Recorded example: `turn_model_not_found.jsonl`.
- **Model gotcha.**
  - This machine's `~/.codex/config.toml` sets `model = "gpt-6.2-sol"`. A ChatGPT Plus account rejects it (`modelNotFound`: "not supported when using Codex with a ChatGPT account"), and that model is absent from `model/list`.
  - A worker started without an explicit model therefore fails on its first turn.
  - Selection (Task 8) validates against `model/list`. When no model is chosen, the classified error must name the problem and list the account's models.
- **`model/list`.**
  - Returns `{data: [{id, model, displayName, description, hidden, isDefault, supportedReasoningEfforts: [{reasoningEffort, description}], defaultReasoningEffort, inputModalities, …}], nextCursor}`.
  - On this account: `gpt-6.1-terra` (isDefault), `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-sol` with efforts `low…ultra`, and `gpt-6-luna`, `gpt-5.6-luna` with efforts `low…max`.
  - Default efforts differ per model.
- **Usage.**
  - The server pushes `thread/tokenUsage/updated` (`{threadId, turnId, tokenUsage}`) and `account/rateLimits/updated` (`{rateLimits: {primary: {usedPercent, windowDurationMins, resetsAt}, secondary: {…}, credits, planType, rateLimitReachedType}}`) during each turn.
  - `account/rateLimits/read` returns the same data on demand (`rate_limits.json`).
- **Inspection calls (Task 7).**
  - `plugin/list` with no `marketplaceKinds` pulls the whole remote catalogue: about 20,000 plugins, 96 MB. Call it with `{cwds: [cwd], marketplaceKinds: ["local"]}`.
  - `mcpServerStatus/list` with the default detail returns every tool schema (18 MB here). Call it with `{detail: "toolsAndAuthOnly"}` and follow `nextCursor`.
  - `skills/list {cwds}`, `hooks/list {cwds}`, `config/read {cwd}`, `account/read {refreshToken: false}` (→ `{account: {type, planType}, requiresOpenaiAuth}`) and `account/rateLimits/read {}` all work as recorded.
  - In the fixtures, long `tools`/`plugins`/`skills` lists keep 3–5 entries plus a `<key>_total` count.
- **Private mode** (`codex app-server`, line-delimited JSON) behaves the same for the recorded flows (`private/initialize.json`, `private/turn_simple.jsonl`).

## Grok Build (ACP)

### Unknowns

| # | Answer | Evidence | Consequence |
|---|---|---|---|
| 2 | **Partly verified; the dashboard check is the user's, in Task 18.** `grok agent --leader stdio` works as an ACP client: same handshake and session flow as private mode. A second client on the leader sees our session in `session/list`. That same client cannot attach to it while we hold it: `session/resume` and `session/load` answer `-32600 Invalid request`, and `session/prompt` answers `-32602`. With a session from another client (`FLEET_AGENT=holder-0`) already open on the leader, a second client's session still gets that second client's own env in its shell and hooks (`FLEET_AGENT=probe-1`). `grok leader list` printed "No background service processes found" during both leader runs, so the leader is not one of the processes that command lists. | `initialize_leader.json`, `session_new_leader.json`, `other_client_own.jsonl`, `env_probe_preleader.jsonl` | Task 10 keeps shared mode (leader) as the default and private mode as the fallback. Whether `grok dashboard` lists the session and lets the user type into it is checked with the user in Task 18. Until then, `watch_hint` says "visible in grok dashboard" only for shared mode. |
| 3 | **Queued, not merged.** A `session/prompt` sent while a turn runs is accepted. Grok puts it in the session queue (`_x.ai/queue/changed` lists it) and runs it as the next turn as soon as the current one ends. The first call returns with the first turn (`DONE`); the second returns after its own turn (`MIDTURN`). Nothing errors and nothing interrupts. | `prompt_midturn.jsonl` | Task 10's `steer` sends the message as a mid-turn `session/prompt` and returns True (ruling R15). The worker reads it right after its current turn, not inside it. The driver stays RUNNING until every outstanding prompt has returned and emits one `turn_completed` when the queue drains. |
| 4 | **Yes, per session, and per model.** `session/new` returns `configOptions`: `model` (56 options here, including Claude, GPT, Gemini, Kimi, GLM and DeepSeek models), `reasoning_effort` (category `thought_level`; options for the current model only), and `fast`. Each `models.availableModels[]._meta` carries `supportsReasoningEffort` and `reasoningEfforts: [{id, value, label, default}]`, so per-model efforts can be read without switching. `session/set_config_option {sessionId, configId: "model" \| "reasoning_effort", value}` sets either one and returns the new `configOptions`. `session/set_model {sessionId, modelId}` also works. An effort the model doesn't offer is refused with `-32602 Invalid params`. | `session_new.json`, `set_model.json` | Task 10 sets model, then effort, with `set_config_option`. Task 7 reads per-model efforts from `availableModels[]._meta.reasoningEfforts`. Task 8 validates against those lists. |
| 6 | **Env inheritance reaches the shell and hooks, but not MCP servers.** A worker's shell tool sees the spawn env (`FLEET_AGENT=probe-1`), and so do Claude-format plugin hooks Grok runs (`hook_env.json`). Grok starts every stdio MCP server with a bare environment: 17 system variables and no `FLEET_*`, `CLAUDE*`, `GROK*` or `CURSOR*`, plus whatever `env` the server entry gives. Grok loads the user's Claude MCP servers and Claude plugin servers into every session. So a fleet MCP server loaded from the Claude plugin inside a worker sees no identity at all, and today's identity fallback would make it `supervisor`. The worker's shell also inherits the Claude session's own variables (`CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_MESSAGING_SOCKET`/`_TOKEN`, `CLAUDE_CODE_USER_EMAIL` and more) from whatever launched the pilot. | `mcp_env_names.jsonl` (`inherit_echo`, injected with `env: []`, reports `{"count": 17, "names": []}`; `fleet_probe`, injected with `FLEET_*` env, reports those two), `env_probe.jsonl`, `hook_env.json` | Mechanism 1 fails for MCP, so ruling R16 uses mechanism 2, made strict. The fleet MCP server shows supervisor tools only on a positive supervisor signal: an explicit `FLEET_AGENT`, `CLAUDE_CODE_SESSION_ID`, or the `CLAUDE_PID` session file. With none of these it lists no tools and refuses every call. Hooks keep the env rule (worker → no output). Hooks Grok runs also carry `GROK_SESSION_ID`, `GROK_HOOK_EVENT`, `GROK_HOOK_NAME` and `GROK_AGENT`, and Claude-style payloads whose `session_id` is the *Grok* session id. So without `FLEET_ROLE=worker`, a Grok marker makes the identity `none`. Otherwise a user's own Grok session would run fleet's hooks as a supervisor named after the Grok session. The pilot strips `CLAUDECODE` and `CLAUDE*` (except `CLAUDE_CONFIG_DIR`) from every child env (ruling R17). Task 14 gets the tests. |
| 7 | **Not testable without the user; another ACP client can't join.** The only other client that could type into a session our pilot holds is Grok's own UI (dashboard or TUI on the leader), because a second ACP client is refused (see #2). What our client receives when the user types there is checked in Task 18. | `other_client_own.jsonl` | Task 10 still handles turns it didn't start (prompt ids it never sent, from `_x.ai/queue/changed` `runningPromptId` or chunks' `_meta.promptId`) as `user_turn`, and the stub tests it. If Task 18 shows no such turns arrive, the README says so (the spec's fallback). |

### Protocol shapes (as recorded)

- **Spawn.** `grok agent --no-leader stdio` (private) or `grok agent --leader stdio` (shared). Line-delimited JSON-RPC on stdio. `--plugin-dir DIR` loads only the directory's hooks; Grok warns that its skills, commands, agents and MCP servers do not load.
- **Handshake.**
  - Client sends `initialize` `{protocolVersion: 1, clientCapabilities: {fs: {readTextFile: false, writeTextFile: false}, terminal: false}, clientInfo}`.
  - The result has `agentCapabilities`: `loadSession: true`, `sessionCapabilities: {list, resume, close}`, `mcpCapabilities: {http, sse}`, and `_meta["x.ai/hooks"]` (`stopSignals: continue | stopReason | additionalContext`). It also has `authMethods` (`cached_token`, `grok.com`), and `_meta` with the cwd and machine identifiers (scrubbed in the fixtures).
- **`session/new`.**
  - Params: `{cwd, mcpServers: [{name, command, args, env: [{name, value}]}]}`. `env` is a list of name/value pairs, not a map.
  - Result: `{sessionId, modes: {currentModeId: "default", availableModes: default/plan/ask}, models: {currentModelId, availableModels}, configOptions, _meta}`.
  - Injected servers' tools are reached through Grok's `search_tool` / `use_tool`. The model-facing name is `<server>__<tool>` (`fleet_probe__echo_env`). The call works and returns the injected env.
- **Turn lifecycle.**
  - The text streams as `session/update` `agent_message_chunk` (`content.text`, `_meta.promptId`). Reasoning streams as `agent_thought_chunk`, tools as `tool_call` / `tool_call_update` (`rawInput`, `rawOutput`, `status`).
  - The turn ends with `_x.ai/session_notification` `turn_completed {prompt_id, stop_reason, usage}`, then `_x.ai/session/prompt_complete {promptId, stopReason}`, then the `session/prompt` result `{stopReason, _meta: {sessionId, requestId, promptId}}`.
  - Grok also sends `_x.ai/queue/changed`, `_x.ai/sessions/changed` (session list upserts with title, cwd and model), `_x.ai/mcp/*` progress, a generated title (`session_info_update`), and `hook_run_started` / `hook_execution` for the user's own hooks.
- **`stopReason`.** Recorded: `end_turn`, and `cancelled` after `session/cancel` (`prompt_complete` adds `cancellationCategory: "MidTurnAbort"`; the cancelled `turn_completed` carries `elapsed_ms` and no usage).
- **Cancel.** `session/cancel {sessionId}` is a notification. The running prompt returns `cancelled` within about a second (`prompt_cancel.jsonl`).
- **Permissions.**
  - The agent asks with `session/request_permission {sessionId, toolCall: {toolCallId, kind, title, rawInput}, options}`.
  - Options are `always-allow` (`allow_always`), `allow-once` (`allow_once`), `reject-once` (`reject_once`), and for shell commands also `reject-always` (`reject_always`).
  - Reply `{outcome: {outcome: "selected", optionId}}`; Grok then sends `interaction_resolved`.
  - Fleet picks `allow-once` (ruling R18). `always-allow` would save a rule in the user's Grok settings, outside the worker.
- **Usage.** Per turn, in `turn_completed.usage`: `{inputTokens, outputTokens, totalTokens, cachedReadTokens, cacheCreationTokens, reasoningTokens}`. The `response_completed` events carry zeros; ignore them. Account quota is only in `grok usage` text (`usage.txt`).
- **Resume.** After our client closes the session (`session/close` → `_meta["x.ai/closeOutcome"]: "closed"`), a new client's `session/resume {sessionId, cwd, mcpServers}` reattaches. The worker remembers the conversation (`resume.jsonl`: it names the first request, then replies `RESUMED`). Task 10 resumes with `session/resume` (ruling R19).
- **The user's environment leaks in.** Every worker session loads the user's Claude MCP servers and Claude plugin servers, Cursor-connected servers, and the user's global hooks (they run on every worker turn). Project `.mcp.json` and `.cursor/mcp.json` servers did not load in the probe's temp repo, which was untrusted.
- **Errors.** No rate, auth or subscription failure happened during recording, so their texts are not recorded. Task 10's classifier stays text-based (stub fixtures), and Task 18 notes any real ones.
- **Not used:** `_x.ai/settings/update` advertises a `pending_steer_enabled` setting (null here). It may later allow true mid-turn steering, but fleet does not rely on it.

## End-to-end (Task 18, 2026-12-14)

Versions: Windows 11; fleet 0.8.0; codex-cli 0.165.0 (npm), Codex app-server daemon 0.165.0 → 0.177.4 (auto-update mid-run), ChatGPT Plus; grok 2.0.15 logged in through cursor.com Premium; Claude Code 2.1.345 supervisor.

| Check | Result | Evidence |
|---|---|---|
| Codex start with explicit model + effort | PASS | DISPATCHED model_source/effort_source `user`, MODE shared |
| Worker → supervisor push | PASS | PostToolUse hook delivered the worker's status after the next tool call |
| Codex mid-turn steer | PASS | `delivered … (steer)`; docstrings applied in the same turn |
| Codex thread visibility | PARTIAL | joinable live in `codex agents`. The Codex desktop app lists fleet threads under Recents (Codex's own titles, not under a project), shows their history, and continued a finished worker's thread when the user typed there; it runs its own private app-server (separate process from the daemon), so it cannot join a running worker |
| Codex daemon restart | FAIL → fixed | auto-update restarted the daemon; the pilot's proxy stayed alive with a dead upstream; inbound turns unseen, turn/start timed out. Fixed (746d3a1, 0ca17df): liveness probe (`thread/loaded/list`), reconnect + `thread/resume`; live re-test: detected after 36 s, reconnected 2 s later, next message answered |
| Codex user takeover | PASS | `user_turn` at once; supervisor message held 300 s, then delivered |
| Worker shell identity (I2.1) | PASS | worker shell printed `ROLE=worker AGENT=codex-3 SUP=claude-707a` (nested `shell_environment_policy.set` works) |
| Daemon log location (M9) | PASS | `~/.fleet/logs/codex-daemon.log` |
| Grok on a plan-excluded model | FAIL → fixed | live error `-32003 "Rate limited"` with `data.message` "<model> is not included in your weekly usage…"; fleet set a provider-wide 900 s cooldown. Fixed (307071e..8a74711 + round 1): kind `plan`, no cooldown, sentence quoted, model remembered and refused |
| Grok non-xAI model | PASS (composer-2.5) | Claude/GPT/GLM/Kimi need credits on this plan |
| Grok `fleet_set` model switch | PASS | applied from the next turn |
| Grok mid-turn steer | PASS | queued prompt, same driver turn |
| Grok live join / takeover | NOT AVAILABLE | `--leader` ignored under Grok's background service; not in `grok dashboard`; `grok --resume` refuses while fleet holds the session |
| Grok `fleet_handoff` | PASS | pilot exited, session released; `grok --resume <id>` opened it with history |
| Cross-worker `fleet_ask` | PASS | codex-4 → grok-2 answered correctly; bus hops 0 → 1, `in_reply_to` set |
| Broadcast to idle workers | PASS | held (`why: idle`) until `fleet_release`, per worker |
| Pilot survives quitting the Claude app (M10) | PASS | 2026-12-15: a `launch_detached` placeholder kept running after the user fully quit and reopened the Claude desktop app; `CREATE_BREAKAWAY_FROM_JOB` was accepted (no ACCESS_DENIED fallback) |
| Hook command under Windows PowerShell 5.1 | PASS | 2026-12-15: the `powershell` form from hooks/hooks.json, run in powershell.exe 5.1.26100 with a PostToolUse payload, exited 0 in 269 ms. Not checked: `/clear` and `--resume` effects on the session id, and whether hooks see `CLAUDE_PID` |

Neither worker's sandbox could run `py` on this machine; the supervisor verified every result with `py -3 test_calc.py`.
