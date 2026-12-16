"""Codex live driver: one Codex thread driven over the app-server JSON-RPC.

Shared mode (the default): `codex app-server daemon start`, then talk to the
daemon through `codex app-server proxy` (WebSocket frames over stdio), so the
thread shows up in the Codex app and `codex agents`. If the daemon or the proxy
fails, or FLEET_CODEX_MODE=private, a private `codex app-server` (one JSON
object per line) runs the thread instead.

The thread gets the fleet MCP server injected with the worker's identity, the
sandbox from the spec and approval policy "never". Approval requests the server
sends anyway are declined. Turns are never queued with `codex queue`; a message
for a running turn is a `turn/steer` (R14). Errors are acted on only when a turn
completes as failed; an `error` with willRetry is informational (R13).

Shared mode and the daemon: the daemon restarts (Codex auto-updates restart
it) while the `codex app-server proxy` child stays alive, leaving the worker
connected to nothing: no events, every request timing out. The driver treats
"the proxy closed its connection while running" and "a probe RPC got no
answer" (every PROBE_INTERVAL, and at once after any RPC timeout) as the
upstream being lost, and reconnects once: daemon start, a new proxy,
`thread/resume` of the same thread. A message whose turn/start timed out is
never resent; the pilot holds it. If the reconnect fails the worker dies.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..inspectors import CLIENT_VERSION, normalize_codex
from ..jsonrpc import PEER_CLOSED, TIMEOUT, RpcError, kill_tree, spawn_peer
from ..paths import cli_argv, fleet_home
from .base import DriverError, OpenResult, WorkerSpec, without_claude_vars, worker_env
from .process import ProcessDriver

RPC_TIMEOUT = 60.0        # thread/start, thread/resume, turn/start, initialize
TURN_RPC_TIMEOUT = 30.0   # turn/steer, turn/interrupt
QUOTA_TIMEOUT = 15.0      # account/rateLimits/read
DAEMON_TIMEOUT = 60.0     # `codex app-server daemon start`
HANDSHAKE_TIMEOUT = 30.0  # the proxy's WebSocket upgrade
PROBE_INTERVAL = 60.0     # shared mode: how often the upstream is probed (FLEET_CODEX_PROBE_INTERVAL)
PROBE_TIMEOUT = 10.0      # a probe that gets no answer in this long means the upstream is lost
PROBE_METHOD = "thread/loaded/list"   # local (no network fetch), read-only, recorded; the daemon answers it from memory
STALE_TURN = -32600       # turn/steer on a turn that is no longer active
TEXT_CAP = 2000           # longest turn input copied into a turn_started event
# After `thread/status/changed` to systemError, how long the active turn's own
# `error` and `turn/completed` get to arrive (they follow it in the recording)
# before the turn is ended as failed without them.
SYSTEM_ERROR_GRACE = 5.0
SYSTEM_ERROR_END = "fleet/systemErrorEnd"   # internal queue item, never on the wire

RATE_ERRORS = ("usageLimitExceeded", "rateLimitExceeded", "sessionBudgetExceeded")
AUTH_ERRORS = ("unauthorized",)

# Server -> client requests that ask for permission, and the answer that grants
# nothing (values from `codex app-server generate-json-schema`).
DENIALS: dict[str, Any] = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "execCommandApproval": {"decision": "denied"},
    "applyPatchApproval": {"decision": "denied"},
    "item/permissions/requestApproval": {"permissions": {}},
    "mcpServer/elicitation/request": {"action": "decline"},
}


def classify(info: Any) -> str:
    """codexErrorInfo -> error kind: rate | auth | other."""
    if info in RATE_ERRORS:
        return "rate"
    if info in AUTH_ERRORS:
        return "auth"
    return "other"


def daemon_env(base) -> dict[str, str]:
    """The shared daemon outlives this worker and serves others: it gets no
    Claude session variables and no FLEET_* identity (ruling 6)."""
    return {k: v for k, v in without_claude_vars(base).items() if not k.upper().startswith("FLEET_")}


def _no_window() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _input(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def _user_text(item: dict) -> str:
    return "".join(c.get("text") or "" for c in item.get("content") or []
                   if isinstance(c, dict) and c.get("type") == "text")


def _tool_summary(item: dict) -> str:
    kind = item.get("type") or "tool"
    if kind == "mcpToolCall":
        return f"{item.get('server') or '?'}.{item.get('tool') or '?'}"
    if kind == "commandExecution":
        cmd = item.get("command")
        return " ".join(cmd) if isinstance(cmd, list) else str(cmd or kind)
    if kind == "fileChange":
        paths = [c.get("path") for c in item.get("changes") or [] if isinstance(c, dict) and c.get("path")]
        return "edit " + ", ".join(paths) if paths else kind
    return kind


class CodexDriver(ProcessDriver):
    """Driver (see base.Driver) for one Codex thread. `emit` has the signature
    of EventLog.emit; `log_dir` receives the processes' stderr and the
    driver's own diagnostics (a temporary directory when None). Process
    lifecycle (alive/running, death, close) comes from ProcessDriver."""

    NAME = "codex"
    LABEL = "codex app-server"

    def __init__(self, spec: WorkerSpec, emit: Callable[..., dict], *, log_dir: str | Path | None = None):
        super().__init__(spec, emit, log_dir=log_dir)
        self._thread_id: str | None = None
        self._active: str | None = None      # the running turn (ours or another client's)
        self._own: set[str] = set()          # turns this driver started
        self._done: set[str] = set()         # turns seen completed
        self._foreign: dict[str, bool] = {}  # another client's turn -> user_turn emitted
        self._last_msg: dict[str, str] = {}  # turn -> last agentMessage text seen
        self._errors: dict[str, dict] = {}   # turn -> its non-retried `error`
        self._tokens: dict[str, int] = {}
        self._gen = 0                        # connection generation; stale peers' traffic is ignored
        self._last_rx = 0.0                  # monotonic time of the last inbound message
        self._reconnect_guard = threading.Lock()   # one reconnect at a time
        self._probe_wake = threading.Event()       # set: probe now (or, when closing, stop)
        self._probe_thread: threading.Thread | None = None
        self._argv: list[str] | None = None
        self._step = ""                      # the connect step in progress, for failure messages

    # -- Driver API ----------------------------------------------------------------

    def open(self) -> OpenResult:
        with self._lock:
            if self._opened or self._closed:
                raise DriverError("codex driver already opened")
            try:
                argv = cli_argv("codex")
            except (ValueError, FileNotFoundError) as e:
                raise DriverError(f"codex: {e}") from e
            self._argv = argv
            mode = "private" if os.environ.get("FLEET_CODEX_MODE", "").strip().lower() == "private" else "shared"
            if mode == "shared":
                why = self._start_shared(argv)
                if why:
                    self._diag(f"shared mode failed: {why}")
                    self._emit("system", f"codex shared app-server unavailable ({why}); "
                                         "running a private app-server instead", fallback="private")
                    mode = "private"
            if mode == "private":
                self._connect(argv + ["app-server"], "lines")
            self._mode = mode
            method = "thread/resume" if self.spec.resume else "thread/start"
            try:
                res = self._peer.request(method, self._thread_params(), timeout=RPC_TIMEOUT)
            except RpcError as e:
                self._teardown()
                raise DriverError(f"codex {method} failed: {e.message}", code=e.code) from e
            tid = ((res or {}).get("thread") or {}).get("id") or self.spec.resume
            if not tid:
                self._teardown()
                raise DriverError(f"codex {method} returned no thread id")
            self._thread_id = tid
            self._opened = True
            self._start_workers()
            if mode == "shared":
                hint = (f"join live in `codex agents` (thread {tid}); the Codex desktop app lists it "
                        "under Recents but can't join it live; continue there once the worker ends")
            else:
                hint = f"fleet-run.cmd watch {self.spec.name}; afterwards: codex resume {tid}"
            self._emit("session", f"codex thread {tid} ({mode})", session_id=tid, mode=mode, watch=hint,
                       resumed=bool(self.spec.resume))
            self._report_usage()
            return OpenResult(session_id=tid, mode=mode, watch_hint=hint)

    def start_turn(self, text: str, *, model: str | None = None, effort: str | None = None) -> str:
        with self._lock:
            if not self.alive:
                raise DriverError("codex session is not open")
            if self._active is not None:
                raise DriverError(f"turn {self._active} is still running")
            if model:
                self._model = model
            if effort:
                self._effort = effort
            params: dict[str, Any] = {"threadId": self._thread_id, "input": _input(text)}
            if self._model:
                params["model"] = self._model
            if self._effort:
                params["effort"] = self._effort
            try:
                res = self._peer.request("turn/start", params, timeout=RPC_TIMEOUT)
            except RpcError as e:
                if e.code == TIMEOUT:
                    self._probe_soon()   # a dead upstream looks like this; the message is NOT resent
                raise DriverError(f"codex turn/start failed: {e.message}", code=e.code) from e
            tid = ((res or {}).get("turn") or {}).get("id")
            if not tid:
                raise DriverError("codex turn/start returned no turn id")
            self._own.add(tid)
            if tid not in self._done:
                self._active = tid
            self._emit("turn_started", text[:TEXT_CAP], turn_id=tid, model=self._model, effort=self._effort)
            return tid

    def steer(self, text: str) -> bool:
        with self._lock:
            tid = self._active
            if tid is None or not self.alive:
                return False
            peer, thread = self._peer, self._thread_id
        try:
            peer.request("turn/steer", {"threadId": thread, "expectedTurnId": tid, "input": _input(text)},
                         timeout=TURN_RPC_TIMEOUT)
            return True
        except RpcError as e:
            if e.code == TIMEOUT:
                self._probe_soon()
            if e.code != STALE_TURN:  # -32600: the turn ended underneath; expected, not news
                self._emit("system", f"codex turn/steer failed: {e.message}", code=e.code, turn_id=tid)
            return False

    def interrupt(self) -> None:
        with self._lock:
            tid = self._active
            if tid is None or not self.alive:
                return
            peer, thread = self._peer, self._thread_id
        try:
            peer.request("turn/interrupt", {"threadId": thread, "turnId": tid}, timeout=TURN_RPC_TIMEOUT)
        except RpcError as e:
            if e.code == TIMEOUT:
                self._probe_soon()
            self._emit("system", f"codex turn/interrupt failed: {e.message}", code=e.code, turn_id=tid)

    def set_model(self, model: str | None, effort: str | None) -> bool:
        with self._lock:
            if model:
                self._model = model
            if effort:
                self._effort = effort
        return True

    # -- connecting ----------------------------------------------------------------

    def _start_shared(self, argv: list[str]) -> str | None:
        """Start (or find) the daemon and connect through the proxy; the reason
        it failed, or None."""
        cmd = argv + ["app-server", "daemon", "start"]
        self._step = "daemon start"
        # The daemon outlives this task and may inherit the log handle, so its log
        # is per user (~/.fleet/logs), never in the task's directory, which an open
        # handle would keep locked on Windows. Per-task driver logs stay there.
        log = fleet_home() / "logs" / "codex-daemon.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            # Output to a file, not a pipe: a daemon that inherits the pipe would
            # keep it open and the wait would never end.
            with open(log, "ab") as out:
                r = subprocess.run(cmd, cwd=self.spec.cwd, env=daemon_env(os.environ),
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                   timeout=DAEMON_TIMEOUT, check=False, **_no_window())
        except subprocess.TimeoutExpired:
            return f"`codex app-server daemon start` took over {DAEMON_TIMEOUT:.0f}s"
        except OSError as e:
            return f"`codex app-server daemon start` failed: {e}"
        if r.returncode != 0:
            return f"`codex app-server daemon start` exited {r.returncode}"
        try:
            self._connect(argv + ["app-server", "proxy"], "websocket")
        except DriverError as e:
            return str(e)
        return None

    def _connect(self, argv: list[str], framing: str) -> None:
        what = " ".join(["codex"] + argv[argv.index("app-server"):]) if "app-server" in argv else "codex"
        self._gen += 1
        gen = self._gen   # this connection's traffic is tagged with it; an older one's is dropped
        env = worker_env(os.environ, name=self.spec.name, supervisor=self.spec.supervisor,
                         bus_root=self.spec.bus_root)
        try:
            proc, peer = spawn_peer(argv, cwd=self.spec.cwd, env=env,
                                    stderr_path=self._log_dir / "codex-app-server.err",
                                    on_notification=lambda m, p: self._on_notification(m, p, gen),
                                    on_request=lambda m, p: self._on_request(m, p, gen),
                                    framing=framing)
        except OSError as e:
            raise DriverError(f"{what} did not start: {e}") from e
        self._step = "handshake"
        failure: list[BaseException] = []
        done = threading.Event()

        def handshake() -> None:
            try:
                peer.start()
            except BaseException as e:  # noqa: BLE001 - reported to the caller
                failure.append(e)
            finally:
                done.set()

        threading.Thread(target=handshake, daemon=True).start()
        if not done.wait(HANDSHAKE_TIMEOUT):
            failure.append(TimeoutError(f"no handshake within {HANDSHAKE_TIMEOUT:.0f}s"))
        try:
            if failure:
                raise DriverError(f"{what}: {failure[0]}")
            self._step = "initialize"
            try:
                peer.request("initialize", {"clientInfo": {"name": "fleet", "version": CLIENT_VERSION}},
                             timeout=RPC_TIMEOUT)
                peer.notify("initialized")
            except RpcError as e:
                raise DriverError(f"{what}: initialize failed: {e.message}") from e
        except DriverError:
            peer.close()
            kill_tree(proc)
            raise
        self._proc, self._peer = proc, peer

    # -- the daemon going away (shared mode) ---------------------------------------------

    def _start_workers(self) -> None:
        super()._start_workers()
        if self._mode == "shared":
            t = threading.Thread(target=self._probe_loop, name=f"{self.NAME}-{self.spec.name}-probe", daemon=True)
            t.start()
            self._workers.append(t)   # close() joins it

    def _on_close(self) -> None:
        self._probe_wake.set()

    @staticmethod
    def _probe_interval() -> float:
        try:
            v = float(os.environ.get("FLEET_CODEX_PROBE_INTERVAL", ""))
        except ValueError:
            v = 0.0
        return v if v > 0 else PROBE_INTERVAL

    def _probe_soon(self) -> None:
        """An RPC timed out: probe now rather than at the next interval."""
        if self._mode == "shared":
            self._probe_wake.set()

    def _probe_loop(self) -> None:
        interval = self._probe_interval()
        while True:
            self._probe_wake.wait(interval)
            if self._closed or self._dead:
                return
            self._probe_wake.clear()
            if not self._probe():
                self._queue.put(("dead", None))   # the reconnect failed: the death path
                return

    def _probe(self) -> bool:
        """One liveness probe. False only when the upstream was lost and the
        reconnect failed (the worker is dead)."""
        peer = self._peer
        if peer is None or self._reconnecting:
            return True
        sent = time.monotonic()
        try:
            peer.request(PROBE_METHOD, {}, timeout=PROBE_TIMEOUT)
            return True
        except RpcError as e:
            if e.code not in (TIMEOUT, PEER_CLOSED):
                return True   # an RPC error is an answer: the link is alive
            if e.code == TIMEOUT:
                if self._last_rx > sent:
                    self._probe_wake.set()   # the current connection talked meanwhile: slow, not gone; probe again at once
                    return True
                why = f"no answer to a liveness probe within {PROBE_TIMEOUT:g}s"
            else:
                why = "the connection closed"
        return self._upstream_lost(peer, why)

    def _peer_lost(self, proc, peer) -> bool:
        # ProcessDriver hook: the proxy closed its connection but is still running.
        if self._mode != "shared":
            return False
        return self._upstream_lost(peer, "the proxy closed its connection to the daemon")

    def _upstream_lost(self, peer, why: str) -> bool:
        """Reconnect once, under the lock. True: the worker lives (reconnected,
        or someone else is doing it, or `peer` is already replaced, or we are
        closing). False: the reconnect failed; the caller takes the death path."""
        if not self._reconnect_guard.acquire(blocking=False):
            return True   # a reconnect is already running
        try:
            self._reconnecting = True   # alive stays True while we wait for the lock
            with self._lock:
                if self._closed:
                    return True
                if self._dead:
                    return False
                if peer is not self._peer:
                    return True
                try:
                    return self._reconnect(why)
                except Exception as e:  # noqa: BLE001 - the caller is the probe or watch thread: never die silently
                    return self._reconnect_failed(self._step or "reconnect", f"{type(e).__name__}: {e}")
        finally:
            self._reconnecting = False
            self._reconnect_guard.release()

    def _reconnect(self, why: str) -> bool:
        """(lock held) Replace the lost connection and resume the thread."""
        tid = self._active
        user = tid is not None and tid not in self._own   # another client's turn (codex agents), not ours
        self._emit("system", f"the connection to the Codex app-server was lost ({why}); the daemon restarted, "
                             "often an auto-update. fleet is reconnecting", connection_lost=True, reason=why)
        # Whatever ran on the old connection is gone with it.
        self._active = None
        for d in (self._foreign, self._last_msg, self._errors):
            d.clear()
        self._own.clear()
        if tid is not None:
            msg = f"the connection to the Codex app-server was lost during turn {tid}"
            self._emit("error", msg, kind="other", code=None, message=msg, turn_id=tid, connection_lost=True, user=user)
        self._step = "closing the lost connection"
        if self._peer is not None:
            self._peer.close()
        if self._proc is not None:
            kill_tree(self._proc)
        why_not = self._start_shared(self._argv or cli_argv("codex"))
        if self._closed:
            self._teardown()
            return True
        if why_not:
            return self._reconnect_failed(self._step or "connect", why_not)
        try:
            self._peer.request("thread/resume", self._thread_params(self._thread_id), timeout=RPC_TIMEOUT)
        except RpcError as e:
            return self._reconnect_failed("thread/resume", e.message)
        if self._closed:
            return True
        self._emit("system", f"reconnected to the Codex app-server; thread {self._thread_id} resumed",
                   reconnected=True, session_id=self._thread_id)
        return True

    def _reconnect_failed(self, step: str, why: str) -> bool:
        """(lock held) The reconnect failed. Dead from here on, before the lock
        is let go: a start_turn waiting for it must not reach a thread the new
        connection never resumed. When we are closing, close() caused the
        failure (it tore the new connection down): nothing to report."""
        if self._closed:
            return True
        self._dead = True   # the caller still sends the queue's "dead": _on_death tears down
        msg = f"could not reconnect to the Codex app-server ({step} failed: {why}); the worker is ending"
        self._emit("error", msg, kind="other", code=None, message=msg, step=step, connection_lost=True,
                   exited=True, exit_code=None)
        self._diag(msg)
        return False

    def _thread_params(self, resume: str | None = None) -> dict:
        """thread/start params; with `resume` (or a spec.resume), thread/resume's
        (the same overrides plus the thread id)."""
        s = self.spec
        resume = resume or s.resume
        worker = {"FLEET_ROLE": "worker", "FLEET_AGENT": s.name, "FLEET_SUPERVISOR": s.supervisor,
                  "FLEET_BUS": s.bus_root}
        params: dict[str, Any] = {
            "cwd": s.cwd,
            "sandbox": s.sandbox or "workspace-write",
            "approvalPolicy": "never",
            "config": {
                "mcp_servers": {"fleet": {
                    "command": s.python,
                    "args": [s.fleet_py, "mcp"],
                    "env": dict(worker),
                    "default_tools_approval_mode": "approve",
                }},
                # The worker's shell commands run as the worker too. In shared
                # mode they run under the daemon's environment, which may be the
                # Codex app's own (the user's desktop): without this a worker's
                # `fleet-run.cmd send/start` would act as a supervisor.
                # The config.toml table [shell_environment_policy] set = {...},
                # sent nested like mcp_servers. Live-verified 2026-12-14 on the
                # 0.177.4 daemon: the worker's shell saw FLEET_ROLE=worker and
                # its own FLEET_AGENT. Not checked: how it merges with a user's
                # own shell_environment_policy.
                "shell_environment_policy": {"set": dict(worker)},
            },
        }
        if resume:
            # thread/resume takes the same overrides: a resumed thread is held to
            # the same sandbox, approval policy and fleet server.
            params = {"threadId": resume, **params}
        if self._model:
            params["model"] = self._model
        return params

    # -- incoming --------------------------------------------------------------------

    def _on_notification(self, method: str, params: dict, gen: int | None = None) -> None:
        # Reader thread: never block here, never call request() from here.
        if gen is None or gen == self._gen:
            self._last_rx = time.monotonic()   # only the current connection proves life
        self._queue.put(("n", method, params, self._gen if gen is None else gen))

    def _on_request(self, method: str, params: dict, gen: int | None = None) -> Any:
        if gen is not None and gen != self._gen:
            raise RuntimeError("stale connection")   # the peer was replaced; it is closed anyway
        self._last_rx = time.monotonic()
        params = params if isinstance(params, dict) else {}
        what = params.get("command") or params.get("reason") or params.get("message") or ""
        if isinstance(what, list):
            what = " ".join(str(x) for x in what)
        answer = DENIALS.get(method)
        if answer is None:
            self._emit("system", f"codex asked for {method}; fleet workers don't answer it", method=method,
                       turn_id=params.get("turnId"))
            raise RuntimeError(f"fleet worker does not handle {method}")
        self._emit("system", f"denied codex approval request {method}" + (f": {what}" if what else ""),
                   method=method, turn_id=params.get("turnId"))
        return answer

    # ProcessDriver hooks
    def _dispatch(self, item: tuple) -> None:
        _, method, params, gen = item
        if gen != self._gen:
            return   # from a connection that has since been replaced
        self._handle(method, params if isinstance(params, dict) else {})

    def _active_turn(self) -> str | None:
        return self._active

    def _forget_turns(self) -> None:
        self._active = None

    def _handle(self, method: str, p: dict) -> None:
        thread = p.get("threadId")
        if thread is not None and thread != self._thread_id:
            return  # another thread's traffic on a shared connection
        if method == "turn/started":
            tid = (p.get("turn") or {}).get("id")
            if not tid or tid in self._done:
                return
            if tid not in self._own:
                self._foreign.setdefault(tid, False)
            self._active = tid
        elif method == "item/completed":
            self._item_completed(p.get("turnId"), p.get("item") or {})
        elif method == "thread/tokenUsage/updated":
            total = (p.get("tokenUsage") or {}).get("total") or {}
            self._tokens = {"input_tokens": total.get("inputTokens"), "output_tokens": total.get("outputTokens"),
                            "cached_input_tokens": total.get("cachedInputTokens"),
                            "reasoning_output_tokens": total.get("reasoningOutputTokens"),
                            "total_tokens": total.get("totalTokens")}
        elif method == "error":
            err = p.get("error") or {}
            if p.get("willRetry"):
                self._emit("system", f"codex error, retrying: {err.get('message') or ''}",
                           code=err.get("codexErrorInfo"), will_retry=True, turn_id=p.get("turnId"))
            elif p.get("turnId"):
                self._errors[p["turnId"]] = err
        elif method == "turn/completed":
            self._turn_completed(p.get("turn") or {})
        elif method == "thread/status/changed":
            if (p.get("status") or {}).get("type") == "systemError" and self._active is not None:
                # The thread failed under the active turn. Its `error` and
                # failed turn/completed normally follow; if they don't, end the
                # turn as failed anyway, or the worker stays RUNNING forever.
                tid = self._active
                t = threading.Timer(SYSTEM_ERROR_GRACE, self._queue.put,
                                    args=(("n", SYSTEM_ERROR_END, {"threadId": self._thread_id, "turnId": tid},
                                           self._gen),))
                t.daemon = True
                t.start()
        elif method == SYSTEM_ERROR_END:
            tid = p.get("turnId")
            if tid and tid not in self._done:
                err = self._errors.get(tid) or {
                    "message": "codex reported a system error on the thread and never finished the turn"}
                self._turn_completed({"id": tid, "status": "failed", "error": err})
        elif method == "warning":
            self._emit("system", f"codex warning: {p.get('message') or ''}")
        elif method == "mcpServer/startupStatus/updated":
            if p.get("name") == "fleet" and p.get("status") not in ("starting", "ready"):
                self._emit("system", f"fleet MCP server {p.get('status')}: "
                                     f"{p.get('error') or p.get('failureReason') or ''}".rstrip(": "),
                           status=p.get("status"))

    def _item_completed(self, tid: str | None, item: dict) -> None:
        kind = item.get("type")
        if kind == "userMessage":
            if tid in self._foreign and not self._foreign[tid]:
                self._foreign[tid] = True
                self._emit("user_turn", _user_text(item), turn_id=tid)
        elif kind == "agentMessage":
            text = item.get("text") or ""
            if tid:
                self._last_msg[tid] = text
            self._emit("agent_message", text, turn_id=tid, phase=item.get("phase"))
        elif kind and kind != "reasoning":
            self._emit("tool", _tool_summary(item), turn_id=tid, item_type=kind, status=item.get("status"))

    def _turn_completed(self, turn: dict) -> None:
        tid = turn.get("id")
        if not tid or tid in self._done:
            return
        self._done.add(tid)
        if self._active == tid:
            self._active = None
        user = tid not in self._own
        items = turn.get("items") or []
        if user and not self._foreign.get(tid):
            said = next((i for i in items if i.get("type") == "userMessage"), None)
            if said is not None:
                self._emit("user_turn", _user_text(said), turn_id=tid)
        status = turn.get("status")
        if status == "failed":
            err = turn.get("error") or self._errors.get(tid) or {}
            info = err.get("codexErrorInfo")
            message = err.get("message") or "codex turn failed"
            self._emit("error", message, kind=classify(info), code=info, message=message, turn_id=tid, user=user)
        else:
            msgs = [i.get("text") or "" for i in items if i.get("type") == "agentMessage"]
            final = msgs[-1] if msgs else self._last_msg.get(tid, "")
            self._emit("turn_completed", final, turn_id=tid, status=status, user=user)
        for d in (self._foreign, self._last_msg, self._errors):
            d.pop(tid, None)
        self._own.discard(tid)
        threading.Thread(target=self._report_usage, daemon=True).start()

    # -- out ------------------------------------------------------------------------

    def _report_usage(self) -> None:
        """Emit `usage`: the thread's token totals and, when it can be read,
        the account's quota."""
        data: dict[str, Any] = {k: v for k, v in self._tokens.items() if v is not None}
        peer = self._peer
        try:
            res = peer.request("account/rateLimits/read", {}, timeout=QUOTA_TIMEOUT)
            data["quota"] = normalize_codex({"rate_limits": res}, "")["quota"]
        except RpcError as e:
            self._diag(f"account/rateLimits/read: {e.message}")
        if not self._closed:
            self._emit("usage", "", **data)
