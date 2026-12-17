# fleet

An **agent-portable skill** (plus a Claude Code plugin wrapper) that turns your
coding agent into the supervisor of a **multi-provider fleet** of AI coding
workers. The supervisor stays the planner, architect, router, and reviewer;
well-specified implementation work runs in the background on whichever worker
is best suited and cheapest — OpenAI Codex, Google Antigravity CLI (Gemini
CLI's successor), xAI Grok Build, Cursor CLI, GitHub Copilot CLI, Qwen Code,
Factory Droid, Amp, Claude Code headless, or any of 75+ providers via
OpenCode, including DeepSeek, Kimi, GLM, and local models served by LM Studio
or Ollama.

The skill follows the [Agent Skills open standard](https://agentskills.io)
(SKILL.md), so the **same skill folder works under Claude Code, Codex CLI,
Gemini CLI, Cursor, and other compatible agents** — any of them can be the
supervisor, and thanks to the `claude` adapter, Claude Code is also a
dispatchable worker. Claude Code additionally gets a plugin wrapper with
`/dispatch`, `/fleet-status`, and `/fleet-init` commands.

> ## ⚠️ Read this before installing
>
> This plugin runs **autonomous background agents in your repository — from
> multiple providers, in parallel.** When Claude delegates a task, it launches
> a worker CLI headlessly with auto-approved tool execution: Codex with
> `--sandbox workspace-write`, Antigravity with
> `--dangerously-skip-permissions`, Gemini with `--approval-mode yolo`,
> OpenCode per your permissions config. Concretely, workers can **edit files and run
> commands inside your project directory without asking you first**, while
> Claude works on other things. With API-billed providers enabled, delegation
> also **spends real money**.
>
> Mitigations built in: workers only run inside git repositories so every
> change is reviewable via `git diff` before commit; workers are briefed never
> to commit (Claude reviews and commits); sandboxes/permissions are never
> escalated by Claude; every dispatch is announced with provider, model, and
> reasoning; per-provider `trust` levels restrict what smaller models may
> touch; costs are surfaced per task via the ledger; and Claude must verify
> results against the brief's acceptance criteria before accepting them.
>
> Even so: **only use this in repositories you trust**, don't point it at
> repos containing untrusted code, review diffs before committing, and only
> enable providers whose billing you understand. If you are not comfortable
> with unattended agents modifying your working tree, do not install this.

## Demo

One prompt asking for four things. The supervisor reads the repo, writes two
self-contained briefs, dispatches them to **Codex and Copilot in parallel**,
re-runs each brief's acceptance commands itself, and keeps the two tasks that
needed judgment.

![fleet: two briefs written and dispatched to codex and copilot in parallel](docs/fleet-demo.gif)

**Full walkthrough (3:36)** — the same session with the brief, the worker's own
log, and the ledger shown alongside it:
[`fleet-demo.mp4`](https://github.com/adam-N-singh/fleet/releases/latest) ·
also available as an unedited terminal recording,
[`fleet-demo-plain-terminal.mp4`](https://github.com/adam-N-singh/fleet/releases/latest).

Everything on screen is a real run against a real five-provider registry.
What it produced, verified independently afterwards:

| task | routed to | outcome |
|---|---|---|
| JSON config loader + 29 tests + CLI wiring | `codex` | accepted · 8m15s |
| Concurrent `run_checks` + 9 tests | `copilot` | accepted · first pass |
| README usage docs | *kept* | depends on both workers landing first |
| Incident-history storage | *kept* | open-ended design — never delegated |

51 tests pass. Nothing was committed by a worker. Both providers were on
flat-rate subscriptions, so the per-token rung was never touched.

## What it does

- **Registry-driven fleet knowledge.** A user-owned `providers.json` describes
  what you actually have access to: adapter, access mode (subscription / API /
  free tier / local), models, costs, strengths and weaknesses, concurrency
  caps, trust levels. `/fleet-init` interviews you and web-researches current
  models and pricing to draft it — fleet knowledge is never fossilized in a
  prompt.
- **Intelligent routing.** For each delegable task Claude filters by
  capability, then walks a cheapest-first cost cascade (local free →
  subscription flat → cheap API → expensive API), then checks availability,
  then consults the **outcome ledger** — observed success rates per
  provider/model/task-type from your actual usage. Routing gets smarter every
  week you use it.
- **Parallel execution and supervision.** Workers launch as background
  processes with per-provider and global concurrency caps. Claude dispatches,
  keeps working, checks in between its own tasks, and classifies each worker
  as RUNNING / DONE / FAILED / RATE_LIMITED / AUTH_ERROR / INCOMPLETE.
- **Quota pacing and true-cost visibility.** Optional per-provider
  `soft_weekly_cap` values let the supervisor deprioritize a flat-rate
  provider *before* it hits invisible subscription limits (`ledger.py usage`),
  preserving frontier quota for the work that needs it. `ledger.py dashboard`
  shows spend by provider by day, and the ledger books wasted spend from
  misroutes (plus redo costs) so cheap-but-flaky providers surface at their
  true cost-to-merge, not their sticker price. Each accepted task can also log
  a self-cost estimate (what it would have cost done in-session), and
  `ledger.py summary` reports **realized savings** — per provider and
  fleet-wide, with misroute spend counted against it — so the core
  cost-reduction claim is measured, not assumed. Where the harness records
  session usage on disk (Claude Code, Codex), `self_usage.py` measures the
  supervisor's *actual* token burn — snapshot before a span of work, delta
  after — turning self-cost baselines and dispatch overhead into measured
  numbers instead of estimates. A `review_after` date field
  flags providers whose access terms are scheduled to change.
- **Live workers (Codex, Grok Build, Antigravity).** Instead of a fire-and-forget command,
  a worker can be a live session the supervisor can message mid-task and wake
  when it goes idle, that you can watch and join in the vendor's own app, and
  that can message back (or ask you something, via the supervisor). Model and
  effort are chosen per task and validated against what the harness actually
  offers, and a **fit check** compares harness+model pairs (Claude included)
  before substantial work is handed off. See [Live workers](#live-workers).
- **Cascade fallback.** A rate-limited provider gets an automatic cooldown and
  the brief re-routes to the next capable provider; Claude absorbs the task
  itself only when no provider remains. No provider outage blocks the build.
- **Verification-gated acceptance.** "DONE" is a claim, not evidence: git diff
  review + the brief's acceptance commands (+ the `verification-gate` skill if
  installed) before anything is accepted. Remediation resumes the same worker
  session where supported (Codex, OpenCode).

## Requirements

- Any Agent Skills-compatible supervisor: Claude Code, Codex CLI, Gemini CLI,
  Cursor, OpenCode, and others; `git`, `bash`, `python3`
- At least one worker CLI installed and authenticated:
  - **Codex CLI** (`codex login`) — OpenAI, subscription or API
  - **Antigravity CLI** (`agy`, Google login or `GEMINI_API_KEY` /
    `ANTIGRAVITY_API_KEY`) — Google's Gemini CLI successor
  - **Gemini CLI** — ⚠️ retired 2026-06-18 for free/AI Pro/Ultra accounts;
    only enterprise Gemini Code Assist licenses still work
  - **Grok Build CLI** (`grok login`) — xAI, SuperGrok / X Premium+. Its list
    also has non-xAI models, but your plan decides which of them run; fleet
    reports an excluded one as a plan error (no cooldown) and refuses it for
    7 days, shown as `(not in plan)` in `fleet inspect`. After buying credits,
    clear that with `fleet-run.cmd inspect grok --forget <model>` (or
    `inspect --refresh`, which forgets every model recorded this way)
  - **Cursor CLI** (`cursor-agent login` or `CURSOR_API_KEY`) — Cursor plans
  - **GitHub Copilot CLI** (`copilot` login or `GH_TOKEN`) — Copilot plans
  - **Qwen Code** (API key or Qwen Coding Plan) — Alibaba Qwen models
  - **Factory Droid** (`FACTORY_API_KEY`) — Factory platform, usage-billed
  - **Amp** (`amp login` or `AMP_API_KEY`) — ampcode.com, usage-billed
  - **Claude Code** (`claude /login`) — as a worker, on any account/model
  - **OpenCode** (`opencode auth login` per provider) — everything else,
    including local models

## Install

### Easiest: one command

No checkout needed — the installer fetches the repo itself, detects which
agents you have installed (Claude Code, Codex, Gemini CLI, Antigravity), and
installs for each. For Claude Code it installs the full plugin, slash commands
included.

macOS / Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/adam-N-singh/fleet/main/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/adam-N-singh/fleet/main/install.ps1 | iex
```

### Or: paste one prompt into your AI agent

Works in Claude Code, Codex, Gemini CLI, Cursor, or any coding agent — copy
the whole block:

```text
Install the "fleet" skill from https://github.com/adam-N-singh/fleet for me.
Before installing, fetch the repo's README, show me its "Read this before
installing" warning, and get my explicit go-ahead. Then:
- If you are Claude Code, run: claude plugin marketplace add adam-N-singh/fleet
  and then: claude plugin install fleet@fleet-marketplace
- Otherwise, clone the repo and run its installer for the agent you are
  (macOS/Linux: bash install.sh codex|gemini|antigravity; Windows PowerShell:
  .\install.ps1 <same targets>). If you are a different Agent Skills-compatible
  agent, run the installer with --dir <your skills directory> instead.
Verify the installed skill's SKILL.md exists. Then read the skill's
references/providers-guide.md and interview me to create my provider registry
at ~/.fleet/providers.json, and validate it by running:
python scripts/registry.py validate (from the installed skill directory).
```

### Manual install

**Claude Code (richest experience — adds the slash commands):**

```
/plugin marketplace add adam-N-singh/fleet
/plugin install fleet@fleet-marketplace
```

**Codex CLI / Gemini CLI / Antigravity / anything else** — the skill alone is
fully functional; supervisors without the commands are simply *asked* ("set up
my fleet registry", "dispatch the test suite to gemini", "check on the fleet"):

```bash
git clone https://github.com/adam-N-singh/fleet.git && cd fleet
./install.sh                # -> auto-detect installed agents, install for each
./install.sh codex          # -> ~/.codex/skills/fleet-delegation
./install.sh gemini         # -> ~/.gemini/skills/fleet-delegation
./install.sh antigravity    # -> ~/.gemini/antigravity/skills/fleet-delegation
./install.sh --dir <path>   # any other agent's skills directory
./install.sh <target> --project   # project-level instead of user-level
./install.sh codex --codex-mcp    # also register the fleet MCP server in ~/.codex/config.toml
```

`--codex-mcp` (`-CodexMcp` in PowerShell) is opt-in: it backs up
`~/.codex/config.toml` to `config.toml.bak-<timestamp>`, then appends a
`[mcp_servers.fleet]` table pointing at the installed `fleet.py`, only when no
such table exists. Without the flag the installers never touch your Codex
config. The fleet server lists tools only for fleet-launched workers or with an
explicit `FLEET_AGENT`.

**Windows:** PowerShell doesn't execute `.sh` files (it opens them in your
editor). Either run the bash installer through Git Bash — `bash ./install.sh
codex` — or use the native PowerShell installer: `.\install.ps1 codex`
(same targets, `-Dir <path>`, `-Project`, `-CodexMcp`). Claude Code users can skip
installers entirely: `/plugin marketplace add <path-or-repo>` works with a
local folder path. Runtime requirements on Windows: Git for Windows (the
skill's scripts run under Git Bash at dispatch time) and Python on PATH —
plain `python` is fine, the scripts fall back automatically when `python3`
doesn't exist (override with `FLEET_PYTHON`). The Python found is remembered
in `~/.fleet/python-path` so later runs skip the search; delete that file to
search again.

Skill directory locations vary by agent version — if the agent doesn't
discover it, check that agent's skills docs and rerun with `--dir`. Then have
the supervisor create your provider registry (Claude Code: `/fleet-init`;
others: "read the fleet-delegation skill's providers-guide and set up my
registry"). Add `.fleet-runs/` to your project's `.gitignore` (the skill also
does this on first dispatch).

## Usage

The `fleet-delegation` skill triggers on its own during multi-task builds;
the supervisor announces every dispatch with provider, model, and reasoning.
Claude Code manual controls (other agents: just ask in natural language):

- `/dispatch <task> [on <provider>]` — explicitly delegate (skips the rubric)
- `/fleet-status [task-id]` — check workers across all providers
- `/fleet-init` — create or refresh the provider registry (also records
  each live provider's capabilities)

`/dispatch` also takes a model and effort, and `/fleet-status` shows live
workers with their state, activity and messages. See
[Live workers](#live-workers).

## Live workers

Providers with `"live": true` in the registry (`codex`, `grok` and `antigravity`;
`/fleet-init` and the example file set it) start as **live sessions**: `fleet-dispatch.sh`
(or the `fleet_start` MCP tool) starts a small detached *pilot* process that
holds one vendor session open. The `DISPATCHED` block adds `NAME` (`codex-1`),
`MODE` and `WATCH`. A provider with `"live": false`, or with no `live` field
at all, stays one-shot, and the one-shot path, its output and its tests are
unchanged. **Upgrading from 0.7 or earlier:** your registry has no `live`
field, so your workers stay one-shot until you run `/fleet-init` (which offers
it) or add `"live": true` to the `codex`, `grok` or `antigravity` entry. There is **no always-on
fleet service**: a pilot lives only while its worker does, survives the Claude
session closing, closes an IDLE worker after `FLEET_IDLE_TIMEOUT` (2 h), and
stops a RUNNING one that has shown no activity for `FLEET_STALL_TIMEOUT` (1 h:
interrupted, marked INCOMPLETE, you are told);
the vendor session stays in its history.

### Where you can see and join a session

| Harness | Shared mode (default) | Private mode (fallback) |
|---|---|---|
| Codex | The pilot connects to the Codex app-server daemon, so you can join the thread live in `codex agents`, and turns you type there are seen by the pilot. The Codex desktop app lists it too, under Recents (with Codex's own short title, not under a project), but the app runs its own private Codex server, so it can't join a running worker: anything typed there while the worker runs is a separate run that fleet never sees. Once the worker has finished or been handed off, you can carry on in the desktop app like any other thread. If the daemon restarts (a Codex auto-update does this), the pilot notices within about a minute, reconnects and resumes the thread. A turn of the worker's that was running at that moment is ended as failed. | A private `codex app-server`; not joinable live, but saved in Codex's history (`codex resume <id>`). |
| Antigravity | No shared mode: Antigravity has no daemon to share, so fleet always runs its own `agy acp`. The worker **can't be joined while fleet runs it**: a second `agy --conversation <id>` is not refused, but its writes and the worker's interleave into a garbled conversation, so don't open it. Pick the worker up after `fleet_handoff`: from the worker's folder, run `agy --conversation <id>` (the id is in the `WATCH` line). The Antigravity desktop app keeps its own conversations and doesn't see CLI ones, so it never lists a fleet worker. | A private `agy acp`; the conversation is saved in agy's history (`agy conversations list`, `agy --conversation <id>`). Always this mode. |
| Grok Build | Fleet asks for Grok's leader (`grok agent --leader stdio`), but Grok 2.0.15 ignores `--leader` while its background service runs, so fleet's own Grok process holds the session. It is **not** listed in `grok dashboard`, and `grok --resume <id>` refuses while fleet runs it ("open in another Grok window"; you can fork it there instead). To join, have Claude hand it off (`fleet_handoff`), then run `grok --resume <id>` from the worker's folder, as the `WATCH` line says. | A private `grok agent --no-leader stdio`; saved in Grok's history (`grok -r <id>`). |

In `grok dashboard`, the input box at the bottom starts a **new** agent in the
dashboard's own folder; it does not reach a fleet worker.

The `MODE` and `WATCH` lines say which one is active; fleet never claims
visibility that is not there. `FLEET_CODEX_MODE=private` /
`FLEET_GROK_MODE=private` force the fallback (Antigravity is always private). In any mode,
`scripts/fleet-run.cmd watch <name>` shows that worker's live activity (its events,
not its inbox; add `--from-start` for the earlier ones; it ends when the worker
finishes). `scripts/fleet-run.cmd watch` tails your own inbox (a short wake-up
per message; it marks nothing read), and `watch --agent you` shows the messages
meant for you.

**From a plain terminal** (outside Claude Code) `fleet-run.cmd` has no fleet
identity, so it only reads: `watch <name>`, `watch --agent you`, `who`,
`status`, `inspect`, `recommend`, `counts` and `version`. Anything else
(`start`, `send`, `ask`, `inbox`, your own `watch`, every control) exits 2. To
act as a supervisor from a terminal, set `FLEET_AGENT=<supervisor name>` (the
name `fleet_who` shows, e.g. `claude-ab12`).

### Taking a session over

**Codex:** open the thread in `codex agents` and type. The pilot sees you
active, holds the supervisor's messages to that worker (**you outrank Claude
inside a worker**) and tells the supervisor; it resumes after
`FLEET_USER_QUIET` (5 min) of silence, or as soon as you tell Claude to.
**Grok:** live takeover is not possible on Grok 2.0.15 (see above); hand the
worker off first. **Antigravity:** live takeover is not possible either (see
the table); hand the worker off, then `agy --conversation <id>` from its
folder. To take a worker over for good, ask Claude to hand it off
(`fleet_handoff`): fleet stops injecting and closes its connection, the task is
ledgered as `handed-off`, and from then on it is your session.

### Antigravity workers

An Antigravity worker is `agy acp` (the Agent Client Protocol over stdio),
tested on `agy` 1.5.32. What is specific to it:

- **Model and thought level.** Fleet's *effort* is Antigravity's thought level,
  and it differs per model: on the tested plan Neon and Hydrogen take
  low/medium/high/xhigh, Carbon and the Claude models take low/medium/high, and
  the Orchestrator models take none. `fleet inspect antigravity` lists each
  model's levels. A session starts on Gemini 4 Neon at high, and agy keeps the
  current level when you switch to a model that takes it, so a worker started
  without an effort runs high on any model that takes high (only Neon's default
  is shown as its own). An effort you type that the model doesn't take is
  an error; a registry `default_effort` or `effort_by_task_type` effort that the
  chosen model doesn't take is dropped for that start with a warning (agy's own
  default applies), so one provider-wide default stays usable across the
  model list. `fleet_set` changes the model and effort at once; after a model
  change, the effort you chose is re-applied if the new model takes it;
  otherwise it is dropped (with a notice) and agy picks one the model takes.
  With no effort chosen, agy picks the level (agy 1.5.32 keeps the current one
  when the new model takes it). Either way `fleet_who` shows what the session runs.
- **Steer and interrupt.** A message to a running worker is a second prompt:
  Antigravity ends the first at once and carries on in the new one, in the same
  driver turn. Interrupt sends `session/cancel`. Permission requests are
  answered **allow-once**, one by one (never allow-always), and each shows as a
  `system` event; fleet does not use `--dangerously-skip-permissions` for live
  workers.
- **Your own `agy` setup loads into the worker.** Workers are not isolated from
  your `agy` MCP servers and hooks (as Codex and Grok workers load theirs).
  Fleet's injected server is named `fleet`; if `agy mcp list` already shows one
  named `fleet`, starting a worker warns that it may clash.
- **Environment.** Fleet sets `AGY_CLI_DISABLE_AUTO_UPDATE=true` for its own
  `agy` processes (workers and inspect), so the binary doesn't update under a
  running worker. On Windows, fleet also looks for
  `%LOCALAPPDATA%\agy\bin\agy.exe` when `agy` isn't on `PATH` yet, as in a
  Claude desktop app started before you installed `agy`. `FLEET_CLI_AGY` (a JSON
  array) overrides both.
- **Inspect.** `fleet inspect antigravity` reports the version, plan, models
  with their thought levels, quota by group (Gemini; Claude and GPT, each with
  a weekly and a 5-hour bucket, from `agy usage --json`) and your `agy` MCP
  servers; `fleet recommend` shows each model's group quota. Fleet sends no
  prompt, so none of it uses quota. Each inspect (cached for about a day) opens
  one `agy acp` session without a prompt from its own folder under `~/.fleet`,
  and `agy` saves even that as an untitled conversation in its global
  `agy conversations list`. Inspect deletes that one conversation by id when it
  is done (`agy conversations clean -y <id>`, nothing else); if it can't, the
  error says so. `fleet inspect --all` lists Antigravity only when a registry
  provider uses the `antigravity` adapter; before that, run
  `fleet-run.cmd inspect antigravity --refresh`.

### Messaging

Workers get four tools from the fleet MCP server (`fleet_send`, `fleet_inbox`,
`fleet_ask`, `fleet_who`); the supervisor gets sixteen, including start, stop,
interrupt, set model/effort, handoff and adopt. Workers can message but never
start, stop or steer workers. Messages live on a file bus under
`~/.fleet/bus/<project-key>/`, outside the repo. Claude Code sees worker
messages through plugin hooks after each tool call and on each prompt (at most
five at a time; the rest wait in `fleet_inbox`), and, when idle, through
`Monitor` on `watch`. Hooks add about 0.3 s per tool call on Windows when
there is nothing to show, are inert inside workers and subagents (so worker
messages wait for the main conversation), and never block you ending a turn.
Hop and rate limits (`FLEET_MAX_HOPS`, `FLEET_SEND_CAP`) stop message loops;
the pilot's own posts (turn-end status, notices) count hops but not toward a
worker's send cap. A message to a worker is injected exactly once: the pilot
claims it first, returns it unread if the injection fails, and leaves an answer
to the worker's own `fleet_ask` for that ask to collect.

How the plugin loads it: the fleet MCP server is declared inline in
`.claude-plugin/plugin.json` (`mcpServers`) and launched through
`launch/${OS:-posix}/fleet-mcp.cmd` (a batch launcher on Windows, a `#!/bin/sh`
one elsewhere); the hooks are in `hooks/hooks.json`. The launcher caches the
Python it verified in `~/.fleet/python-path` (delete the file to re-probe;
`FLEET_PYTHON` overrides it).

The server lists the supervisor tools only when it sees a positive signal that
it is inside a supervising session (`FLEET_AGENT`, `CLAUDE_CODE_SESSION_ID`, the
session file for `CLAUDE_PID`, or `CLAUDECODE=1`). Inside a Grok session, which
gives MCP servers a bare environment, it lists no tools; a fleet-launched worker
gets only the four worker tools. Workers launch without `CLAUDE*` (except
`CLAUDE_CONFIG_DIR`) or `ORCA_*` variables and with `FLEET_ROLE=worker`; each
Codex thread also sets `FLEET_ROLE=worker` (and its own name, supervisor and
bus) for the shell commands the worker runs, since in shared mode those run
under the Codex daemon's environment (live-verified on Codex 0.177.4: the
worker's shell saw `FLEET_ROLE=worker` and its own `FLEET_AGENT`). With `FLEET_ROLE=worker` the fleet CLI
acts only as that worker and `fleet-dispatch.sh` refuses to run, so a worker's
shell can't start, stop or steer workers either.

**Codex's own config is not touched by default.** `install.sh --codex-mcp`
(`install.ps1 -CodexMcp`) opts in to registering the fleet server in
`~/.codex/config.toml`; with it the server lists tools only for fleet-launched
workers or with an explicit `FLEET_AGENT`.

### Threat model

Workers are cooperative but fallible, the same trust fleet already extends
(they can edit the repo and run commands). The bus prevents accidents and casual
forgery, not a determined hostile worker:

- a worker's MCP server can only post with its injected identity, so it cannot
  choose `from`;
- the pilot re-checks `from` against the inbox drop a message came through and
  drops mismatches with a `system` notice to the supervisor;
- only messages from the supervisor's own channel, plus messages the pilot saw
  you type, reset a message's hop count.

Codex's `workspace-write` sandbox cannot reach the bus (it is outside the
workspace). Grok workers have no filesystem sandbox, so a worker that
deliberately writes bus files is out of scope, as is a worker that deliberately
damages the repo today. Permissions are unchanged from one-shot mode: Codex
`workspace-write` with no approvals; Grok permission requests auto-allowed
exactly as `--always-approve` does, nothing broader; Antigravity permission
requests answered allow-once, one at a time. Approval requests are not
forwarded to you.

> **Live workers: live-verified status (2026-12-14, Windows 11, fleet 0.8.0).**
>
> - **Codex** (codex-cli 0.165.0; app-server daemon 0.165.0, then 0.177.4
>   after an auto-update mid-run; ChatGPT Plus; gpt-6.1-sol, effort low). Pass:
>   - start with an explicit model and effort;
>   - the worker's messages appear in the Claude session after its next tool
>     call;
>   - a mid-turn steer is applied in the same turn;
>   - the thread can be joined live in `codex agents`; the Codex desktop app
>     lists it under Recents, and a finished worker's thread can be continued
>     there, but the app can't join a running worker;
>   - a turn you type in `codex agents` is seen at once, and the supervisor's messages are
>     held, then delivered after 5 min of quiet;
>   - the worker's shell runs with `FLEET_ROLE=worker`;
>   - a worker's pilot keeps running when the Claude desktop app is quit
>     (checked 2026-12-15);
>   - a daemon restart is caught by a liveness probe and the worker reconnects:
>     in the test, it was noticed after 36 s and reconnected 2 s later.
> - **Grok Build** (grok 2.0.15, logged in through cursor.com Premium;
>   composer-2.5). Pass:
>   - start;
>   - switching the model with `fleet_set`;
>   - the worker's messages reach the supervisor;
>   - a mid-turn steer (Grok queues it, and it runs in the same driver turn);
>   - `fleet_handoff`, after which `grok --resume <id>` opens the session with
>     its history.
>
>   **Not available:** live join and takeover (see the table above).
>   **Non-xAI models:** on this plan only Cursor's composer-2.5 ran. Claude,
>   GPT, GLM and Kimi models were "not included in your weekly usage" without
>   credits. Fleet reports that as a plan error with no cooldown.
> - **Antigravity** (agy 1.5.32, Google AI Pro; checked 2026-12-17). Pass:
>   - start with an explicit model and thought level (Gemini 4 Hydrogen, low);
>   - the worker's messages reach the supervisor;
>   - a mid-turn steer, applied in the same driver turn;
>   - interrupt;
>   - `fleet_set` of the model and effort, with the dropped-effort notice and
>     the effort the session runs shown after a switch;
>   - a Claude Opus 5.5 worker's `fleet_ask` to a Codex worker;
>   - `fleet_handoff`, after which `agy --conversation <id>` shows the history;
>   - `--resume`, which keeps the history (the model and level come back as
>     agy's defaults, so pass them again);
>   - inspect, which deletes the one conversation it opens.
>
>   **Not available:** live join (see the table above).
> - **Across workers:** a Codex worker's `fleet_ask` to a Grok worker came back
>   correct within seconds. A broadcast to idle workers is
>   held until `fleet_release`.
> - Neither worker's sandbox could run `py` on this machine, so the supervisor
>   verified every result.

## Configuration

Registry: `$FLEET_PROVIDERS` → `./.fleet/providers.json` →
`~/.fleet/providers.json`. Schema in
`skills/fleet-delegation/references/providers-guide.md`; starter in
`skills/fleet-delegation/config/providers.example.json`.

| Env var | Default | Meaning |
|---|---|---|
| `FLEET_RUNS_DIR` | `.fleet-runs` | Bookkeeping (briefs, logs, pids, ledger) |
| `FLEET_MAX_WORKERS_TOTAL` | `4` | Global concurrency cap (per-provider caps live in the registry) |
| `FLEET_COOLDOWN_SECONDS` | `900` | Per-provider cooldown after a rate limit |
| `FLEET_CODEX_SANDBOX` | `workspace-write` | Codex sandbox mode |
| `FLEET_ANTIGRAVITY_PRINT_TIMEOUT` | `45m` | One-shot Antigravity `--print-timeout`, so a long run is bounded (the flag applies to one-shot runs only) |
| `FLEET_ANTIGRAVITY_SANDBOX` | (unset) | Set to `1` to pass `--sandbox` to one-shot Antigravity workers |
| `FLEET_CLI_<NAME>` | (unset) | A JSON array that replaces the command the live workers and `fleet inspect` run for a CLI, e.g. `FLEET_CLI_AGY='["C:/tools/agy.exe"]'` |
| `FLEET_LEDGER` | `.fleet-runs/ledger.jsonl` | Outcome ledger path |
| `FLEET_PROVIDERS` | (search order above) | Explicit registry path |
| `FLEET_PYTHON` | (probed) | Python interpreter for every fleet script, the MCP server and the hooks; wins over the cache in `~/.fleet/python-path` |
| `FLEET_IDLE_TIMEOUT` | `7200` | Seconds an IDLE live worker may sit with no traffic before its pilot closes it |
| `FLEET_STALL_TIMEOUT` | `3600` | Seconds a RUNNING live worker may go without any event from its session before its pilot interrupts it, marks it INCOMPLETE and tells the supervisor |
| `FLEET_USER_QUIET` | `300` | Seconds without your turns before a USER_ACTIVE worker takes supervisor messages again |
| `FLEET_MAX_HOPS` | `6` | Reply-chain depth beyond which a message is not delivered |
| `FLEET_SEND_CAP` / `FLEET_SEND_WINDOW` | `20` / `600` | Messages one worker may send per window (seconds) |
| `FLEET_CODEX_MODE` / `FLEET_GROK_MODE` | (shared) | `private` forces the private-session fallback |
| `FLEET_BUS` | `~/.fleet/bus/<project-key>` | Message bus directory |

## Per-provider setup notes

- **Codex:** works out of the box once `codex login` is done. Resume supported.
- **Antigravity:** for **live workers** (`"live": true`, tested on `agy`
  1.5.32) see [Antigravity workers](#antigravity-workers). The one-shot path
  below needs `agy` **>= 1.1.1** (earlier versions hang on stdin in
  subprocesses, and 1.0.0 silently dropped stdout under a non-TTY — if a worker
  reports DONE with an empty FINAL_MESSAGE, check `agy --version` first), and
  **1.5.x** (tested on 1.5.32) whenever it passes an effort.
  One-shot headless prints **one plain-text response** at the end — fleet
  doesn't use `agy`'s `--output-format json|stream-json`, so there are no live
  progress events or token/usage reporting — and has **no resumable session**
  (`-p` runs never surface their conversation id; `-c` resumes the most recent
  conversation *globally*, unsafe with concurrent workers) — follow-ups are
  fresh briefs, so use a live worker when you want to steer or resume. It
  passes the effort as `--effort`, which needs `agy` 1.5.x (an older `agy`
  rejects the flag); a one-shot effort is not checked against the model's
  thought levels (a live worker's is). Runs unattended via
  `--dangerously-skip-permissions`; set `FLEET_ANTIGRAVITY_SANDBOX=1` to add
  `--sandbox`, but note its terminal restrictions can block the brief's
  acceptance commands. The free tier is ~20 requests/day and one agentic task
  can burn several — keep `max_workers` at 1 and expect daily-quota rate
  limits; paid plans have a quota per model group.
- **Gemini:** ⚠️ **retired 2026-06-18** for free-tier/AI Pro/Ultra accounts —
  Google stopped serving requests and replaced it with the [Antigravity
  CLI](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/).
  The adapter remains for **enterprise Gemini Code Assist licenses only**,
  which retain access: headless mode returns one JSON object at the end (no
  live progress events) and has no resumable session — follow-ups are fresh
  briefs. YOLO approval mode may enable Gemini's own sandbox by default,
  which wants Docker; if workers fail with sandbox errors, disable sandboxing
  in Gemini's settings.json or install Docker.
- **Claude (as worker):** headless `claude -p` with `--permission-mode
  bypassPermissions` (override via `FLEET_CLAUDE_PERMISSIONS`; optional caps
  `FLEET_CLAUDE_MAX_TURNS` / `FLEET_CLAUDE_MAX_BUDGET_USD`). Resume is
  directory-scoped, which the dispatcher satisfies. If the supervisor is
  Claude Code on the same account, this adapter buys parallelism, not savings.
- **OpenCode:** set each registry entry's `default_model` to an exact
  `provider/model` string (check `opencode models`). Unattended tool execution
  is governed by OpenCode's own permissions config — set edit/bash permissions
  to allow for the project or workers will stall waiting for approval that
  never comes. Local models: run LM Studio's server (or Ollama), configure it
  as an OpenAI-compatible provider in `opencode.json`, then reference it in
  the registry.
- **Grok Build:** auth is subscription-gated (`grok login`, needs SuperGrok
  or X Premium+; `--device-auth` for headless boxes). Early beta and the JSON
  output schema is unpublished — the parser uses tolerant key search; verify
  extraction on first run. Resume supported (`-r`); `--effort` maps through
  like codex. As of 2026-07 full Grok 4.5 access is confirmed only on
  SuperGrok Heavy; `-m grok-build-0.1` is the cheap mechanical-work model.
- **Cursor:** `cursor-agent login` (browser) or `CURSOR_API_KEY` for
  headless. Runs with `--force` — required or headless runs stall. Resume
  supported (`--resume`). Known headless quirk: it has been reported to
  fabricate "Questions skipped by the user" answers rather than failing when
  a brief is ambiguous — keep briefs fully self-contained.
- **Copilot:** auth via `copilot` login flow or `COPILOT_GITHUB_TOKEN` /
  `GH_TOKEN` / `GITHUB_TOKEN`. Plain-text output only (no usage reporting)
  and no scriptable resume — follow-ups are fresh briefs. Runs with
  `--allow-all-tools --no-ask-user`; GitHub recommends containers for that
  flag — the fleet's git-repo-only + diff-review discipline is the
  mitigation, same as every other adapter here. Model choice affects your
  plan's premium-request multipliers.
- **Qwen Code:** Gemini CLI fork with Claude-style stream-json output and
  session resume. The old OAuth free tier (~2000 req/day) was discontinued —
  use an API key or Qwen Coding Plan. Hard caps are available via
  `FLEET_QWEN_MAX_WALL_TIME` / `FLEET_QWEN_MAX_TURNS` (distinct exit codes:
  53 turn limit, 55 budget). No sandbox in yolo mode.
- **Droid (Factory):** `FACTORY_API_KEY`. The brief passes as a file via
  `droid exec -f`. Autonomy defaults to `--auto medium` (override with
  `FLEET_DROID_AUTO`); medium permits git commits, so the brief's
  do-not-commit instruction is the guard — never use `high` (deploy/push
  territory) for fleet work. Resume (`--session-id`) and reasoning effort
  (`-r`) supported. JSON output reports no token counts.
- **Amp:** `amp login` or `AMP_API_KEY`; usage-billed credits with no token
  reporting — watch the ampcode.com dashboard. Plain-text output, no
  scriptable resume, no model pinning (Amp routes models itself). Prefer
  Amp's settings.json command allowlist over `--dangerously-allow-all`
  (then set `FLEET_AMP_ALLOW_ALL=0`).

## Verify before trusting (first-run checklist)

The provider-agnostic core (registry resolution, routing inputs, dispatch,
background execution, per-provider cooldown isolation, status classification,
cascade signaling, ledger) is tested against stubs that mimic each CLI's
documented output — see `tests/` (run locally with `pytest tests/ && bash
tests/test_dispatch.sh`; CI runs both on Linux and Windows). What depends on
your installed CLI versions — verify once per provider on a throwaway repo:

> **Live-verified adapters (2026-07, Windows / Git Bash):** **codex**,
> **copilot**, **claude**, and **opencode** (LM Studio local model) have each
> passed a real end-to-end dispatch — background execution, status
> classification, output/session/usage parsing, verification-gated acceptance,
> and ledger recording — against the actual CLIs. Live testing also exercised
> the failure path: a real local-model failure (context overflow) cascaded
> correctly to the next provider, and exposed a status-classification bug
> fixed in **v0.6.2** — bare `401`/`429` in the adapter patterns could match
> incidental numerics like epoch-ms timestamps, reporting phantom
> AUTH_ERROR/RATE_LIMITED (upgrade if you're on v0.6.0/v0.6.1). The other
> seven adapters (antigravity, gemini, grok, cursor, qwen, droid, amp) are
> stub-tested against documented output shapes only, so the checklist below
> matters most for them.

1. **Codex** (carried from v1): stdin prompt via `codex exec ... -`; `resume`
   flag placement; JSONL field names; your plan's rate-limit message strings.
2. **Antigravity:** `agy --version` is >= 1.1.1 (1.5.x for `--effort` and live
   workers); that `agy -p` with stdout
   redirected to a file actually captures the response on your version (the
   1.0.0 non-TTY stdout drop); that `--dangerously-skip-permissions` runs
   unattended in your environment; daily-quota exhaustion message strings
   against `ADAPTER_RATE_PATTERNS` in `adapters/antigravity.sh`.
3. **Gemini (enterprise licenses only):** that `--output-format json` emits
   the `{response, stats}` object on your version (this shipped mid-2025;
   very old versions lack it); that `--approval-mode yolo` runs unattended in
   your environment (sandbox/Docker interaction); quota-exhaustion message
   strings against `ADAPTER_RATE_PATTERNS` in `adapters/gemini.sh`.
4. **OpenCode:** exact event shapes from `--format json` (the parser is
   tolerant, but confirm `final`/`usage` extraction on your version); that a
   session id is discoverable in the event stream for `--resume` (if not,
   `opencode session list` is the fallback — adjust `parse_events.py`);
   permissions config actually allows unattended edit/bash.
5. **Claude worker:** that `claude -p --output-format json` emits the result
   object with `session_id`/`total_cost_usd` on your version, and that
   `--permission-mode bypassPermissions` runs unattended in your environment.
6. **Grok Build:** the JSON output schema is unpublished — run
   `grok -p "Say ok" --output-format json` once and confirm the parser's
   `session`/`final`/`usage` extraction (generic key search in
   `parse_events.py`); rate-limit and auth message strings against the
   patterns in `adapters/grok.sh`; that `--always-approve` runs unattended.
7. **Cursor:** stream-json event shapes on your version (`session_id`
   discovery for `--resume`); that `--force` actually prevents approval
   stalls; the headless fabricated-answers quirk against a deliberately
   ambiguous test brief.
8. **Copilot:** that `-p` with `-s` emits the response on stdout on your
   version; that `--allow-all-tools --no-ask-user` runs unattended; premium
   request consumption for your chosen `--model`.
9. **Qwen Code:** stream-json event shapes and `--resume` session id
   discovery; that `--approval-mode yolo` runs unattended; your account's
   actual quota/pricing (the OAuth free tier was discontinued).
10. **Droid:** the result object's field names on your version; that your
    chosen `--auto` level covers the brief's needs without approval stalls;
    Factory billing for your plan.
11. **Amp:** that `amp -x` prints the final response to stdout when
    redirected to a file; whether a thread id is discoverable for follow-ups
    on your version (if so, consider wiring resume in `adapters/amp.sh`);
    credit consumption per task on the dashboard.
12. **Registry pricing:** the example file's per-token prices are placeholders —
    `/fleet-init` researches real ones; verify before enabling API providers.

## Layout

```
fleet/
├── .claude-plugin/{plugin.json, marketplace.json}
├── .github/workflows/ci.yml     shellcheck + pytest + dispatch integration tests
├── commands/{dispatch.md, fleet-status.md, fleet-init.md}
├── hooks/hooks.json             inbox push (PostToolUse, UserPromptSubmit) + fit-check reminder
├── tests/
│   ├── test_registry.py         resolution order, get/list/validate contract
│   ├── test_parse_events.py     every adapter output format vs documented shapes
│   ├── test_ledger.py           outcomes, pacing vs soft caps, true-cost math
│   ├── test_self_usage.py       transcript summing, pricing, snapshot/delta
│   ├── test_dispatch.sh         dispatch/status/cooldown/concurrency vs stub CLIs
│   └── stubs/{codex, copilot}   fake CLIs emitting documented output
└── skills/fleet-delegation/
    ├── SKILL.md                     rubric, routing, supervision, ledger protocol
    ├── references/{brief-template.md, providers-guide.md}
    ├── config/providers.example.json
    └── scripts/
        ├── fleet-dispatch.sh        provider-agnostic dispatcher
        ├── fleet-status.sh          provider-aware classification
        ├── fleet.py, fleet-run.cmd  live-fleet CLI (start, send, watch, inspect, ...) and its Python-finding launcher
        ├── fleetlib/                bus, pilots, Codex/Grok/Antigravity drivers, inspect, recommend, MCP server, hooks
        ├── launch/                  per-OS launcher for the plugin's MCP server
        ├── registry.py              providers.json reader
        ├── parse_events.py          per-CLI output parsing (JSONL, NDJSON, object, text)
        ├── ledger.py                outcome tracking + summaries
        ├── self_usage.py            supervisor's own measured session usage
        └── adapters/{codex, antigravity, gemini, opencode, claude,
                      grok, cursor, copilot, qwen, droid, amp}.sh
```

Plus `install.sh` / `install.ps1` at the repo root — self-bootstrapping
installers (they fetch the repo when piped from the web) with agent
auto-detection. The
`.claude-plugin/`, `commands/` and `hooks/` directories are the Claude Code wrapper;
everything under `skills/` is the portable core.

Extending to a new provider CLI = one adapter file + registry entry (contract
in `references/providers-guide.md`).
