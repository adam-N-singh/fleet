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
"""
from __future__ import annotations

import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..inspectors import CLIENT_VERSION, normalize_codex
from ..jsonrpc import RpcError, kill_tree, spawn_peer
from ..paths import cli_argv
from .base import DriverError, OpenResult, WorkerSpec, without_claude_vars, worker_env

RPC_TIMEOUT = 60.0        # thread/start, thread/resume, turn/start, initialize
TURN_RPC_TIMEOUT = 30.0   # turn/steer, turn/interrupt
QUOTA_TIMEOUT = 15.0      # account/rateLimits/read
DAEMON_TIMEOUT = 60.0     # `codex app-server daemon start`
HANDSHAKE_TIMEOUT = 30.0  # the proxy's WebSocket upgrade
EXIT_GRACE = 2.0          # after the connection ends, how long to wait for the exit code
STALE_TURN = -32600       # turn/steer on a turn that is no longer active
TEXT_CAP = 2000           # longest turn input copied into a turn_started event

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


class CodexDriver:
    """Driver (see base.Driver) for one Codex thread. `emit` has the signature
    of EventLog.emit; `log_dir` receives the processes' stderr and the
    driver's own diagnostics (a temporary directory when None)."""

    def __init__(self, spec: WorkerSpec, emit: Callable[..., dict], *, log_dir: str | Path | None = None):
        self.spec = spec
        self._emit_fn = emit
        self._log_dir = Path(log_dir) if log_dir else Path(tempfile.mkdtemp(prefix="fleet-codex-"))
        self._lock = threading.RLock()       # turn state, and the order of emitted events
        self._close_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._peer = None
        self._mode: str | None = None
        self._thread_id: str | None = None
        self._model, self._effort = spec.model, spec.effort
        self._opened = self._dead = self._closed = False
        self._active: str | None = None      # the running turn (ours or another client's)
        self._own: set[str] = set()          # turns this driver started
        self._done: set[str] = set()         # turns seen completed
        self._foreign: dict[str, bool] = {}  # another client's turn -> user_turn emitted
        self._last_msg: dict[str, str] = {}  # turn -> last agentMessage text seen
        self._errors: dict[str, dict] = {}   # turn -> its non-retried `error`
        self._tokens: dict[str, int] = {}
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
        return self._active is not None and self.alive

    def open(self) -> OpenResult:
        with self._lock:
            if self._opened or self._closed:
                raise DriverError("codex driver already opened")
            try:
                argv = cli_argv("codex")
            except (ValueError, FileNotFoundError) as e:
                raise DriverError(f"codex: {e}") from e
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
            for target in (self._process, self._watch):
                t = threading.Thread(target=target, name=f"codex-{self.spec.name}-{target.__name__}", daemon=True)
                t.start()
                self._workers.append(t)
            if mode == "shared":
                hint = f"visible in the Codex app and `codex agents` (thread {tid})"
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
            self._emit("system", f"codex turn/interrupt failed: {e.message}", code=e.code, turn_id=tid)

    def set_model(self, model: str | None, effort: str | None) -> bool:
        with self._lock:
            if model:
                self._model = model
            if effort:
                self._effort = effort
        return True

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(("stop",))
        self._teardown()
        for t in self._workers:
            if t is not threading.current_thread():
                t.join(1.0)

    # -- connecting ----------------------------------------------------------------

    def _start_shared(self, argv: list[str]) -> str | None:
        """Start (or find) the daemon and connect through the proxy; the reason
        it failed, or None."""
        cmd = argv + ["app-server", "daemon", "start"]
        log = self._log_dir / "codex-daemon.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        try:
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
        env = worker_env(os.environ, name=self.spec.name, supervisor=self.spec.supervisor,
                         bus_root=self.spec.bus_root)
        try:
            proc, peer = spawn_peer(argv, cwd=self.spec.cwd, env=env,
                                    stderr_path=self._log_dir / "codex-app-server.err",
                                    on_notification=self._on_notification, on_request=self._on_request,
                                    framing=framing)
        except OSError as e:
            raise DriverError(f"{what} did not start: {e}") from e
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

    def _thread_params(self) -> dict:
        s = self.spec
        params: dict[str, Any] = {
            "cwd": s.cwd,
            "sandbox": s.sandbox or "workspace-write",
            "approvalPolicy": "never",
            "config": {"mcp_servers": {"fleet": {
                "command": s.python,
                "args": [s.fleet_py, "mcp"],
                "env": {"FLEET_ROLE": "worker", "FLEET_AGENT": s.name, "FLEET_SUPERVISOR": s.supervisor,
                        "FLEET_BUS": s.bus_root},
                "default_tools_approval_mode": "approve",
            }}},
        }
        if s.resume:
            # thread/resume takes the same overrides: a resumed thread is held to
            # the same sandbox, approval policy and fleet server.
            params = {"threadId": s.resume, **params}
        if self._model:
            params["model"] = self._model
        return params

    def _teardown(self) -> None:
        if self._peer is not None:
            self._peer.close()
        if self._proc is not None:
            kill_tree(self._proc)

    # -- incoming --------------------------------------------------------------------

    def _on_notification(self, method: str, params: dict) -> None:
        # Reader thread: never block here, never call request() from here.
        self._queue.put(("n", method, params))

    def _on_request(self, method: str, params: dict) -> Any:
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

    def _process(self) -> None:
        while True:
            item = self._queue.get()
            if item[0] == "stop":
                return
            if item[0] == "dead":
                self._on_death(item[1])
                return
            _, method, params = item
            try:
                with self._lock:
                    self._handle(method, params if isinstance(params, dict) else {})
            except Exception as e:  # one odd notification must not stop the driver
                self._diag(f"handling {method}: {e!r}")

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
            tid, self._active = self._active, None
            if not self._closed:
                if code is None:
                    what = "the connection to the codex app-server closed"
                else:
                    what = f"the codex app-server exited (exit code {code})"
                if tid is not None:
                    self._emit("error", f"{what} during turn {tid}", kind="other", code=None, message=what,
                               turn_id=tid, exited=True, exit_code=code)
                else:
                    self._emit("system", what, exited=True, exit_code=code)
        self._teardown()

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

    def _emit(self, type: str, text: str = "", **data: Any) -> None:
        with self._lock:
            try:
                self._emit_fn(type, text, **data)
            except Exception as e:  # the event sink must not take the driver down
                self._diag(f"emit {type} failed: {e!r}")

    def _diag(self, text: str) -> None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            with open(self._log_dir / "codex-driver.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {text}\n")
        except OSError:
            pass
