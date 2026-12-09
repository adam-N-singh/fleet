"""Grok Build live driver: one Grok session driven over ACP (JSON-RPC on stdio).

Shared mode (the default): `grok agent --leader stdio`, so the session lives on
the Grok leader and shows up in `grok dashboard`. If the leader can't be used
(the spawn, `initialize` or `session/new|resume` fails), or
FLEET_GROK_MODE=private, a private `grok agent --no-leader stdio` runs the
session instead.

The session gets the fleet MCP server injected with the worker's identity:
Grok starts MCP servers with a bare environment plus the entry's own env list
(finding #6). Model and effort are session settings (`session/set_config_option`,
finding #4): once set they stay for later turns. Permission requests get the
allow-once option, as `--always-approve` would, never allow-always (R18).

Turns. Grok can't steer a running prompt: a prompt sent while one runs is
queued and runs right after it (finding #3). So a driver turn is every prompt
this driver sent until the last of them returns: `steer` sends one more, and
one `turn_completed` (the final message of the last prompt to finish) follows
when none is outstanding (R15). `start_turn` returns a driver-local turn id
("turn-..."): Grok picks prompt ids itself and announces them only after the
prompt is sent, so events carry Grok's id as data.prompt_id. A prompt Grok runs
that this driver never sent (someone typed into the session) is a `user_turn`
(finding #7).
"""
from __future__ import annotations

import itertools
import os
import queue
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..inspectors import CLIENT_VERSION
from ..jsonrpc import PEER_CLOSED, RpcError, kill_tree, spawn_peer
from ..paths import cli_argv
from .base import DriverError, OpenResult, WorkerSpec, worker_env

RPC_TIMEOUT = 60.0      # initialize, session/new, session/resume
CONFIG_TIMEOUT = 30.0   # session/set_config_option
SEND_TIMEOUT = 30.0     # writing a session/prompt to the agent (its answer has no timeout)
CLOSE_TIMEOUT = 5.0     # session/close when the driver closes
EXIT_GRACE = 2.0        # after the connection ends, how long to wait for the exit code
SESSION_HELD = -32600   # session/resume of a session another client holds (finding #2)
TEXT_CAP = 2000         # longest turn input copied into a turn_started event

# No rate or auth failure was recorded live (findings, "Errors"): classify by text.
RATE_RE = re.compile(r"rate.?limit|quota|usage limit|too many requests|\b429\b", re.I)
AUTH_RE = re.compile(r"authenticat|unauthori[sz]ed|not logged in|log ?in|subscription", re.I)

INITIALIZE = {"protocolVersion": 1,
              "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
              "clientInfo": {"name": "fleet", "version": CLIENT_VERSION}}

# turn_completed.usage -> the fleet's usage keys (the same as Codex's)
USAGE_KEYS = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
              "cached_input_tokens": "cachedReadTokens", "reasoning_output_tokens": "reasoningTokens",
              "total_tokens": "totalTokens"}


def classify(message: str | None) -> str:
    """A JSON-RPC error message -> error kind: rate | auth | other. Rate wins
    when both match ("usage limit of your subscription")."""
    text = message or ""
    if RATE_RE.search(text):
        return "rate"
    if AUTH_RE.search(text):
        return "auth"
    return "other"


def _usage(u: Any) -> dict[str, int]:
    if not isinstance(u, dict):
        return {}
    return {k: u[v] for k, v in USAGE_KEYS.items() if isinstance(u.get(v), int)}


def _status(stop_reason: Any) -> str:
    return "interrupted" if stop_reason == "cancelled" else "completed"


class _LeaderUnusable(Exception):
    """Shared mode failed in a way a private agent may not: fall back."""


class _Prompt:
    __slots__ = ("key", "text", "gid")

    def __init__(self, key: int, text: str):
        self.key = key
        self.text = text
        self.gid: str | None = None   # Grok's prompt id, once announced


class GrokDriver:
    """Driver (see base.Driver) for one Grok session. `emit` has the signature
    of EventLog.emit; `log_dir` receives the agent's stderr and the driver's own
    diagnostics (a temporary directory when None)."""

    def __init__(self, spec: WorkerSpec, emit: Callable[..., dict], *, log_dir: str | Path | None = None):
        self.spec = spec
        self._emit_fn = emit
        self._log_dir = Path(log_dir) if log_dir else Path(tempfile.mkdtemp(prefix="fleet-grok-"))
        self._lock = threading.RLock()       # driver state, and the order of emitted events
        self._api = threading.Lock()         # one start_turn / steer / set_model at a time
        self._close_lock = threading.Lock()
        self._proc = None
        self._peer = None
        self._gen = 0                        # which connection attempt the callbacks belong to
        self._mode: str | None = None
        self._session_id: str | None = None
        self._model, self._effort = spec.model, spec.effort
        self._opened = self._dead = self._closed = False
        self._keys = itertools.count(1)
        self._turn: str | None = None        # our running turn (driver-local id)
        self._turn_prompts: list[_Prompt] = []
        self._outstanding: dict[int, _Prompt] = {}   # our prompts whose session/prompt hasn't returned
        self._ours: dict[str, _Prompt] = {}  # Grok prompt id -> our prompt
        self._foreign: set[str] = set()      # prompt ids another client sent
        self._foreign_running: set[str] = set()
        self._entry_text: dict[str, str] = {}   # prompt id -> its text, from the queue
        self._running_id: str | None = None  # the queue's runningPromptId
        self._streaming: str | None = None   # prompt id of the latest streamed update
        self._seg: dict[str, list[str]] = {}    # prompt id -> chunks of the message being streamed
        self._last_msg: dict[str, str] = {}     # prompt id -> its latest finished message
        self._ended: set[str] = set()        # our prompt ids whose turn_completed arrived
        self._last: tuple[str, Any] | None = None   # (prompt id, stop reason) of our latest finished prompt
        self._tools: dict[str, dict] = {}    # toolCallId -> {title, kind, done}
        self._turn_usage: dict[str, int] = {}
        self._tokens: dict[str, int] = {}    # session totals
        self._cancel_wanted = False
        self._cancel_sent: set[str] = set()
        self._queue: queue.Queue = queue.Queue()
        self._workers: list[threading.Thread] = []

    # -- Driver API ----------------------------------------------------------------

    @property
    def alive(self) -> bool:
        proc, peer = self._proc, self._peer
        return (self._opened and not self._dead and not self._closed and proc is not None
                and proc.poll() is None and not peer.closed)

    @property
    def running(self) -> bool:
        return (self._turn is not None or bool(self._foreign_running)) and self.alive

    def open(self) -> OpenResult:
        with self._lock:
            if self._opened or self._closed:
                raise DriverError("grok driver already opened")
            try:
                argv = cli_argv("grok")
            except (ValueError, FileNotFoundError) as e:
                raise DriverError(f"grok: {e}") from e
            mode = "private" if os.environ.get("FLEET_GROK_MODE", "").strip().lower() == "private" else "shared"
            if mode == "shared":
                try:
                    self._start(argv, "--leader", shared=True)
                except _LeaderUnusable as e:
                    self._diag(f"shared mode failed: {e}")
                    self._emit("system", f"grok leader unavailable ({e}); running a private grok agent instead",
                               fallback="private")
                    mode = "private"
            if mode == "private":
                self._start(argv, "--no-leader", shared=False)
            self._mode = mode
            sid = self._session_id
            self._opened = True
            for target in (self._process, self._watch):
                t = threading.Thread(target=target, name=f"grok-{self.spec.name}-{target.__name__}", daemon=True)
                t.start()
                self._workers.append(t)
            if mode == "shared":
                hint = f"visible in grok dashboard (session {sid})"
            else:
                hint = f"fleet-run.cmd watch {self.spec.name}; afterwards: grok -r {sid}"
            self._emit("session", f"grok session {sid} ({mode})", session_id=sid, mode=mode, watch=hint,
                       resumed=bool(self.spec.resume))
            return OpenResult(session_id=sid, mode=mode, watch_hint=hint)

    def start_turn(self, text: str, *, model: str | None = None, effort: str | None = None) -> str:
        """Returns a driver-local turn id; Grok's prompt ids are data.prompt_id."""
        with self._api:
            self._check_idle()
            failed = self._apply(model, effort)
            if failed:
                what, e = failed
                raise DriverError(f"grok could not {what}", kind=classify(e.message), code=e.code)
            with self._lock:
                self._check_idle()
                tid = f"turn-{uuid.uuid4().hex[:12]}"
                self._turn, self._turn_prompts, self._last, self._turn_usage = tid, [], None, {}
                self._cancel_wanted = False
                self._cancel_sent.clear()
                if self._send(text) is None:
                    self._turn = None
                    raise DriverError("grok session/prompt could not be sent")
                self._emit("turn_started", text[:TEXT_CAP], turn_id=tid, model=self._model, effort=self._effort)
                return tid

    def steer(self, text: str) -> bool:
        """Queue text as one more prompt of the running turn; Grok runs it right
        after the current prompt (finding #3). True once it has been sent."""
        with self._api, self._lock:
            if self._turn is None or not self.alive:
                return False
            if self._send(text) is None:
                self._emit("system", "grok session/prompt (steer) could not be sent", turn_id=self._turn)
                return False
            return True

    def interrupt(self) -> None:
        """Cancel the running prompt, and each queued prompt of ours as it starts."""
        with self._lock:
            if self._turn is None or not self.alive:
                return
            self._cancel_wanted = True
            rid = self._running_id
            if rid is not None and rid not in self._ours:
                return   # another client's prompt runs: ours are cancelled when they start
            if rid is not None:
                self._cancel_sent.add(rid)
            self._cancel()

    def set_model(self, model: str | None, effort: str | None) -> bool:
        """Applies at once: Grok keeps both per session, for every later turn."""
        with self._api:
            if not self.alive:
                return False
            failed = self._apply(model, effort)
            if failed:
                what, e = failed
                self._emit("system", f"grok could not {what}", code=e.code)
                return False
            return True

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(("stop",))
        peer, sid = self._peer, self._session_id
        if peer is not None and sid and not peer.closed and not self._dead:
            try:
                peer.request("session/close", {"sessionId": sid}, timeout=CLOSE_TIMEOUT)
            except RpcError:
                pass
        self._teardown()
        for t in self._workers:
            if t is not threading.current_thread():
                t.join(1.0)

    # -- connecting ----------------------------------------------------------------

    def _start(self, argv: list[str], flag: str, *, shared: bool) -> None:
        """Spawn the agent, initialize, open (or resume) the session and apply
        the spec's model and effort. Raises _LeaderUnusable (shared mode, worth
        a private retry) or DriverError."""
        what = f"`grok agent {flag} stdio`"

        def fail(why: str) -> None:
            if shared:
                raise _LeaderUnusable(why)
            raise DriverError(f"grok: {why}")

        self._gen += 1
        gen = self._gen

        def on_notification(method: str, params: dict) -> None:
            # Reader thread: never block here, never call request() from here.
            if gen == self._gen:
                self._queue.put(("n", method, params))

        def on_request(method: str, params: dict) -> Any:
            if gen != self._gen:
                raise RuntimeError("stale connection")
            return self._on_request(method, params)

        env = worker_env(os.environ, name=self.spec.name, supervisor=self.spec.supervisor,
                         bus_root=self.spec.bus_root)
        try:
            proc, peer = spawn_peer(argv + ["agent", flag, "stdio"], cwd=self.spec.cwd, env=env,
                                    stderr_path=self._log_dir / "grok-agent.err",
                                    on_notification=on_notification, on_request=on_request, framing="lines")
        except OSError as e:
            fail(f"{what} did not start: {e}")
        self._proc, self._peer = proc, peer
        peer.start()
        try:
            peer.request("initialize", INITIALIZE, timeout=RPC_TIMEOUT)
        except RpcError as e:
            self._teardown()
            fail(f"{what}: initialize failed: {e.message}")
        method = "session/resume" if self.spec.resume else "session/new"
        try:
            res = peer.request(method, self._session_params(), timeout=RPC_TIMEOUT)
        except RpcError as e:
            self._teardown()
            kind = classify(e.message)
            if self.spec.resume and e.code == SESSION_HELD:
                raise DriverError(f"grok {method} failed: another client holds session {self.spec.resume} "
                                  f"({e.message})", code=e.code) from e
            if shared and kind == "other":
                raise _LeaderUnusable(f"{method} failed: {e.message}") from e
            raise DriverError(f"grok {method} failed: {e.message}", kind=kind, code=e.code) from e
        res = res if isinstance(res, dict) else {}
        sid = res.get("sessionId") or self.spec.resume
        if not sid:
            self._teardown()
            fail(f"{method} returned no session id")
        self._session_id = sid
        self._note_config(res)
        failed = self._apply(self.spec.model, self.spec.effort)
        if failed:
            self._teardown()
            what_failed, e = failed
            raise DriverError(f"grok could not {what_failed}", kind=classify(e.message), code=e.code)

    def _session_params(self) -> dict:
        s = self.spec
        identity = (("FLEET_ROLE", "worker"), ("FLEET_AGENT", s.name), ("FLEET_SUPERVISOR", s.supervisor),
                    ("FLEET_BUS", s.bus_root))
        params: dict[str, Any] = {"cwd": s.cwd, "mcpServers": [{
            "name": "fleet",
            "command": s.python,
            "args": [s.fleet_py, "mcp"],
            "env": [{"name": k, "value": v} for k, v in identity],   # a name/value list, as recorded
        }]}
        if s.resume:
            params = {"sessionId": s.resume, **params}
        return params

    def _apply(self, model: str | None, effort: str | None) -> tuple[str, RpcError] | None:
        """Set the model, then the effort (each only when given). None when
        both took; else what failed and its error."""
        for config_id, value in (("model", model), ("reasoning_effort", effort)):
            if not value:
                continue
            try:
                res = self._peer.request("session/set_config_option", {
                    "sessionId": self._session_id, "configId": config_id, "value": value}, timeout=CONFIG_TIMEOUT)
            except RpcError as e:
                return f"set {config_id} to {value}: {e.message}", e
            with self._lock:
                if config_id == "model":
                    self._model = value
                else:
                    self._effort = value
                self._note_config(res)
        return None

    def _note_config(self, res: Any) -> None:
        """The current model and effort from a result's configOptions."""
        opts = res.get("configOptions") if isinstance(res, dict) else None
        for opt in opts or []:
            if isinstance(opt, dict) and isinstance(opt.get("currentValue"), str):
                if opt.get("id") == "model":
                    self._model = opt["currentValue"]
                elif opt.get("id") == "reasoning_effort":
                    self._effort = opt["currentValue"]

    def _check_idle(self) -> None:
        with self._lock:
            if not self.alive:
                raise DriverError("grok session is not open")
            if self.running:
                raise DriverError(f"turn {self._turn or next(iter(self._foreign_running))} is still running")

    def _teardown(self) -> None:
        if self._peer is not None:
            self._peer.close()
        if self._proc is not None:
            kill_tree(self._proc)

    # -- out -----------------------------------------------------------------------

    def _send(self, text: str) -> _Prompt | None:
        """Send a session/prompt (lock held) and return once it is written; its
        answer arrives later on the queue. None when it could not be sent."""
        peer, sid = self._peer, self._session_id
        p = _Prompt(next(self._keys), text)
        self._outstanding[p.key] = p
        sent = threading.Event()
        early: list[RpcError] = []

        def work() -> None:
            try:
                res = peer.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
                                   timeout=None, on_sent=sent.set)
            except RpcError as e:
                if not sent.is_set():
                    early.append(e)
                    sent.set()
                else:
                    self._queue.put(("result", p.key, None, e))
                return
            self._queue.put(("result", p.key, res, None))

        threading.Thread(target=work, name=f"grok-{self.spec.name}-prompt-{p.key}", daemon=True).start()
        if not sent.wait(SEND_TIMEOUT) or early:
            self._outstanding.pop(p.key, None)
            self._diag(f"session/prompt not sent: {early[0].message if early else 'timed out'}")
            return None
        self._turn_prompts.append(p)
        return p

    def _cancel(self) -> None:
        try:
            self._peer.notify("session/cancel", {"sessionId": self._session_id})
        except RpcError as e:
            self._diag(f"session/cancel: {e.message}")

    def _emit(self, type: str, text: str = "", **data: Any) -> None:
        with self._lock:
            try:
                self._emit_fn(type, text, **data)
            except Exception as e:  # the event sink must not take the driver down
                self._diag(f"emit {type} failed: {e!r}")

    def _diag(self, text: str) -> None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            with open(self._log_dir / "grok-driver.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {text}\n")
        except OSError:
            pass

    # -- incoming --------------------------------------------------------------------

    def _on_request(self, method: str, params: Any) -> Any:
        # Its own thread: answer at once, without the driver lock; the event is
        # emitted by the processor.
        params = params if isinstance(params, dict) else {}
        if method == "session/request_permission":
            call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            title = call.get("title") or call.get("kind") or "a tool call"
            options = [o for o in params.get("options") or [] if isinstance(o, dict)]
            pick = next((o for o in options if o.get("kind") == "allow_once"), None)
            data = {"method": method, "tool_call_id": call.get("toolCallId")}
            if pick is not None:
                self._queue.put(("emit", "system", f"allowed once: {title}",
                                 {**data, "outcome": "selected", "option_id": pick.get("optionId")}))
                return {"outcome": {"outcome": "selected", "optionId": pick.get("optionId")}}
            self._queue.put(("emit", "system", f"cancelled a permission request with no allow-once option: {title}",
                             {**data, "outcome": "cancelled"}))
            return {"outcome": {"outcome": "cancelled"}}
        self._queue.put(("emit", "system", f"grok asked for {method}; fleet workers don't answer it",
                         {"method": method}))
        raise RuntimeError(f"fleet worker does not handle {method}")

    def _process(self) -> None:
        while True:
            item = self._queue.get()
            if item[0] == "stop":
                return
            if item[0] == "dead":
                self._on_death(item[1])
                return
            try:
                with self._lock:
                    if item[0] == "n":
                        self._handle(item[1], item[2] if isinstance(item[2], dict) else {})
                    elif item[0] == "result":
                        self._result(*item[1:])
                    elif item[0] == "emit":
                        data = item[3]
                        if "turn_id" not in data and self._running_id:
                            data["turn_id"] = self._tid(self._running_id)
                        self._emit(item[1], item[2], **data)
            except Exception as e:  # one odd message must not stop the driver
                self._diag(f"handling {item[:2]!r}: {e!r}")

    def _watch(self) -> None:
        proc, peer = self._proc, self._peer
        while not self._closed:
            if peer.closed or proc.poll() is not None:
                deadline = time.monotonic() + EXIT_GRACE
                while (proc.poll() is None or not peer.closed) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self._queue.put(("dead", proc.poll()))
                return
            time.sleep(0.1)

    def _on_death(self, code: int | None) -> None:
        with self._lock:
            self._dead = True
            active = self._turn or next(iter(self._foreign_running), None)
            self._turn = None
            self._outstanding.clear()
            self._foreign_running.clear()
            if not self._closed:
                if code is None:
                    what = "the connection to the grok agent closed"
                else:
                    what = f"the grok agent exited (exit code {code})"
                if active is not None:
                    self._emit("error", f"{what} during turn {active}", kind="other", code=None, message=what,
                               turn_id=active, exited=True, exit_code=code)
                else:
                    self._emit("system", what, exited=True, exit_code=code)
        self._teardown()

    def _handle(self, method: str, p: dict) -> None:
        sid = p.get("sessionId")
        if sid is not None and sid != self._session_id:
            return  # another session's traffic on a shared leader
        if method == "_x.ai/queue/changed":
            self._queue_changed(p)
        elif method == "session/update":
            self._update(p)
        elif method == "_x.ai/session_notification":
            self._notification(p.get("update") or {})
        elif method == "_x.ai/session/prompt_complete":
            gid = p.get("promptId")
            if gid in self._foreign_running:   # its turn_completed never came
                self._foreign_done(gid, p.get("stopReason"), {})

    # Which prompts are ours. Our session/prompt carries no id; Grok announces
    # one: a queued prompt as an entry {id, text}, a running one as
    # runningPromptId (with runningText when it was queued), and every update
    # carries _meta.promptId. An id whose text is one we sent is ours; an id
    # announced without a text, while a prompt of ours has not been announced
    # yet, is that prompt; anything else is another client's.

    def _queue_changed(self, p: dict) -> None:
        for e in p.get("entries") or []:   # queued prompts: attributed when they start
            if isinstance(e, dict) and e.get("id") and isinstance(e.get("text"), str):
                self._entry_text[e["id"]] = e["text"]
        rid = p.get("runningPromptId") or None
        self._running_id = rid
        if rid is None:
            return
        self._see(rid, p.get("runningText") if isinstance(p.get("runningText"), str) else None)
        mine = self._ours.get(rid)
        if (mine is not None and mine.key in self._outstanding and self._cancel_wanted
                and rid not in self._cancel_sent):
            self._cancel_sent.add(rid)   # a queued prompt of ours started after an interrupt
            self._cancel()

    def _see(self, gid: str, text: str | None = None) -> None:
        if gid in self._ours or gid in self._foreign:
            return
        if text is None:
            text = self._entry_text.get(gid)
        mine = self._match(text) if text is not None else next(
            (q for q in self._outstanding.values() if q.gid is None), None)
        if mine is not None:
            self._bind(mine, gid)
            return
        self._foreign.add(gid)
        self._foreign_running.add(gid)
        self._emit("user_turn", text or "", turn_id=gid)

    def _match(self, text: str) -> _Prompt | None:
        t = text.strip()
        return next((q for q in self._outstanding.values() if q.gid is None and q.text.strip() == t), None)

    def _bind(self, p: _Prompt, gid: str) -> None:
        p.gid = gid
        self._ours[gid] = p

    def _tid(self, gid: str) -> str:
        """The turn id events about this prompt carry."""
        return self._turn if gid in self._ours and self._turn else gid

    def _update(self, p: dict) -> None:
        u = p.get("update") or {}
        kind = u.get("sessionUpdate")
        gid = (p.get("_meta") or {}).get("promptId") or self._running_id
        if not gid:
            return
        self._see(gid)
        self._streaming = gid
        if kind == "agent_message_chunk":
            c = u.get("content") or {}
            if c.get("type") == "text" and c.get("text"):
                self._seg.setdefault(gid, []).append(c["text"])
        elif kind in ("agent_thought_chunk", "plan"):
            self._flush(gid)
        elif kind in ("tool_call", "tool_call_update"):
            self._flush(gid)
            self._tool(gid, u)

    def _flush(self, gid: str) -> None:
        """The message being streamed for gid is finished."""
        parts = self._seg.pop(gid, None)
        if not parts:
            return
        text = "".join(parts)
        self._last_msg[gid] = text
        self._emit("agent_message", text, turn_id=self._tid(gid), prompt_id=gid)

    def _tool(self, gid: str, u: dict) -> None:
        cid = u.get("toolCallId")
        if not cid:
            return
        t = self._tools.setdefault(cid, {"title": None, "kind": None, "done": False})
        for k in ("title", "kind"):
            if u.get(k):
                t[k] = u[k]
        status = u.get("status")
        if status in ("completed", "failed") and not t["done"]:
            t["done"] = True
            self._emit("tool", t["title"] or t["kind"] or "tool", turn_id=self._tid(gid),
                       item_type=t["kind"] or "tool", status=status, prompt_id=gid)

    def _notification(self, u: dict) -> None:
        kind = u.get("sessionUpdate")
        if kind == "response_completed":     # its usage is all zeros: ignored
            if self._streaming:
                self._flush(self._streaming)
        elif kind == "turn_completed":
            gid = u.get("prompt_id")
            if not gid:
                return
            self._see(gid)
            self._flush(gid)
            usage = _usage(u.get("usage"))
            for k, v in usage.items():
                self._tokens[k] = self._tokens.get(k, 0) + v
            if gid in self._ours:
                for k, v in usage.items():
                    self._turn_usage[k] = self._turn_usage.get(k, 0) + v
                self._ended.add(gid)
                self._last = (gid, u.get("stop_reason"))
            elif gid in self._foreign_running:
                self._foreign_done(gid, u.get("stop_reason"), usage)

    def _foreign_done(self, gid: str, stop: Any, usage: dict) -> None:
        self._foreign_running.discard(gid)
        self._emit("turn_completed", self._last_msg.get(gid, ""), turn_id=gid, status=_status(stop), user=True,
                   prompt_id=gid, stop_reason=stop, usage=usage)
        self._emit_usage()
        self._forget(gid)

    def _result(self, key: int, res: Any, err: RpcError | None) -> None:
        """A session/prompt of ours returned (or failed)."""
        p = self._outstanding.get(key)
        if p is None:
            return
        if err is not None and err.code == PEER_CLOSED:
            return   # the agent is gone: _on_death (or close) reports it
        del self._outstanding[key]
        if err is not None:
            self._emit("error", err.message, kind=classify(err.message), code=err.code, message=err.message,
                       turn_id=self._turn, user=False, prompt_id=p.gid)
        else:
            res = res if isinstance(res, dict) else {}
            gid = (res.get("_meta") or {}).get("promptId") or p.gid
            if gid and gid != p.gid:   # Grok's word on which prompt this was wins
                self._ours.pop(p.gid, None)
                self._bind(p, gid)
                self._foreign.discard(gid)
                self._foreign_running.discard(gid)
            if gid:
                self._flush(gid)
                if gid not in self._ended:   # no turn_completed came for it
                    self._last = (gid, res.get("stopReason"))
        if not self._outstanding:
            self._end_turn()

    def _end_turn(self) -> None:
        """The last prompt of our turn returned: one turn_completed, with the
        final message of the last prompt that finished (none when every
        prompt failed: their errors were emitted)."""
        tid, last = self._turn, self._last
        self._turn = None
        self._cancel_wanted = False
        self._cancel_sent.clear()
        if last is not None:
            gid, stop = last
            self._emit("turn_completed", self._last_msg.get(gid, ""), turn_id=tid, status=_status(stop),
                       user=False, prompt_id=gid, stop_reason=stop, usage=dict(self._turn_usage))
        self._emit_usage()
        for p in self._turn_prompts:
            if p.gid:
                self._forget(p.gid)
                self._ended.discard(p.gid)
        self._turn_prompts, self._last, self._turn_usage = [], None, {}
        self._tools = {k: t for k, t in self._tools.items() if not t["done"]}

    def _forget(self, gid: str) -> None:
        for d in (self._seg, self._last_msg, self._entry_text):
            d.pop(gid, None)

    def _emit_usage(self) -> None:
        if self._tokens:
            self._emit("usage", "", **self._tokens)
