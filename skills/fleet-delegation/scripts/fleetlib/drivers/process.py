"""Harness-neutral lifecycle shared by drivers that hold one JSON-RPC peer
process (a vendor CLI spoken to over stdio).

ProcessDriver owns what every such driver does the same way:

- `alive` / `running`, from the process, the peer and the subclass's
  `_active_turn()`;
- the processor thread: the peer's reader thread only enqueues; one thread
  takes items off `_queue` and handles them under `_lock` (`_dispatch`);
- the watch thread, which notices the process exiting or the connection
  closing and hands that to the processor;
- death: one `error` (kind "other") when a turn was running, else a `system`
  event; then `alive` and `running` are False;
- an idempotent `close()`, with an `_on_close()` hook that runs while the
  connection may still be up;
- `_emit` (never lets the event sink take the driver down) and `_diag` (the
  driver's own log file).

A subclass sets NAME (thread names and file names: "<NAME>-driver.log",
temporary log dir "fleet-<NAME>-...") and LABEL (the process in messages: "the
<LABEL> exited ..."), sets `_proc` / `_peer` when it connects, puts
("n", method, params) items on `_queue` from the peer's notification callback,
and implements `_dispatch`, `_active_turn` and `_forget_turns`.
"""
from __future__ import annotations

import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..jsonrpc import kill_tree
from .base import WorkerSpec

EXIT_GRACE = 2.0   # after the connection ends, how long to wait for the exit code


class ProcessDriver:
    NAME = "driver"     # short harness name, e.g. for "<NAME>-driver.log"
    LABEL = "agent"     # the process, as messages name it

    def __init__(self, spec: WorkerSpec, emit: Callable[..., dict], *, log_dir: str | Path | None = None):
        self.spec = spec
        self._emit_fn = emit
        self._log_dir = Path(log_dir) if log_dir else Path(tempfile.mkdtemp(prefix=f"fleet-{self.NAME}-"))
        self._lock = threading.RLock()       # driver state, and the order of emitted events
        self._close_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._peer = None
        self._mode: str | None = None
        self._model, self._effort = spec.model, spec.effort
        self._opened = self._dead = self._closed = False
        self._reconnecting = False           # a subclass is swapping the connection (still alive)
        self._queue: queue.Queue = queue.Queue()
        self._workers: list[threading.Thread] = []

    # -- for the subclass ------------------------------------------------------------

    def _dispatch(self, item: tuple) -> None:
        """Handle one queued item (called with `_lock` held)."""
        raise NotImplementedError

    def _active_turn(self) -> str | None:
        """The id of the turn running now (this driver's or another client's)."""
        raise NotImplementedError

    def _forget_turns(self) -> None:
        """The process is gone: no turn is running any more."""
        raise NotImplementedError

    def _on_close(self) -> None:
        """close() runs this before the process is ended."""

    def _peer_lost(self, proc, peer) -> bool:
        """The peer's connection ended while its process is still running. A
        subclass that can replace the connection does it here (blocking) and
        returns True; False (the default) means the driver is dead."""
        return False

    # -- Driver API ----------------------------------------------------------------

    @property
    def alive(self) -> bool:
        if self._opened and self._reconnecting and not self._dead and not self._closed:
            return True   # the connection is being replaced; not dead (yet)
        proc, peer = self._proc, self._peer
        return (self._opened and not self._dead and not self._closed and proc is not None
                and proc.poll() is None and not peer.closed)

    @property
    def running(self) -> bool:
        return self._active_turn() is not None and self.alive

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(("stop",))
        self._on_close()
        self._teardown()
        for t in self._workers:
            if t is not threading.current_thread():
                t.join(1.0)

    # -- lifecycle -------------------------------------------------------------------

    def _start_workers(self) -> None:
        for target in (self._process, self._watch):
            t = threading.Thread(target=target, name=f"{self.NAME}-{self.spec.name}-{target.__name__}", daemon=True)
            t.start()
            self._workers.append(t)

    def _teardown(self) -> None:
        if self._peer is not None:
            self._peer.close()
        if self._proc is not None:
            kill_tree(self._proc)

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
                    self._dispatch(item)
            except Exception as e:  # one odd message must not stop the driver
                self._diag(f"handling {item[1] if item[0] == 'n' else item[0]}: {e!r}")

    def _watch(self) -> None:
        while not self._closed and not self._dead:
            proc, peer = self._proc, self._peer   # re-read: a reconnect replaces both
            if self._reconnecting:
                time.sleep(0.05)
            elif peer.closed or proc.poll() is not None:
                deadline = time.monotonic() + EXIT_GRACE
                while (proc.poll() is None or not peer.closed) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if self._reconnecting or proc is not self._proc:
                    continue   # a reconnect ended this connection (or has replaced it): not a death
                if proc.poll() is None and not self._closed and self._peer_lost(proc, peer):
                    continue
                self._queue.put(("dead", proc.poll()))
                return
            else:
                time.sleep(0.1)

    def _on_death(self, code: int | None) -> None:
        with self._lock:
            self._dead = True
            tid = self._active_turn()
            self._forget_turns()
            if not self._closed:
                if code is None:
                    what = f"the connection to the {self.LABEL} closed"
                else:
                    what = f"the {self.LABEL} exited (exit code {code})"
                if tid is not None:
                    self._emit("error", f"{what} during turn {tid}", kind="other", code=None, message=what,
                               turn_id=tid, exited=True, exit_code=code)
                else:
                    self._emit("system", what, exited=True, exit_code=code)
        self._teardown()

    # -- out -------------------------------------------------------------------------

    def _emit(self, type: str, text: str = "", **data: Any) -> None:
        with self._lock:
            try:
                self._emit_fn(type, text, **data)
            except Exception as e:  # the event sink must not take the driver down
                self._diag(f"emit {type} failed: {e!r}")

    def _diag(self, text: str) -> None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            with open(self._log_dir / f"{self.NAME}-driver.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {text}\n")
        except OSError:
            pass
