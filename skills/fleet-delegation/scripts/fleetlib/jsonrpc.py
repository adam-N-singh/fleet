"""Bidirectional JSON-RPC 2.0 peer over a child process's stdio.

Two framings: "lines" (one JSON object per newline-terminated UTF-8 line; the
private `codex app-server` and `grok agent stdio`) and "websocket" (JSON text
frames after an HTTP Upgrade; `codex app-server proxy` -> shared daemon).
One daemon reader thread, a lock around writes, a dict of pending requests.
"""
from __future__ import annotations

import itertools
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Literal

from . import wsframe

LOG_CAP = 200
PEER_CLOSED = -32099
TIMEOUT = -32098
INTERNAL_ERROR = -32603


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


class _Pending:
    __slots__ = ("event", "result", "error")

    def __init__(self):
        self.event = threading.Event()
        self.result: Any = None
        self.error: RpcError | None = None


class JsonRpcPeer:
    def __init__(self, reader, writer,
                 on_notification: Callable[[str, dict], None],
                 on_request: Callable[[str, dict], Any] | None = None,
                 *, framing: Literal["lines", "websocket"] = "lines"):
        if framing not in ("lines", "websocket"):
            raise ValueError(f"unknown framing {framing!r}")
        self._reader, self._writer = reader, writer
        self._on_notification, self._on_request = on_notification, on_request
        self._framing = framing
        self._wlock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._ids = itertools.count(1)
        self._closed = False
        self._started = False
        self.log: list[str] = []

    @property
    def closed(self) -> bool:
        return self._closed

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._framing == "websocket":
            key = wsframe.new_key()
            try:
                self._write_raw(wsframe.handshake_request(key))
                wsframe.check_handshake_response(self._reader, key)
            except (OSError, ValueError) as e:
                self._shutdown()
                raise ConnectionError(f"websocket handshake failed: {e}") from e
            except ConnectionError:
                self._shutdown()
                raise
        threading.Thread(target=self._read_loop, name="jsonrpc-reader", daemon=True).start()

    def close(self) -> None:
        """Stop talking to the peer. Does not kill a process; use kill_tree."""
        self._shutdown()
        try:
            self._writer.close()
        except Exception:
            pass

    # -- public API --------------------------------------------------------

    def request(self, method: str, params: Any = None, timeout: float | None = 60.0, *,
                on_sent: Callable[[], None] | None = None) -> Any:
        """Send a request and wait for its answer. timeout=None waits until the
        answer comes or the peer closes; on_sent runs once the request has been
        written, before the wait (a caller in another thread learns it went out)."""
        slot = _Pending()
        with self._lock:
            if self._closed:
                raise RpcError(PEER_CLOSED, "peer closed")
            rid = next(self._ids)
            self._pending[rid] = slot
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg)
        except (OSError, ValueError):
            self._drop(rid)
            raise RpcError(PEER_CLOSED, "peer closed") from None
        if on_sent is not None:
            on_sent()
        if not slot.event.wait(timeout):
            self._drop(rid)
            raise RpcError(TIMEOUT, f"timed out after {timeout}s waiting for {method}")
        if slot.error is not None:
            raise slot.error
        return slot.result

    def notify(self, method: str, params: Any = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg)
        except (OSError, ValueError):
            raise RpcError(PEER_CLOSED, "peer closed") from None

    # -- internals ---------------------------------------------------------

    def _drop(self, rid: int) -> None:
        with self._lock:
            self._pending.pop(rid, None)

    def _note(self, text: str) -> None:
        self.log.append(text)
        if len(self.log) > LOG_CAP:
            del self.log[: len(self.log) - LOG_CAP]

    def _write_raw(self, data: bytes) -> None:
        with self._wlock:
            self._writer.write(data)
            self._writer.flush()

    def _send(self, obj: dict) -> None:
        payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")  # ASCII-escaped: no raw newlines
        if self._framing == "websocket":
            self._write_raw(wsframe.encode_frame(wsframe.OP_TEXT, payload))
        else:
            self._write_raw(payload + b"\n")

    def _shutdown(self) -> None:
        with self._lock:
            self._closed = True
            pending, self._pending = self._pending, {}
        for slot in pending.values():
            slot.error = RpcError(PEER_CLOSED, "peer closed")
            slot.event.set()

    def _messages(self):
        """Yield raw message payloads (bytes) until EOF."""
        if self._framing == "lines":
            while True:
                line = self._reader.readline()
                if not line:
                    return
                line = line.strip()
                if line:
                    yield line
        else:
            buf = bytearray()
            kind: int | None = None
            while True:
                fr = wsframe.read_frame(self._reader)
                if fr is None:
                    return
                fin, op, payload = fr
                if op == wsframe.OP_CLOSE:
                    return
                if op == wsframe.OP_PING:
                    try:
                        self._write_raw(wsframe.encode_frame(wsframe.OP_PONG, payload))
                    except OSError:
                        return
                    continue
                if op == wsframe.OP_PONG:
                    continue
                if op in (wsframe.OP_TEXT, wsframe.OP_BINARY):
                    kind, buf = op, bytearray(payload)
                elif op == wsframe.OP_CONT:
                    if kind is None:
                        self._note("websocket: continuation frame without a message start")
                        continue
                    buf += payload
                else:
                    self._note(f"websocket: ignoring frame opcode {op:#x}")
                    continue
                if fin:
                    data, k = bytes(buf), kind
                    kind, buf = None, bytearray()
                    if k == wsframe.OP_TEXT:
                        yield data
                    else:
                        self._note(f"websocket: non-text data frame ({len(data)} bytes)")

    def _read_loop(self) -> None:
        try:
            for raw in self._messages():
                try:
                    self._dispatch(raw)
                except Exception as e:  # one bad message must not end the stream
                    self._note(f"dropped malformed message: {e!r}")
        except Exception as e:  # unusable stream (EOF mid-frame, absurd length, ...)
            self._note(f"reader stopped: {e!r}")
        finally:
            self._shutdown()

    def _dispatch(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace")
        try:
            msg = json.loads(text)
        except ValueError:
            self._note(text)
            return
        if not isinstance(msg, dict):
            self._note(text)
            return
        method, mid = msg.get("method"), msg.get("id")
        if method is not None:
            params = msg.get("params")
            if params is None:
                params = {}
            if mid is None:
                try:
                    self._on_notification(method, params)
                except Exception as e:  # a bad handler must not kill the reader
                    self._note(f"notification handler for {method} raised: {e!r}")
            else:
                # Own thread: a handler that blocks (or calls request()) must not stall reading.
                threading.Thread(target=self._serve_request, args=(mid, method, params),
                                 daemon=True).start()
            return
        if mid is None:
            self._note(text)
            return
        with self._lock:
            slot = self._pending.pop(mid, None) if isinstance(mid, int) else None
        if slot is None:
            self._note(f"response for unknown id {mid!r}")
            return
        try:
            if "error" in msg and msg["error"] is not None:
                err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                code = err.get("code")
                if isinstance(code, bool) or not isinstance(code, int):
                    code = INTERNAL_ERROR
                slot.error = RpcError(code, str(err.get("message", "")), err.get("data"))
            else:
                slot.result = msg.get("result")
        except Exception as e:
            slot.error = RpcError(INTERNAL_ERROR, f"malformed response: {e!r}")
        finally:
            slot.event.set()

    def _serve_request(self, mid: Any, method: str, params: Any) -> None:
        try:
            if self._on_request is None:
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32601, "message": f"method not found: {method}"}}
            else:
                try:
                    reply = {"jsonrpc": "2.0", "id": mid, "result": self._on_request(method, params)}
                except Exception as e:
                    reply = {"jsonrpc": "2.0", "id": mid, "error": {
                        "code": INTERNAL_ERROR, "message": str(e) or type(e).__name__}}
            try:
                self._send(reply)
            except TypeError as e:  # unserializable handler result
                self._send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": INTERNAL_ERROR, "message": f"unserializable result: {e}"}})
        except (OSError, ValueError):
            pass  # peer went away; nothing to answer to


def spawn_peer(argv: list[str], *, cwd: str | Path | None = None,
               env: dict[str, str] | None = None, stderr_path: Path,
               on_notification: Callable[[str, dict], None],
               on_request: Callable[[str, dict], Any] | None = None,
               framing: Literal["lines", "websocket"] = "lines",
               ) -> tuple[subprocess.Popen, JsonRpcPeer]:
    """Start argv with binary stdio pipes and wrap them in a peer. The caller
    calls peer.start() (for websocket framing that performs the handshake)."""
    stderr_path = Path(stderr_path)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    with open(stderr_path, "ab") as err:
        proc = subprocess.Popen(
            argv, cwd=None if cwd is None else str(cwd), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            **kwargs,
        )
    peer = JsonRpcPeer(proc.stdout, proc.stdin, on_notification, on_request, framing=framing)
    return proc, peer


def kill_tree(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """End a process and its children. On Windows an npm .CMD shim's child
    keeps the pipes open if only the shim is killed, hence taskkill /T."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True, check=False)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
        return
    proc.terminate()
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            pass
