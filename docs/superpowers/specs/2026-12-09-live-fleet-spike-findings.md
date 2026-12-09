# Live fleet: spike findings

Recorded on this machine (Windows 11, Codex CLI 0.165.0, ChatGPT Plus login; Grok Build 2.0.15)
on 2026-12-09, before building on the spec's unknowns. Fixtures live in `tests/fixtures/codex_app/`
and `tests/fixtures/grok_acp/`. They were recorded by `tests/tools/probe_codex_app.py` and
`tests/tools/probe_grok_acp.py`, and scrubbed: no emails, tokens, account ids or home paths
(home → `<HOME>`). `config_read.json` and `mcp_status.json` are cut down to the fields inspection
reads (see `shrink()` in the probe).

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

Recorded in Task 4.
