"""Google Antigravity live driver: one `agy acp` session driven over ACP v1
(newline-delimited JSON-RPC on stdio).

Always private: `agy acp` runs the session in its own process, and nothing can
join it live. A second `agy --conversation <id>` is not refused while the worker
holds the conversation, but its writes and the worker's interleave into a
garbled conversation, and the desktop app doesn't know CLI conversations at all
(spike findings, "Joining a running worker"). So the WATCH line points at
`fleet-run.cmd watch`, and at `agy --conversation <id>` only after
fleet_handoff, which ends the pilot and with it the session.

The session gets the fleet MCP server injected with the worker's identity, as
Grok's does (acp.session_params). Permission requests get the allow-once
option, never allow-always (R18). `AGY_CLI_DISABLE_AUTO_UPDATE=true` keeps the
binary from updating itself under a running worker.

Turns. A second `session/prompt` sent while one runs makes Antigravity end the
running one at once (`end_turn`) and carry on in the new one. So a driver turn
is every prompt this driver sent until none is outstanding: `steer` sends one
more, a prompt's result never ends the turn while another prompt is
outstanding, and one `turn_completed` (the turn's last message, its usage
summed over the prompts) follows when the last one returns. Usage comes from
prompt results only (`usage_update` is ignored), so nothing counts twice.

Effort is Antigravity's `thought_level` config option, whose values depend on
the model (an Orchestrator has none). On a model change agy picks the level
itself (agy 1.5.32 keeps the current one when the new model takes it). The
driver keeps the effort the worker chose (the spec's, one given explicitly, or
one carried over) and, after a model change with no effort given, applies it
again when the new model takes it; otherwise it is dropped (a system event says
so, with the effort the session now runs). With no chosen effort a model change
sends no effort, and a system event says what the session now runs. An effort
given explicitly that the model lacks is an error; when the model did change
before it, the system event says so too.
"""
from __future__ import annotations

import itertools
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from ..inspectors import agy_acp_silent
from ..jsonrpc import PEER_CLOSED, TIMEOUT, RpcError, spawn_peer
from ..paths import cli_argv
from . import acp
from .base import DriverError, OpenResult, WorkerSpec, worker_env
from .process import ProcessDriver

RPC_TIMEOUT = 60.0      # initialize, session/new, session/resume
CONFIG_TIMEOUT = 30.0   # session/set_config_option
SEND_TIMEOUT = 30.0     # writing a session/prompt to the agent (its answer has no timeout)
CLOSE_TIMEOUT = 5.0     # session/close when the driver closes
TEXT_CAP = 2000         # longest turn input copied into a turn_started event

EFFORT_ID = "thought_level"
# a prompt result's usage -> the fleet's usage keys
USAGE_KEYS = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
              "cached_input_tokens": "cachedReadTokens", "reasoning_output_tokens": "thoughtTokens",
              "total_tokens": "totalTokens"}
EXHAUSTED_RE = re.compile(r"exhausted", re.I)   # Google's quota errors: "RESOURCE_EXHAUSTED", "Quota exhausted"


def classify(message: str | None, data: Any = None) -> str:
    """A JSON-RPC error (its message, and data.message when there is one) ->
    rate | auth | other."""
    text = message or ""
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        text = f"{text} {data['message']}"
    if EXHAUSTED_RE.search(text):
        return "rate"
    return acp.classify_text(text)


def _levels(res: Any) -> list[str] | None:
    """The thought_level values a result's configOptions offer; None when the
    option is absent (the model takes no effort)."""
    for opt in (res.get("configOptions") if isinstance(res, dict) else None) or []:
        if isinstance(opt, dict) and opt.get("id") == EFFORT_ID:
            return [o["value"] for o in opt.get("options") or []
                    if isinstance(o, dict) and isinstance(o.get("value"), str)]
    return None


class AntigravityDriver(ProcessDriver):
    """Driver (see base.Driver) for one Antigravity session. `emit` has the
    signature of EventLog.emit; `log_dir` receives the agent's stderr and the
    driver's own diagnostics (a temporary directory when None). Process
    lifecycle (alive/running, death, close) comes from ProcessDriver."""

    NAME = "antigravity"
    LABEL = "agy acp"

    def __init__(self, spec: WorkerSpec, emit: Callable[..., dict], *, log_dir: str | Path | None = None):
        super().__init__(spec, emit, log_dir=log_dir)
        self._api = threading.Lock()         # one start_turn / steer / set_model at a time
        self._session_id: str | None = None
        self._keys = itertools.count(1)
        self._turn: str | None = None        # our running turn
        self._outstanding: set[int] = set()  # our prompts whose session/prompt hasn't returned
        self._ok = False                     # a prompt of the turn returned a result
        self._stop: Any = None               # the stop reason of the turn's latest result
        self._buf: list[str] = []            # chunks of the message being streamed
        self._buf_id: Any = None             # ... and its messageId
        self._last_msg = ""                  # the turn's latest finished message
        self._tools: dict[str, dict] = {}    # toolCallId -> {title, kind, done}
        self._turn_usage: dict[str, int] = {}
        self._tokens: dict[str, int] = {}    # session totals
        self._levels: list[str] | None = None   # the current model's thought_level values
        self._chosen: str | None = None      # the effort the worker chose; None: agy picks the level
        self._model_names: dict[str, str] = {}
        # set_config_option answers noted so far. A config_option_update is
        # stamped with it when read: one stamped before a later answer was
        # noted echoes an older state, and is skipped.
        self._answers = 0

    # -- Driver API ----------------------------------------------------------------

    def open(self) -> OpenResult:
        with self._lock:
            if self._opened or self._closed:
                raise DriverError("antigravity driver already opened")
            try:
                argv = cli_argv("agy")
            except (ValueError, FileNotFoundError) as e:
                raise DriverError(f"antigravity: {e}") from e
            self._start(argv)
            self._mode = "private"
            sid = self._session_id
            self._opened = True
            self._start_workers()
            hint = (f"fleet-run.cmd watch {self.spec.name}; after fleet_handoff: agy --conversation {sid} "
                    f"(from {self.spec.cwd}). Don't open it while fleet runs it.")
            self._emit("session", f"antigravity session {sid} (private)", session_id=sid, mode="private",
                       watch=hint, resumed=bool(self.spec.resume))
            return OpenResult(session_id=sid, mode="private", watch_hint=hint)

    def start_turn(self, text: str, *, model: str | None = None, effort: str | None = None) -> str:
        with self._api:
            self._check_idle()
            failed = self._apply(model, effort)
            if failed:
                raise self._config_error(*failed)
            with self._lock:
                self._check_idle()
                tid = f"turn-{uuid.uuid4().hex[:12]}"
                self._turn, self._ok, self._stop, self._last_msg, self._turn_usage = tid, False, None, "", {}
                if not self._send(text):
                    self._turn = None
                    raise DriverError("antigravity session/prompt could not be sent")
                self._emit("turn_started", text[:TEXT_CAP], turn_id=tid, model=self._model, effort=self._effort)
                return tid

    def steer(self, text: str) -> bool:
        """Send one more prompt of the running turn: Antigravity ends the
        running prompt and carries on in this one. True once it has been sent."""
        with self._api, self._lock:
            if self._turn is None or not self.alive:
                return False
            if not self._send(text):
                self._emit("system", "antigravity session/prompt (steer) could not be sent", turn_id=self._turn)
                return False
            return True

    def interrupt(self) -> None:
        with self._lock:
            if self._turn is None or not self.alive:
                return
            try:
                self._peer.notify("session/cancel", {"sessionId": self._session_id})
            except RpcError as e:
                self._diag(f"session/cancel: {e.message}")

    def set_model(self, model: str | None, effort: str | None) -> bool:
        """Applies at once: Antigravity keeps both per session."""
        with self._api:
            if not self.alive:
                return False
            failed = self._apply(model, effort)
            if failed:
                config_id, value, e = failed
                text, data = f"antigravity could not set {config_id} to {value}", {}
                if model and config_id == EFFORT_ID:   # the model did change: the session runs the level agy picked
                    text += f"; the model did change to {model}"
                    data = {"model": model, "effort": self._effort, "model_changed": True}
                self._emit("system", text, code=e.code, message=e.message, **data)
                return False
            return True

    def _on_close(self) -> None:
        # ProcessDriver.close() runs this before ending the agent.
        peer, sid = self._peer, self._session_id
        if peer is not None and sid and not peer.closed and not self._dead:
            try:
                peer.request("session/close", {"sessionId": sid}, timeout=CLOSE_TIMEOUT)
            except RpcError as e:
                self._diag(f"session/close: {e.message}")

    # -- connecting ----------------------------------------------------------------

    def _start(self, argv: list[str]) -> None:
        """Spawn `agy acp`, initialize, open (or resume) the session and apply
        the spec's model and effort. Raises DriverError, the process ended."""

        def on_notification(method: str, params: dict) -> None:
            # Reader thread: never block here, never call request() from here.
            self._queue.put(("n", method, params, self._answers))

        env = worker_env(os.environ, name=self.spec.name, supervisor=self.spec.supervisor,
                         bus_root=self.spec.bus_root)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        try:
            proc, peer = spawn_peer(argv + ["acp"], cwd=self.spec.cwd, env=env,
                                    stderr_path=self._log_dir / "agy-acp.err",
                                    on_notification=on_notification, on_request=self._on_request, framing="lines")
        except OSError as e:
            raise DriverError(f"antigravity: `agy acp` did not start: {e}") from e
        self._proc, self._peer = proc, peer
        peer.start()
        method = "session/resume" if self.spec.resume else "session/new"
        res: Any = None
        for what, params in (("initialize", acp.INITIALIZE), (method, acp.session_params(self.spec))):
            try:
                res = peer.request(what, params, timeout=RPC_TIMEOUT)
            except RpcError as e:
                self._teardown()
                why = e.message
                if what == "initialize" and e.code in (PEER_CLOSED, TIMEOUT):   # an agy without `acp`
                    why = f"{agy_acp_silent(e.code)}; see {self._log_dir / 'agy-acp.err'}"
                raise DriverError(f"antigravity {what} failed: {why}", kind=classify(e.message, e.data),
                                  code=e.code) from e
        res = res if isinstance(res, dict) else {}
        sid = res.get("sessionId") or self.spec.resume
        if not sid:
            self._teardown()
            raise DriverError(f"antigravity {method} returned no session id")
        self._session_id = sid
        self._note_config(res)
        failed = self._apply(self.spec.model, self.spec.effort)
        if failed:
            err = self._config_error(*failed)
            self._teardown()
            raise err

    def _set(self, config_id: str, value: str) -> None:
        """One session/set_config_option, its answer noted. Raises RpcError."""
        res = self._peer.request("session/set_config_option", {
            "sessionId": self._session_id, "configId": config_id, "value": value}, timeout=CONFIG_TIMEOUT)
        with self._lock:
            self._note_config(res)
            self._answers += 1
            if config_id == "model":
                self._model = value
            else:
                self._effort = value

    def _apply(self, model: str | None, effort: str | None) -> tuple[str, str, RpcError] | None:
        """Set the model, then the effort (each only when given). On a model
        change agy picks the session's level itself (agy 1.5.32 keeps the
        current one when the new model takes it); with no effort given, the
        chosen one (if any) is set again when the new model takes it, else
        dropped, and with none chosen a system event says what the session
        now runs. None when all took; else (config id, value tried, error)."""
        if model:
            chosen = self._chosen
            try:
                self._set("model", model)
            except RpcError as e:
                return "model", model, e
            self._chosen = None
            if not effort:
                with self._lock:
                    levels = self._levels or []
                    if chosen and chosen in levels:
                        effort = chosen
                    elif chosen:
                        takes = f"takes {', '.join(levels)}" if levels else "takes no effort"
                        self._emit("system", f"effort {chosen} dropped: {model} {takes}", effort_dropped=chosen,
                                   model=model, effort=self._effort)
                    else:
                        runs = f"it runs effort {self._effort}" if self._effort else "it takes no effort"
                        self._emit("system", f"switched to {model}; {runs}", model_changed=True,
                                   model=model, effort=self._effort)
        if effort:
            try:
                self._set(EFFORT_ID, effort)
            except RpcError as e:
                return EFFORT_ID, effort, e
            self._chosen = effort
        return None

    def _note_config(self, res: Any) -> None:
        """The current model and effort, the model's efforts and the models'
        display names from a result's configOptions (none: nothing changes)."""
        if not isinstance(res, dict) or not isinstance(res.get("configOptions"), list):
            return
        model, effort, names = acp.note_config(res, EFFORT_ID)
        self._model_names.update(names)
        if model is not None:
            self._model = model
        self._effort = effort       # None: this model takes no effort
        self._levels = _levels(res)

    def _config_error(self, config_id: str, value: str, e: RpcError) -> DriverError:
        return DriverError(f"antigravity could not set {config_id} to {value}: {e.message}",
                           kind=classify(e.message, e.data), code=e.code)

    def _check_idle(self) -> None:
        with self._lock:
            if not self.alive:
                raise DriverError("antigravity session is not open")
            if self.running:
                raise DriverError(f"turn {self._turn} is still running")

    # -- out -----------------------------------------------------------------------

    def _send(self, text: str) -> bool:
        """Send a session/prompt (lock held) and return once it is written; its
        answer arrives later on the queue. False when it could not be sent."""
        peer, sid, key = self._peer, self._session_id, next(self._keys)
        self._outstanding.add(key)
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
                    self._queue.put(("result", key, None, e))
                return
            self._queue.put(("result", key, res, None))

        threading.Thread(target=work, name=f"antigravity-{self.spec.name}-prompt-{key}", daemon=True).start()
        if not sent.wait(SEND_TIMEOUT) or early:
            self._outstanding.discard(key)
            self._diag(f"session/prompt not sent: {early[0].message if early else 'timed out'}")
            return False
        return True

    # -- incoming --------------------------------------------------------------------

    def _on_request(self, method: str, params: Any) -> Any:
        # Its own thread: answer at once, without the driver lock; the event is
        # emitted by the processor.
        params = params if isinstance(params, dict) else {}
        if method == "session/request_permission":
            response, text, data = acp.answer_permission(params)
            self._queue.put(("emit", "system", text, data))
            return response
        self._queue.put(("emit", "system", f"antigravity asked for {method}; fleet workers don't answer it",
                         {"method": method}))
        raise RuntimeError(f"fleet worker does not handle {method}")

    # ProcessDriver hooks
    def _dispatch(self, item: tuple) -> None:
        if item[0] == "n":
            p = item[2] if isinstance(item[2], dict) else {}
            if item[1] == "session/update" and p.get("sessionId") in (None, self._session_id):
                self._update(p.get("update") or {}, item[3])
        elif item[0] == "result":
            self._result(*item[1:])
        elif item[0] == "emit":
            data = item[3]
            if self._turn is not None:
                data.setdefault("turn_id", self._turn)
            self._emit(item[1], item[2], **data)

    def _active_turn(self) -> str | None:
        return self._turn

    def _forget_turns(self) -> None:
        self._turn = None
        self._outstanding.clear()

    def _update(self, u: dict, stamp: int) -> None:
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            mid = u.get("messageId")
            if self._buf and mid != self._buf_id:
                self._flush()
            c = u.get("content") or {}
            if c.get("type") == "text" and c.get("text"):
                self._buf.append(c["text"])
                self._buf_id = mid
        elif kind == "agent_thought_chunk":
            self._flush()
        elif kind in ("tool_call", "tool_call_update"):
            self._flush()
            self._tool(u)
        elif kind == "config_option_update":
            if stamp == self._answers:   # else an echo of a state a later answer replaced
                self._note_config(u)
        # session_info_update, usage_update, available_commands_update: nothing

    def _flush(self) -> None:
        """The message being streamed is finished."""
        if not self._buf:
            return
        text, mid = "".join(self._buf), self._buf_id
        self._buf, self._buf_id = [], None
        self._last_msg = text
        self._emit("agent_message", text, turn_id=self._turn, message_id=mid)

    def _tool(self, u: dict) -> None:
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
            self._emit("tool", t["title"] or t["kind"] or "tool", turn_id=self._turn,
                       item_type=t["kind"] or "tool", status=status)

    def _result(self, key: int, res: Any, err: RpcError | None) -> None:
        """A session/prompt of ours returned (or failed)."""
        if key not in self._outstanding:
            return
        if err is not None and err.code == PEER_CLOSED:
            return   # the agent is gone: _on_death (or close) reports it
        self._outstanding.discard(key)
        if not self._outstanding:
            # the turn's last prompt: its message is finished. A superseded
            # prompt's result may come while the steer's message streams, which
            # must not be cut in two (an id change, a thought or a tool still
            # closes the earlier prompt's message).
            self._flush()
        if err is not None:
            self._emit("error", err.message, kind=classify(err.message, err.data), code=err.code,
                       message=err.message, raw=err.message, turn_id=self._turn, user=False)
        else:
            res = res if isinstance(res, dict) else {}
            for k, v in acp.usage(res.get("usage"), USAGE_KEYS).items():
                self._turn_usage[k] = self._turn_usage.get(k, 0) + v
                self._tokens[k] = self._tokens.get(k, 0) + v
            self._ok, self._stop = True, res.get("stopReason")
        if not self._outstanding:
            self._end_turn()

    def _end_turn(self) -> None:
        """The last prompt of our turn returned: one turn_completed (none when
        every prompt failed: their errors were emitted), then the session's
        usage totals."""
        tid, stop = self._turn, self._stop
        self._turn = None
        if self._ok:
            self._emit("turn_completed", self._last_msg, turn_id=tid, status=acp.status(stop), user=False,
                       stop_reason=stop, usage=dict(self._turn_usage))
        if self._tokens:
            self._emit("usage", "", **self._tokens)
        self._ok, self._stop, self._last_msg, self._turn_usage = False, None, "", {}
        self._tools = {k: t for k, t in self._tools.items() if not t["done"]}
