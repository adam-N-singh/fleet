# Live Fleet Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn fleet's Codex and Grok Build workers into live, visible, steerable sessions with push messaging, per-harness introspection, validated model/effort selection and a fit-check recommender — shipped inside the existing fleet plugin as v0.8.0.

**Architecture:** One detached Python *pilot* per live worker owns that worker's protocol connection (Codex app-server JSON-RPC via the shared daemon; Grok ACP via `grok agent stdio` on the shared leader), mirrors events to disk, and delivers messages from a file-per-message bus at `~/.fleet/bus/<project-key>/`. A stdlib MCP server, Claude Code hooks and a `fleet.py` CLI all call the same `fleetlib` functions. One-shot dispatch for the other adapters is untouched.

**Tech Stack:** Python ≥3.10 stdlib only; bash (Git Bash on Windows); line-delimited JSON-RPC 2.0 (Codex app-server, ACP v1, MCP stdio); pytest; GitHub Actions (ubuntu + windows).

**Spec:** `docs/superpowers/specs/2026-12-09-live-fleet-design.md` (approved 2026-12-09). Read it before any task; this plan argues from it.

## Global Constraints

- Python **stdlib only**, minimum 3.10; CI runs 3.12 on Linux and Windows.
- Windows is first-class: shell scripts run under Git Bash; real Python may only be reachable as `py` (`python3`/`python` can be Microsoft Store stubs that print an error and exit non-zero; `bash` on Windows PATH can be WSL's).
- Workers only in git repos; workers never commit; supervisor verifies before accepting — unchanged.
- The existing one-shot path, its tests (`tests/test_dispatch.sh`, `tests/test_*.py`) and its output contract (`DISPATCHED` / `TASK_ID` / `STATUS …` lines the skill parses) must not change.
- No always-on fleet service. Pilots are per worker and exit on their own.
- Never escalate permissions: Codex sandbox `workspace-write` (or `FLEET_CODEX_SANDBOX`) with approval policy never; Grok permission requests auto-allowed exactly as `--always-approve` does, nothing broader.
- Bus root: `~/.fleet/bus/<project-key>/`; inspect cache: `~/.fleet/harnesses/<harness>.json`, TTL 24 h.
- Defaults (env-overridable): `FLEET_MAX_HOPS=6`; worker send cap 20 per 600 s; `FLEET_IDLE_TIMEOUT=7200`; `FLEET_USER_QUIET=300`; `fleet_ask` wait ≤ 50 s.
- Names: workers `<provider>-<n>` (never reused per project); supervisors `claude-<first 4 chars of CLAUDE_CODE_SESSION_ID>`.
- Every fleet-launched worker process (live and one-shot) gets `FLEET_ROLE=worker`, `FLEET_AGENT=<name>`, `FLEET_SUPERVISOR=<supervisor name>`, `FLEET_BUS=<bus root>`. `FLEET_ROLE` is checked before any other identity signal.
- Workers can message but never start, stop or steer workers.
- No secrets in briefs, messages or committed fixtures (scrub emails, tokens, account ids, home paths → `<HOME>`).
- Release version 0.8.0.

## Review Focus

1. **Worker CLI dies or is killed from the vendor app mid-turn** → within one pilot tick the worker is INCOMPLETE (or FAILED with the classified error), the supervisor gets a `system` message, and the pilot exits — never RUNNING forever. *(Test in Task 11.)*
2. **A message arrives just as a turn ends** (`turn/steer` rejected for a stale `expectedTurnId`, or Grok refuses a mid-turn prompt) → delivered exactly once, on the next turn if the sender may wake the worker, otherwise held — never lost, never doubled. *(Tests in Tasks 9 and 11.)*
3. **Non-ASCII, multi-line, very large message bodies** → round-trip byte-exact through the bus on Windows; hook injection truncates per message and says where the full text is. *(Tests in Tasks 5 and 15.)*
4. **Supervisor session closes while workers run** → messages to it accumulate unread; a new session sees the orphans in `who`, adopts one, and receives every queued message. *(Test in Task 12.)*
5. **Repo path with spaces, or a worker in a git worktree** → supervisor (main checkout) and worker (worktree) compute the same project key and share one bus. *(Test in Task 2.)*

---

## File map

```
skills/fleet-delegation/scripts/
  lib/python.sh            NEW  fleet_resolve_python (bash)
  fleet-run.cmd            NEW  polyglot launcher (Windows cmd + POSIX sh) → fleet.py
  fleet.py                 NEW  CLI entry (argparse) → fleetlib.commands
  fleetlib/__init__.py     NEW
  fleetlib/paths.py        NEW  project key, fleet home, bus/runs/cache dirs
  fleetlib/identity.py     NEW  Identity, current_identity()
  fleetlib/jsonrpc.py      NEW  line-delimited JSON-RPC peer over subprocess stdio
  fleetlib/bus.py          NEW  Message, Bus (file-per-message), guards
  fleetlib/state.py        NEW  WorkerState, liveness, names, counts
  fleetlib/events.py       NEW  normalized event writer
  fleetlib/inspectors.py   NEW  per-harness snapshots + cache
  fleetlib/selection.py    NEW  model/effort precedence + validation
  fleetlib/drivers/base.py NEW  WorkerSpec, OpenResult, Driver protocol
  fleetlib/drivers/codex.py NEW CodexDriver (app-server)
  fleetlib/drivers/grok.py NEW  GrokDriver (ACP)
  fleetlib/pilot.py        NEW  decide_delivery(), run_pilot(), launch_detached()
  fleetlib/commands.py     NEW  every user/MCP-facing operation
  fleetlib/recommend.py    NEW  fit-check evidence
  fleetlib/mcp_server.py   NEW  MCP stdio server, role-gated tools
  fleetlib/hooks.py        NEW  PostToolUse / UserPromptSubmit / PreToolUse(Agent)
  fleet-dispatch.sh        MOD  python resolution; live branch; worker env tags
  fleet-status.sh          MOD  python resolution; live tasks via fleet.py
  parse_events.py          MOD  `fleet` event format
  registry.py              MOD  new fields + validation + list output
  ledger.py                MOD  --effort, --harness, outcome handed-off
  adapters/cursor.sh       MOD  deprecation note
.mcp.json                  NEW  plugin MCP server
hooks/hooks.json           NEW  plugin hooks
commands/{dispatch,fleet-init,fleet-status}.md MOD; commands/fleet-inspect.md NEW
install.sh, install.ps1    MOD  --codex-mcp opt-in
SKILL.md, references/providers-guide.md, config/providers.example.json, README.md,
CHANGELOG.md, .claude-plugin/plugin.json  MOD
tests/stubs/fake_codex_app.py, tests/stubs/fake_acp_agent.py NEW; tests/stubs/codex MOD; tests/stubs/grok NEW
tests/tools/probe_codex_app.py, tests/tools/probe_grok_acp.py, tests/tools/echo_mcp.py NEW
tests/fixtures/codex_app/*.json, tests/fixtures/grok/* NEW (recorded, scrubbed)
tests/test_*.py NEW per task; tests/test_launcher.sh NEW
docs/superpowers/specs/2026-12-09-live-fleet-spike-findings.md NEW
```

Python tests import `fleetlib` by adding `SCRIPTS` (already defined in `tests/conftest.py`) to `sys.path` in a new `conftest.py` fixture-free line: `sys.path.insert(0, str(SCRIPTS))`. Every test that touches `~/.fleet` uses the existing `isolated_env` fixture plus `monkeypatch.setenv` for `HOME`/`USERPROFILE`.

---

### Task 1: Python resolution and the polyglot launcher

**Files:**
- Create: `skills/fleet-delegation/scripts/lib/python.sh`, `skills/fleet-delegation/scripts/fleet-run.cmd`, `skills/fleet-delegation/scripts/fleet.py` (stub: `version` subcommand only), `tests/test_launcher.sh`
- Modify: `skills/fleet-delegation/scripts/fleet-dispatch.sh:27-31`, `skills/fleet-delegation/scripts/fleet-status.sh:25-29`, `.github/workflows/ci.yml` (run `tests/test_launcher.sh` on both OSes; shellcheck `lib/python.sh`)

**Interfaces:**
- Produces: bash `fleet_resolve_python` → sets `PY` (may be two words, e.g. `py -3`; always used unquoted as `${PY}`); `fleet-run.cmd <args>` runs `fleet.py <args>` with a working Python ≥3.10 and passes through stdin/stdout/exit code; `fleet.py version` prints `fleet 0.8.0-dev`.

- [ ] **Step 1: Write the failing test** `tests/test_launcher.sh` (same tiny harness style as `tests/test_dispatch.sh`). Make a temp `badbin/` holding executable `python3` and `python` stubs that print `Python was not found` to stderr and `exit 9009`; prepend it to `PATH`, unset `FLEET_PYTHON`. Assert:
  - `source lib/python.sh; fleet_resolve_python; ${PY} -c "import sys; print(sys.version_info >= (3,10))"` prints `True`
  - `FLEET_PYTHON=/nonexistent` → `fleet_resolve_python` ignores it and still resolves (and prints a one-line warning to stderr)
  - `bash fleet-run.cmd version` prints `fleet 0.8.0-dev`, exit 0
  - on Windows only (`$OS == Windows_NT`): `cmd //c "$(cygpath -w fleet-run.cmd) version"` prints `fleet 0.8.0-dev`
  - `bash fleet-dispatch.sh --help` and `bash fleet-status.sh --help` still exit 0 with the badbin first in `PATH`
- [ ] **Step 2: Run** `bash tests/test_launcher.sh` → FAIL (files missing).
- [ ] **Step 3: Implement.**
  - `lib/python.sh`: try `$FLEET_PYTHON`, `python3`, `python`, `py -3` in order. Accept the first that *executes* `-c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"`.
  - `fleet-run.cmd`: polyglot.
    - First line is `#!/bin/sh`. cmd prints one harmless "not recognized" line to stderr and continues.
    - Next comes `: << 'CMDBLOCK'`, then the batch part, `CMDBLOCK`, then the sh part.
    - Batch part: try `%FLEET_PYTHON%`, `py -3`, `%LOCALAPPDATA%\Python\bin\python3.exe`, then `python3`/`python` found via `"%SystemRoot%\System32\where.exe" $PATH:`. Skip any match under `%LOCALAPPDATA%\Microsoft\WindowsApps\`. Probe each by running it, then `"<py>" "%~dp0fleet.py" %*` and `exit /b %ERRORLEVEL%`.
    - sh part: the same probe as `lib/python.sh`, then `exec`.
    - Mark it executable in git: `git update-index --chmod=+x`.
  - Replace the inline resolution in both bash scripts with `source "$SCRIPT_DIR/lib/python.sh"; fleet_resolve_python`.
- [ ] **Step 4: Run** `bash tests/test_launcher.sh && bash tests/test_dispatch.sh && pytest tests -q` → all pass.
- [ ] **Step 5: Commit** `fix: resolve a working Python on Windows (py launcher, skip Store stubs); add fleet-run.cmd launcher`

### Task 2: Paths, identity and the JSON-RPC peer

**Files:**
- Create: `scripts/fleetlib/{__init__,paths,identity,jsonrpc}.py`, `tests/test_paths_identity.py`, `tests/test_jsonrpc.py`, `tests/stubs/echo_rpc.py` (reads lines, answers `{"method":"echo"}` with its params, emits a `tick` notification before each answer, answers `{"method":"fail"}` with error `-32000`, and on `{"method":"ask"}` sends a server→client request `confirm` and returns the client's answer)
- Modify: `tests/conftest.py` (add `sys.path.insert(0, str(SCRIPTS))`)

**Interfaces:**
- Produces (`paths.py`):
  - `class NotInRepo(Exception)`
  - `git_common_dir(cwd: str | Path) -> Path` — absolute, from `git rev-parse --path-format=absolute --git-common-dir`
  - `project_key(cwd) -> str` = `f"{name}-{h}"`. `name` is the folder name of the main checkout (the parent of the common `.git`) with spaces replaced by `-`. `h` is the first 8 hex chars of sha1 of `str(git_common_dir).casefold()` on Windows, or as-is elsewhere.
  - `fleet_home() -> Path` (`Path.home() / ".fleet"`)
  - `bus_root(cwd) -> Path` — honors `FLEET_BUS` when set
  - `harness_cache_dir() -> Path`
  - `runs_dir(cwd) -> Path` — `FLEET_RUNS_DIR` or `.fleet-runs`, resolved against `cwd`
  - `find_bash() -> str | None` — `FLEET_BASH`, then Git for Windows' standard locations (`%ProgramFiles%\Git\bin\bash.exe`, `%LOCALAPPDATA%\Programs\Git\bin\bash.exe`), then `shutil.which("bash")`. On Windows it skips anything under `%SystemRoot%\System32` or `%LOCALAPPDATA%\Microsoft\WindowsApps` (the WSL launchers). On POSIX it is just `which`.
- Produces (`identity.py`):
  - `@dataclass(frozen=True) class Identity: name: str; role: Literal["supervisor","worker"]; supervisor: str | None`
  - `class IdentityError(Exception)`
  - `current_identity(env: Mapping[str,str] = os.environ, session_id: str | None = None) -> Identity`. Rules, in order:
    1. `FLEET_ROLE == "worker"` → a worker named by `FLEET_AGENT` (missing → `IdentityError`), with supervisor `FLEET_SUPERVISOR`.
    2. `FLEET_AGENT` set → a supervisor with that name.
    3. `session_id` or `CLAUDE_CODE_SESSION_ID` → `claude-xxxx`.
    4. Otherwise → `supervisor`.
- Produces (`jsonrpc.py`):
  - `class RpcError(Exception): code: int; message: str; data: Any`
  - `class JsonRpcPeer(reader, writer, on_notification: Callable[[str, dict], None], on_request: Callable[[str, dict], Any] | None = None)`
    - methods: `start()`, `request(method, params=None, timeout=60.0) -> Any`, `notify(method, params=None)`, `close()`
    - property `closed: bool`
    - `on_request` return values become results; exceptions become error `-32603`
    - non-JSON lines go to `log` (a `list[str]`, capped at 200)
    - on EOF every pending request fails with `RpcError(-32099, "peer closed")`
  - `spawn_peer(argv, *, cwd=None, env=None, stderr_path: Path, on_notification, on_request=None) -> tuple[subprocess.Popen, JsonRpcPeer]` — UTF-8 text mode, `bufsize=1`, newline `"\n"`.

- [ ] **Step 1: Write failing tests.** `test_paths_identity.py`:
  - `test_project_key_same_for_worktree` (git init in a dir named `my repo`, `git worktree add ../wt`; `project_key` equal from both; key starts with `my-repo-`)
  - `test_bus_root_honors_env`
  - `test_find_bash_skips_wsl_launchers` (Windows only: with PATH = `System32` + a temp dir holding `bash.exe`, and `FLEET_BASH` unset and no Git install visible via monkeypatched env, it returns the temp one, never System32)
  - `test_identity_worker_wins_over_claude_session` (`FLEET_ROLE=worker, FLEET_AGENT=codex-1, CLAUDE_CODE_SESSION_ID=707ad462…` → `Identity("codex-1","worker",…)`)
  - `test_identity_worker_without_agent_raises`
  - `test_identity_claude_session` → name `claude-707a`
  - `test_identity_default_supervisor`

  `test_jsonrpc.py`:
  - `test_request_roundtrip_and_notifications_in_order` (tick notification seen before the result returns)
  - `test_error_raises_rpcerror` (code -32000)
  - `test_server_to_client_request` (on_request answers `confirm` → `ask` returns it)
  - `test_peer_exit_fails_pending` (kill the stub mid-request → RpcError -32099 within 2 s)
  - `test_utf8_and_newlines_in_strings` (`"ünïcødé\nline2 ✓"` echoes exactly)
- [ ] **Step 2: Run** `pytest tests/test_paths_identity.py tests/test_jsonrpc.py -q` → FAIL (import errors).
- [ ] **Step 3: Implement** the three modules per Interfaces. The peer uses one daemon reader thread, a `threading.Lock` around writes, and `dict[int, Future-like]` for pending requests.
- [ ] **Step 4: Run** the same command → PASS; then `pytest tests -q`.
- [ ] **Step 5: Commit** `feat(fleetlib): project paths, identity rules, line-delimited JSON-RPC peer`

### Task 3: Spike — Codex app-server on this machine

Investigation task: it produces fixtures and answers, not product code. It uses the user's Codex quota (a few tiny prompts).

**Files:**
- Create: `tests/tools/probe_codex_app.py`, `tests/tools/echo_mcp.py` (minimal MCP stdio server exposing tool `echo_env` that returns `FLEET_AGENT`, `FLEET_ROLE`), `tests/fixtures/codex_app/*.json`, `docs/superpowers/specs/2026-12-09-live-fleet-spike-findings.md`

**Interfaces:**
- Consumes: `fleetlib.jsonrpc.spawn_peer`.
- Produces: fixtures named `initialize.json, model_list.json, skills_list.json, mcp_status.json, plugin_list.json, hooks_list.json, config_read.json, account_read.json, rate_limits.json, thread_start.json, turn_simple.jsonl, turn_steer.jsonl, turn_interrupt.jsonl, other_client_turn.jsonl`. Each holds the exact request params and the scrubbed response, or, for `.jsonl`, every message in order with a `dir` field. Findings for spec unknowns **#1, #5, #7**, plus the exact handshake, `thread/start` param shapes (sandbox, approvalPolicy, config), the `model/list` shape including per-model reasoning efforts, `turn/steer` behavior with a stale `expectedTurnId`, error shapes for rate/auth, and how usage arrives.

- [ ] **Step 1:** `codex app-server daemon start`; `codex app-server daemon version`. Record whether it works on Windows (unknown #1).
- [ ] **Step 2:** Write `probe_codex_app.py --mode shared|private --out tests/fixtures/codex_app`.
  - Shared mode spawns `codex app-server proxy`; private mode spawns `codex app-server`.
  - It sends `initialize` (`clientInfo: {name: "fleet-probe", version: "0"}`) then the `initialized` notification, then each read-only method.
  - It runs `thread/start` with `cwd` = a temp git repo, `sandbox: "workspace-write"`, `approvalPolicy: "never"`, and `config` injecting `mcp_servers.fleet_probe` → `echo_mcp.py` with env `FLEET_AGENT=probe-1`.
  - Turn 1: "Call the echo_env tool and reply with its output only." Turn 2: "Run a shell loop that prints a number every 2 seconds up to 20, then reply DONE"; `turn/steer` "Stop now and reply STEERED" after the first output delta; a second steer with the old `expectedTurnId` once the turn completes.
  - Turn 3: started, then `turn/interrupt`.
  - It scrubs emails, tokens and UUID-like account ids, replaces the home path with `<HOME>`, and writes the fixtures.
- [ ] **Step 3:** Run it in shared mode (fall back to private if Step 1 failed). While it holds turn 3's thread open, run `codex queue --thread <id> --message "hello from another client"` and record whether our client gets notifications (unknown #7). Check `codex agents` lists the thread (visibility).
- [ ] **Step 4:** Write the Codex section of the findings doc: a table of unknowns #1/#5/#7 with *answer, evidence (fixture name), consequence for Tasks 9/11/14*. If any answer contradicts this plan, edit the affected task in this plan file now.
- [ ] **Step 5: Commit** `test: record Codex app-server fixtures and spike findings`

### Task 4: Spike — Grok ACP on this machine (needs `grok login`)

**Files:**
- Create: `tests/tools/probe_grok_acp.py`, `tests/fixtures/grok/{initialize.json, session_new.json, set_model.json, prompt_simple.jsonl, prompt_midturn.jsonl, prompt_cancel.jsonl, env_probe.jsonl, hook_env.json, mcp_env_names.jsonl, resume.jsonl, inspect.txt, models.txt, whoami.txt, usage.txt, initialize_leader.json, session_new_leader.json, other_client_own.jsonl, env_probe_preleader.jsonl, hook_env_preleader.json}` (as recorded; `other_client.jsonl`, the user typing in `grok dashboard`, moves to Task 18 — ruling R20)
- Modify: findings doc (Grok section)

**Interfaces:**
- Consumes: `spawn_peer`; `tests/tools/echo_mcp.py`.
- Produces: answers for unknowns **#2, #3, #4, #6, #7**. It also records the exact `session/new` mcpServers shape, how models and efforts appear (modelState / config options / model-id variants), how `session/request_permission` options look, the `stopReason` values, how usage arrives, and the error text for rate, auth and subscription failures.

- [ ] **Step 1:** Ask the user to run `grok login` if `grok whoami` fails; stop the task until it succeeds. Save `grok inspect` (run in a temp git repo), `grok models`, `grok whoami` and `grok usage` text, scrubbed.
- [ ] **Step 2:** Write `probe_grok_acp.py --leader/--no-leader --out tests/fixtures/grok`. It spawns `grok agent [--leader] stdio` with env `FLEET_ROLE=worker FLEET_AGENT=probe-1` and sends `initialize`.
  - It runs `session/new` with cwd = a temp git repo and mcpServers = `echo_mcp.py` (stdio, env `FLEET_AGENT=probe-1`).
  - If models are listed, it tries setting a non-default model and an effort by every mechanism the protocol advertises.
  - Prompt 1: "Call echo_env and reply with its output only." Auto-allow permission requests.
  - Prompt 2 is the slow loop prompt. A second `session/prompt` is sent 4 s in; record whether it errors, queues or merges (#3).
  - Prompt 3: "Run a shell command that prints the FLEET_AGENT environment variable and reply with it" → env inheritance into tools (#6, part 1).
- [ ] **Step 3:**
  - Leader mode: while the session is open, ask the user to open `grok dashboard` and confirm the session is listed (#2), and to type a short message into it. Record whether our client receives updates for that turn (#7).
  - Also check whether the Claude-plugin-loaded MCP servers show up inside the worker session with `FLEET_AGENT` inherited (#6, part 2): list the session's available MCP tools from the `session/new` response or `session/update`.
- [ ] **Step 4:** Write the Grok findings (same table format). Decide and record the identity-isolation mechanism for #6, picking the strictest that works:
  1. Env inheritance makes plugin-loaded children workers.
  2. Otherwise, the plugin-level server refuses supervisor tools when `FLEET_BUS` is set without a Claude session.
  3. Otherwise, the pilot passes a Grok option that disables plugin MCP for the session.

  Edit Tasks 10/14/15 in this plan if needed.
- [ ] **Step 5: Commit** `test: record Grok ACP fixtures and spike findings`

### Task 5: Message bus and guards

**Files:**
- Create: `scripts/fleetlib/bus.py`, `tests/test_bus.py`

**Interfaces:**
- Consumes: `paths.bus_root`, `identity.Identity`.
- Produces:
  - `KINDS = {"message","question","answer","status","user","system"}`
  - `@dataclass class Message: id: str; ts: float; sender: str; to: str; kind: str; body: str; task: str | None = None; in_reply_to: str | None = None; hops: int = 0; for_user: bool = False` — serialized as JSON with key `"from"` for `sender`; `to_json() -> str`; `from_json(s) -> Message`
  - `class SendRefused(Exception): reason: str`
  - `class Bus(root: Path)` with:
    - `register(name: str, info: dict) -> None` (`agents/<name>.json`)
    - `agents() -> dict[str, dict]`
    - `post(sender: Identity, to: str, body: str, kind="message", *, task=None, in_reply_to=None, for_user=False) -> list[Message]` — one per recipient. `to="all"` fans out to every registered agent except the sender; `to="supervisor"` resolves to `sender.supervisor`. It writes `inbox/<to>/from-<sender>/<id>.json` atomically (tmp + `os.replace`) and appends to `log.jsonl` under an exclusive lock (`msvcrt.locking` / `fcntl.flock` on `log.lock`).
    - `fetch(name, *, include_read=False) -> list[Message]` — sorted by id. Rejects (moves to `inbox/<name>/rejected/`) any file whose `"from"` ≠ its `from-<x>` folder, and posts a `system` message to the supervisor about it.
    - `ack(name, ids) -> None` → `read/`
    - `hold(name, ids)` → `held/`
    - `held(name) -> list[Message]`
    - `release(name) -> int`
    - `watch(name, *, poll=0.5, ack=True, stop: threading.Event | None = None) -> Iterator[Message]`
  - Message ids: `f"{time.time_ns():020d}-{secrets.token_hex(2)}"`.
  - Guards inside `post`:
    - hops = parent.hops + 1 when `in_reply_to` resolves (search `log.jsonl`), else 0; the sender being a supervisor or `you` forces 0
    - `hops > FLEET_MAX_HOPS` → `SendRefused("hop limit 6 reached")`
    - a worker with ≥20 posts in the last 600 s → `SendRefused("send cap 20 per 10 min reached")`
    - every refusal also posts a `system` message to the sender's supervisor

- [ ] **Step 1: Write failing tests** (`tmp_path` as root):
  - `test_post_fetch_ack_roundtrip`
  - `test_body_unicode_multiline_large_exact` (300 KB body with `ü✓\r\n\n`, byte-exact after fetch)
  - `test_broadcast_excludes_sender`
  - `test_supervisor_alias_resolves`
  - `test_forged_from_rejected_and_reported` (hand-write a file under `from-codex-1/` claiming `"from": "claude-707a"` → not returned; supervisor inbox has a `system` message)
  - `test_hops_increment_and_reset_for_supervisor`
  - `test_hop_limit_refuses_seventh_hop`
  - `test_send_cap_refuses_21st_in_window`
  - `test_concurrent_posts_from_8_processes_no_loss` (multiprocessing, 8×50 posts → 400 unique ids in inbox and 400 lines in log, every line valid JSON)
  - `test_hold_release`
  - `test_watch_yields_new_and_acks`
- [ ] **Step 2: Run** `pytest tests/test_bus.py -q` → FAIL.
- [ ] **Step 3: Implement** `bus.py` per Interfaces.
- [ ] **Step 4: Run** → PASS (CI runs it on Windows too).
- [ ] **Step 5: Commit** `feat(fleetlib): file-per-message bus with sender checks, hop limit and send cap`

### Task 6: Worker state and normalized events

**Files:**
- Create: `scripts/fleetlib/{state,events}.py`, `tests/test_state_events.py`
- Modify: `scripts/parse_events.py` (add format `fleet`), `tests/test_parse_events.py`

**Interfaces:**
- Produces (`state.py`):
  - `STATUSES = ("STARTING","RUNNING","IDLE","DONE","HANDED_OFF","FAILED","RATE_LIMITED","AUTH_ERROR","INCOMPLETE")`
  - `@dataclass class WorkerState` with these fields:
    - who and what: `name, task_id, provider, adapter, model, effort, model_source, effort_source, supervisor`
    - status: `status="STARTING"`, `session_id=None`, `turn_id=None`
    - visibility: `mode="private"`, `watch=""`
    - process: `pilot_pid=None`
    - user activity and holds: `user_active_until=0.0`, `paused=False`, `held_count=0`, `wake_queued=False`
    - usage and quota: `usage: dict = {"input_tokens":0,"output_tokens":0}`, `quota: dict = {}` (as last read from the harness; empty when it exposes none)
    - timing and outcome: `started=0.0`, `updated=0.0`, `last_activity=0.0`, `error=None`, `pilot_exit_reason=None`
  - `read_state(task_dir) -> WorkerState`
  - `write_state(task_dir, st) -> None` (atomic)
  - `pid_alive(pid: int | None) -> bool` (POSIX `os.kill(pid, 0)`; Windows `OpenProcess` + `GetExitCodeProcess` via ctypes)
  - `effective_status(st) -> str` — RUNNING/IDLE/STARTING with a dead pilot and `pilot_exit_reason is None` → `INCOMPLETE`; IDLE with `pilot_exit_reason == "idle_timeout"` stays IDLE
  - `find_task(runs: Path, name: str) -> Path | None`
  - `next_name(bus: Bus, provider: str) -> str` (max existing n + 1 across `agents/`)
  - `running_counts(runs: Path) -> tuple[int, dict[str, int]]` — live tasks count only when effective status is RUNNING; one-shot tasks keep today's rule (pid alive, no exit-code)
- Produces (`events.py`):
  - `class EventLog(path)` with `emit(type: str, text: str = "", **data) -> dict` — appends `{"ts","type","text","data"}` lines; types: `session, turn_started, turn_completed, agent_message, tool, usage, error, user_turn, delivered, held, system`.
- `parse_events.py --format fleet` implements the six fields:
  - `session` = last `session` event `data.session_id`
  - `final` = text of last `turn_completed`
  - `usage` = `in=<n> out=<n>` from the last `usage`
  - `last_event` = `type: text[:120]`
  - `errors` = the text of all `error` events
  - `completed` = `yes` if any `turn_completed`

- [ ] **Step 1: Write failing tests:**
  - `test_state_roundtrip_atomic`
  - `test_effective_status_dead_pilot_is_incomplete`
  - `test_idle_timeout_stays_idle`
  - `test_next_name_never_reuses` (register codex-1, codex-3 → codex-4)
  - `test_running_counts_ignores_idle_live_tasks`
  - `test_pid_alive_self_and_dead`
  - in `test_parse_events.py`: `test_fleet_format_all_six_fields`
- [ ] **Step 2: Run** `pytest tests/test_state_events.py tests/test_parse_events.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(fleetlib): live worker state, liveness, names, normalized event log`

### Task 7: Inspect (all harnesses) and `fleet.py inspect`

**Files:**
- Create: `scripts/fleetlib/inspectors.py`, `tests/test_inspectors.py`, `commands/fleet-inspect.md`
- Modify: `scripts/fleet.py` (subcommand), `tests/stubs/codex` (route `app-server*` to `fake_codex_app.py`, created minimal here: replies to the read-only methods from Task 3 fixtures), `tests/stubs/grok` (new: `inspect|models|whoami|usage` print fixtures; `agent … stdio` → `fake_acp_agent.py`, minimal here: `initialize` + `session/new` from Task 4 fixtures)

**Interfaces:**
- Consumes: Task 3/4 fixtures and findings; `jsonrpc.spawn_peer`; `paths.harness_cache_dir`.
- Produces:
  - `SNAPSHOT_KEYS = ("harness","version","checked_at","auth","quota","default_model","default_effort","models","tools","skills","mcp_servers","plugins","hooks","agents","sources","errors")`; each model = `{"id","name","family","efforts","default_effort","context_window","notes"}`
  - `normalize_codex(responses: dict[str, Any], version: str) -> dict` (keys of `responses` = fixture names without extension)
  - `parse_grok_inspect(text: str) -> dict` (sections → skills/agents/plugins/mcp_servers/hooks lists)
  - `normalize_grok(init: dict, session_new: dict | None, inspect_text, models_text, whoami_text, usage_text, version) -> dict`
  - `inspect_claude(home: Path, mcp_list_text: str, registry: dict | None) -> dict` (models from `supervisor.model` + `supervisor.subagent_models`)
  - `shallow(provider: str, entry: dict, version_text: str) -> dict`
  - `inspect(harness: str, *, refresh=False, registry: dict | None = None) -> dict` — cache read/write with 24 h TTL; on failure returns a snapshot with `errors` filled, never raises
  - CLI: `fleet.py inspect <harness>|--all [--refresh] [--json]`. Human output is one block per harness with models and their efforts, then counts and names for tools/skills/MCP/plugins/hooks, login, quota.
- Rule: a field whose source failed is empty and its error is listed. Values are never guessed.

- [ ] **Step 1: Write failing tests:**
  - `test_normalize_codex_from_fixtures` (models non-empty, each with an `efforts` list matching `model_list.json`; `mcp_servers` names match `mcp_status.json`; `quota` populated from `rate_limits.json`; no email-like string anywhere in the output)
  - `test_parse_grok_inspect_counts` (`inspect.txt` → counts equal the numbers in its section headers)
  - `test_normalize_grok_models` (from fixtures: every `availableModels` id present)
  - `test_inspect_cache_ttl` (fresh cache is returned without running anything; 25-h-old cache triggers a refresh)
  - `test_inspect_failure_reports_error_not_raise` (PATH without codex → `errors` non-empty)
  - `test_cli_inspect_all_json` (stub CLIs on PATH → JSON list with codex, grok, claude)
- [ ] **Step 2: Run** `pytest tests/test_inspectors.py -q` → FAIL.
- [ ] **Step 3: Implement** inspectors and the CLI. Live Codex calls (spike findings §Codex): `plugin/list` with `{cwds: [cwd], marketplaceKinds: ["local"]}` (the default pulls ~20k remote plugins); `mcpServerStatus/list` with `{detail: "toolsAndAuthOnly"}`, following `nextCursor`; `model/list` excluding `hidden` models; the model flagged `isDefault` is `default_model` only when `config/read` names no model. Fixture lists may be cut to a few entries plus `<key>_total`; prefer `<key>_total` for counts when present. Grok (spike findings §Grok, finding #4): models come from `session/new` `models.availableModels`; each model's `efforts` are `_meta.reasoningEfforts[].value` (empty when `_meta.supportsReasoningEffort` is false) and its `default_effort` is the entry with `default: true`; `context_window` is `_meta.totalContextTokens`. The ACP `initialize`/`session/new` calls for inspect use a throwaway private session that is closed with `session/close` right after. `commands/fleet-inspect.md`: "Run `fleet-run.cmd inspect --all` (or one harness) and summarize for the user; `--refresh` when they changed logins/plugins".
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: per-harness inspect (models+efforts, tools, skills, MCP, plugins, hooks, quota) with cache`

### Task 8: Model/effort selection and registry fields

**Files:**
- Create: `scripts/fleetlib/selection.py`, `tests/test_selection.py`
- Modify: `scripts/registry.py` (validate + list), `tests/test_registry.py`, `config/providers.example.json` (codex/grok gain `"live": true`, `"default_effort": ""`; add `effort_by_task_type`, `benchmarks` examples on codex; `supervisor.subagent_models: []`)

**Interfaces:**
- Consumes: `inspectors.inspect`.
- Produces:
  - `@dataclass class Choice: model: str; effort: str; model_source: str; effort_source: str; warnings: list[str]`
  - `resolve(entry: dict, *, task_type: str | None, model: str | None, effort: str | None) -> Choice`. Sources: `"user"`, `"registry:effort_by_task_type"`, `"registry:default_effort"`, `"registry:default_model"`, `"cli default"`. An empty string means unset.
  - `validate(choice: Choice, snapshot: dict | None, *, harness: str) -> list[str]` (errors). Rules:
    - unknown model → `"model '<m>' is not offered by <harness>. Valid: <ids>"`. For `grok` this is a warning instead: `"model '<m>' is not in grok's list; grok accepts unlisted ids, so a typo only fails at session start"`.
    - effort not in that model's non-empty `efforts` → `"effort '<e>' is not supported by <m>. Supported: <efforts>"`
    - missing snapshot → warning `"no inspect data for <harness>; model/effort not validated"`
- `registry.py validate` adds checks:
  - `live` must be a bool
  - `default_effort` must be a string
  - `effort_by_task_type` must map string → string
  - `benchmarks` must be a list of objects with string `model,note,source,date`, where `date` is ISO
  - `supervisor.subagent_models` must be a list of strings
- `list` prints `live=` and `effort=` on the provider line.

- [ ] **Step 1: Write failing tests:**
  - `test_precedence_user_over_task_type_over_default`
  - `test_cli_default_when_nothing_set`
  - `test_validate_unknown_model_lists_valid`
  - `test_validate_grok_unknown_model_is_warning`
  - `test_validate_bad_effort_lists_supported`
  - `test_validate_without_snapshot_warns`
  - registry: `test_validate_new_fields_types` (one bad value per field → one PROBLEM line each)
  - `test_list_shows_live_and_effort`
- [ ] **Step 2: Run** `pytest tests/test_selection.py tests/test_registry.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: model/effort precedence and validation; registry live/default_effort/effort_by_task_type/benchmarks`

### Task 9: Codex driver

**Files:**
- Create: `scripts/fleetlib/drivers/{__init__,base,codex}.py`, `tests/test_driver_codex.py`
- Modify: `tests/stubs/fake_codex_app.py` (full: scriptable turns via env `FAKE_CODEX_SCRIPT=<json file>`; supports `thread/start`, `thread/resume`, `turn/start`, `turn/steer` (rejects a stale `expectedTurnId` with the error shape recorded in Task 3), `turn/interrupt`, notifications as in `turn_*.jsonl`, an injected `other_client_turn`, and `die_mid_turn`)

**Interfaces:**
- Consumes: findings #1/#5/#7, `jsonrpc`, `events.EventLog`.
- Produces (`base.py`):
  - `@dataclass class WorkerSpec: name, provider, adapter, cwd, model, effort, brief_text, resume: str | None, supervisor, bus_root: str, sandbox: str, python: str, fleet_py: str` — the last two build the injected MCP command
  - `@dataclass class OpenResult: session_id: str; mode: Literal["shared","private"]; watch_hint: str`
  - `class Driver(Protocol)`:
    - `open() -> OpenResult`
    - `start_turn(text, *, model=None, effort=None) -> str`
    - `steer(text) -> bool`
    - `interrupt() -> None`
    - `set_model(model, effort) -> bool`
    - `close() -> None`
    - properties `running: bool`, `alive: bool`
  - Events flow through the `emit` callable given at construction. Turn ends emit `turn_completed` with the final text. Errors emit `error` with `data.kind ∈ {"rate","auth","other"}`. Turns we didn't start emit `user_turn`.
- Produces (`codex.py`): `CodexDriver(spec: WorkerSpec, emit: Callable[..., dict])`.
  - Shared mode: run `codex app-server daemon start`, then spawn `codex app-server proxy`. On failure, or with `FLEET_CODEX_MODE=private`, spawn `codex app-server`.
  - `thread/start` params use the exact shapes from the findings. The MCP server is injected as `{command: spec.python, args: [spec.fleet_py, "mcp"], env: {FLEET_ROLE: "worker", FLEET_AGENT, FLEET_SUPERVISOR, FLEET_BUS}, default_tools_approval_mode: "approve"}` — without the last key, approval policy `never` declines every fleet tool call (findings #5, ruling R12).
  - `turn/start` returns `turn.id` at once; the final text is the last `agentMessage` in `turn/completed`'s `turn.items`; `turn.status` ∈ `completed|failed|interrupted`.
  - `steer` sends `turn/steer` with `expectedTurnId`. Any `-32600` (recorded: "no active turn to steer") returns False, so the pilot decides.
  - Errors: classify the `error` notification's `codexErrorInfo` — `usageLimitExceeded|rateLimitExceeded|sessionBudgetExceeded` → `rate`, `unauthorized` → `auth`, else `other`; raw value in `data.code`, Codex's message in `data.message`. Act only on the failed `turn/completed`; `willRetry: true` errors are informational (ruling R13). Never use `codex queue` (R14).
  - `open()` with `spec.resume` uses `thread/resume` instead of `thread/start`. After the thread opens, and after each turn, it calls `account/rateLimits/read` and emits `usage` with `data.quota`.
  - Server approval requests are answered with a denial, and a `system` event is emitted.
  - `watch_hint`: shared → `"visible in the Codex app and `codex agents` (thread <id>)"`; private → `"fleet-run.cmd watch <name>; afterwards: codex resume <id>"`.

- [ ] **Step 1: Write failing tests** (stub `codex` on PATH):
  - `test_open_shared_and_first_turn_completes` (OpenResult.mode == "shared"; events include session, turn_started, turn_completed with the scripted final text; usage event present)
  - `test_private_fallback_when_daemon_fails` (`FAKE_CODEX_DAEMON=fail` → mode "private")
  - `test_mcp_injection_params` (the fake records thread/start params → `config` carries the fleet server with `FLEET_ROLE=worker`, the spec's name and `default_tools_approval_mode: "approve"`)
  - `test_model_not_found_classified` (fake replays `turn_model_not_found.jsonl` → `error` event `kind == "other"`, `data.code == "modelNotFound"`, Codex's message kept)
  - `test_steer_running_turn` (steer returns True; the fake echoes the steered text into the final message)
  - `test_steer_stale_turn_returns_false`
  - `test_per_turn_model_effort` (start_turn with model/effort → the fake saw them)
  - `test_interrupt`
  - `test_other_client_turn_emits_user_turn`
  - `test_rate_error_classified` (fake errors with the recorded rate-limit shape → `error` event `kind == "rate"`)
  - `test_server_death_sets_alive_false`
  - `test_resume_uses_thread_resume` (spec.resume = "th_x" → the fake saw `thread/resume` with that id and no `thread/start`)
  - `test_quota_emitted_after_turn` (a usage event carries `data.quota` from the fake's rate-limits reply)
- [ ] **Step 2: Run** `pytest tests/test_driver_codex.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: Codex live driver (shared daemon with private fallback, steer, per-turn model/effort)`

### Task 10: Grok driver

**Files:**
- Create: `scripts/fleetlib/drivers/grok.py`, `tests/test_driver_grok.py`
- Modify: `tests/stubs/fake_acp_agent.py` (full: scriptable via `FAKE_ACP_SCRIPT`; `session/new`, `session/resume`, `session/close`, `session/cancel`, `session/prompt` streaming `session/update` then `_x.ai/session_notification` `turn_completed {prompt_id, stop_reason, usage}` then returning `{stopReason}`, a mid-turn `session/prompt` queued and run after the current turn (finding #3), `session/request_permission` round-trip, `session/set_config_option` for `model` / `reasoning_effort` with `-32602` for an unknown effort (finding #4), a turn the client didn't send, die mid-turn). Shapes: `tests/fixtures/grok/` and the findings doc §Grok.

**Interfaces:**
- Consumes: findings #2/#3/#4/#6/#7; `base.Driver`.
- Produces: `GrokDriver(spec, emit)` implementing `Driver`.
  - Command: `grok agent --leader stdio` (shared), or `grok agent --no-leader stdio` (private, used when the leader isn't usable or with `FLEET_GROK_MODE=private`). The spawn env is the pilot's worker env (Task 11, ruling R17: the four `FLEET_*` vars, `CLAUDECODE`/`CLAUDE*` stripped).
  - `session/new` with the fleet MCP server in the recorded `mcpServers` shape.
  - Model and effort: `session/set_config_option {sessionId, configId: "model", value}`, then `configId: "reasoning_effort"` (finding #4). A JSON-RPC error on either returns False.
  - `session/prompt` runs on a worker thread; its response `{stopReason}` ends that prompt. The final text is the `agent_message_chunk` text whose `_meta.promptId` is that prompt's; usage comes from `_x.ai/session_notification` `turn_completed.usage` (`inputTokens`, `outputTokens`, …). `stopReason: "cancelled"` → `interrupted`.
  - Permission requests pick the option whose `kind` is `allow_once` (ruling R18), never `allow_always` (that saves a rule in the user's Grok settings); with no `allow_once` option the reply is `{outcome: {outcome: "cancelled"}}`.
  - `steer` sends the text as a mid-turn `session/prompt`; Grok queues it and runs it right after the current turn (finding #3, ruling R15), so `steer` returns True once the request is sent. The driver stays running while any prompt it sent is outstanding and emits one `turn_completed` when the last returns. `interrupt` sends `session/cancel` and repeats it while a queued prompt starts running.
  - A turn the driver didn't send (a `runningPromptId` in `_x.ai/queue/changed`, or chunks with a `promptId` it never sent) → `user_turn` (finding #7; Task 18 confirms on the real dashboard).
  - `resume(session_id)` uses `session/resume {sessionId, cwd, mcpServers}` (ruling R19); a session another client still holds answers `-32600`, which the driver reports as an error.
  - `watch_hint`: shared → `"visible in grok dashboard (session <id>)"`; private → `"fleet-run.cmd watch <name>; afterwards: grok -r <id>"`.

- [ ] **Step 1: Write failing tests** mirroring Task 9 by name, prefix `test_grok_`:
  - open shared + turn completes
  - private fallback
  - mcp injection shape
  - `test_grok_steer_queues_mid_turn_prompt` (returns True; one `turn_completed` after both prompts return)
  - `test_grok_set_model_uses_set_config_option` (model then effort; an unknown effort → False)
  - `test_grok_permission_auto_allow_only_allow_option` (never picks an option outside what `--always-approve` allows)
  - user turn, per #7
  - auth error classified ("subscription required" → kind "auth")
  - death → alive False
  - `test_grok_resume_uses_session_resume`
- [ ] **Step 2: Run** `pytest tests/test_driver_grok.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: Grok Build live driver over ACP (shared leader with private fallback)`

### Task 11: Pilot, delivery rules and live dispatch

**Files:**
- Create: `scripts/fleetlib/pilot.py`, `tests/test_delivery_rules.py`, `tests/test_pilot.py`
- Modify: `scripts/fleet.py` (`start`, `pilot`, `whoami`), `scripts/fleet-dispatch.sh` (live branch + worker env tags), `scripts/fleet-status.sh` (live tasks), `tests/test_dispatch.sh` (add a live case using the stubs; assert every existing case is unchanged)

**Interfaces:**
- Consumes: Tasks 2, 5, 6, 8, 9, 10.
- Produces:
  - `decide_delivery(st: WorkerState, msg: Message, *, now: float, driver_running: bool, at_cap: bool) -> Literal["steer","start_turn","hold","queue_wake","drop"]` — a pure function implementing the spec's rules:
    - terminal states (`DONE`, `HANDED_OFF`, `FAILED`, `RATE_LIMITED`, `AUTH_ERROR`, `INCOMPLETE`) → `drop`
    - sender is the worker's supervisor or `you`:
      - `paused`, or `now < user_active_until` → `hold` (supervisor only; `you` is never held)
      - running → `steer`
      - idle → `queue_wake` if `at_cap`, else `start_turn`
    - peer or broadcast: running → `steer`; idle → `hold`
    - A message that misses a running turn (its steer failed) is re-decided on the next tick against whatever state the worker is in then. A supervisor message therefore steers the new turn or starts the next one. A peer message waits, because the wake rule wins. This covers both Codex "turn changed underneath" and Grok "no mid-turn prompt".
  - `worker_env(base: Mapping[str, str], *, name, supervisor, bus_root) -> dict[str, str]` (ruling R17): `base` minus `CLAUDECODE` and every `CLAUDE*` variable except `CLAUDE_CONFIG_DIR`, plus `FLEET_ROLE=worker`, `FLEET_AGENT`, `FLEET_SUPERVISOR`, `FLEET_BUS`. Drivers spawn with it; test `test_worker_env_strips_claude_vars` (a base with `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_MESSAGING_TOKEN`, `CLAUDECODE`, `CLAUDE_CONFIG_DIR` keeps only the last).
  - `format_injection(msg) -> str` = `[fleet] from {sender} ({kind}; reply with fleet_send to "{sender}"):\n{body}`
  - `run_pilot(task_dir: Path) -> int`. It reads `spec.json` and opens the driver. Then it loops every 0.5 s:
    - **Driver events:** update state and usage, and write `events.jsonl` in fleet format.
    - **Turn completed** → IDLE, plus a `status` message to the supervisor with the first 300 chars of the final text.
    - **Error** → status per `data.kind`:
      - `rate` also writes `<runs>/cooldown-<provider>` exactly as `fleet-status.sh` does (epoch now + `FLEET_COOLDOWN_SECONDS`).
      - Every error posts a `system` message and the pilot exits.
    - **Driver not alive** → INCOMPLETE, `system` message, exit.
    - **User turn** → `user_active_until = now + FLEET_USER_QUIET` and a `kind=user` message to the supervisor. The first time a supervisor message is then held, a `system` notice goes to the supervisor too.
    - **Control files:** consume `control/*.json` (`set`, `interrupt`, `stop` → DONE, `handoff` → HANDED_OFF, `pause`, `resume`, `release`).
    - **Inbox:** apply `decide_delivery` to unacked messages in id order. Ack only after the driver accepts the message. A failed `steer` leaves it unacked for the next tick, so it's delivered exactly once. `queue_wake` sets `wake_queued` and posts one `system` "wake queued: at cap" notice; it is re-decided each tick until a slot frees.
    - **Idle timeout** → `pilot_exit_reason="idle_timeout"`, `close()`, exit.
  - `launch_detached(argv, *, cwd, env, log_path) -> int` (pid). Windows uses `creationflags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`; POSIX uses `start_new_session=True`. stdio goes to `log_path`.
  - `fleet.py start --provider P (--brief FILE | --brief-text T) [--model M] [--effort E] [--task-type T] [--cwd D] [--resume S]`:
    - It refuses when run as a worker (`ERROR: workers can't start workers`, exit 2 — exit 3 already means "provider unavailable").
    - It resolves and validates model/effort (errors → `ERROR: …` exit 2; warnings → `WARN …` lines), checks cooldown and `running_counts` against `max_workers` / `FLEET_MAX_WORKERS_TOTAL` (prints today's `BUSY …` / `PROVIDER_UNAVAILABLE …` lines and exit codes), registers the name on the bus, writes `spec.json`, `meta.json` (same keys as today plus `"live": true`) and `pre-state` (same content as `fleet-dispatch.sh` writes), and launches the pilot.
    - It waits ≤15 s for `session_id`, then prints:
      ```
      DISPATCHED
      TASK_ID <id>
      PROVIDER <p>
      NAME <name>
      MODEL <m or (cli default)> (source: <model_source>)
      EFFORT <e or (cli default)> (source: <effort_source>)
      SESSION <id or pending>
      MODE <shared|private>
      WATCH <watch_hint>
      LOG <task_dir>/events.jsonl
      CHECK bash <scripts>/fleet-status.sh <id>
      ```
  - `fleet.py whoami` prints the current identity's name.
  - `fleet.py counts [--provider P]` prints `TOTAL <n> PROVIDER <m>` from `running_counts`.
  - `fleet-dispatch.sh`: after preflight and before the cooldown block, if `$REG get "$PROVIDER" live false` is `true` and the adapter is `codex|grok`, `exec ${PY} "$SCRIPT_DIR/fleet.py" start …` with the same arguments, plus `--task-type` when given. A new optional `--task-type` flag is accepted and ignored on the one-shot path. The busy check at `fleet-dispatch.sh:108-126` replaces its own loop with `read -r _ LIVE_TOTAL _ LIVE_PROVIDER < <(${PY} "$SCRIPT_DIR/fleet.py" counts --provider "$PROVIDER")`, so RUNNING live workers count and IDLE ones don't; the `BUSY` lines and exit 5 stay the same. One-shot worker subshells get `FLEET_ROLE=worker FLEET_AGENT="$PROVIDER-$TASK_ID" FLEET_SUPERVISOR="$(${PY} "$SCRIPT_DIR/fleet.py" whoami)"`.
  - `fleet-status.sh`: a task dir containing `state.json` is reported by `${PY} fleet.py status --task-dir <dir>`. Its output uses today's line keys (`TASK`, `PROVIDER … MODEL …`, `SESSION`, `STATUS <effective status>`, `LAST_EVENT`, `USAGE`, `FINAL_MESSAGE:`, `NEXT:` with the ledger command including `--effort`), plus `NAME`, `MODE`, `WATCH`, `HELD <n>`, and `QUOTA <json>` when `quota` is non-empty. `--wait` returns on any status except RUNNING and STARTING.

- [ ] **Step 1: Write failing tests.**

  `test_delivery_rules.py` (table-driven; every row of the rules above, e.g.):
  - `("IDLE", sender=supervisor, paused=False) → start_turn`
  - `("IDLE", sender=peer) → hold`
  - `("RUNNING", sender=supervisor, user_active) → hold`
  - `("IDLE", supervisor, at_cap) → queue_wake`
  - `("HANDED_OFF", any) → drop`
  - `("IDLE", sender=you) → start_turn`
  - `("RUNNING", sender=you, user_active) → steer` (the user is never held)
  - `("IDLE", sender=peer, after a failed steer) → hold` (the wake rule wins)

  `test_pilot.py` (stub CLIs, temp git repo, temp HOME):
  - `test_start_prints_dispatched_block_with_sources`
  - `test_invalid_effort_refused_before_launch` (exit 2, no task dir)
  - `test_worker_identity_cannot_start` (exit 2, `ERROR: workers can't start workers`, no task dir)
  - `test_turn_completion_messages_supervisor_and_goes_idle`
  - `test_supervisor_message_steers_running_turn_once`
  - `test_message_racing_turn_end_delivered_exactly_once` (fake rejects steer as stale → delivered as the next turn's input; the fake's received-inputs list contains it once)
  - `test_peer_message_to_idle_is_held_then_release_delivers`
  - `test_user_turn_holds_supervisor_messages_until_quiet` (`FLEET_USER_QUIET=1`)
  - `test_worker_crash_marks_incomplete_and_notifies` (fake `die_mid_turn` → INCOMPLETE ≤2 s, system message, pilot exited)
  - `test_rate_error_writes_cooldown_and_status`
  - `test_idle_timeout_closes_pilot_status_idle` (`FLEET_IDLE_TIMEOUT=2`)
  - `test_idle_workers_dont_count_toward_cap`
  - `test_full_lifecycle` (start → RUNNING → supervisor steer → IDLE → supervisor message wakes a turn → IDLE → stop control → DONE, pilot exited; the fake's inputs are brief, steer, wake in that order)
  - `test_resume_reattaches` (start with `--resume th_x` → state.session_id == "th_x", the fake saw `thread/resume`)

  `tests/test_dispatch.sh`: two new blocks:
  - `live codex dispatch via fleet-dispatch.sh prints NAME and MODE`
  - `one-shot dispatch is BUSY when a live worker is RUNNING at max_workers 1, and not BUSY when it is IDLE`

  Every existing assertion stays.
- [ ] **Step 2: Run** `pytest tests/test_delivery_rules.py tests/test_pilot.py -q && bash tests/test_dispatch.sh` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS, including on Windows CI.
- [ ] **Step 5: Commit** `feat: live pilots with delivery rules, detached launch, live dispatch/status integration`

### Task 12: Messaging and control commands

**Files:**
- Create: `scripts/fleetlib/commands.py`, `tests/test_commands.py`
- Modify: `scripts/fleet.py` (subcommands below)

**Interfaces:**
- Consumes: bus, state, pilot control files, identity.
- Produces: functions that return `dict`s, used by both the CLI and the MCP server. Each takes `ident: Identity` first; supervisor-only ones raise `PermissionError("workers can't <op>")`.
  - `send(ident, to, body, kind="message", in_reply_to=None, for_user=False) -> dict` (`{"sent": [ids]}`, or `{"refused": reason}`). When the recipient is a worker in a terminal state, the message is still posted and the result adds `"warning": "<name> is <STATUS> (pilot not running); it will be delivered only if the worker is resumed"`.
  - `inbox(ident, unread_only=True) -> dict` (acks what it returns)
  - `ask(ident, to, question, wait_seconds=30) -> dict` (clamped to 50; polls for an `answer` with `in_reply_to` = the question id; on timeout → `{"pending": id, "note": "the answer will arrive as a pushed message"}`)
  - `who(ident) -> dict` (agents with harness, model, effort, effective status, supervisor; orphans flagged when their supervisor has no live process and no recent activity)
  - `status(ident, name=None) -> dict`
  - `set_model(ident, name, model=None, effort=None) -> dict` (validated like `start`)
  - `interrupt`, `stop`, `handoff`, `release`, `pause`, `resume` (all `(ident, name) -> dict`, written as control files; `handoff` ledgers nothing itself but returns the ledger command with `--outcome handed-off`)
  - `adopt(ident, name) -> dict` (rewrites the worker's supervisor in state and agents and re-points its pending supervisor-bound messages)
  - `watch(ident, agent=None)` (CLI only; prints `[fleet] <HH:MM:SS> <from> → <to> (<kind>): <first line, 200 chars>` per message, flushed). `agent=None` means the caller's own inbox. `agent="you"` tails `log.jsonl` for `for_user` messages without acking anything.
  - CLI: `fleet.py send|inbox|ask|who|status|set|interrupt|stop|handoff|release|pause|resume|adopt|watch` with flags mirroring the parameters; `--json` on read commands.
- Supervisor-only: `set, interrupt, stop, handoff, release, pause, resume, adopt, status(other workers)`. Workers may use `send, inbox, ask, who, watch` (own inbox only).

- [ ] **Step 1: Write failing tests:**
  - `test_worker_cannot_stop_or_steer` (each supervisor-only op raises for a worker identity)
  - `test_send_for_user_flag_routes_to_supervisor`
  - `test_ask_returns_answer_within_wait`
  - `test_ask_times_out_with_pending_note`
  - `test_inbox_acks_returned_messages`
  - `test_orphan_flagged_and_adopt_delivers_queued` (supervisor A posts → worker replies to A; A gone; B runs `who` → orphan; `adopt` → B's inbox has the queued reply)
  - `test_watch_line_format`
  - `test_watch_you_shows_for_user_only`
  - `test_send_to_done_worker_warns`
  - `test_set_model_validates`
- [ ] **Step 2: Run** `pytest tests/test_commands.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: messaging and control commands (send/ask/inbox/who/watch/set/stop/handoff/pause/adopt)`

### Task 13: Fit-check evidence and ledger fields

**Files:**
- Create: `scripts/fleetlib/recommend.py`, `tests/test_recommend.py`
- Modify: `scripts/ledger.py` (`--effort`, `--harness`; outcome `handed-off`; `summary` groups by provider/model and by effort when present; old rows still read), `tests/test_ledger.py`, `scripts/fleet.py` (`recommend`)

**Interfaces:**
- Consumes: registry data, `inspectors.inspect`, ledger rows (`ledger.load_rows`), cooldown/busy/soft-cap state.
- Produces:
  - `@dataclass class Candidate: provider: str; harness: str; model: str; gaps: list[str]; record: dict; notes: list[str]; cost_mode: str; availability: str; evidence: Literal["thin","ok"]`
  - `parse_needs(spec: str) -> list[tuple[str, str]]` — accepts `mcp:<name>`, `tool:<name>`, `skill:<name>`, `model:<id>`, `context:<tokens>`; anything else → `ValueError`
  - `gather(registry: dict, snapshots: dict[str, dict], rows: list[dict], *, task_type: str, needs: list[tuple[str,str]]) -> list[Candidate]`:
    - one candidate per enabled provider × (its `default_model` plus every snapshot model that has ledger rows for this task type)
    - `self` candidates from `supervisor.model` and `subagent_models`
  - `rank(cands) -> list[Candidate]`, ordered by:
    1. no gaps first
    2. success rate (accepted+remediated)/n, using n ≥ 3, else 0.5
    3. availability: `available` < `soft-capped` < `busy` < `cooldown`
    4. cost: `free`/`local` < `flat` < `per_token`

    `evidence = "thin"` when n < 3.
  - CLI: `fleet.py recommend --task-type T [--needs a,b] [--text "..."] [--json]`. It prints a table `rank | provider/model | gaps | record (n, ok%) | availability | cost | evidence` and the line `NOTE: evidence only — the supervisor decides and states the recommendation in 1–3 lines.`

- [ ] **Step 1: Write failing tests:**
  - `test_gap_ranks_last` (provider missing `mcp:supabase` ranks below one with it)
  - `test_track_record_beats_cost_when_n_ge_3`
  - `test_thin_evidence_flag`
  - `test_self_included_from_supervisor_block`
  - `test_grok_hosted_models_are_separate_pairs` (ledger rows for `grok`+`gemini-x` and `grok`+`grok-4.5` → two candidates with separate records)
  - `test_parse_needs_rejects_unknown_prefix`
  - ledger: `test_append_effort_harness_and_handed_off`, `test_summary_reads_old_rows_without_effort`
- [ ] **Step 2: Run** `pytest tests/test_recommend.py tests/test_ledger.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: fit-check evidence (harness×model pairs incl. self) and ledger effort/harness/handed-off`

### Task 14: MCP server

**Files:**
- Create: `scripts/fleetlib/mcp_server.py`, `.mcp.json`, `tests/test_mcp_server.py`
- Modify: `scripts/fleet.py` (`mcp` subcommand)

**Interfaces:**
- Consumes: `commands.*`, `inspectors.inspect`, `recommend.*`, `paths.find_bash`, and the identity rule per Task 4 finding #6 (ruling R16).
- Modifies: `scripts/fleetlib/identity.py` and `tests/test_paths_identity.py` (ruling R16): `Identity.role` gains `"none"`. After the `FLEET_ROLE=worker` check, an env carrying `GROK_SESSION_ID` or `GROK_HOOK_EVENT` resolves to `Identity("", "none", None)`: Grok runs Claude plugins' hooks in its own sessions with Claude-style payloads whose `session_id` is the Grok session. Tests: `test_grok_marker_without_worker_role_is_none`, `test_worker_role_wins_over_grok_markers`.
- Adds `commands.start(ident, *, provider, brief_text, model=None, effort=None, task_type=None, cwd=None, resume=None) -> dict`:
  - A live provider runs the same logic as `fleet.py start` and returns its DISPATCHED fields as lower-case keys.
  - Any other provider writes the brief to a temp file and runs `fleet-dispatch.sh` through `find_bash()`, parsing its `KEY value` lines into the dict.
  - No bash found → error `one-shot dispatch needs Git Bash (install Git for Windows) or a live provider`.
- Produces:
  - `serve(stdin, stdout, ident: Identity) -> None`. It handles:
    - `initialize`, answering with the client's `protocolVersion` and `serverInfo {name: "fleet", version: "0.8.0"}`
    - `tools/list`, `tools/call`, `ping`
    - notifications are ignored
    - errors return `isError: true` with the message
  - `tools_for(ident) -> list[dict]`:
    - workers: `fleet_send, fleet_inbox, fleet_ask, fleet_who`
    - supervisors: those plus `fleet_inspect, fleet_recommend, fleet_start, fleet_set, fleet_status, fleet_interrupt, fleet_stop, fleet_handoff, fleet_release, fleet_adopt, fleet_pause, fleet_resume`
    - each has a JSON Schema matching the spec's table (`fleet_ask.wait_seconds` maximum 50)
  - `.mcp.json`: `{"mcpServers": {"fleet": {"command": "${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-run.cmd", "args": ["mcp"]}}}`
  - Supervisor session id inside Claude Code: `CLAUDE_CODE_SESSION_ID` from the server's env, else the contents of `fleet_home()/sessions/by-pid/<CLAUDE_PID>` (written by the hooks in Task 15; `UserPromptSubmit` fires before the first tool call, so it exists in time). Supervisor tools need a positive supervisor signal (ruling R16): an explicit `FLEET_AGENT`, `CLAUDE_CODE_SESSION_ID`, the `CLAUDE_PID` session file, or `CLAUDECODE=1` (then the name is `supervisor` and `fleet_who` says the session couldn't be identified). Grok starts MCP servers with a bare env (finding #6), so the plugin-level server inside a Grok session has none of these: with no signal, or with role `none`, `tools/list` returns no tools and every call is an error `no fleet identity in this process`. Step 4 records which source worked on this machine in the findings doc.

- [ ] **Step 1: Write failing tests** (spawn `fleet.py mcp` as a subprocess, speak MCP):
  - `test_initialize_and_list_supervisor_tools` (16 tools)
  - `test_worker_env_lists_only_worker_tools` (`FLEET_ROLE=worker` → 4 tools, even with `CLAUDE_CODE_SESSION_ID` set)
  - `test_worker_calling_supervisor_tool_is_error`
  - `test_bare_env_lists_no_tools` (env = only `PATH` and the OS basics, like Grok gives MCP servers → 0 tools; a call → error)
  - `test_grok_markers_list_no_tools` (`GROK_SESSION_ID` and `CLAUDE_CODE_SESSION_ID` set, no `FLEET_ROLE` → 0 tools)
  - `test_send_then_inbox_via_mcp`
  - `test_ask_wait_seconds_clamped`
  - `test_start_validation_error_is_tool_error_not_crash`
  - `test_start_one_shot_provider_runs_dispatch_sh` (stub `gemini` on PATH, provider not live → result has `task_id`, `provider`)
  - `test_session_id_from_pid_file` (no `CLAUDE_CODE_SESSION_ID`, `CLAUDE_PID=4242`, file `sessions/by-pid/4242` = `abcd1234…` → supervisor tools listed and `fleet_who` reports `claude-abcd`)
  - `test_launch_via_fleet_run_cmd` (spawn through `fleet-run.cmd mcp`; on Windows via `cmd /c`) → initialize succeeds
- [ ] **Step 2: Run** `pytest tests/test_mcp_server.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS. Then, manually, `/reload-plugins` or a fresh Claude Code session with the plugin loaded from this checkout (`claude --plugin-dir .`): call `fleet_who`, and confirm the supervisor name is `claude-<first 4 of session id>`.
- [ ] **Step 5: Commit** `feat: fleet MCP server with role-gated tools; plugin .mcp.json`

### Task 15: Hooks

**Files:**
- Create: `scripts/fleetlib/hooks.py`, `hooks/hooks.json`, `tests/test_hooks.py`
- Modify: `scripts/fleet.py` (`hook <event>` reads JSON on stdin, prints hook JSON or nothing, always exits 0)

**Interfaces:**
- Consumes: bus, identity (`session_id` from the payload), Task 4 finding #6.
- Produces:
  - `inbox_context(payload: dict, ident: Identity, bus: Bus, event: str) -> dict | None`:
    - returns `None` for workers and for identity `none` (Grok-run hooks, ruling R16), or when the bus root has no `agents/`
    - otherwise fetches and acks the supervisor's unread messages
    - each body is cut at 600 chars with ` … (full text: fleet_inbox)`; at most 5 messages, then `+<n> more (fleet_inbox)`
    - `for_user` messages are prefixed `RELAY TO USER VERBATIM:`
    - returns `{"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}`
  - `agent_reminder(payload: dict, ident: Identity) -> dict | None` — fires only when all of these hold:
    - `payload["tool_name"]` is `Agent` or `Task`
    - `tool_input.subagent_type` is not in `{"Explore","Plan","claude-code-guide","statusline-setup","web-fetch"}`
    - `tool_input.prompt` matches (case-insensitive) `\b(implement|build|write|refactor|fix|add|create|migrate|port|test)\b`

    It returns the PreToolUse additionalContext `fleet: before handing implementation work to a subagent, run the fit check (fleet_recommend) and state your recommendation in one line; wait for the user only if it contradicts a harness they named or proposes handing off the whole task.` It never blocks.
  - `hooks/hooks.json` events:
    - `PostToolUse` (matcher `*`) → `hook post-tool-use`
    - `UserPromptSubmit` → `hook user-prompt-submit`
    - `PreToolUse` (matcher `Agent|Task`) → `hook pre-agent`

    Each command is `"\"${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-run.cmd\" hook <event>"`, with the same `powershell` variant and `"shell": "bash"` that superpowers uses.
  - `record_session(payload: dict, env: Mapping[str,str]) -> None` — runs first on every hook event for a supervisor identity (never for `worker` or `none`). When `CLAUDE_PID` is set, it writes `payload["session_id"]` to `fleet_home()/sessions/by-pid/<CLAUDE_PID>`, only if that differs from what's there.

- [ ] **Step 1: Write failing tests:**
  - `test_no_bus_no_output`
  - `test_worker_identity_no_output` (`FLEET_ROLE=worker`)
  - `test_grok_hook_env_no_output` (`GROK_HOOK_EVENT` and `GROK_SESSION_ID` set, payload `session_id` set, no `FLEET_ROLE` → no output, no session file written; `agent_reminder` returns None too)
  - `test_unread_injected_and_acked` (a second call returns None)
  - `test_large_and_unicode_body_truncated_with_pointer`
  - `test_more_than_five_summarized`
  - `test_for_user_prefixed`
  - `test_agent_reminder_fires_for_implementation`
  - `test_agent_reminder_skips_explore_and_lookups`
  - `test_hook_cli_bad_json_exits_0_silently`
  - `test_record_session_writes_by_pid_once` (second identical call doesn't rewrite: mtime unchanged)
  - `test_record_session_skipped_for_worker`
- [ ] **Step 2: Run** `pytest tests/test_hooks.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS. Manual check in a Claude Code session with the plugin: post a message to the supervisor via `fleet-run.cmd send --to supervisor` from a worker-env shell → it appears after the next tool call.
- [ ] **Step 5: Commit** `feat: supervisor push hooks (inbox after each tool call) and fit-check reminder on subagent calls`

### Task 16: Installers and commands

**Files:**
- Modify: `install.sh`, `install.ps1` (flag `--codex-mcp` / `-CodexMcp`), `commands/fleet-init.md`, `commands/dispatch.md`, `commands/fleet-status.md`
- Create: `tests/test_install_codex_mcp.sh`

**Interfaces:**
- Produces:
  - The `--codex-mcp` flag appends to `~/.codex/config.toml`, only when `[mcp_servers.fleet]` is absent, after writing `config.toml.bak-<timestamp>`:
    ```
    [mcp_servers.fleet]
    command = "<resolved python>"
    args = ["<installed scripts>/fleet.py", "mcp"]
    ```
    It's idempotent; without the flag, Codex config is never touched.
  - `/fleet-init` additionally:
    - runs `fleet-run.cmd inspect --all --refresh` and summarizes it
    - adds a `grok` entry (adapter grok, `live: true`) when the `grok` CLI is present
    - sets `live: true` on codex
    - asks the user for `default_effort` per live provider, and optionally `effort_by_task_type`
    - researches benchmarks with dates into `benchmarks`
    - asks whether Claude subagent models should be listed in `supervisor.subagent_models`
  - `/dispatch`: accepts `on <provider> [model <m>] [effort <e>]` and announces the resolved model/effort/source line before dispatch.
  - `/fleet-status`: shows live workers with NAME/MODE/WATCH/HELD.

- [ ] **Step 1: Write failing test** `tests/test_install_codex_mcp.sh`, with a temp HOME containing a `config.toml` that has other servers:
  - running twice with the flag → exactly one `[mcp_servers.fleet]` and a backup exists
  - without the flag → file byte-identical

  Add it to CI on Linux (and Windows through Git Bash).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** the installers and edit the three command files.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: opt-in Codex MCP install; /fleet-init live setup, /dispatch model+effort, /fleet-status live view`

### Task 17: Skill, docs, examples, version

**Files:**
- Modify: `skills/fleet-delegation/SKILL.md`, `references/providers-guide.md`, `config/providers.example.json`, `scripts/adapters/cursor.sh`, `scripts/registry.py` (list prints `DEPRECATED` for adapter cursor), `README.md`, `CHANGELOG.md`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` (description), `tests/test_adapter_patterns.py` (cursor still passes)

**Interfaces:** none new. The doc content is fixed by the spec.
- **SKILL.md:**
  - New sections "Live workers", "Messaging while work runs", "Model and effort", "Fit check", with the decided rules stated exactly as in the spec's "Decided with the user".
  - "After dispatching live workers, start `Monitor` on `<scripts>/fleet-run.cmd watch` so worker messages wake you; relay `for_user` messages verbatim."
  - Remove "(codex only)" from `--effort`.
  - Add a Windows Python note pointing at `fleet-run.cmd`.
- **providers-guide:** the new registry fields table rows and a "Live adapter contract" subsection (Driver protocol, events, findings links).
- **README:** live section (visibility per harness, watch, takeover); the threat-model paragraph from the spec verbatim in substance; the `--codex-mcp` option; and the live-verified callout, left as a placeholder filled by Task 18.
- **cursor.sh:** header comment `DEPRECATED: Grok Build is now Cursor's CLI; use the grok adapter. Kept for installs that still have cursor-agent.`
- **CHANGELOG** `[v0.8.0] - <release date>`; `plugin.json` `"version": "0.8.0"`; `fleet.py version` → `fleet 0.8.0`.

- [ ] **Step 1: Write failing test:** `tests/test_registry.py::test_list_marks_cursor_deprecated`; `tests/test_launcher.sh` expects `fleet 0.8.0`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** the edits.
- [ ] **Step 4: Run** `pytest tests -q && bash tests/test_dispatch.sh && bash tests/test_launcher.sh` → PASS.
- [ ] **Step 5: Commit** `docs: live fleet skill/guide/README; deprecate cursor adapter; v0.8.0`

### Task 18: Real-CLI end-to-end verification

**Files:**
- Modify: `README.md` (live-verified callout), findings doc ("End-to-end" section)

**Interfaces:** Consumes everything. This task produces evidence, not code. Any defect found becomes a fix with a regression test in the owning task's test file, committed separately.

- [ ] **Step 1:** In a scratch git repo, with the plugin loaded from this checkout:
  - `/fleet-init` adds grok and sets live and efforts
  - `fleet-run.cmd inspect --all --refresh` shows real models and efforts for codex and grok
- [ ] **Step 2: Codex.**
  - `fleet_start` codex with an explicit model and effort and a small brief (add a function + test). Confirm the DISPATCHED sources line, and that the thread is visible in `codex agents` / the Codex app.
  - Steer it mid-turn ("also add a docstring"), and confirm the result reflects it.
  - The worker calls `fleet_send` to the supervisor and the message appears after the next tool call.
  - Type into the thread from the Codex app → the supervisor gets a `user` message and its own messages are held.
  - Then `fleet_stop`, verify, and ledger it with `--effort`.
- [ ] **Step 3: Grok.**
  - The same flow on a non-xAI model offered by Grok (e.g. a Gemini or GPT id from inspect).
  - Confirm `grok dashboard` visibility, mid-turn or next-step delivery per the findings, and `fleet_handoff` → the user continues in Grok.
- [ ] **Step 4: Cross.**
  - codex-1 asks grok-2 a question via `fleet_ask`, and grok-2 answers. Confirm the hop counts in `log.jsonl`.
  - A broadcast to an idle worker is held until `fleet_release`.
- [ ] **Step 5:** Record each check as pass/fail with the date and versions in the README callout and the findings doc; commit `docs: live-verified results for codex and grok`.
