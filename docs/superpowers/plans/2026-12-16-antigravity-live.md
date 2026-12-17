# Antigravity Live Worker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Google Antigravity (`agy acp`) a live fleet worker on equal terms with Codex and Grok Build: start with model and thought level, steer, interrupt, message, inspect and recommend.

**Architecture:** A new `AntigravityDriver` (on `ProcessDriver`) speaks plain ACP to `agy acp`. The plain-ACP parts of the Grok driver move into a shared `drivers/acp.py`, without changing Grok's behaviour. Inspect, selection, recommend, the pilot and the dispatcher learn a third live adapter, and a scripted fake `agy` makes all of it testable without quota.

**Tech Stack:** Python 3 standard library (`fleetlib`), pytest, bash (`fleet-dispatch.sh` and its shell test), JSON-RPC over stdio (`fleetlib.jsonrpc`).

**Spec:** `docs/superpowers/specs/2026-12-16-antigravity-live-design.md` (evidence: `docs/superpowers/specs/2026-12-16-antigravity-live-spike-findings.md`). Read the spec before any task.

## Global Constraints

- Tested `agy` version: 1.5.32. Workers run `agy acp` (ACP protocol version 1, newline-delimited JSON-RPC on stdio).
- `fleetlib` uses the Python standard library only.
- Windows first, POSIX kept working. CI runs `pytest tests/ -q` and `bash tests/test_dispatch.sh` on Linux and Windows.
- Grok's tests (`tests/test_driver_grok.py`, `tests/test_pilot.py`, `tests/test_inspectors.py`) pass **unchanged**.
- Permission requests are answered with their allow-once option, never allow-always. No `--dangerously-skip-permissions` for live workers.
- `AGY_CLI_DISABLE_AUTO_UPDATE=true` goes into the environment of worker and inspect `agy` processes only.
- Fixtures and docs hold no emails, tokens, account ids or home paths (home → `<HOME>`, email → `<EMAIL>`).
- Never print the Antigravity desktop app's CSRF token.
- The user's registry (`~/.fleet/providers.json`) is written only after the user has seen the diff and said yes.
- Commits: stage only the task's files (never `.superpowers/` or `.claude/`); end each message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Local commands on this Windows machine, from the repo root: `py -3 -m pytest tests/... -q`; shell tests with `FLEET_PYTHON=py bash tests/test_dispatch.sh` (`python`/`python3` are broken Store aliases here).
- Event and data names already used by Codex and Grok (`session`, `turn_started`, `agent_message`, `tool`, `turn_completed`, `usage`, `error`, `system`; usage keys `input_tokens`, `output_tokens`, `cached_input_tokens`, `reasoning_output_tokens`, `total_tokens`) are reused as they are.

## Review Focus

The inputs the spec implies that no task's main tests reach, most likely first. Each has a test in the task named.

1. **A registry `default_effort` the chosen model doesn't take** (for example `xhigh` with `claude-opus-5-5`, or any effort with an Orchestrator): the start goes ahead on the model's own default, with a warning. → Task 5, `test_validate_registry_effort_the_model_lacks_is_dropped_with_a_warning`.
2. **A model switch while the worker has an effort the new model lacks** (`fleet_set` to an Orchestrator): the switch succeeds, the effort is dropped and a system event says so; it is not an error. → Task 4, `test_set_model_to_a_model_without_the_effort_drops_it`.
3. **`agy` installed but not on the PATH this process inherited** (the Claude desktop app started before the install): fleet still finds `%LOCALAPPDATA%\agy\bin\agy.exe`. → Task 2, `test_cli_argv_falls_back_to_the_agy_install_folder`.
4. **Inspect while not signed in** (`session/new` answers -32000 "Authentication required"): a snapshot with `logged_in: False` and the error listed, no crash, no cache. → Task 6, `test_inspect_antigravity_not_signed_in`.
5. **A quota group whose buckets have no `reset_time`** (the Claude group, unused): the quota line formats without a reset, and recommend still notes the group. → Task 6, `test_format_antigravity_quota_groups`.

---

### Task 1: Shared ACP helpers (`drivers/acp.py`)

Pure moves out of `drivers/grok.py`; Grok's behaviour and tests do not change.

**Files:**
- Create: `skills/fleet-delegation/scripts/fleetlib/drivers/acp.py`
- Modify: `skills/fleet-delegation/scripts/fleetlib/drivers/grok.py` (imports; `_on_request`, `_session_params`, `_note_config`, `_usage`, `_status`, `classify` delegate)
- Test: `tests/test_acp_helpers.py` (new)

**Interfaces:**
- Consumes: `drivers.base.WorkerSpec`; `inspectors.CLIENT_VERSION`.
- Produces (used by Tasks 4 and 6):
  - `INITIALIZE: dict` — Grok's payload, unchanged.
  - `RATE_RE`, `AUTH_RE` — Grok's patterns, unchanged.
  - `classify_text(text: str | None) -> str` — `"rate"` if `RATE_RE` matches, else `"auth"` if `AUTH_RE`, else `"other"`.
  - `usage(u: Any, keys: dict[str, str]) -> dict[str, int]` — fleet key → value of `u[keys[fleet key]]` when it is an int.
  - `status(stop_reason: Any) -> str` — `"interrupted"` for `"cancelled"`, else `"completed"`.
  - `session_params(spec: WorkerSpec) -> dict` — Grok's `_session_params` body (fleet MCP entry with the name/value env list; `sessionId` first when `spec.resume`).
  - `answer_permission(params: dict) -> tuple[dict, str, dict]` — (response, system-event text, system-event data), exactly what Grok's `_on_request` builds today for `session/request_permission`.
  - `note_config(res: Any, effort_id: str) -> tuple[str | None, str | None, dict[str, str]]` — (current model, current value of `effort_id`, model id → display name) from `res["configOptions"]`; None where absent.
- Grok keeps its own `classify` (the plan check, then `acp.classify_text`), `USAGE_KEYS`, `plan_detail`, `named_model`, `probe_plan_exclusion`, `_apply` and everything about queues and prompt ids. The names `grok.INITIALIZE`, `grok.RATE_RE`, `grok.AUTH_RE`, `grok._usage`, `grok._status` stay importable from `grok`.

- [ ] **Step 1: Write the failing tests** in `tests/test_acp_helpers.py`

```python
from fleetlib.drivers import acp, grok
from fleetlib.drivers.base import WorkerSpec

PERM = {"sessionId": "s", "toolCall": {"toolCallId": "call_1", "title": "MCP Tool echo", "kind": "execute"},
        "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}

def test_answer_permission_picks_allow_once():
    resp, text, data = acp.answer_permission(PERM)
    assert resp == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    assert text == "allowed once: MCP Tool echo"
    assert data == {"method": "session/request_permission", "tool_call_id": "call_1",
                    "outcome": "selected", "option_id": "allow"}

def test_answer_permission_without_allow_once_cancels():
    p = {**PERM, "options": [{"optionId": "always", "kind": "allow_always"}]}
    resp, text, data = acp.answer_permission(p)
    assert resp == {"outcome": {"outcome": "cancelled"}} and data["outcome"] == "cancelled"
    assert text == "cancelled a permission request with no allow-once option: MCP Tool echo"

def test_classify_text():
    assert acp.classify_text("Rate limit exceeded") == "rate"
    assert acp.classify_text("Authentication required") == "auth"
    assert acp.classify_text("usage limit of your subscription") == "rate"
    assert acp.classify_text(None) == "other"

def test_usage_maps_by_key_table_and_skips_non_ints():
    keys = {"input_tokens": "inputTokens", "reasoning_output_tokens": "thoughtTokens"}
    assert acp.usage({"inputTokens": 5, "thoughtTokens": "x"}, keys) == {"input_tokens": 5}
    assert acp.usage(None, keys) == {}

def test_note_config_reads_model_effort_and_names():
    res = {"configOptions": [
        {"id": "model", "currentValue": "gemini-4-neon",
         "options": [{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}]},
        {"id": "thought_level", "currentValue": "high", "options": []}]}
    assert acp.note_config(res, "thought_level") == ("gemini-4-neon", "high", {"gemini-4-neon": "Gemini 4 Neon"})
    assert acp.note_config({}, "thought_level") == (None, None, {})

def test_grok_names_still_resolve():
    assert grok.INITIALIZE is acp.INITIALIZE and grok.classify("Rate limit") == "rate"
```

Add `test_session_params_matches_grok_shape` asserting `acp.session_params(spec)` for a spec with `resume="sid-1"` equals `{"sessionId": "sid-1", "cwd": spec.cwd, "mcpServers": [{"name": "fleet", "command": spec.python, "args": [spec.fleet_py, "mcp"], "env": [{"name": "FLEET_ROLE", "value": "worker"}, {"name": "FLEET_AGENT", "value": spec.name}, {"name": "FLEET_SUPERVISOR", "value": spec.supervisor}, {"name": "FLEET_BUS", "value": spec.bus_root}]}]}`.

- [ ] **Step 2: Run them to see them fail**

Run: `py -3 -m pytest tests/test_acp_helpers.py -q`
Expected: FAIL with `ImportError: cannot import name 'acp'`.

- [ ] **Step 3: Create `acp.py` by moving the code** listed in Interfaces out of `grok.py`, and make `GrokDriver` call it (`self._on_request` uses `acp.answer_permission` and puts the same `("emit", "system", text, data)` item; `_session_params` returns `acp.session_params(self.spec)`; `_note_config` updates `self._model`, `self._effort`, `self._model_names` from `acp.note_config(res, "reasoning_effort")`, only for values that are not None).

- [ ] **Step 4: Run the new and the Grok tests**

Run: `py -3 -m pytest tests/test_acp_helpers.py tests/test_driver_grok.py tests/test_pilot.py -q`
Expected: all PASS, with no change to `tests/test_driver_grok.py` or `tests/test_pilot.py` (`git diff --stat tests/test_driver_grok.py tests/test_pilot.py` prints nothing).

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/fleetlib/drivers/acp.py skills/fleet-delegation/scripts/fleetlib/drivers/grok.py tests/test_acp_helpers.py
git commit -m "refactor: move plain ACP helpers out of the Grok driver"
```

---

### Task 2: Finding `agy` (adapter → CLI name, install-folder fallback)

**Files:**
- Modify: `skills/fleet-delegation/scripts/fleetlib/paths.py` (`cli_argv`, new `adapter_cli`, `CLI_FALLBACKS`)
- Test: `tests/test_paths_identity.py`

**Interfaces:**
- Produces:
  - `adapter_cli(adapter: str) -> str` — `"agy"` for `"antigravity"`, otherwise the adapter name.
  - `cli_argv(name)` unchanged in signature. After `FLEET_CLI_<NAME>` and `shutil.which`, it tries `CLI_FALLBACKS.get(name)`: a function returning candidate paths. For `"agy"` on Windows: `%LOCALAPPDATA%\agy\bin\agy.exe`. POSIX gets no fallback (ruling: the stale-PATH problem comes from Windows GUI apps inheriting the PATH from before the install; on POSIX a new shell already has it, which also settles the spec's unknown #4).
  - `FLEET_CLI_AGY` is the override variable (the existing `FLEET_CLI_<NAME>` rule).

- [ ] **Step 1: Write the failing tests**

```python
def test_adapter_cli_maps_antigravity_to_agy():
    assert paths.adapter_cli("antigravity") == "agy"
    assert paths.adapter_cli("grok") == "grok"

def test_cli_argv_falls_back_to_the_agy_install_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_CLI_AGY", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    exe = tmp_path / "agy" / "bin" / "agy.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths.os, "name", "nt")
    assert paths.cli_argv("agy") == [str(exe)]

def test_cli_argv_env_override_beats_the_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_CLI_AGY", '["x"]')
    assert paths.cli_argv("agy") == ["x"]
```

Also `test_cli_argv_agy_missing_everywhere_raises`: no PATH hit, `LOCALAPPDATA` points at an empty folder → `FileNotFoundError` whose message contains `agy not found on PATH`.

- [ ] **Step 2: Run them to see them fail**

Run: `py -3 -m pytest tests/test_paths_identity.py -q -k "agy or adapter_cli"`
Expected: FAIL (`adapter_cli` missing; fallback not tried).

- [ ] **Step 3: Implement** `adapter_cli` and the fallback in `paths.py`. If monkeypatching `os.name` breaks `shutil.which` on POSIX CI, make the fallback read a module-level `_windows()` helper instead and patch that.

- [ ] **Step 4: Run the file**

Run: `py -3 -m pytest tests/test_paths_identity.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/fleetlib/paths.py tests/test_paths_identity.py
git commit -m "feat: find agy by adapter name, with the Windows install folder as a fallback"
```

---

### Task 3: Fixtures and a fake `agy`

**Files:**
- Create: `tests/tools/probe_agy_acp.py` (records fixtures from the real `agy`; no prompt, no quota)
- Create: `tests/fixtures/antigravity/initialize.json`, `session_new.json`, `configs.json`, `usage.json`, `mcp_list.txt`, `version.txt`
- Create: `tests/stubs/fake_agy.py`
- Test: `tests/test_fake_agy.py` (new; checks the fake itself)

**Interfaces:**
- Fixture formats (Tasks 4 and 6 read them):
  - `initialize.json`, `session_new.json`: the bare `result` objects of those requests.
  - `configs.json`: `{"<model id>": <result of session/set_config_option {configId: "model", value: id}>}` for every model option.
  - `usage.json`: the stdout of `agy usage --json`, as is.
  - `mcp_list.txt`: the text of `agy mcp list` (header line plus one row per server). Write it by hand in the recorded format with one neutral row, `example-server  stdio  enabled  npx example-mcp`, rather than the user's real servers.
  - `version.txt`: the stdout of `agy --version`.
- `fake_agy.py` CLI (`FLEET_CLI_AGY='["<python>", "tests/stubs/fake_agy.py"]'`):
  - `--version` → `version.txt`; `usage --json` → `usage.json`; `mcp list` → `mcp_list.txt` (or the file named by `FAKE_AGY_MCP_LIST`).
  - `acp` → an ACP agent on stdio:
    - `initialize` → `initialize.json`. `session/new` → `session_new.json` (its recorded `sessionId`). `session/resume` → `session_new.json` with the requested `sessionId`. `session/close` → `{}`. Other methods → -32601.
    - `session/set_config_option`: `model` with a value not in the model option → -32602 `"Unknown model ID: <value>"`; otherwise answer `configs.json[value]` (its `thought_level` is the model's default), then send a `config_option_update` notification with the same `configOptions`. `thought_level` with a value the current model's `thought_level` option lacks (or when the model has none) → -32602 `"Invalid params"`; otherwise answer the current options with that `currentValue`.
    - `session/prompt` runs the next scripted prompt (the last repeats). Default stream, in order: `agent_thought_chunk` (messageId `step-1`); `tool_call` (`toolCallId` `call_1`, `title` `"MCP Tool echo"`, `kind` `"execute"`, `status` `"in_progress"`); a `session/request_permission` request with options `allow`/`allow_once` and `deny`/`reject_once`, awaiting the answer; `tool_call_update` `completed` when the answer selected an allow option, else `failed`; `agent_message_chunk`s `"ALL "` and `"DONE"` (messageId `step-3`); a `usage_update`; then the result `{"stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 50, "cachedWriteTokens": 0, "thoughtTokens": 7, "totalTokens": 170}}`.
    - The JSON shape of each update copies the spike's recordings (see the Shapes block below).
    - `session/cancel` (notification) ends the running prompt: `tool_call_update` `failed`, then result `{"stopReason": "cancelled", "usage": {...same}}`. With nothing running it is ignored.
    - A `session/prompt` arriving while one runs makes the running one return at once with `end_turn` (its usage), and the new one runs its own stream (as Antigravity does on a steer).
  - `FAKE_AGY_SCRIPT=<json file>`: `{"prompts": [<prompt>, ...]}` with optional keys per prompt: `"final": "<text>"` (replaces `"ALL DONE"`, still sent as two chunks split in the middle); `"hold": true` (after the permission answer, wait for a cancel or a newer prompt before going on); `"no_permission": true`; `"permission_options": [...]`; `"error": {"code", "message"}` (answer with this error, stream nothing); `"die": true` (exit 3 right after the `tool_call`).
  - `FAKE_AGY_FAIL=<method>` answers that method with `FAKE_AGY_ERROR` (JSON `{code, message}`; default `{"code": -32000, "message": "<method> failed"}`).
  - `FAKE_AGY_LOG=<file>`: one JSON line per client request (`{method, params, cwd}`), notification (same plus `"notification": true`) and answer to a server request (`{response, result, error}`), as `fake_acp_agent.py` writes them.
  - `FAKE_AGY_ENV_LOG=<file>`: one line per `acp` start: `{argv, fleet: {FLEET_* values}, auto_update: <AGY_CLI_DISABLE_AUTO_UPDATE or null>}`.

Shapes (from `<scratchpad>/agy-spike/events.jsonl`; every one is a `session/update` with `{"sessionId", "update": {...}}`):

```json
{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ALL "}, "messageId": "step-3"}
{"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Thinking."}, "messageId": "step-1"}
{"sessionUpdate": "tool_call", "toolCallId": "call_1", "name": "call_mcp_tool", "status": "in_progress", "kind": "execute", "title": "MCP Tool echo"}
{"sessionUpdate": "tool_call_update", "toolCallId": "call_1", "name": "call_mcp_tool", "status": "completed", "kind": "execute", "title": "MCP Tool echo"}
{"sessionUpdate": "usage_update", "used": 170, "size": 1048576, "_meta": {"antigravity": {"turnUsage": {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 50, "cachedWriteTokens": 0, "thoughtTokens": 7, "totalTokens": 170}}}}
```

The permission request is `{"sessionId", "toolCall": {"sessionUpdate": "tool_call", "toolCallId", "name", "status": "pending", "kind", "title"}, "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}, {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}`.

- [ ] **Step 1: Write `probe_agy_acp.py` and record the fixtures**

`probe_agy_acp.py --out tests/fixtures/antigravity [--agy PATH]` (default `--agy`: `paths.cli_argv("agy")`). It runs `agy --version`, `agy usage --json`, and `agy acp` in a temporary folder with `AGY_CLI_DISABLE_AUTO_UPDATE=true`. It sends `initialize` (`acp.INITIALIZE`), then `session/new` `{cwd, mcpServers: []}`, then `set_config_option` model=<id> for each model option, then `session/close`, and writes the files. Scrub before writing: emails → `<EMAIL>`, the user's home path (both slash styles, JSON-escaped too) → `<HOME>`. It sends no `session/prompt`.

Run: `py -3 tests/tools/probe_agy_acp.py --out tests/fixtures/antigravity`
Expected: the six files exist; `configs.json` has eight models; `grep -ri "$USERNAME\|@gmail" tests/fixtures/antigravity` prints nothing.

- [ ] **Step 2: Write the failing fake tests** in `tests/test_fake_agy.py`. Drive the fake with `fleetlib.jsonrpc.spawn_peer(..., framing="lines")` and check:
  - `test_fake_agy_set_model_resets_thought_level`: after `set_config_option` model=`claude-opus-5-5`, `thought_level` is `medium` with options `low, medium, high`; model=`gemini-pro-orchestrator` has no `thought_level` option.
  - `test_fake_agy_unknown_model`: model=`no-such-model` → `RpcError` code -32602, message `"Unknown model ID: no-such-model"`.
  - `test_fake_agy_second_prompt_ends_the_first_with_end_turn`: with `{"prompts": [{"hold": true}, {"final": "SECOND"}]}`, the first `session/prompt` returns `{"stopReason": "end_turn", ...}` once the second is sent, and the second returns `end_turn` after its `"SEC"`/`"OND"` chunks.
  - `test_fake_agy_cancel`: with `{"prompts": [{"hold": true}]}`, `session/cancel` → the prompt returns `stopReason` `"cancelled"`.

- [ ] **Step 3: Run them to see them fail**

Run: `py -3 -m pytest tests/test_fake_agy.py -q`
Expected: FAIL (`fake_agy.py` missing).

- [ ] **Step 4: Write `tests/stubs/fake_agy.py`** to the CLI above. It is standard-library only, with a module docstring documenting the CLI and env the way `fake_acp_agent.py` does.

- [ ] **Step 5: Run them**

Run: `py -3 -m pytest tests/test_fake_agy.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add tests/tools/probe_agy_acp.py tests/fixtures/antigravity tests/stubs/fake_agy.py tests/test_fake_agy.py
git commit -m "test: Antigravity fixtures (recorded without a prompt) and a scripted fake agy"
```

---

### Task 4: `AntigravityDriver`

**Files:**
- Create: `skills/fleet-delegation/scripts/fleetlib/drivers/antigravity.py`
- Test: `tests/test_driver_antigravity.py` (new; fixture modelled on `grok` in `tests/test_driver_grok.py`, with `FLEET_CLI_AGY` → `fake_agy.py`, spec `name="agy-1", provider="antigravity", adapter="antigravity"`)

**Interfaces:**
- Consumes: `acp.*` (Task 1); `paths.cli_argv("agy")` (Task 2); `fake_agy.py` and its fixtures (Task 3); `ProcessDriver`, `WorkerSpec`, `OpenResult`, `DriverError`, `worker_env`.
- Produces (Task 8 relies on it):
  - `class AntigravityDriver(ProcessDriver)` with `NAME = "antigravity"`, `LABEL = "agy acp"` and the `Driver` protocol: `open() -> OpenResult`, `start_turn(text, *, model=None, effort=None) -> str` (`"turn-<12 hex>"`), `steer(text) -> bool`, `interrupt() -> None`, `set_model(model, effort) -> bool`, `close()`.
  - `classify(message: str | None, data: Any = None) -> str` — `acp.classify_text` over the message and `data["message"]` (when present), plus `"rate"` for `exhausted` (case-insensitive) — `"rate" | "auth" | "other"`.
  - `USAGE_KEYS = {"input_tokens": "inputTokens", "output_tokens": "outputTokens", "cached_input_tokens": "cachedReadTokens", "reasoning_output_tokens": "thoughtTokens", "total_tokens": "totalTokens"}`.
  - `EFFORT_ID = "thought_level"`.

Behaviour pinned by the spec (implement exactly):
- **Spawn:** `cli_argv("agy") + ["acp"]`, cwd `spec.cwd`. The env is `worker_env(os.environ, name=, supervisor=, bus_root=)` plus `AGY_CLI_DISABLE_AUTO_UPDATE="true"`. Stderr goes to `<log_dir>/agy-acp.err`. A missing CLI → `DriverError("antigravity: <the FileNotFoundError text>")`.
- **Open:** `initialize` (`acp.INITIALIZE`), then `session/new` (`acp.session_params(spec)`), or `session/resume` when `spec.resume`. Then apply `spec.model`, then `spec.effort`, via `session/set_config_option` (configId `model`, then `thought_level`). Then note the config. Mode is always `"private"`.
  - A failure of any of these tears the process down and raises `DriverError` with `kind=classify(...)` and `code`.
  - Session event: `("session", f"antigravity session {sid} (private)", session_id=sid, mode="private", watch=hint, resumed=bool(spec.resume))`, where `hint = f"fleet-run.cmd watch {name}; after fleet_handoff: agy --conversation {sid} (from {cwd}). Don't open it while fleet runs it."` `OpenResult(sid, "private", hint)`.
- **Turns:** a driver turn is every `session/prompt` this driver sent until none is outstanding (send on a thread, as Grok's `_send` does; the result comes back as a `("result", key, res, err)` queue item).
  - `start_turn` refuses while running, emits `turn_started` (text capped at 2000, `turn_id`, `model`, `effort`).
  - `steer` sends one more prompt; it returns False when no turn runs.
  - A prompt result never ends the turn while another prompt is outstanding.
  - When the last one returns: one `turn_completed` (none when every prompt of the turn failed, as with Grok: their `error` events were emitted). Its text is the last `agent_message` of the turn, `turn_id`, `status=acp.status(last stopReason)`, `user=False`, `stop_reason`, and `usage` = the sum of `acp.usage(result.usage, USAGE_KEYS)` over the turn's prompts. Then a `usage` event with the session totals.
  - A prompt that fails emits `("error", msg, kind=, code=, message=msg, raw=msg, turn_id=, user=False)`; the turn still ends when none is outstanding.
- **Messages:** `agent_message_chunk` text is buffered per `messageId`. The buffer is flushed into `("agent_message", text, turn_id=, message_id=)` when the `messageId` changes, on `agent_thought_chunk`, `tool_call` or `tool_call_update`, and when a prompt returns.
- **Tools:** one `("tool", title or kind or "tool", turn_id=, item_type=kind or "tool", status=)` per `toolCallId`, when it first reaches `completed` or `failed`.
- **Config notes:** `config_option_update` and every `set_config_option` result go through `acp.note_config(res, EFFORT_ID)`, and the driver also keeps the current model's `thought_level` option values (None when the option is absent).
- **Effort rules in `_apply(model, effort)`** (used by open, `start_turn` and `set_model`):
  - An explicit effort the current model lacks fails (`DriverError` from `start_turn`; `False` plus `("system", "antigravity could not set thought_level to <x>", code=)` from `set_model`).
  - After a model change with no explicit effort, the previous effort is re-applied when the new model's levels include it. Otherwise it is dropped: `self._effort` becomes the new model's current level (or None), with `("system", f"effort {old} dropped: {model} takes {', '.join(levels)}" | f"effort {old} dropped: {model} takes no effort", effort_dropped=old, model=model)`.
- **Permissions:** `session/request_permission` → `acp.answer_permission`; its event is queued and emitted with the running turn's id. Any other agent request → `("system", f"antigravity asked for {method}; fleet workers don't answer it", method=method)` and an error answer.
- **interrupt:** while a turn runs, notify `session/cancel` `{sessionId}`; otherwise nothing.
- **close:** `_on_close` sends `session/close` (timeout 5 s) while the connection is up; `ProcessDriver` does the rest.
- `session_info_update`, `usage_update` and `available_commands_update` emit nothing (ruling: usage comes from prompt results only, so nothing is counted twice; the title is not used by fleet).

- [ ] **Step 1: Write the failing tests** in `tests/test_driver_antigravity.py` (one test per line; `FIX_SESSION` is `session_new.json`'s `sessionId`):
  - `test_open_and_first_turn_completes`: `open()` → `mode == "private"`, `session_id == FIX_SESSION`, `watch_hint` equals the hint string above. `start_turn("hi")` → `turn_completed` text `"ALL DONE"`, `status "completed"`, `user False`. `agent_message` texts include `"ALL DONE"`. A `tool` event `"MCP Tool echo"` has status `completed`. A `system` event has `outcome == "selected"` and `option_id == "allow"`. The usage event has `input_tokens == 100`, `reasoning_output_tokens == 7`, `cached_input_tokens == 50`, `total_tokens == 170`. The `initialize` params equal `acp.INITIALIZE`.
  - `test_spawn_env_and_argv`: the env log shows `argv[-1] == "acp"`, `auto_update == "true"`, `fleet["FLEET_ROLE"] == "worker"` and `fleet["FLEET_AGENT"] == "agy-1"`.
  - `test_mcp_injection_shape`: the `session/new` params equal `acp.session_params(spec)`.
  - `test_open_applies_model_then_effort`: spec `model="claude-opus-5-5", effort="low"` → the `set_config_option` requests are `[("model", "claude-opus-5-5"), ("thought_level", "low")]` in that order. `turn_started` data has `model == "claude-opus-5-5"` and `effort == "low"`.
  - `test_open_unknown_model_raises_and_cleans_up`: spec `model="no-such-model"` → `DriverError` with `kind == "other"` and `code == -32602`. `d.alive` is False.
  - `test_open_auth_error_is_auth`: `FAKE_AGY_FAIL=session/new`, `FAKE_AGY_ERROR={"code": -32000, "message": "Authentication required"}` → `DriverError.kind == "auth"`.
  - `test_resume_uses_session_resume_and_reapplies_config`: spec `resume="sid-9", model="gemini-4-carbon", effort="medium"` → one `session/resume` with `sessionId "sid-9"` and no `session/new`. Both config ids are set after it. `OpenResult.session_id == "sid-9"`. The session event has `resumed True`.
  - `test_steer_completes_once`: script `[{"hold": true}, {"final": "FIRST SECOND"}]`. `start_turn`, wait for the `tool` event, `steer("also SECOND")` → True. Exactly one `turn_completed`, with text `"FIRST SECOND"` and usage `input_tokens == 200` (two prompts). `d.running` stays True between the first prompt's result and the second's.
  - `test_steer_without_a_turn_returns_false`.
  - `test_interrupt_ends_the_turn_interrupted`: script `[{"hold": true}]`. `interrupt()` → a `session/cancel` notification is logged; `turn_completed` has `status "interrupted"` and `stop_reason "cancelled"`; the tool event status is `failed`.
  - `test_start_turn_refused_while_running` → `DriverError`.
  - `test_set_model_and_effort_apply_at_once`: idle `set_model("gemini-4-hydrogen", "xhigh")` → True; both requests logged.
  - `test_set_model_to_a_model_without_the_effort_drops_it`: open with `model="gemini-4-neon", effort="xhigh"`, then `set_model("claude-sonnet-5-5", None)` → True, no `thought_level` request after the model one, and a system event with `effort_dropped == "xhigh"` whose text is `"effort xhigh dropped: claude-sonnet-5-5 takes low, medium, high"`. A later `turn_started` has `effort == "medium"`. Then `set_model("gemini-pro-orchestrator", None)` → text `"effort medium dropped: gemini-pro-orchestrator takes no effort"`.
  - `test_set_model_reapplies_an_effort_the_new_model_takes`: open `model="gemini-4-neon", effort="low"`; `set_model("gemini-4-carbon", None)` → a `thought_level` `low` request follows the model request.
  - `test_explicit_effort_the_model_lacks_fails`: open `model="gemini-pro-orchestrator"`; `set_model(None, "low")` → False plus a system event `"antigravity could not set thought_level to low"`.
  - `test_permission_without_allow_once_is_cancelled`: script `[{"permission_options": [{"optionId": "a", "kind": "allow_always"}]}]` → the logged answer is `{"outcome": {"outcome": "cancelled"}}`, and the tool ends `failed`.
  - `test_prompt_error_is_classified`: script `[{"error": {"code": -32000, "message": "Quota exhausted for Gemini Models"}}]` → an `error` event with `kind "rate"`, and the turn ends (no `turn_completed`, `d.running` False).
  - `test_death_mid_turn`: script `[{"die": true}]` → an `error` event with `exited True`; `d.alive` False.
  - `test_close_is_idempotent_and_sends_session_close`: `session/close` is logged once; a second `close()` is a no-op.
  - `test_classify`: `classify("Authentication required") == "auth"`, `classify("RESOURCE_EXHAUSTED") == "rate"`, `classify("Unknown model ID: x") == "other"`.

- [ ] **Step 2: Run them to see them fail**

Run: `py -3 -m pytest tests/test_driver_antigravity.py -q`
Expected: FAIL (`ModuleNotFoundError: fleetlib.drivers.antigravity`).

- [ ] **Step 3: Implement `drivers/antigravity.py`** to the behaviour above. Use `GrokDriver` as the model for the lock discipline (`_api` lock around start_turn/steer/set_model; reader-thread callbacks only enqueue), but none of its queue, prompt-id or foreign-turn logic. Open the module with a docstring stating the turn rule, the effort rules and the WATCH reasoning (no live join), as `grok.py` does.

- [ ] **Step 4: Run the driver tests, then the whole suite**

Run: `py -3 -m pytest tests/test_driver_antigravity.py -q` then `py -3 -m pytest tests/ -q`
Expected: PASS both. Repeat the driver file 5 times (`for i in 1 2 3 4 5; do py -3 -m pytest tests/test_driver_antigravity.py -q || break; done`) to shake out timing flakes.

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/fleetlib/drivers/antigravity.py tests/test_driver_antigravity.py
git commit -m "feat: Antigravity live driver over agy acp"
```

---

### Task 5: Selection — per-model efforts, models without effort, registry efforts dropped

**Files:**
- Modify: `skills/fleet-delegation/scripts/fleetlib/selection.py` (`validate`)
- Test: `tests/test_selection.py`

**Interfaces:**
- Consumes: snapshot model entries `{"id", "efforts", "default_effort", ...}`, optionally `"no_effort": True` (Task 6 writes them).
- Produces: `validate(choice, snapshot, *, harness) -> list[str]`, unchanged in signature, with new rules:
  - Effort from `"user"`, model entry `no_effort`: error `f"model '{id}' takes no effort. Models that take one: {', '.join(ids with efforts)}"`.
  - Effort from `"user"` not in a non-empty `efforts`: today's error, unchanged.
  - Effort whose `effort_source` starts with `"registry:"` that the target lacks (not in `efforts`, or `no_effort`): no error. `choice.effort = ""`, `choice.effort_source = "cli default"`, and the warning `f"effort '{e}' ({source}) dropped: {id} " + (f"takes {', '.join(efforts)}" if efforts else "takes no effort") + "; the model's own default applies"`.
  - Empty `efforts` without `no_effort` still means "unknown, don't check".

- [ ] **Step 1: Write the failing tests**

```python
def test_validate_effort_for_a_model_that_takes_none_is_an_error():
    s = snap(dict(model("gemini-pro-orchestrator"), no_effort=True), model("gemini-4-neon", ["low", "high"]))
    errs = validate(Choice("gemini-pro-orchestrator", "low", "user", "user", []), s, harness="antigravity")
    assert errs == ["model 'gemini-pro-orchestrator' takes no effort. Models that take one: gemini-4-neon"]

def test_validate_registry_effort_the_model_lacks_is_dropped_with_a_warning():
    s = snap(model("claude-opus-5-5", ["low", "medium", "high"], "medium"))
    c = Choice("claude-opus-5-5", "xhigh", "user", "registry:default_effort", [])
    assert validate(c, s, harness="antigravity") == []
    assert (c.effort, c.effort_source) == ("", "cli default")
    assert c.warnings == ["effort 'xhigh' (registry:default_effort) dropped: claude-opus-5-5 takes low, "
                          "medium, high; the model's own default applies"]

def test_validate_registry_effort_for_a_no_effort_model_is_dropped():
    s = snap(dict(model("gemini-pro-orchestrator"), no_effort=True))
    c = Choice("gemini-pro-orchestrator", "high", "user", "registry:effort_by_task_type", [])
    assert validate(c, s, harness="antigravity") == [] and c.effort == ""
    assert c.warnings[0].endswith("dropped: gemini-pro-orchestrator takes no effort; the model's own default applies")
```

- [ ] **Step 2: Run them to see them fail**

Run: `py -3 -m pytest tests/test_selection.py -q`
Expected: the three new tests FAIL; the rest PASS.

- [ ] **Step 3: Implement the rules in `validate`.** The module docstring gains one line on the registry-effort drop.

- [ ] **Step 4: Run it**

Run: `py -3 -m pytest tests/test_selection.py tests/test_pilot.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/fleetlib/selection.py tests/test_selection.py
git commit -m "feat: per-model effort checks; a registry effort the model lacks is dropped with a warning"
```

---

### Task 6: Inspect and recommend for Antigravity

**Files:**
- Modify: `skills/fleet-delegation/scripts/fleetlib/inspectors.py` (`BIG_THREE`, `_inspect`, new `normalize_antigravity`, `parse_agy_mcp_list`, `_agy_session`, `_inspect_antigravity`, `format_snapshot` quota and model lines)
- Modify: `skills/fleet-delegation/scripts/fleetlib/recommend.py` (`NATIVE_HARNESSES`, group-quota note)
- Test: `tests/test_inspectors.py`, `tests/test_recommend.py`

**Interfaces:**
- Consumes: Task 3 fixtures and fake; `acp.INITIALIZE`; `paths.cli_argv("agy")`; `paths.fleet_home()`.
- Produces:
  - `BIG_THREE = ("codex", "grok", "claude", "antigravity")` (the name stays). `inspect("antigravity")` is deep.
  - `normalize_antigravity(init: dict | None, session_new: dict | None, configs: dict[str, dict] | None, usage_json: str | None, mcp_text: str | None, version: str) -> dict`, a snapshot where:
    - `auth = {"logged_in": True if session_new else None, "method": "", "plan": session_new._meta.antigravity.tier.name or ""}`.
    - One model entry per `model` option, in its order: `name` is the display name; `efforts` are the `thought_level` option values from `configs[id]`; `default_effort` is that option's `currentValue`; `no_effort: True` when `configs[id]` has no `thought_level` option.
    - `default_model` is the `model` option's `currentValue` in `session_new`; `default_effort` is that model's.
    - `quota = {"groups": [{"name", "models": [ids whose display name the group description lists], "weekly_remaining_percent", "weekly_reset", "five_hour_remaining_percent", "five_hour_reset"}]}`. Percent = `round(remaining_fraction * 100, 1)`. Buckets are matched by `window` `"weekly"` / `"5h"`. A missing `reset_time` leaves out its `_reset` key.
    - `mcp_servers = parse_agy_mcp_list(mcp_text)`.
    - A source entry for each field it fills.
  - `parse_agy_mcp_list(text: str) -> list[dict]` → `[{"name", "transport", "source": "agy mcp list", "status"}]` per row after the `NAME` header.
  - `_inspect_antigravity() -> dict`: runs `agy --version`, `agy usage --json`, `agy mcp list` and `_agy_session` (initialize, session/new with no MCP servers, `set_config_option` model for each option, session/close), in the fixed scratch folder `paths.fleet_home() / "inspect" / "antigravity"` (created if missing, never deleted), all with `AGY_CLI_DISABLE_AUTO_UPDATE=true`. When `session/new` fails with an auth error, `auth.logged_in` is False. Each failure is added to `errors` (so the snapshot is not cached).
  - `format_snapshot`:
    - Quota line for groups: `"quota: " + "; ".join(f"{name}: weekly {w:g}% left" + (f" (resets {r})" if r) + f", 5h {f:g}% left" + ...)`.
    - A model with `no_effort` prints `"no effort"` (other models are printed as today).
  - `recommend.NATIVE_HARNESSES = ("codex", "grok", "claude", "antigravity")`, and `_quota_group_note(snap: dict | None, model: str) -> str | None` → `f"quota ({group}): weekly {w:g}% left, 5h {f:g}% left"` for the group listing the model (the default model when `model` is empty), else None. The note is appended to each Antigravity candidate.

- [ ] **Step 1: Write the failing tests**
  - `test_normalize_antigravity_models_efforts_and_defaults` (from the fixtures): 8 models. `gemini-4-neon` has efforts `["low","medium","high","xhigh"]` and default `high`. `claude-opus-5-5` has `["low","medium","high"]` and default `medium`. `gemini-pro-orchestrator` has `no_effort is True` and `efforts == []`. `"no_effort" not in` the neon entry. `default_model == "gemini-4-neon"`. `auth["plan"] == "Google AI Pro"`.
  - `test_normalize_antigravity_quota_groups`: two groups. The Gemini group's `models` contains the six Gemini and Orchestrator ids. The Claude group lists `claude-opus-5-5` and `claude-sonnet-5-5`, has `weekly_remaining_percent == 100.0` and no `weekly_reset` key.
  - `test_parse_agy_mcp_list`: `parse_agy_mcp_list(fixture) == [{"name": "example-server", "transport": "stdio", "source": "agy mcp list", "status": "enabled"}]`.
  - `test_inspect_antigravity_live_uses_scratch_folder_and_closes_it` (fake via `FLEET_CLI_AGY`, `HOME`/`USERPROFILE` → tmp): the log shows `session/new` with `cwd == str(<home>/.fleet/inspect/antigravity)` and `mcpServers == []`, one `set_config_option` per model, one `session/close`, no `session/prompt`; the env log shows `auto_update == "true"`; `snap["errors"] == []`.
  - `test_inspect_antigravity_not_signed_in`: `FAKE_AGY_FAIL=session/new` with -32000 `"Authentication required"` → `snap["auth"]["logged_in"] is False`, `snap["models"] == []`, `snap["errors"]` non-empty, and no cache file written.
  - `test_format_antigravity_quota_groups`: the text contains `"Gemini Models: weekly 98% left (resets "` (use the fixture's figures, whatever they are, computed in the test) and `"Claude and GPT models: weekly 100% left, 5h 100% left"`, and the orchestrator line contains `"no effort"`.
  - In `tests/test_recommend.py`, `test_antigravity_candidate_notes_its_quota_group`: registry `{"agy": {"enabled": True, "adapter": "antigravity", "access": "subscription", "default_model": "claude-opus-5-5"}}`, the snapshot from `normalize_antigravity(fixtures)` → that candidate's notes include `"quota (Claude and GPT models): weekly 100% left, 5h 100% left"`.

- [ ] **Step 2: Run them to see them fail**

Run: `py -3 -m pytest tests/test_inspectors.py tests/test_recommend.py -q`
Expected: the new tests FAIL; the existing ones PASS.

- [ ] **Step 3: Implement** the Interfaces above, modelled on `normalize_grok` / `_grok_session` / `_inspect_grok`.

- [ ] **Step 4: Run them, then the CLI**

Run: `py -3 -m pytest tests/test_inspectors.py tests/test_recommend.py -q`
Expected: PASS.
Run: `FLEET_PYTHON=py skills/fleet-delegation/scripts/fleet-run.cmd inspect antigravity --refresh`
Expected: a real snapshot with 8 models, the plan `Google AI Pro`, both quota groups and no `ERROR:` line. Then check that `agy conversations list`, run from `<HOME>/.fleet/inspect/antigravity`, is the only place any probe session shows up (spec unknown #2; note the result in the ledger for Task 9).

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/fleetlib/inspectors.py skills/fleet-delegation/scripts/fleetlib/recommend.py tests/test_inspectors.py tests/test_recommend.py
git commit -m "feat: inspect and recommend Antigravity: per-model thought levels, plan, quota groups"
```

---

### Task 7: Wiring — pilot, dispatcher, start warnings

**Files:**
- Modify: `skills/fleet-delegation/scripts/fleetlib/pilot.py` (`LIVE_ADAPTERS`, `make_driver`, the CLI check in `start_live`, the MCP-name warning)
- Modify: `skills/fleet-delegation/scripts/fleetlib/commands.py` (`_is_live` docstring; `set_model` validates an effort-only change against the worker's model)
- Modify: `skills/fleet-delegation/scripts/fleet-dispatch.sh` (lines 9 and 104: antigravity takes the live path)
- Test: `tests/test_pilot.py`, `tests/test_dispatch.sh`, `tests/test_commands.py`

**Interfaces:**
- Consumes: `AntigravityDriver` (Task 4); `paths.adapter_cli` (Task 2); the snapshot's `mcp_servers` (Task 6); `validate` (Task 5).
- Produces:
  - `LIVE_ADAPTERS = ("codex", "grok", "antigravity")`; `make_driver("antigravity", ...)` returns `AntigravityDriver`.
  - `start_live` checks `cli_argv(adapter_cli(adapter))`, keeps the inspect snapshot in a variable, and passes it to `validate`. When `adapter == "antigravity"` and a snapshot MCP server is named `fleet`, it appends the warning `"agy already has an MCP server named 'fleet' (agy mcp list); the worker's injected fleet server may clash with it"`.
  - The Grok-only plan probe in the pilot stays Grok-only.
  - `commands.set_model` validates an effort-only change against the worker's current model: it resolves with `model=model or st.model or None` for validation, but still writes only the fields the caller gave to the control file. Today an effort-only `fleet_set` is checked against the snapshot's default model, so an effort for a worker running an Orchestrator would pass validation and then fail in the driver.

- [ ] **Step 1: Write the failing tests**
  - In `tests/test_commands.py`, `test_set_effort_only_is_checked_against_the_workers_model`: modelled on `test_set_model_validates`. The worker state has `adapter "antigravity"` and `model "gemini-pro-orchestrator"`; the monkeypatched snapshot marks that model `no_effort`. `set_model(ident, name, effort="low")` returns an error containing `"takes no effort"`, and no control file is written.
  - In `tests/test_pilot.py`: add `"agy": {"enabled": True, "adapter": "antigravity", "access": "subscription", "live": True, "max_workers": 1}` to `REGISTRY`, and `FLEET_CLI_AGY` → `fake_agy.py` (plus `FAKE_AGY_LOG`) to the `live` fixture's env. Then add:
    - `test_antigravity_lifecycle`: script `{"prompts": [{"final": "agy did it"}]}` via `FAKE_AGY_SCRIPT` → `NAME agy-1`, `MODE private`, the `WATCH` line contains `agy --conversation`. IDLE; a supervisor status message contains `"agy did it"`; `stop` → DONE; the pilot is gone.
    - `test_antigravity_registry_effort_dropped_for_orchestrator`: start with `--model gemini-pro-orchestrator` while the registry entry has `"default_effort": "high"` → the start succeeds; a `WARN` line contains `dropped: gemini-pro-orchestrator takes no effort`; the fake logs no `thought_level` request.
    - `test_antigravity_mcp_name_clash_warns`: `FAKE_AGY_MCP_LIST` → a file listing a server named `fleet` → a `WARN` line with `already has an MCP server named 'fleet'`.
  - In `tests/test_dispatch.sh`: export `FLEET_CLI_AGY` (the fake) and add an `lagy` provider (`"adapter": "antigravity", "live": true`) to `LIVE_REG`. One live dispatch expects exit 0, `DISPATCHED`, `NAME lagy-1` and `MODE private`; then kill it via `live_kill`.

- [ ] **Step 2: Run them to see them fail**

Run: `py -3 -m pytest tests/test_pilot.py -q -k antigravity` and `FLEET_PYTHON=py bash tests/test_dispatch.sh`
Expected: FAIL (`adapter 'antigravity' ... has no live driver`; the dispatch takes the one-shot path).

- [ ] **Step 3: Implement** the Interfaces above.

- [ ] **Step 4: Run the full suites**

Run: `py -3 -m pytest tests/ -q` and `FLEET_PYTHON=py bash tests/test_dispatch.sh`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/fleetlib/pilot.py skills/fleet-delegation/scripts/fleetlib/commands.py skills/fleet-delegation/scripts/fleet-dispatch.sh tests/test_pilot.py tests/test_dispatch.sh tests/test_commands.py
git commit -m "feat: Antigravity is a live adapter: pilot, dispatcher and start warnings"
```

---

### Task 8: One-shot adapter, example registry and docs

**Files:**
- Modify: `skills/fleet-delegation/scripts/adapters/antigravity.sh` (notes; `--effort`)
- Modify: `skills/fleet-delegation/config/providers.example.json` (the `antigravity` entry)
- Modify: `skills/fleet-delegation/SKILL.md`, `README.md` (live-workers section and its table), `skills/fleet-delegation/references/providers-guide.md`, `commands/fleet-init.md`, `CHANGELOG.md` (`[Unreleased]`)
- Test: `tests/test_adapter_patterns.py`

**Interfaces:**
- Consumes: everything above (docs describe it).
- Produces:
  - `antigravity.sh` adds `[[ -n "$effort" ]] && CMD+=(--effort "$effort")`. Its notes say `--output-format json|stream-json` and `--conversation <id>` exist (1.5.x). The one-shot path keeps plain-text output and `ADAPTER_SUPPORTS_RESUME="no"` (ruling: JSON output would need a new parse_events format, which is beyond "small"; live workers cover resume). The notes point to the live worker for steering and resume.
  - Example entry: `"live": true`, `"default_effort": ""`, `"access": "subscription"`. Strengths and weaknesses are true for 1.5.32 (live worker via `agy acp` with model and thought level; no live join, pick up only after `fleet_handoff`; quota per model group). The notes name `AGY_CLI_DISABLE_AUTO_UPDATE` and the install folder fallback.
  - `/fleet-init` (`commands/fleet-init.md`): its "Live workers" step covers Antigravity like Codex and Grok. If `agy` is present and there is no `antigravity` entry, add one with `"adapter": "antigravity"` and `"live": true`; ask for `default_effort` from the inspected levels; never pick one; show the diff and write only on yes.
  - README: the live-workers table gains an Antigravity row (start, steer, message, model and thought level, inspect; pick up after `fleet_handoff` with `agy --conversation <id>`; no live join, and the desktop app can't see CLI conversations). The live-verified versions callout gains a line, left as `TODO(Task 9)` for Task 9 to fill.

- [ ] **Step 1: Write the failing test** in `tests/test_adapter_patterns.py`: `test_antigravity_adapter_passes_effort`. Source `antigravity.sh` in bash (`paths.find_bash()`; skip if None), call `adapter_build_cmd gemini-4-neon high "$PWD" "" <brief file>`, print `"${CMD[@]}"` one per line, and assert that `--effort` is followed by `high` and `--model` by `gemini-4-neon`.

- [ ] **Step 2: Run it to see it fail**

Run: `py -3 -m pytest tests/test_adapter_patterns.py -q -k effort`
Expected: FAIL (no `--effort`).

- [ ] **Step 3: Make the adapter, example registry and doc changes** listed above. Run `py -3 skills/fleet-delegation/scripts/registry.py validate` against the example (`FLEET_PROVIDERS=skills/fleet-delegation/config/providers.example.json`).

- [ ] **Step 4: Run the suites**

Run: `py -3 -m pytest tests/ -q` and `FLEET_PYTHON=py bash tests/test_dispatch.sh`
Expected: PASS; `registry.py validate` prints no problems.

- [ ] **Step 5: Commit**

```bash
git add skills/fleet-delegation/scripts/adapters/antigravity.sh skills/fleet-delegation/config/providers.example.json skills/fleet-delegation/SKILL.md README.md skills/fleet-delegation/references/providers-guide.md commands/fleet-init.md CHANGELOG.md tests/test_adapter_patterns.py
git commit -m "docs: Antigravity live workers; one-shot adapter passes --effort"
```

---

### Task 9: Live check on this machine (main session, with the user)

Needs the real `agy` (Google AI Pro), the user's yes for the registry change, and a little Antigravity quota. Not for a subagent.

**Files:**
- Modify: `README.md` (fill the `TODO(Task 9)` callout line), `docs/superpowers/specs/2026-12-16-antigravity-live-spike-findings.md` (append "Build-time findings" for unknowns 1, 2, 3 and 5)
- Possibly modify: `fleetlib/drivers/antigravity.py` `classify` (if a real error text is not classified right; add its test to Task 4's file)
- User's `~/.fleet/providers.json` (only after the user's yes)

- [ ] **Step 1: Show the registry diff and wait for yes.** It adds `antigravity` (`"adapter": "antigravity"`, `"live": true`, `"enabled": true`, `"access": "subscription"`, `"max_workers": 1`, `"default_effort"`: the user's choice from the inspected levels, never picked for them). Write it only on yes, then run `registry.py validate`.
- [ ] **Step 2: Start a worker on a Gemini model with a thought level** (`fleet_start`, `--model gemini-4-hydrogen --effort low`, a tiny brief that calls `fleet_who` and replies). Expected: `MODE private`, the WATCH line as in the spec, IDLE with the reply, and the worker's `fleet_send` to the supervisor arrives.
- [ ] **Step 3: Steer, interrupt and set.** Send a message mid-turn (steered, one turn completes). Interrupt a long turn (`INTERRUPTED`/idle). `fleet_set` the model to `claude-sonnet-5-5` while it has effort `xhigh` → the effort-dropped system note.
- [ ] **Step 4: Claude via Antigravity and peer messaging.** Start a second worker on `claude-opus-5-5`; have it `fleet_ask` a live Codex worker (or the reverse) and confirm the answer.
- [ ] **Step 5: Handoff.** `fleet_handoff` the first worker, then run `agy --conversation <id>` from its folder in the Terminal panel and confirm the history is there and coherent.
- [ ] **Step 6: Unknowns.**
  - #1: try to capture a real quota or auth error text. If none occurs naturally, record "not seen" rather than forcing one.
  - #2: `agy conversations list` in the inspect scratch folder and in the worker folders.
  - #3: whether model and effort survived a resume (`fleet_start --resume`).
  - #5: `agy --version` before and after the session, unchanged with auto-update disabled.
  - Write the results to the findings doc and fill the README callout ("live-verified on agy 1.5.32, Google AI Pro, Windows 11, 2026-12-..").
- [ ] **Step 7: Full suites, then commit**

Run: `py -3 -m pytest tests/ -q` and `FLEET_PYTHON=py bash tests/test_dispatch.sh`
Expected: PASS.

```bash
git add README.md docs/superpowers/specs/2026-12-16-antigravity-live-spike-findings.md
git commit -m "docs: Antigravity live check results"
```
