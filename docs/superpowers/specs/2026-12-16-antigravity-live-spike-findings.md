# Antigravity live worker: spike findings (2026-12-16)

Throwaway scripts drove `agy acp` the way a fleet driver would, using fleet's
own `fleetlib.jsonrpc` helper. Setup:
- Windows 11.
- Antigravity CLI `agy` 1.5.32, installed with Google's installer to
  `%LOCALAPPDATA%\agy\bin`. It reused the desktop app's Google sign-in, with
  no separate login.
- Plan: Google AI Pro, as reported in `session/new` `_meta.antigravity.tier`.
- Desktop app: Antigravity, with its local server (`language_server.exe`) at
  version 2.41.1.
- Model for the prompts: Gemini 4 Hydrogen at thought level low.

## ACP: what `agy acp` speaks

1. **initialize**
   - The server is "Antigravity ACP Server" 1.5.32, speaking protocol version 1.
   - `sessionCapabilities`: resume, close, load, list, additionalDirectories and fork.
   - `mcpCapabilities.http`: true.
   - `_meta.antigravity`: tier, systemPrompt.append, autoReview and turnUsage.
   - `authMethods`: oauth-personal, gemini-api-key and agent-platform.
2. **session/new** `{cwd, mcpServers}` takes a stdio MCP server entry in the
   same shape fleet gives Grok (`env` as a name/value list).
   - The worker called the server's tool, and the entry's env reached the server.
   - The result has `sessionId`, `models`, `modes`, `configOptions` and `_meta`.
3. **Config options.** These can be set with `session/set_config_option`
   `{sessionId, configId, value}`, which answers with the full `configOptions`
   and also sends a `config_option_update`.
   - `model`: gemini-4-neon (the default), gemini-4-carbon, gemini-4-hydrogen,
     gemini-pro-orchestrator-neon, gemini-pro-orchestrator,
     gemini-pro-orchestrator-argon, claude-opus-5-5 and claude-sonnet-5-5.
   - `thought_level` depends on the model:

     | Model | thought_level values | Default |
     |---|---|---|
     | Neon, Hydrogen | low, medium, high, xhigh | high |
     | Carbon | low, medium, high | high |
     | Claude Opus 5.5, Claude Sonnet 5.5 | low, medium, high | medium |
     | The three Orchestrators | none (the option is absent) | none |

   - `mode`: default, accept-edits, auto, plan.
   - The legacy `models.availableModels` list carries the same information as
     ids of the form `<model>-<level>`, for example `gemini-4-carbon-low`.
   - An unknown model is refused with -32602 "Unknown model ID: <id>".
4. **Environment.** The `agy acp` process's environment reaches the worker's
   shell commands. A variable set on the process was printed correctly by the
   agent's `echo $env:…`. So `worker_env` (FLEET_ROLE and the rest) works as it
   does for Grok.
5. **Permissions.** In mode `default`, both the MCP tool call and each shell
   command send a `session/request_permission`.
   - The options offered are `allow` (allow_once) and `deny` (reject_once).
   - Answering allow_once lets the call run.
6. **Updates (`session/update`).** None of them carries a prompt or turn id. The
   kinds seen:
   - `agent_message_chunk`, with `messageId` (for example "step-4");
   - `agent_thought_chunk`;
   - `tool_call` and `tool_call_update`, with status in_progress, pending,
     completed or failed, plus kind and title;
   - `usage_update`, whose `_meta.antigravity.turnUsage` holds per-call tokens;
   - `session_info_update`, a title;
   - `config_option_update`;
   - `available_commands_update`.
7. **Prompt results.** A prompt's result is `{stopReason, usage: {inputTokens,
   outputTokens, cachedReadTokens, cachedWriteTokens, thoughtTokens,
   totalTokens}}`.
8. **Steering.** A second `session/prompt` sent while one runs makes the first
   one return at once with stopReason `end_turn`. The second then carries on
   with the work: the running ping finished under it, and the reply answered
   both prompts ("FIRST SECOND").
9. **Cancel.** `session/cancel` (a notification) makes the running prompt return
   within about 0.1 s with stopReason `cancelled`. The running tool call is
   marked `failed`.
10. **List, close and resume.**
    - `session/list` `{cwd}` returns the session with its title.
    - `session/close` returns `{}`.
    - `session/resume` `{sessionId, cwd, mcpServers}` in a new `agy acp`
      process works, and the history is kept.
    - It is unclear whether model and effort survive a resume: the next prompt
      spent about 1,800 thought tokens, which suggests it went back to the
      defaults.
11. **Storage.** CLI conversations live in
    `<HOME>\.gemini\antigravity-cli\conversations\<id>.db` and are scoped to
    the cwd. `agy conversations list` shows them.

## Joining a running worker

- **A second `agy -p --conversation <id>` is not refused** while `agy acp` holds
  the conversation, even mid-turn. `agy conversations list` still reports
  `idle` during that time.
- **The ACP process gets no update about the other process's turns.**
- **The two processes' histories diverge.** A fresh process afterwards saw a
  garbled mix of both sets of replies. Opening a worker's conversation while
  fleet runs it is unsafe.
- So the only safe way to pick a worker up is after fleet has closed it
  (`fleet_handoff`): run `agy --conversation <id>` from the worker's folder.

## The desktop app

- **The app stores its conversations elsewhere,** in
  `<HOME>\.gemini\antigravity\conversations\*.pb`.
- **The app does not know CLI conversations.** Asked about the spike's
  conversation, its local server answered NotFound "trajectory not found".
- **The app has `agentapi`.** `language_server.exe agentapi` is the command
  behind `<HOME>\.gemini\antigravity\bin\agentapi.bat`. It offers
  `new-conversation`, `send-message` and `get-conversation-metadata`.
  - It works from outside the app when it is given `ANTIGRAVITY_LS_ADDRESS`
    (127.0.0.1:<httpPort>) and `ANTIGRAVITY_CSRF_TOKEN`. Both come from the
    newest `<HOME>\.gemini\antigravity\daemon\hub_<port>.json`.
  - The metadata it returns is static: workspaces, repo, branch, creation time
    and parent ids. There is no status, turn state or message.
  - Google does not document it. Community reports say its syntax changed
    between app versions.
- **Remote Control** (`agy remote-control start|status|stop`, `--remote-control`)
  drives desktop sessions and interactive CLI sessions from a browser. It is not
  registered on this machine, and it is untested with ACP sessions.

## Other

- **PATH.** The installer adds `%LOCALAPPDATA%\agy\bin` to the user PATH.
  Processes that started before the install, such as the Claude desktop app
  and the pilots it launches, don't see it until they restart.
- **Quota.** `agy usage --json` reports two groups, "Gemini Models" and "Claude
  and GPT models". Each has a weekly bucket and a 5-hour bucket with a
  remaining fraction and a reset time. It uses no quota and needs no prompt.
- **`--hub`** serves the CLI's own web UI for a session you start yourself. It
  does not attach to another process's session.

## Build-time findings (live check, 2026-12-17)

Same setup: agy 1.5.32, Google AI Pro, Windows 11. Fleet ran its own workers
from the `feat/antigravity-live` branch.

- **Live worker.** A start on Gemini 4 Hydrogen at low ran in private mode
  with the WATCH line; the worker called `fleet_who`, messaged the supervisor
  and went IDLE with its reply. A message sent mid-turn ended the first prompt
  at once, and agy restarted its answer with the new instruction in the same
  driver turn (one `turn_completed`). An interrupt ended the turn as
  `cancelled`. On Claude Opus 5.5 the worker asked a Codex worker a question
  with `fleet_ask` and got the right answer; each message to an idle worker was
  held until `fleet_release`, as for Codex and Grok.
- **Thought level across a model switch.** agy keeps the current level when the
  new model takes it, and otherwise picks one: Neon high → Sonnet high;
  Hydrogen xhigh → Sonnet high; low → Carbon low; → an Orchestrator: none;
  Orchestrator → Opus medium; → Neon high. A new session starts on Gemini 4
  Neon at high, so a worker started without an effort runs high on any model
  that takes it, and the level each model shows in inspect's sweep depends on
  the model before it (inspect now shows a default for the starting model
  only). Found and fixed: after a model-only switch with no effort chosen,
  fleet kept showing the old effort ("high" on an Orchestrator); the driver now
  reports what the session runs, and the fix was checked live (Orchestrator:
  none, then Opus: medium).
- **Unknown 1, error texts.** No quota or sign-in error happened: not seen.
  `classify` keeps the spike's patterns.
- **Unknown 2, inspect history.** agy saves even an unprompted `session/new` in
  its global `agy conversations list` (one untitled ~416 KB entry per inspect,
  whatever the folder). `agy conversations clean -y <id>` deletes one by id as
  soon as the `agy acp` process has ended: exit 0 and "Deleted 1
  conversation(s)"; an unknown id exits 1 with `Error: conversation "<id>" not
  found`. On the user's choice, inspect now deletes its own conversation, and a
  real `inspect --refresh` left the list unchanged. The five that earlier runs
  had left were deleted on the user's yes.
- **Unknown 3, resume.** `session/resume` keeps the history (the resumed worker
  quoted the earlier answer) but not the model or level: it came back on
  Gemini 4 Neon at high, not the Claude Opus 5.5 it last ran. Pass `--model`
  and `--effort` again with `--resume`; fleet applies them.
- **Unknown 4, POSIX install path.** Not checked (Windows only).
- **Unknown 5, auto-update.** `agy --version` printed 1.5.32 before and after,
  and the binary was unchanged.
- **Handoff.** After `fleet_handoff` the worker's `agy acp` exited, and
  `agy --conversation <id>` from the worker's folder showed the whole history
  in order. On its first interactive run agy asks for a colour scheme first;
  its status line showed agy's own default model (Gemini 4 Neon · high), not
  the worker's last one. An interactive agy left open while fleet resumed the
  same session ran beside it; both were idle, and the history stayed coherent
  (checked by a later turn), but quit agy before giving a session back to fleet.
