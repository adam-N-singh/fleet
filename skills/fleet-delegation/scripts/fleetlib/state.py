"""Live worker state (state.json), liveness checks, naming and run counts.

A task dir holding state.json is a *live* task (owned by a pilot process);
any other task dir under the runs dir is a one-shot task (pid + exit-code).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .bus import RESERVED_NAMES, Bus, _replace_retry

STATUSES = ("STARTING", "RUNNING", "IDLE", "DONE", "HANDED_OFF", "FAILED",
            "RATE_LIMITED", "AUTH_ERROR", "INCOMPLETE")
STATE_FILE = "state.json"


@dataclass
class WorkerState:
    name: str
    task_id: str
    provider: str
    adapter: str
    model: str
    effort: str
    model_source: str
    effort_source: str
    supervisor: str
    status: str = "STARTING"
    session_id: str | None = None
    turn_id: str | None = None
    mode: str = "private"
    watch: str = ""
    pilot_pid: int | None = None
    user_active_until: float = 0.0
    paused: bool = False
    held_count: int = 0
    wake_queued: bool = False
    usage: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0})
    quota: dict = field(default_factory=dict)  # as last read from the harness; empty when it exposes none
    started: float = 0.0
    updated: float = 0.0
    last_activity: float = 0.0
    error: str | None = None
    pilot_exit_reason: str | None = None


_FIELD_NAMES = {f.name for f in fields(WorkerState)}


def read_state(task_dir: str | Path) -> WorkerState:
    """Rides out the Windows sharing violation a reader gets while the pilot
    is replacing the file (the rename is atomic; the open just fails)."""
    path = Path(task_dir) / STATE_FILE
    for attempt in range(50):
        try:
            raw = path.read_text(encoding="utf-8")
            break
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.02)
    d = json.loads(raw)
    return WorkerState(**{k: v for k, v in d.items() if k in _FIELD_NAMES})


def write_state(task_dir: str | Path, st: WorkerState) -> None:
    """Atomic: temp file in the same dir, then os.replace."""
    task_dir = Path(task_dir)
    path = task_dir / STATE_FILE
    tmp = task_dir / f".{STATE_FILE}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    tmp.write_text(json.dumps(asdict(st), ensure_ascii=False), encoding="utf-8")
    try:
        _replace_retry(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            # Access denied means the process exists; anything else, it is gone.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def effective_status(st: WorkerState) -> str:
    """Recorded status, except a live-looking worker whose pilot died without
    saying why is INCOMPLETE. An idle-timeout exit is a normal IDLE."""
    if (st.status in ("RUNNING", "IDLE", "STARTING")
            and st.pilot_exit_reason is None
            and not pid_alive(st.pilot_pid)):
        return "INCOMPLETE"
    return st.status


def display_status(st: WorkerState) -> str:
    """What a reader is shown: the effective status, except an IDLE worker
    whose pilot is gone (it closed after FLEET_IDLE_TIMEOUT) is CLOSED. It
    looks IDLE on disk, but nothing reads its inbox any more."""
    eff = effective_status(st)
    if eff == "IDLE" and (st.pilot_exit_reason or not pid_alive(st.pilot_pid)):
        return "CLOSED"
    return eff


def _live_tasks(runs: Path):
    if not runs.is_dir():
        return
    for d in sorted(runs.iterdir()):
        if d.is_dir() and (d / STATE_FILE).is_file():
            try:
                yield d, read_state(d)
            except (OSError, ValueError, TypeError):
                continue


def find_task(runs: Path, name: str) -> Path | None:
    for d, st in _live_tasks(Path(runs)):
        if st.name == name:
            return d
    return None


def next_name(bus: Bus, provider: str) -> str:
    """<provider>-<n> with n one past the highest ever registered; never reused."""
    prefix = f"{provider}-"
    top = 0
    for name in bus.agents():
        if name.startswith(prefix) and name[len(prefix):].isdigit():
            top = max(top, int(name[len(prefix):]))
    return f"{prefix}{top + 1}"


def claim_name(bus: Bus, provider: str, info: dict) -> str:
    """Register and return the next free <provider>-<n>. Two concurrent
    starts never get the same name: the claim is exclusive, and a lost race
    moves on to n+1."""
    floor = 0
    for _ in range(1000):
        n = int(next_name(bus, provider).rsplit("-", 1)[1])
        n = max(n, floor + 1)
        name = f"{provider}-{n}"
        # Bus.claim refuses the reserved names (you, fleet, all, supervisor);
        # a <provider>-<n> name can't be one, but never hand one out.
        if name not in RESERVED_NAMES and bus.claim(name, info):
            return name
        floor = n
    raise RuntimeError(f"could not claim a {provider} worker name")


def _oneshot_provider(d: Path) -> str:
    try:
        return str(json.loads((d / "meta.json").read_text(encoding="utf-8")).get("provider") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _oneshot_running(d: Path) -> bool:
    if (d / "exit-code").exists():
        return False
    # Under Git Bash, `pid` holds the MSYS pid of the worker's subshell, which
    # means nothing to Windows; fleet-dispatch.sh also records its Windows pid.
    pid_file = d / "winpid" if os.name == "nt" and (d / "winpid").is_file() else d / "pid"
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return pid_alive(pid)


def running_counts(runs: Path) -> tuple[int, dict[str, int]]:
    """(total running, per-provider). Live tasks count when effective status is
    RUNNING or STARTING (a starting worker is about to run its brief); one-shot
    tasks when their pid is alive and no exit-code exists."""
    runs = Path(runs)
    total = 0
    per: dict[str, int] = {}

    def add(provider: str) -> None:
        nonlocal total
        total += 1
        per[provider] = per.get(provider, 0) + 1

    if not runs.is_dir():
        return 0, {}
    for d in sorted(runs.iterdir()):
        if not d.is_dir():
            continue
        if (d / STATE_FILE).is_file():
            try:
                st = read_state(d)
            except (OSError, ValueError, TypeError):
                continue
            if effective_status(st) in ("RUNNING", "STARTING"):
                add(st.provider)
        elif (d / "pid").is_file() and _oneshot_running(d):
            add(_oneshot_provider(d))
    return total, per
