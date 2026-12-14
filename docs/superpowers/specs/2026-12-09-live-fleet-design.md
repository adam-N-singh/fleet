# Live fleet: steerable, visible, introspectable workers

Date: 2026-12-09 · Status: draft for approval · Target release: fleet v0.8.0

## Intent

Today fleet treats Codex and Grok Build as fire-and-forget workers: write a
brief, run the CLI once headlessly, read the final report. The user wants them
to behave like Claude Code's own subagents:

- start a session on a chosen model and thinking effort,
- see everything each harness can use (models, efforts, tools, skills, MCPs,
  plugins, hooks),
- message back and forth *while* the work is happening, in both directions and
  between workers, with messages pushed rather than polled,
- watch any worker live in its own app (Codex app / `grok dashboard`) and jump
  in,
- have Claude recommend another harness — or another harness+model pair —
  when the evidence says it would serve the task better than Claude itself.

All of it ships inside the existing fleet plugin, so one install covers it.

## Goals

1. **Live workers for Codex and Grok Build.** A long-lived session per worker,
   started with an explicit model and effort, steerable mid-task, resumable,
   stoppable.
2. **Visible sessions.** Codex workers run on Codex's shared app-server daemon
   (visible in `codex agents` and the Codex app); Grok workers run on Grok's
   shared leader (visible in `grok dashboard`, attachable via `grok persist`).
3. **Push messaging mesh.** Every participant has a name (`claude`, `codex-1`,
   `grok-2`, `you`). Anyone can message anyone. Delivery is pushed: into a
   running Codex turn, into Grok mid-turn or at its next step, and into Claude
   after its next tool call or by waking it when idle.
4. **Introspection.** One `inspect` per harness returns a normalized snapshot:
   models with the effort levels each supports, defaults, tools, skills, MCP
   servers, plugins, hooks, agents, login state, and quota where exposed.
5. **Model/effort selection with validation.** Precedence: what the user said
   for this task → registry defaults (per provider, optionally per task type) →
   the CLI's own default. Validated against inspect data before launch.
   Changeable between turns of a running worker.
6. **Fit check and recommendations.** When a task involves subagents or the
   user makes Claude the coordinator, Claude compares harness+model pairs
   (Claude itself included) on the same evidence and recommends; the user
   decides.
7. **Fix what's broken on Windows today** (Python detection) and refresh stale
   adapter knowledge (Cursor → Grok Build).

## Non-goals (v1)

- Live control for the other nine adapters. They keep today's one-shot
  dispatch unchanged. Claude headless (`--input-format stream-json`) is the
  natural third live adapter later.
- Automatic wake-ups for Codex or Grok *as the supervisor*. They get the MCP
  tools (can dispatch, message, inspect); push-to-supervisor hooks are built
  and tested for Claude Code only. Grok-as-supervisor may work for free because
  Grok loads Claude plugins' hooks — best effort, untested.
- MCP Agent Mail integration (the bus sits behind an interface, so a bridge
  can come later).
- A fleet web dashboard; cloud agents (`codex cloud`, `grok cloud`);
  cross-machine fleets.
- Workers spawning workers. Workers get messaging tools, not `start`.

## Anti-goals (failure even if it "works")

- A worker able to act as — or be mistaken for — the supervisor identity.
- Message loops between agents silently burning subscription quota.
- Reporting a model/harness that isn't the one that actually ran.
- Breaking the existing one-shot dispatch path, its tests, or its CLI output
  contract (`DISPATCHED` / `STATUS` blocks that the skill parses).
- Requiring an always-on fleet service.
- Escalating a worker's sandbox or permissions to unblock it.
- Secrets in briefs or messages (both land on disk).

## Constraints

- Python **stdlib only** (fleet's existing rule: bash + python, no installs).
  Minimum Python 3.10; CI runs 3.12 on Linux and Windows.
- Windows is a first-class platform: Git Bash for shell scripts; real Python
  may only be reachable as `py` (on the user's machine `python3`/`python` are
  Microsoft Store stubs that print an error and exit non-zero).
- Agent Skills portability: the skill keeps working under Codex/Gemini/etc. as
  supervisor; Claude-specific pieces (hooks, Monitor) degrade gracefully.
- Workers only in git repos; workers never commit; the supervisor verifies
  before accepting (all unchanged).
- Protocol facts verified on this machine (2026-12-09):
  - `codex-cli 0.165.0`: `codex app-server` JSON-RPC, 103 client methods
    including `model/list`, `skills/list`, `mcpServerStatus/list`,
    `plugin/list`, `hooks/list`, `config/read`, `account/read`,
    `account/rateLimits/read`, `thread/start`, `thread/resume`, `turn/start`
    (per-turn `model` and `effort`), `turn/steer` (`threadId`,
    `expectedTurnId`, `input`), `turn/interrupt`; 80 server notifications
    (`turn/started|completed`, `item/*`, `thread/tokenUsage/updated`, ...);
    `codex app-server daemon start|stop|version` and
    `codex app-server proxy` (stdio ↔ daemon control socket);
    `codex queue --thread --message`. Codex hooks are a stable feature.
    The daemon is not running yet; one connection attempt failed with
    Windows socket error 10050 (no daemon listening — to be confirmed).
  - `grok 2.0.15 [unified]` (Grok Build = Cursor's CLI): `grok agent stdio`
    speaks ACP (Agent Client Protocol) v1. `initialize` reports `loadSession`,
    session `list/resume/close`, per-session MCP servers (stdio/http/sse),
    `modelState.availableModels` + `acceptsUnlistedModelIds: true`,
    hooks with blocking events `pre_tool_use|stop|subagent_stop` and stop
    signals `continue|stopReason|additionalContext`. `grok agent --leader`
    connects to the shared leader (`~/.grok/leader.sock`); `grok dashboard`
    shows every session; `grok persist list|attach|stop`; `grok inspect`
    prints skills, agents, plugins, MCP servers, LSP servers, hooks;
    `grok models`, `grok whoami`, `grok usage`. **Grok loads Claude Code
    plugins, their hooks and `~/.claude.json` MCP servers.** Not logged in
    yet, so the real model list is unseen.

## Approaches considered

| | How | Trade-offs |
|---|---|---|
| **A. Per-worker pilots + file bus** *(chosen by the user)* | Each live dispatch starts a detached Python *pilot* that owns one worker's protocol connection, streams its events to disk, and watches that worker's inbox; messages are files. | Same shape as fleet today (detached processes + `.fleet-runs/` files); no fleet service; crash-isolated per worker; debuggable on disk. Costs ~0.5–1 s delivery latency, one small process per worker, and care with Windows file locking. |
| B. One fleet background service | A single daemon holds every connection and routes all messages; MCP/hooks/CLI are thin clients over a local socket. | Instant delivery, one routing point. But a service to run, a port + auth on Windows, a single point of failure, most new code, against fleet's no-services design. |
| C. MCP Agent Mail + pilots | Agent Mail as the message store; pilots still needed for steering and push. | Reuses Agent Mail's UI and file reservations, but replaces only the simplest piece, adds a Python HTTP service, and its email model doesn't map onto mid-turn steering. |

Dropped early: hosting sessions inside the MCP server process (they would die
with the Claude session, contradicting goal 2).

The bus is accessed through one small Python interface (`post`, `fetch`,
`ack`, `watch`) so B or an Agent Mail bridge could replace the storage later
without touching pilots, MCP tools or hooks.

## Decided with the user

- Approach A.
- Sessions must be **visible and joinable** in the vendor apps.
- Model/effort: user's words → registry defaults → CLI default; validated
  before launch; changeable mid-session; Claude announces the choice in one
  line before starting.
- Grok Build's non-xAI models (Gemini, GPT, Muse, Claude, ...) are selectable,
  but the user's plan decides which of them run (an excluded one fails with
  "not included in your ... usage"; fleet remembers it and refuses it); the
  model list always comes from the harness, never a hardcoded list.
- Fit check compares **harness+model pairs**, includes Claude itself, and is a
  recommendation the user decides on. If the user named a harness, Claude may
  raise a better fit once, then follows the user. Cost breaks ties. Thin
  evidence is stated as thin. Claude may recommend handing a whole task to
  another harness as a visible session the user takes over.
- **When the fit check runs:** whenever work goes to a subagent for
  substantial implementation, including Claude Code's own subagents, but not
  quick searches, lookups or reviews. Usually Claude states the recommendation
  in a line and proceeds unless the user objects; it **stops and waits** only
  when the recommendation contradicts a harness the user named, or proposes
  handing the whole task to another harness.
- **The user outranks Claude inside a worker.** When the user is active in a
  worker's session, fleet holds Claude's messages to it and tells Claude. Claude
  resumes after 5 minutes of the user being quiet, or sooner when the user
  says so.

## Design

### Components

```
                 ┌────────────── fleet plugin ──────────────┐
 Claude Code ──► │ fleet MCP server (stdio)   hooks          │
   (supervisor)  │ skill + commands           scripts/ (CLI) │
                 └──────┬───────────────────────────┬───────┘
                        │ start / send / inspect    │ read inbox
                        ▼                           ▼
        .fleet-runs/<task>/  (meta, events, pilot.log)   .fleet-runs/bus/
                        │                           ▲
          pilot(codex-1) ── app-server proxy ──► Codex daemon ◄── you (Codex app)
          pilot(grok-2)  ── grok agent stdio ──► Grok leader  ◄── you (grok dashboard)
                        ▲                           │
                        └── worker-side fleet MCP ──┘  (send / inbox / ask / who)
```

New Python package `skills/fleet-delegation/scripts/fleetlib/` (bus, pilots,
protocol clients, inspect, recommend, MCP server, hooks), with a single entry
point `scripts/fleet.py <subcommand>` used by the MCP server, the hooks, the
bash scripts and humans alike. Existing scripts stay; `fleet-dispatch.sh` and
`fleet-status.sh` learn about live tasks.

### Live workers and pilots

- A provider is *live* when its registry entry says `"live": true` (default
  true for `codex` and `grok` adapters once this ships; `/fleet-init` writes
  it). `fleet-dispatch.sh` then starts a pilot instead of the one-shot command
  and prints the same `DISPATCHED` block plus `NAME <codex-1>` and
  `WATCH <how to watch>`.
- **Names:** `<provider>-<n>`, unique within the project's bus, reused never.
- **Pilot lifecycle:** STARTING → RUNNING (turn in progress) ⇄ IDLE (turn
  ended, session open, waiting) → DONE (supervisor accepted or stopped) or
  HANDED_OFF (you took it over) or FAILED / RATE_LIMITED / AUTH_ERROR /
  INCOMPLETE (pilot died). USER_ACTIVE overlays RUNNING/IDLE while you're in
  the session (see "You outrank Claude").
- **Ending a worker:** `fleet_stop(name)` ends fleet's control. The pilot
  exits, and the vendor session stays in Codex's or Grok's history, so you can
  reopen it. Accepting still means verify → ledger, as today.
  `fleet_handoff(name)` is for "you take this one": the pilot stops injecting
  and exits, and the task is ledgered as `handed-off` with whatever was
  verified so far. From then on it's your session, so the never-commit brief
  no longer binds you. *(My call.)*
- **Concurrency caps count RUNNING workers only.** IDLE sessions don't hold a
  slot. Waking an IDLE worker when its provider (or the fleet) is at its cap
  queues the wake until a slot frees, and the supervisor is told it's queued.
  `fleet-dispatch.sh`'s live-worker count changes accordingly. *(My call.)* Status lives in
  `.fleet-runs/<task>/state.json`, written atomically. `fleet-status.sh`
  reports live tasks with these states plus current activity, last N events,
  usage so far, and session id. An IDLE worker with no traffic for
  `FLEET_IDLE_TIMEOUT` (default 2 h) is closed by its pilot; the vendor session
  itself persists and can be resumed.
- **Codex pilot:** ensure the daemon (`codex app-server daemon start`), then
  connect via `codex app-server proxy`; `thread/start` (cwd, sandbox
  `workspace-write` or `FLEET_CODEX_SANDBOX`, approval policy never, model,
  injected fleet MCP server via `config`) → `turn/start` with the brief, effort,
  model. Consume notifications into `events.jsonl` (same file name as today so
  existing tooling keeps working; new `codex-app` event format in
  `parse_events.py`). Read quota via `account/rateLimits/read` and surface it.
- **Grok pilot:** spawn `grok agent --leader stdio` (exact flag placement to be
  verified), ACP `initialize` → `session/new` (cwd, injected fleet MCP server,
  model) → `session/prompt` with the brief. Effort: set via whatever the
  session exposes (ACP config option, model variant id, or the CLI flag at
  spawn) — determined in the spike. Permission requests are auto-allowed
  exactly as `--always-approve` does today; nothing broader.
- **Fallback when the shared service isn't usable:** pilot runs a private
  `codex app-server` / `grok agent stdio`. The session is still saved in the
  vendor's history (resumable later with `codex resume` / `grok -r`), and
  `fleet watch <name>` tails it live. The `DISPATCHED` block and status say
  which mode is active — never claim visibility that isn't there.
- **Detached and durable:** pilots start detached (Windows: no console window,
  new process group) so they survive the Claude session closing.
- **Resume:** `--resume <session>` for a live provider re-attaches a pilot to
  an existing thread/session (`thread/resume`, ACP `session/load`).
- **Model/effort change mid-session:** `fleet set <name> --model --effort`
  records the change; Codex applies it on the next `turn/start`; Grok via ACP
  model selection if supported, otherwise reported as unsupported.

### Message bus

- Lives **outside the workspace** at `~/.fleet/bus/<project-key>/`
  (`project-key` = repo folder name + short hash of the git root's absolute
  path), so Codex's `workspace-write` sandbox can't touch it and no worker
  edits it by accident while working on the repo. The absolute path is passed
  to every worker. *(My call, after review.)*
- **Threat model:** workers are cooperative but fallible, the same trust
  fleet already assumes (they can edit the repo and run commands). The bus
  prevents accidents and casual forgery, not a determined hostile worker:
  - a worker's MCP server can only post with its injected identity; it can't
    choose `from`;
  - the pilot re-checks `from` against the inbox drop it came through and
    drops mismatches with a `system` notice to the supervisor;
  - messages from the supervisor are written only through the supervisor's
    channel (its own drop folder), and only those, plus messages the pilot
    observed you typing, reset `hops`.

  Grok workers have no filesystem sandbox, so a worker that deliberately
  writes bus files is out of scope, as is a worker that deliberately damages
  the repo today. README states this plainly.
- **Message:** `{id, ts, from, to, kind, task, in_reply_to, hops, body}`.
  `to` is a name, `all` (broadcast to the project), or `supervisor`.
  `kind ∈ message | question | answer | status | user | system`.
- **Storage:** one file per message under `bus/inbox/<name>/` plus an
  append-only `bus/log.jsonl` written under a lock. Delivery state per
  recipient (`delivered`, `read`). Requirement: no lost, duplicated-on-read or
  interleaved messages with concurrent writers on Windows and POSIX. *(File-per-
  message is my proposed mechanism; the builder may choose another that meets
  the requirement.)*
- **Delivery:**
  - *To a Codex worker:* RUNNING → `turn/steer` with `expectedTurnId`; IDLE →
    `turn/start` with the message (wakes it). If the turn changes underneath,
    retry against the new turn.
  - *To a Grok worker:* RUNNING → mid-turn `session/prompt` if Grok accepts it
    (spike), else held and delivered the moment the turn ends; IDLE →
    `session/prompt`.
  - *To Claude:* see "Supervisor push" below.
  - **Who may wake an IDLE worker:** only its supervisor and `you`. Messages
    from peers and broadcasts to `all` sent to an IDLE (or DONE-awaiting-
    review) worker are held and delivered when the supervisor next starts or
    steers a turn on it, or when the supervisor releases them
    (`fleet_release(name)`). A worker never starts editing again on its own
    while its diff is under review. *(My call, after review.)*
  - **Messages to `you`:** routed to the supervisor that owns the sender,
    flagged `for_user`; the skill requires Claude to relay them verbatim in
    its next reply. `fleet.py watch --agent you` exists for anyone who wants a
    terminal feed. Workers can't reach you without Claude seeing it.
    *(My call.)*
  - Injected text is wrapped in a short header, e.g.
    `[fleet] from claude (reply with fleet_send to "claude"):`, so the worker
    knows who sent it and how to answer.
- **Loop guard:** replies carry `in_reply_to`; `hops = parent.hops + 1`;
  messages from `claude` or `you` reset to 0. Messages beyond
  `FLEET_MAX_HOPS` (default 6) are not delivered; the sender is told why.
  Per-worker send rate cap (default 20 per 10 min) catches loops that don't
  use `in_reply_to`. Both limits are reported to the supervisor when hit.
- **What you type yourself** into a worker's session (Codex app, grok
  dashboard) is observed by the pilot as a turn it didn't start and logged as
  `kind: user, from: you` to the supervisor's inbox, so Claude stays aware.
  Best effort: depends on the vendor broadcasting other clients' turns.
- **You outrank Claude (decided).** When the pilot sees you active in a
  worker's session, the worker enters USER_ACTIVE. The pilot holds supervisor
  messages to it (delivered later, in order), and posts a `system` notice
  to the supervisor. It returns to normal after `FLEET_USER_QUIET` (default
  5 min) with no turns from you, or immediately when the supervisor calls
  `fleet_resume(name)` because you said so. If the vendor doesn't broadcast
  your turns (unknown #7), the same state is entered by hand: you tell Claude
  "I'm in codex-1" and it calls `fleet_pause(name)`.

### fleet MCP server

Stdio, stdlib JSON-RPC, shipped in the plugin's `plugin.json` `mcpServers` and installable
into Codex (`~/.codex/config.toml` `[mcp_servers.fleet]`) by `install.sh` /
`install.ps1`. Grok picks it up through its Claude-plugin compatibility.

| Tool | Supervisor | Worker | Purpose |
|---|:-:|:-:|---|
| `fleet_inspect(harness?, refresh?)` | ✓ | | Normalized capability snapshot(s) |
| `fleet_recommend(task, task_type, needs?)` | ✓ | | Evidence table for the fit check |
| `fleet_start(provider, brief, model?, effort?, cwd?)` | ✓ | | Validated live (or one-shot) dispatch |
| `fleet_set(name, model?, effort?)` | ✓ | | Change model/effort for next turn |
| `fleet_send(to, body, kind?, in_reply_to?)` | ✓ | ✓ | Post a message |
| `fleet_inbox(unread_only?)` | ✓ | ✓ | Read (and mark read) own messages |
| `fleet_ask(to, question, wait_seconds≤50)` | ✓ | ✓ | Ask and briefly wait; otherwise the answer arrives as a pushed message |
| `fleet_who()` | ✓ | ✓ | Names, harness, model, effort, state |
| `fleet_status(name?)` | ✓ | | Live status, activity, usage |
| `fleet_interrupt(name)` / `fleet_stop(name)` | ✓ | | Interrupt current turn / end worker |
| `fleet_handoff(name)` | ✓ | | Release a worker to you |
| `fleet_release(name)` | ✓ | | Deliver held peer messages to an IDLE worker |
| `fleet_adopt(name)` | ✓ | | Take over a worker whose supervisor session ended |
| `fleet_pause(name)` / `fleet_resume(name)` | ✓ | | Hold / resume supervisor messages while you're in the session |

**Supervisors are explicit, one name per session.** Each supervising session
gets its own name (`claude-<4 chars of its session id>`; Codex or Grok
supervisors similarly). A worker's task meta records which supervisor started
it, and its replies and `supervisor`-addressed messages go there. Several
Claude sessions on one repo therefore coexist without sharing an inbox. A new
session can take over orphaned workers with `fleet_adopt(name)` after the old
session closes. *(My call, after review.)*

**Every fleet-launched process carries its role.** `fleet-dispatch.sh` sets
`FLEET_ROLE=worker` and `FLEET_AGENT=<name>` on every worker it launches,
one-shot ones included. One-shot `claude -p` workers would otherwise load the
plugin's hooks and MCP server and look like a supervisor; one-shot
`codex exec` workers would otherwise pick up a globally installed fleet server.
The fleet MCP server and hooks read `FLEET_ROLE` first: `worker` gets worker
tools and no supervisor inbox. Adding the fleet MCP server to
`~/.codex/config.toml` becomes **opt-in** in the installers
(`--codex-mcp`). *(My call, after review.)*

**Identity rule (anti-goal guard):** a worker's identity comes only from the
fleet MCP server config the pilot injects into its session (env
`FLEET_AGENT=<name>`, `FLEET_BUS=<path>`), and a worker-identity server never
exposes supervisor tools. Because Grok also loads the *plugin-level* fleet MCP
server and hooks, those must not be able to act as `claude` inside a Grok
worker. Candidate mechanisms (spike decides): the pilot sets `FLEET_AGENT` on
the spawned Grok process so plugin-loaded children inherit it; the pilot
disables the plugin-level server for worker sessions; or the plugin-level
server refuses supervisor tools when it detects it's inside a pilot-managed
session. Whatever is chosen gets a test.

### Supervisor push (Claude Code)

- **After every tool call:** a plugin `PostToolUse` hook checks the
  supervisor's inbox and returns unread messages as `additionalContext`
  (bounded: long bodies truncated with a pointer to `fleet_inbox`). Same hook
  on `UserPromptSubmit`. No-op unless the identity is the supervisor and live
  workers exist (cheap check first — the hook runs on every tool call).
- **While idle:** the skill tells Claude to start the `Monitor` tool on
  `fleet.py watch --agent claude` after dispatching live workers; each new
  message is a line, which wakes Claude.
- **No Stop-hook blocking** — Claude must be able to end its turn while
  workers run. *(My call.)*
- Other supervisors: the same `watch` command and `fleet_inbox` work anywhere;
  only the automatic hook path is Claude-specific in v1.

### Inspect

`fleet.py inspect <harness> [--refresh]` → JSON cached at
`~/.fleet/harnesses/<harness>.json` (user-level; capabilities are per machine,
not per project), TTL 24 h.

Normalized fields: `harness, version, checked_at, auth{logged_in, account,
plan}, quota{...}, default_model, default_effort, models[{id, name, family,
efforts[], default_effort, context_window?, notes}], tools[], skills[{name,
source}], mcp_servers[{name, transport, source, status}], plugins[],
hooks[{event, matcher, source}], agents[], sources[], errors[]`. Every field
records which command produced it; missing data is empty, never guessed.

| Harness | Sources |
|---|---|
| codex | app-server: `model/list`, `skills/list`, `mcpServerStatus/list`, `plugin/list`, `hooks/list`, `config/read`, `account/read`, `account/rateLimits/read` |
| grok | ACP `initialize` + `session/new` (`modelState`), `grok models`, `grok inspect` (text parse: skills, agents, plugins, MCP, LSP, hooks), `grok whoami`, `grok usage` |
| claude | `~/.claude/settings.json`, installed plugins, skills dirs, `claude mcp list`; models/efforts from the registry `supervisor` block (Claude Code exposes no model list) |
| others | registry entry only (`--version`, `default_model`), marked shallow |

### Model and effort selection

1. Explicit model/effort for this task (from the user, passed by Claude).
2. Registry: `effort_by_task_type[task_type]`, then `default_effort`;
   `default_model`.
3. CLI default.

Before launch, validate against inspect: unknown model → error listing valid
ids (Grok: warn instead, since it accepts unlisted ids); unsupported effort for
that model → error listing supported efforts. The `DISPATCHED` block always
prints the resolved model and effort and where each came from.

### Fit check and recommendations

`fleet.py recommend --task-type <t> [--needs mcp:supabase,tool:web_search]
[--text "<task>"]` gathers evidence per enabled harness+model pair, Claude
included as `self`:

- capability gaps against `--needs` (from inspect),
- ledger record for this task type per pair (n, accepted/remediated/absorbed/
  failed, cost),
- registry strengths/weaknesses and dated benchmark notes,
- cost mode and availability (cooldown, busy, soft cap, live quota).

It returns a ranked evidence table with an explicit "evidence: thin" flag when
n is small or only benchmarks exist. It does **not** decide; Claude writes the
1–3 line recommendation. Skill text governs the rest:
- **When it runs (decided):** before any substantial-implementation handoff,
  whether to a fleet worker or to Claude Code's own subagents, and whenever
  the user makes Claude the coordinator. Not for quick searches, lookups or
  reviews.
- **Proceed or wait (decided):** state the recommendation in a line and
  proceed unless the user objects. Stop and wait only when it contradicts a
  harness the user named, or proposes handing the whole task to another
  harness.
- **Once only:** when the user named a harness, a better fit is raised once.
- **Ties:** cost breaks them.
- **"Keep for yourself":** the list stays a default for autonomous
  delegation, not a bar on recommending.

**Reminder hook:** a plugin `PreToolUse` hook on Claude Code's subagent tool
(`Agent`/`Task`) adds a one-line `additionalContext` reminder to run the fit
check when the subagent prompt is implementation work. It never blocks, and
it's skipped for read-only agent types (Explore, Plan). Claude subagents on
other models count as "self" pairs; the registry's `supervisor` block gains
an optional `subagent_models` list so they can be described.

### Registry and ledger changes

- Provider fields: `live` (bool), `default_effort`, `effort_by_task_type`
  (map), `benchmarks` ([{model, note, source, date}]). Registry validation and
  `/fleet-init` updated; `/fleet-init` also runs inspect and adds a `grok`
  entry when the CLI is present.
- Ledger entries gain `effort` and `harness` (= adapter) so a pair like
  "gemini via grok" has its own record; `summary` groups by
  provider/model(/effort) and keeps reading old entries.
- `providers-guide.md` documents the live adapter contract next to the
  one-shot one.

### Fixes in passing

- **Python resolution:** scripts must test that a candidate actually runs
  (`<py> -c "import sys"`), trying `FLEET_PYTHON`, `python3`, `python`, then
  `py -3`; the MCP server and hooks get the same resolution via a tiny
  launcher. Fixes every fleet script on this machine.
- **Cursor:** the `cursor` adapter targets `cursor-agent`, which is gone;
  Grok Build is now Cursor's CLI. Mark the adapter deprecated with a pointer to
  `grok`; keep it working for anyone who still has `cursor-agent`.
- **Docs:** SKILL.md says effort is "codex only"; the grok adapter already
  passes it. Correct it.

## Unknowns to settle first (spike before building on them)

| # | Question | If the answer is no |
|---|---|---|
| 1 | Does the Codex daemon run on Windows, and does a `proxy`-connected client see/steer threads that appear in the Codex app? | Private app-server mode (still resumable; `fleet watch`); README says so. |
| 2 | Can a stdio ACP client run its session on Grok's leader so it shows in `grok dashboard`? | Private `grok agent stdio`; same fallback. |
| 3 | Does Grok accept `session/prompt` while a turn is running? | Hold until turn end; optionally Grok Stop-hook `additionalContext` to keep it going. |
| 4 | How does Grok expose effort and per-model efforts over ACP? | CLI flag at spawn; per-model efforts unknown → validate model only. |
| 5 | Can Codex threads get the fleet MCP server via `thread/start` `config`? | Write a per-run `CODEX_HOME` overlay or use `-c mcp_servers.fleet...` on the daemon/proxy. |
| 6 | Identity isolation for Grok workers (see Identity rule). | Pick the strictest working mechanism; test it. |
| 7 | Do vendors broadcast turns typed by other clients (the user) to our client? | Drop "you typed" logging for that harness; say so. |

Items 2–4 and 6 need Grok logged in (`grok login`).

## Testing

- Stub servers in `tests/stubs/`: a fake Codex app-server and a fake ACP agent
  (Python, scriptable turns, notifications, steer/prompt handling).
- Unit: bus (concurrent writers, ordering, ack, hop/rate limits), MCP server
  JSON-RPC (tool list per identity, schemas), inspect normalizers fed recorded
  real outputs (`grok inspect`, ACP `initialize`, app-server responses),
  recommend ranking, selection/validation precedence, Python resolution.
- Integration (stub CLIs, Linux + Windows CI): live dispatch → steer → idle →
  wake → stop; pilot crash → INCOMPLETE; one-shot path unchanged
  (`tests/test_dispatch.sh` stays green).
- Real-CLI verification (manual, recorded in README's live-verified callout):
  Codex and Grok end to end on this machine, including visibility in the
  vendor apps.

## Left to the builder

Module layout inside `fleetlib/`; exact JSON-RPC client code; file-locking
mechanism (given the requirement); state file shapes; `fleet watch` output
format (one message per line); `events.jsonl` normalization for the new event
formats; how the MCP server is launched cross-platform (subject to the Python
resolution rule); README/CHANGELOG wording; version bump to 0.8.0.

## Calls I made (please check)

1. Bus lives outside the repo at `~/.fleet/bus/<project-key>/`, with the
   cooperative-worker threat model stated above.
2. Inspect cache is per user (`~/.fleet/harnesses/`).
3. Workers can message but can't start workers.
4. Claude is never blocked from ending a turn by pending messages; idle
   wake-ups come from `Monitor` on `fleet watch`.
5. Hop limit 6, worker send cap 20 per 10 min, idle timeout 2 h (all env
   overridable).
6. Permissions stay exactly as today (Codex workspace-write + no approvals;
   Grok auto-allow equal to `--always-approve`); approval requests are not
   forwarded to you in v1.
7. Live mode is on by default for codex and grok once shipped; one-shot stays
   available per provider with `"live": false`.
8. One supervisor name per session (`claude-xxxx`), workers reply to the
   session that started them, `fleet_adopt` for orphans; every fleet-launched
   worker carries `FLEET_ROLE=worker`; the Codex MCP install is opt-in.
9. Only the supervisor and you can wake an idle worker; peer messages and
   broadcasts wait.
10. Messages addressed to you are relayed by Claude, verbatim.
11. `fleet_stop` leaves the vendor session in its history; `fleet_handoff`
    releases a worker to you; concurrency caps count running workers only.
