"""Live worker pilots: start one, run it, report on it.

A pilot is one detached process per live worker (`fleet.py pilot --task-dir
D`). It holds the worker's driver (Codex, Grok or Antigravity), turns what
the driver reports into the task's state.json and events.jsonl, delivers the
worker's bus inbox into its session and tells the supervisor what happened.
It exits on its own: when the worker is stopped or handed off, fails, dies,
or stays idle for FLEET_IDLE_TIMEOUT seconds. There is no fleet service; nothing outlives the
pilot but the files it wrote.

Who writes what in a task dir:
  start_live   brief.md, spec.json, meta.json, pre-state, and state.json
               (STARTING, pilot_pid) right after the pilot is launched
  the pilot    state.json from then on (read-modify-write; it never creates
               it), events.jsonl, logs/ (driver logs), and consumes control/
  callers      control/<time_ns>-<op>.json through write_control()

The pure parts (decide_delivery, format_injection) are the delivery rules; the
rest is I/O around them.
"""
from __future__ import annotations

import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal

from .bus import SYSTEM_SENDER, USER_NAME, Bus, Message, SendRefused, one_line, quote
from .drivers.base import WORKER_VARS, DriverError, WorkerSpec, without_session_vars, worker_env
from .events import EventLog
from .identity import NO_IDENTITY, Identity
from .paths import (NotInRepo, adapter_cli, bus_root as default_bus_root, cli_argv,
                    runs_dir as default_runs_dir)
from .selection import resolve, validate
from .state import WorkerState, claim_name, display_status, effective_status, read_state, running_counts, write_state

__all__ = ["decide_delivery", "format_injection", "worker_env", "write_control", "launch_detached",
           "start_live", "StartRefused", "format_dispatched", "format_status", "run_pilot"]

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
FLEET_PY = SCRIPTS_DIR / "fleet.py"
TERMINAL = ("DONE", "HANDED_OFF", "FAILED", "RATE_LIMITED", "AUTH_ERROR", "INCOMPLETE")
LIVE_ADAPTERS = ("codex", "grok", "antigravity")
CONTROL_OPS = ("set", "interrupt", "stop", "handoff", "pause", "resume", "release")
STATUS_CHARS = 300      # of a finished turn's final text, in the status message
START_WAIT = 15.0       # start_live waits this long for the session id
STATE_WAIT = 5.0        # the pilot waits this long for start_live's state.json
ERROR_STATUS = {"rate": "RATE_LIMITED", "auth": "AUTH_ERROR"}
# "plan" (the user's plan excludes the model) is deliberately not here: it is
# not a rate limit, sets no cooldown, and the worker stays alive (fleet_set can
# switch its model), so it never becomes a terminal status of a started turn.
PLAN_ADVICE = "use a model your plan includes (for example a grok-* model), or buy credits"
# The longest fleet_ask waits for its answer. For that long after a worker's
# question, the pilot leaves an answer to it for the ask to collect.
MAX_ASK_WAIT = 50

Action = Literal["steer", "start_turn", "hold", "queue_wake", "drop"]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


# -- delivery rules (pure) ---------------------------------------------------------

def decide_delivery(st: WorkerState, msg: Message, *, now: float, driver_running: bool,
                    at_cap: bool) -> Action:
    """What to do with one inbox message, given the worker's state.

    - terminal worker: drop
    - from the user ("you"): never held; steer a running turn, else start
      one (queue_wake when the fleet is at its cap)
    - from the supervisor: held while paused or while the user is active in
      the session; otherwise as for the user
    - from a peer, or any broadcast (a copy of a post to "all", whoever sent
      it, the supervisor and the user included): steer a running turn;
      otherwise hold, since only a message addressed to this worker by the
      supervisor or the user wakes it (a worker idle under review must not
      start editing again because of a broadcast). Held too while paused or
      while the user is active: a peer never steers into a turn the user is
      driving or the supervisor paused.

    A message whose steer failed (the turn ended underneath) is simply decided
    again on the next tick, against whatever state the worker is in then."""
    if st.status in TERMINAL:
        return "drop"
    held_back = st.paused or now < st.user_active_until
    wake: Action = "queue_wake" if at_cap else "start_turn"
    direct = not getattr(msg, "broadcast", False)
    if direct and msg.sender == USER_NAME:
        return "steer" if driver_running else wake
    if held_back:
        return "hold"
    if direct and msg.sender == st.supervisor:
        return "steer" if driver_running else wake
    return "steer" if driver_running else "hold"


def format_injection(msg: Message) -> str:
    """The text a worker's session gets for one message: the header on one
    unquoted line, then every body line quoted (bus.quote), so a body can't
    pass itself off as a message from the supervisor or the user."""
    head = one_line(f'[fleet] from {msg.sender} ({msg.kind}; reply with fleet_send to "{msg.sender}"):')
    body = msg.body if isinstance(msg.body, str) else json.dumps(msg.body)
    return f"{head}\n{quote(body)}"


# -- control files -------------------------------------------------------------------

def write_control(task_dir: str | Path, op: str, sender: str, **args: Any) -> Path:
    """Ask a worker's pilot to do `op` (set, interrupt, stop, handoff, pause,
    resume, release). Atomic: the file appears complete, named
    control/<time_ns>-<op>.json so the pilot applies requests in order."""
    if op not in CONTROL_OPS:
        raise ValueError(f"unknown control op {op!r}")
    d = Path(task_dir) / "control"
    d.mkdir(exist_ok=True)   # the task dir itself must exist
    data = json.dumps({"op": op, "args": args, "from": sender}, ensure_ascii=False).encode("utf-8")
    tmp = d / f".{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp.write_bytes(data)
    ns = time.time_ns()
    try:
        for _ in range(10000):
            path = d / f"{ns:020d}-{op}.json"
            try:
                os.link(tmp, path)   # exclusive: never overwrites a request
                return path
            except FileExistsError:
                ns += 1
            except OSError:   # no hard links here
                if not path.exists():
                    os.replace(tmp, path)
                    return path
                ns += 1
        raise OSError(f"could not write a control file in {d}")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


# -- launching -------------------------------------------------------------------------

_WINDOWS = os.name == "nt"
# Windows creation flags (the subprocess constants exist only on Windows).
_DETACHED_FLAGS = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                   | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
_BREAKAWAY = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
_ERROR_ACCESS_DENIED = 5
# POSIX: sh starts argv in the background with stdout joined to stderr (the
# log), prints its pid and exits, so argv is not our child.
_POSIX_SPAWN = '"$@" </dev/null >&2 & echo $!'


def launch_detached(argv: list[str], *, cwd: str | Path, env: dict[str, str], log_path: str | Path) -> int:
    """Start argv in the background, detached from this process's console and
    session, stdin from nowhere, stdout and stderr to log_path. Returns the pid.

    On Windows it also tries to break away from the parent's job object, so a
    kill-on-close job around Claude Code's process tree doesn't take the pilot
    with it. A job that doesn't allow breakaway refuses CreateProcess with
    ERROR_ACCESS_DENIED; then it starts once more without the flag.

    On POSIX it starts argv through a short-lived sh in a new session, so the
    pilot is not this process's child. As a child it would stay a zombie after
    exiting until this (often long-lived) process reaped it, and a zombie still
    answers kill(pid, 0), so pid_alive would call a finished pilot alive. The
    orphaned pilot is reparented to init (or a subreaper), which reaps it."""
    # Live-verified 2026-12-15 (Windows 11, Claude desktop app): Claude Code's
    # tree runs in jobs, CREATE_BREAKAWAY_FROM_JOB is accepted, and a process
    # started here kept running after the app was quit and reopened.
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not _WINDOWS:
        with open(log_path, "ab") as log:
            sh = subprocess.Popen(["/bin/sh", "-c", _POSIX_SPAWN, "sh", *argv], cwd=str(cwd), env=env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                                  close_fds=True, start_new_session=True)
            out, _ = sh.communicate(timeout=30)
        words = (out or b"").split()
        if sh.returncode != 0 or not words or not words[-1].isdigit():
            raise OSError(f"could not start {argv[0]!r} in the background (sh exited {sh.returncode}); "
                          f"see {log_path}")
        return int(words[-1])
    tries: list[dict[str, Any]] = [{"creationflags": _DETACHED_FLAGS | _BREAKAWAY},
                                   {"creationflags": _DETACHED_FLAGS}]
    with open(log_path, "ab") as log:
        for i, kw in enumerate(tries):
            try:
                proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=log, close_fds=True, **kw)
                break
            except OSError as e:
                if i + 1 < len(tries) and getattr(e, "winerror", None) == _ERROR_ACCESS_DENIED:
                    continue
                raise
    return proc.pid


def pilot_env(bus_root: str | Path) -> dict[str, str]:
    """The pilot's own environment: no Claude session variables and no worker
    identity (the pilot speaks for the worker explicitly; the processes its
    driver starts get worker_env)."""
    env = {k: v for k, v in without_session_vars(os.environ).items() if k.upper() not in WORKER_VARS}
    env["FLEET_BUS"] = str(bus_root)
    return env


# -- start -------------------------------------------------------------------------------

class StartRefused(Exception):
    """start_live did not start a worker.

    `code` is the exit code `fleet.py start` uses (1 no registry, 2 bad input
    or a worker asking, 3 provider unavailable, 4 cooldown, 5 busy) and
    `lines` the text it prints: on stderr for kind "error" (`ERROR: ...`), on
    stdout for "unavailable" and "busy" (the `PROVIDER_UNAVAILABLE` / `BUSY`
    cascade signals the supervisor reads, as fleet-dispatch.sh prints them)."""

    def __init__(self, code: int, lines: list[str], *, kind: str):
        super().__init__("\n".join(lines))
        self.code = code
        self.lines = lines
        self.kind = kind

    @property
    def stream(self) -> str:
        return "stderr" if self.kind == "error" else "stdout"


def _error(code: int, text: str) -> StartRefused:
    return StartRefused(code, [f"ERROR: {text}"], kind="error")


def _load_registry() -> tuple[str | None, dict | None]:
    """The registry, searched like registry.py does, at call time."""
    for p in (os.environ.get("FLEET_PROVIDERS", ""), os.path.join(".fleet", "providers.json"),
              os.path.expanduser("~/.fleet/providers.json")):
        if p and os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError) as e:
                raise _error(2, f"could not parse {p}: {e}") from e
            return p, data if isinstance(data, dict) else {}
    return None, None


def _git(cwd: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def _pre_state(workdir: Path) -> str:
    """What fleet-dispatch.sh writes to pre-state."""
    rev = (_git(workdir, "rev-parse", "HEAD") or "").strip() or "unknown"
    branch = (_git(workdir, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or "unknown"
    return f"revision {rev}\nbranch {branch}\n" + (_git(workdir, "status", "--porcelain") or "")


def _cooldown_left(runs: Path, provider: str) -> int:
    try:
        until = int((runs / f"cooldown-{provider}").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0
    return max(0, until - int(time.time()))


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def start_live(ident: Identity, *, provider: str, brief_text: str, model: str | None = None,
               effort: str | None = None, task_type: str | None = None, cwd: str | Path | None = None,
               resume: str | None = None) -> dict:
    """Start a live worker; returns the DISPATCHED fields as lower-case keys
    (task_id, provider, name, model, model_source, effort, effort_source,
    session, mode, watch, log, check) plus task_dir, adapter, status (its
    effective status after the wait; terminal with session "pending" means it
    failed before it had a session) and warnings (WARN lines to show). The wait
    ends at the session id, so a worker that fails right after it still counts
    as dispatched.

    Refusals raise StartRefused (exit code + the exact lines to print); see
    there. Model and effort are validated against the harness's inspect
    snapshot before anything is written. Runs dir and registry are found from
    this process's working directory, like fleet-dispatch.sh; the worker runs
    in `cwd` (default: this process's working directory)."""
    if ident.role != "supervisor":   # a worker, or no fleet identity at all (Grok's hooks)
        raise _error(2, "workers can't start workers" if ident.role == "worker" else NO_IDENTITY)
    if not brief_text or not brief_text.strip():
        raise _error(2, "the brief is empty")
    workdir = Path(cwd or os.getcwd()).resolve()
    if not workdir.is_dir():
        raise _error(2, f"--cwd {workdir} is not a directory")
    if (_git(workdir, "rev-parse", "--is-inside-work-tree") or "").strip() != "true":
        raise _error(2, f"{workdir} is not inside a git repository "
                        "(required so worker changes stay reviewable)")
    reg_path, reg = _load_registry()
    if reg is None:
        raise _error(1, "no providers.json found (searched $FLEET_PROVIDERS, ./.fleet/, ~/.fleet/). "
                        "Run /fleet-init or copy config/providers.example.json.")
    entry = (reg.get("providers") or {}).get(provider)
    if not isinstance(entry, dict) or entry.get("enabled") is not True:
        raise StartRefused(3, [f"PROVIDER_UNAVAILABLE {provider}: disabled or not in registry. "
                               "Try the next provider in the cascade."], kind="unavailable")
    adapter = str(entry.get("adapter") or "")
    if adapter not in LIVE_ADAPTERS:
        raise _error(2, f"provider '{provider}' uses adapter '{adapter}', which has no live driver "
                        f"(live workers run on {', '.join(LIVE_ADAPTERS[:-1])} or {LIVE_ADAPTERS[-1]})")
    cli = adapter_cli(adapter)   # the binary's name: Antigravity's is `agy`
    try:
        cli_argv(cli)
    except FileNotFoundError:
        raise StartRefused(3, [f"PROVIDER_UNAVAILABLE {provider}: '{cli}' CLI is not installed or not "
                               "on PATH. Try the next provider in the cascade."], kind="unavailable")
    except ValueError as e:
        raise _error(2, str(e))

    choice = resolve(entry, task_type=task_type, model=model, effort=effort)
    from . import inspectors  # lazy: spawns the harness on a cache miss
    snapshot = inspectors.inspect(adapter)
    errors = validate(choice, snapshot, harness=adapter)
    if errors:
        raise StartRefused(2, [f"ERROR: {e}" for e in errors], kind="error")
    if adapter == "antigravity" and any(isinstance(m, dict) and m.get("name") == "fleet"
                                        for m in (snapshot or {}).get("mcp_servers") or []):
        choice.warnings.append("agy already has an MCP server named 'fleet' (agy mcp list); "
                               "the worker's injected fleet server may clash with it")

    runs = default_runs_dir(os.getcwd()).resolve()
    runs.mkdir(parents=True, exist_ok=True)
    left = _cooldown_left(runs, provider)
    if left > 0:
        raise StartRefused(4, [f"PROVIDER_UNAVAILABLE {provider}: rate_limited (cooldown active, {left}s "
                               "remaining). Try the next provider in the cascade."], kind="unavailable")
    max_provider = _int(entry.get("max_workers"), 2)
    max_total = _int(os.environ.get("FLEET_MAX_WORKERS_TOTAL"), 4)
    total, per = running_counts(runs)
    if per.get(provider, 0) >= max_provider:
        raise StartRefused(5, [f"BUSY {provider}: {per.get(provider, 0)} workers running (provider max "
                               f"{max_provider}). Try another provider or wait."], kind="busy")
    if total >= max_total:
        raise StartRefused(5, [f"BUSY fleet: {total} workers running across all providers (max "
                               f"{max_total}). Wait for one to finish."], kind="busy")

    if os.environ.get("FLEET_BUS"):
        broot = Path(os.environ["FLEET_BUS"])
    else:
        try:
            broot = default_bus_root(os.getcwd())
        except NotInRepo:
            broot = default_bus_root(workdir)
    bus = Bus(broot)
    bus.touch_supervisor(ident.name)   # the supervisor's liveness record, for orphan checks
    now = time.time()
    info = {"role": "worker", "provider": provider, "adapter": adapter, "supervisor": ident.name,
            "cwd": str(workdir), "registered": now}
    name = claim_name(bus, provider, info)
    task_id = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{name}"
    task_dir = runs / task_id
    try:
        task_dir.mkdir()
    except FileExistsError:   # same name under another bus root, same second
        task_id = f"{task_id}-{os.getpid()}"
        task_dir = runs / task_id
        task_dir.mkdir()
    bus.register(name, {**info, "task_id": task_id})

    (task_dir / "brief.md").write_text(brief_text, encoding="utf-8")
    (task_dir / "pre-state").write_text(_pre_state(workdir), encoding="utf-8")
    _write_json(task_dir / "meta.json", {
        "task_id": task_id, "provider": provider, "adapter": adapter, "model": choice.model,
        "format": "fleet", "started": int(now), "live": True, "name": name})
    _write_json(task_dir / "spec.json", {
        "name": name, "task_id": task_id, "provider": provider, "adapter": adapter, "cwd": str(workdir),
        "model": choice.model or None, "effort": choice.effort or None,
        "model_source": choice.model_source, "effort_source": choice.effort_source,
        "brief_text": brief_text, "resume": resume or None, "supervisor": ident.name,
        "bus_root": str(broot), "sandbox": os.environ.get("FLEET_CODEX_SANDBOX") or "workspace-write",
        "python": sys.executable, "fleet_py": str(FLEET_PY), "max_workers": max_provider,
        "task_type": task_type or None, "registry": reg_path})

    st = WorkerState(name=name, task_id=task_id, provider=provider, adapter=adapter, model=choice.model,
                     effort=choice.effort, model_source=choice.model_source,
                     effort_source=choice.effort_source, supervisor=ident.name, status="STARTING",
                     started=now, updated=now, last_activity=now)
    argv = [sys.executable, "-u", str(FLEET_PY), "pilot", "--task-dir", str(task_dir)]
    try:
        st.pilot_pid = launch_detached(argv, cwd=workdir, env=pilot_env(broot),
                                       log_path=task_dir / "pilot.log")
    except OSError as e:
        st.status, st.error, st.pilot_exit_reason = "FAILED", f"could not launch the pilot: {e}", "launch_failed"
        write_state(task_dir, st)
        raise _error(1, f"could not launch the pilot for {name}: {e}") from e
    write_state(task_dir, st)

    deadline = time.monotonic() + _env_float("FLEET_START_WAIT", START_WAIT)
    while True:
        try:
            st = read_state(task_dir)
        except (OSError, ValueError, TypeError):
            pass
        eff = effective_status(st)
        if st.session_id or eff in TERMINAL or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return {
        "task_id": task_id, "task_dir": str(task_dir), "provider": provider, "adapter": adapter,
        "name": name, "model": choice.model, "model_source": choice.model_source,
        "effort": choice.effort, "effort_source": choice.effort_source,
        "session": st.session_id or "pending", "mode": st.mode if st.session_id else "pending",
        "watch": st.watch if st.session_id else "pending", "log": str(task_dir / "events.jsonl"),
        "check": f"bash {SCRIPTS_DIR / 'fleet-status.sh'} {task_id}", "status": eff,
        "warnings": list(choice.warnings)}


def format_dispatched(res: dict) -> str:
    return "\n".join([
        "DISPATCHED",
        f"TASK_ID {res['task_id']}",
        f"PROVIDER {res['provider']}",
        f"NAME {res['name']}",
        f"MODEL {res['model'] or '(cli default)'} (source: {res['model_source']})",
        f"EFFORT {res['effort'] or '(cli default)'} (source: {res['effort_source']})",
        f"SESSION {res['session']}",
        f"MODE {res['mode']}",
        f"WATCH {res['watch']}",
        f"LOG {res['log']}",
        f"CHECK {res['check']}",
    ])


# -- status --------------------------------------------------------------------------------

def _events(task_dir: Path) -> list[dict]:
    out = []
    try:
        raw = (task_dir / "events.jsonl").read_bytes()
    except OSError:
        return out
    for line in raw.split(b"\n"):
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _quote(s: str) -> str:
    return f'"{s}"' if " " in s else s


def format_status(task_dir: str | Path) -> str:
    """The fleet-status.sh report of one live task: today's line keys
    (TASK, PROVIDER ... MODEL ..., SESSION, STATUS, LAST_EVENT, USAGE,
    FINAL_MESSAGE:, NEXT:) plus NAME, MODE, WATCH, HELD and QUOTA."""
    td = Path(task_dir)
    st = read_state(td)
    eff = display_status(st)
    events = _events(td)
    out = [f"TASK {st.task_id}", f"NAME {st.name}", f"PROVIDER {st.provider} MODEL {st.model or '(cli default)'}"]
    if st.session_id:
        out.append(f"SESSION {st.session_id}")
    out.append(f"MODE {st.mode}")
    if st.watch:
        out.append(f"WATCH {st.watch}")
    out.append(f"STATUS {eff}")
    if events:
        e = events[-1]
        out.append(f"LAST_EVENT {e.get('type', 'unknown')}: {str(e.get('text') or '')[:120]}")
    out.append(f"HELD {st.held_count}")
    if st.quota:
        out.append(f"QUOTA {json.dumps(st.quota, ensure_ascii=False)}")
    if eff in ("RUNNING", "STARTING"):
        return "\n".join(out)
    if eff in ("IDLE", "CLOSED", "DONE", "HANDED_OFF"):
        u = st.usage or {}
        out.append(f"USAGE in={u.get('input_tokens', 0)} out={u.get('output_tokens', 0)}")
        final = next((e.get("text") or "" for e in reversed(events)
                      if e.get("type") == "turn_completed" and not (e.get("data") or {}).get("user")), "")
        out.append("FINAL_MESSAGE:")
        out.append(final)
        if eff == "IDLE":
            out.append(f"NOTE {st.name} is idle and keeps its session: message it to continue, or stop it.")
        elif eff == "CLOSED":
            out.append(f"NOTE {st.name} was closed after FLEET_IDLE_TIMEOUT with no traffic; messages to it are "
                       "not delivered. Its session is kept: resume it as a new worker (fleet_start with resume "
                       f"{st.session_id or '<session>'}) to continue.")
        elif eff == "HANDED_OFF":
            out.append(f"NOTE {st.name} was handed off to the user; its session stays open for them.")
        py = _quote(sys.executable)
        ledger = _quote(str(SCRIPTS_DIR / "ledger.py"))
        out.append("NEXT: review git diff, run the brief's acceptance commands, then record the outcome:")
        out.append(f"  {py} {ledger} append --provider {st.provider} --model '{st.model}' "
                   f"--effort '{st.effort}' --task-type <type> "
                   f"--outcome <accepted|remediated|absorbed|failed> --task-id {st.task_id}")
        return "\n".join(out)
    if eff == "RATE_LIMITED":
        try:
            until = (td.parent / f"cooldown-{st.provider}").read_text(encoding="utf-8").strip()
        except OSError:
            until = "?"
        out.append(f"COOLDOWN_UNTIL {until} (epoch, provider: {st.provider})")
        out.append(f"NOTE {st.provider} is blocked until the cooldown expires. Re-dispatch this brief on the "
                   "next provider in the cascade; absorb only if none remain.")
    elif eff == "AUTH_ERROR":
        out.append(f"NOTE {st.provider} authentication failed: {st.error or ''}".rstrip(": ")
                   + ". Tell the user to re-authenticate that CLI. Re-dispatch on the next provider in the "
                     "cascade meanwhile.")
    elif eff == "FAILED":
        out.append("ERRORS:")
        out.append(st.error or "")
        out.append("NOTE if the failure traces to an ambiguous brief, retry once with a corrected brief; "
                   "otherwise try the next provider or absorb. Record the outcome in the ledger.")
    else:  # INCOMPLETE
        why = st.error or "the pilot is gone without saying why"
        out.append(f"NOTE worker stopped unexpectedly ({why}). Inspect the log and git diff, revert partial "
                   "changes, treat as FAILED.")
        out.append(f"LOG {td / 'events.jsonl'}")
    return "\n".join(out)


# -- the pilot -----------------------------------------------------------------------------

def make_driver(adapter: str, spec: WorkerSpec, emit, *, log_dir: Path):
    if adapter == "codex":
        from .drivers.codex import CodexDriver
        return CodexDriver(spec, emit, log_dir=log_dir)
    if adapter == "grok":
        from .drivers.grok import GrokDriver
        return GrokDriver(spec, emit, log_dir=log_dir)
    if adapter == "antigravity":
        from .drivers.antigravity import AntigravityDriver
        return AntigravityDriver(spec, emit, log_dir=log_dir)
    raise ValueError(f"no live driver for adapter {adapter!r}")


class Pilot:
    def __init__(self, task_dir: Path):
        self.dir = Path(task_dir)
        self.spec = json.loads((self.dir / "spec.json").read_text(encoding="utf-8"))
        self.name: str = self.spec["name"]
        self.runs = self.dir.parent
        self.bus = Bus(Path(self.spec["bus_root"]))
        self.log = EventLog(self.dir / "events.jsonl")
        self.tick = max(0.02, _env_float("FLEET_PILOT_TICK", 0.5))
        self.quiet = _env_float("FLEET_USER_QUIET", 300)
        self.idle_timeout = _env_float("FLEET_IDLE_TIMEOUT", 7200)
        self.stall_timeout = _env_float("FLEET_STALL_TIMEOUT", 3600)
        self.last_event = time.monotonic()   # the last driver event (any type): the stall clock
        self.ask_window = float(MAX_ASK_WAIT)
        self.events: queue.Queue = queue.Queue()
        self._log_lock = threading.Lock()
        self.st: WorkerState | None = None
        self.driver = None
        self._saved: dict | None = None
        self.forced: set[str] = set()       # held ids a `release` control delivers (decided as the user's)
        self.user_hold_noted = False        # the supervisor was told its message waits for the user
        self.pending_error: tuple[str, str] | None = None   # an error of our turn, not yet settled
        self.error_noted = False    # ... and the supervisor was told about it
        self.error_fresh = False    # ... and it arrived this tick (its turn_completed may be right behind)
        self.plan_verdicts: dict[str, str | None] = {}   # model -> the CLI's "not included" line, or None
        self.brief_turn: str | None = None   # the turn id the brief started
        self.died: str | None = None

    # -- events and messages ----------------------------------------------------------
    def note(self, type: str, text: str = "", **data: Any) -> None:
        """An event of the pilot's own: logged, not acted on."""
        with self._log_lock:
            self.log.emit(type, text, **data)

    def _driver_emit(self, type: str, text: str = "", **data: Any) -> dict:
        with self._log_lock:
            ev = self.log.emit(type, text, **data)
        self.events.put(ev)
        return ev

    def _post(self, sender: Identity, body: str, kind: str) -> None:
        """The pilot's own post (on the worker's account, the user's or
        fleet's): off the worker's send cap, still hop-counted."""
        sup = self.st.supervisor
        try:
            self.bus.post(sender, sup, body, kind, task=self.st.task_id, pilot=True)
        except SendRefused as e:
            self.note("system", f"{kind} message to {sup} refused: {e.reason}")
        except (OSError, ValueError) as e:
            self.note("system", f"could not post a {kind} message to {sup}: {e}")

    def _system(self, body: str) -> None:
        self._post(Identity(SYSTEM_SENDER, "worker", self.st.supervisor), body, "system")

    # -- state ------------------------------------------------------------------------
    def _save(self, force: bool = False) -> None:
        self._sync()   # adopt may have changed the supervisor since the last tick; never write it back stale
        d = asdict(self.st)
        d.pop("updated")
        if not force and d == self._saved:
            return
        self.st.updated = time.time()
        write_state(self.dir, self.st)
        self._saved = d

    def _sync(self) -> None:
        """Pick up what others may change on disk: the supervisor (adoption)."""
        try:
            disk = read_state(self.dir)
        except (OSError, ValueError, TypeError):
            return
        self.st.supervisor = disk.supervisor

    def _wait_state(self) -> WorkerState | None:
        deadline = time.monotonic() + STATE_WAIT
        while True:
            try:
                return read_state(self.dir)
            except (OSError, ValueError, TypeError):
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.05)

    # -- lifecycle --------------------------------------------------------------------
    def run(self) -> int:
        st = self._wait_state()
        if st is None:
            print(f"pilot: no state.json in {self.dir} after {STATE_WAIT:.0f}s", file=sys.stderr)
            return 2
        self.st = st
        st.pilot_pid = os.getpid()
        self._recover()
        try:
            return self._run()
        except Exception as e:  # noqa: BLE001 - a pilot must leave a status behind
            traceback.print_exc()
            return self._finish("INCOMPLETE", "pilot_error", error=f"pilot error: {e!r}",
                                notice=f"{self.name}: its pilot failed ({e!r}); the worker is stopped. "
                                       f"See {self.dir / 'pilot.log'}.")
        finally:
            if self.driver is not None:
                self.driver.close()
            self._recover()

    def _recover(self) -> None:
        """Messages a pilot took but never settled go back in the inbox, unread."""
        try:
            n = self.bus.recover(self.name)
        except (OSError, ValueError) as e:
            self.note("system", f"could not recover in-flight messages: {e}")
            return
        if n:
            self.note("system", f"{n} in-flight message(s) returned to the inbox unread")

    def _run(self) -> int:
        s, st = self.spec, self.st
        spec = WorkerSpec(name=self.name, provider=s["provider"], adapter=s["adapter"], cwd=s["cwd"],
                          model=s.get("model") or None, effort=s.get("effort") or None,
                          brief_text=s["brief_text"], resume=s.get("resume") or None,
                          supervisor=st.supervisor, bus_root=s["bus_root"],
                          sandbox=s.get("sandbox") or "workspace-write",
                          python=s.get("python") or sys.executable, fleet_py=s.get("fleet_py") or str(FLEET_PY))
        self.driver = make_driver(s["adapter"], spec, self._driver_emit, log_dir=self.dir / "logs")
        try:
            res = self.driver.open()
        except DriverError as e:   # e.g. set_config_option refused a model the plan excludes
            return self._fail(*self._diagnose(e.kind, str(e), e.model))
        st.session_id, st.mode, st.watch = res.session_id, res.mode, res.watch_hint
        self._save()
        try:
            st.turn_id = self.brief_turn = self.driver.start_turn(spec.brief_text)
        except DriverError as e:
            kind, message = self._diagnose(e.kind, str(e), e.model)
            if kind != "plan":
                return self._fail(kind, message)
            # the session is open: the worker waits for a model its plan includes
            self._report_error(kind, message, brief=True)
            st.status, st.turn_id, st.last_activity = "IDLE", None, time.time()
        else:
            st.status, st.last_activity, self.last_event = "RUNNING", time.time(), time.monotonic()
        self._save()
        while True:
            rc = self._tick()
            if rc is not None:
                return rc
            time.sleep(self.tick)

    def _tick(self) -> int | None:
        st = self.st
        self._sync()
        dead = not self.driver.alive
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                break
            self._on_event(ev)
        if dead or self.died is not None:
            why = self.died or f"the {st.adapter} session is gone"
            return self._finish("INCOMPLETE", "driver_exited", error=why,
                                notice=f"{self.name}: its {st.adapter} session ended unexpectedly ({why}); "
                                       "status INCOMPLETE. Inspect the log and git diff; treat partial "
                                       "changes as untrusted.")
        if self.pending_error is not None:
            kind, message = self.pending_error
            if self.driver.running:   # e.g. a Grok prompt failed while a queued one runs on
                if not self.error_noted:
                    self._report_error(kind, message)
            elif self.error_fresh:
                # Grok emits a failed last prompt's error and the turn's
                # turn_completed back to back: give the latter a tick to land
                # before taking the error as the end of the turn.
                self.error_fresh = False
            elif kind == "plan":
                # the plan excludes the model: the turn is over, the worker is
                # not (fleet_set can switch its model)
                if not self.error_noted:
                    self._report_error(kind, message)
                self.pending_error, self.error_noted = None, False
                st.status, st.turn_id = "IDLE", None
            else:
                return self._fail(kind, message)
        rc = self._controls()
        if rc is not None:
            return rc
        now = time.time()
        if st.user_active_until and now >= st.user_active_until:
            st.user_active_until = 0.0
            self.user_hold_noted = False
            self.bus.release(self.name)
        rc = self._inbox(now)
        if rc is not None:
            return rc
        if st.status == "RUNNING" and time.monotonic() - self.last_event >= self.stall_timeout:
            # No driver event at all for that long: the turn is wedged (a lost
            # turn end, a hung tool). Free the slot rather than run forever.
            notice = (f"{self.name} stalled: no activity for {int(self.stall_timeout // 60)} min; "
                      "marked INCOMPLETE")
            self.driver.interrupt()
            return self._finish("INCOMPLETE", "stalled", error=notice, notice=notice)
        st.held_count = len(self.bus.held(self.name))
        if (st.status == "IDLE" and not st.wake_queued and not self.driver.running
                and time.time() - st.last_activity >= self.idle_timeout):
            st.pilot_exit_reason = "idle_timeout"
            self._save(force=True)
            self.note("system", f"idle for {self.idle_timeout:.0f}s: the pilot exits (status stays IDLE)")
            self.driver.close()
            return 0
        self._save()
        return None

    def _on_event(self, ev: dict) -> None:
        st, t, text = self.st, ev.get("type"), ev.get("text") or ""
        data = ev.get("data") or {}
        self.last_event = time.monotonic()
        if t in ("turn_started", "turn_completed", "agent_message", "tool", "user_turn"):
            st.last_activity = time.time()
        if t == "session":
            st.session_id = data.get("session_id") or st.session_id
            st.mode = data.get("mode") or st.mode
            st.watch = data.get("watch") or st.watch
        elif t == "turn_started":
            st.status, st.turn_id = "RUNNING", data.get("turn_id") or st.turn_id
        elif t == "usage":
            for k, v in data.items():
                if k == "quota":
                    if v:
                        st.quota = v
                elif k.endswith("tokens") and v is not None:
                    st.usage[k] = v
        elif t == "user_turn":
            st.user_active_until = max(st.user_active_until, time.time() + self.quiet)
            st.status = "RUNNING"
            self.user_hold_noted = False
            self._post(Identity(USER_NAME, "worker", st.supervisor),
                       f"in {self.name}'s session: {text}", "user")
        elif t == "turn_completed":
            if data.get("user"):
                st.user_active_until = max(st.user_active_until, time.time() + self.quiet)
                if st.turn_id is None:
                    st.status = "IDLE"
                return
            if self.pending_error is not None and not self.error_noted:
                # an error inside a turn that still completed (a failed Grok
                # prompt next to one that finished): tell the supervisor, and
                # keep a rate error's cooldown, though the worker goes IDLE
                self._report_error(*self.pending_error)
            self.pending_error, self.error_noted, self.error_fresh = None, False, False
            st.status, st.turn_id = "IDLE", None
            body = text[:STATUS_CHARS] + ("…" if len(text) > STATUS_CHARS else "")
            self._post(Identity(self.name, "worker", st.supervisor),
                       body or "(turn finished without a final message)", "status")
        elif t == "error":
            message = data.get("message") or text
            if data.get("exited"):
                self.died = message
            elif data.get("user"):
                self._system(f"{self.name}: a turn the user started failed: {message}")
            else:
                self.pending_error = self._diagnose(data.get("kind") or "other", message, data.get("model"))
                self.error_noted, self.error_fresh = False, True
        elif t == "system" and data.get("exited"):
            self.died = text
        elif t == "system" and ("effort_dropped" in data or data.get("model_changed")):
            # Antigravity changed the model and the session now runs the level
            # agy picked for it: no effort was chosen, the chosen one was
            # dropped by the switch, or one was refused after it. The state
            # follows what the session runs (at start the model is the one
            # chosen, so its source stays as it was).
            if data.get("model") and data["model"] != st.model:
                st.model, st.model_source = data["model"], "user"
            st.effort, st.effort_source = data.get("effort") or "", "cli default"

    def _write_cooldown(self) -> int:
        """<runs>/cooldown-<provider> = now + FLEET_COOLDOWN_SECONDS (default
        900), as the one-shot path writes it. Returns the seconds."""
        secs = _int(os.environ.get("FLEET_COOLDOWN_SECONDS"), 900)
        until = int(time.time()) + secs
        try:
            (self.runs / f"cooldown-{self.st.provider}").write_text(f"{until}\n", encoding="utf-8")
        except OSError as e:
            self.note("system", f"could not write the cooldown file: {e}")
        return secs

    def _diagnose(self, kind: str, message: str, named: str | None = None) -> tuple[str, str]:
        """Find the real cause of a Grok `rate` error. Grok reports a model the
        user's plan excludes as "Rate limited" (its error data usually says
        more, and the driver then reports `plan` itself, with the model the
        error names as `named`); when it does not, a one-shot `grok -p -m
        <st.model>` shows the CLI's own sentence. That probe runs at most once
        per worker and model: the verdict is kept. A model found excluded is
        recorded for fleet_start/fleet_set: the one the error names, or the one
        the probe ran on. Never st.model on a guess: the user may have switched
        models in Grok's own UI, so when the error names none, nothing is
        recorded. Anything else stays as it was."""
        st = self.st
        if kind == "rate" and st.adapter == "grok" and st.model:
            if st.model not in self.plan_verdicts:
                from .drivers import grok as grok_driver
                self.plan_verdicts[st.model] = grok_driver.probe_plan_exclusion(st.model, self.spec.get("cwd"))
            line = self.plan_verdicts[st.model]
            if line:
                kind, message, named = "plan", line, st.model
        elif kind == "plan" and named:
            self.plan_verdicts.setdefault(named, message)
        if kind == "plan" and named:
            from . import inspectors
            inspectors.record_excluded(st.adapter, named, message)
        return kind, message

    def _report_error(self, kind: str, message: str, *, brief: bool | None = None) -> None:
        """One system message for an error inside a turn that went on (or
        still completed); the worker keeps running. A rate error still sets
        the provider's cooldown: that signal must not be lost. A plan error
        used up the text of its turn (`brief`: the brief's turn; by default,
        whether the current turn is), so the supervisor must send it again
        once fleet_set has switched the model."""
        self.error_noted = True
        if kind == "plan":
            if brief is None:
                brief = self.st.turn_id is not None and self.st.turn_id == self.brief_turn
            text = "the brief" if brief else "the message that started that turn"
            self._system(f"{self.name}: {message} — {PLAN_ADVICE}. The worker is still alive: fleet_set it to "
                         f"a model your plan includes, then fleet_send {text} again (the failed turn used it up).")
            return
        notice = f"{self.name}: a {kind} error in its turn, which went on: {message}"
        if kind == "rate":
            secs = self._write_cooldown()
            notice += (f" — {self.st.provider} is in cooldown for {secs}s; dispatch new work on the next "
                       "provider in the cascade.")
        self._system(notice)

    def _fail(self, kind: str, message: str) -> int:
        status = ERROR_STATUS.get(kind, "FAILED")
        notice = f"{self.name} {status}: {message}"
        if status == "RATE_LIMITED":
            secs = self._write_cooldown()
            notice += (f" — {self.st.provider} is in cooldown for {secs}s; re-dispatch on the next "
                       "provider in the cascade.")
        elif status == "AUTH_ERROR":
            notice += f" — the user needs to re-authenticate the {self.st.adapter} CLI."
        elif kind == "plan":   # the session could not even open on this model
            notice += f" — {PLAN_ADVICE}."
        return self._finish(status, status.lower(), error=message, notice=notice)

    def _finish(self, status: str, reason: str, *, error: str | None = None, notice: str | None = None) -> int:
        st = self.st
        if status == "DONE" and self.driver is not None and self.driver.running:
            self.driver.interrupt()
        st.status, st.pilot_exit_reason, st.turn_id = status, reason, None
        if error:
            st.error = error
        self._save(force=True)
        if notice:
            self._system(notice)
        self.note("system", f"pilot exits: {status} ({reason})")
        if self.driver is not None:
            self.driver.close()
        return 0 if status in ("DONE", "HANDED_OFF") else 1

    # -- control ----------------------------------------------------------------------
    def _controls(self) -> int | None:
        d = self.dir / "control"
        if not d.is_dir():
            return None
        for p in sorted(d.glob("*.json")):
            try:
                c = json.loads(p.read_text(encoding="utf-8"))
                op, args, sender = c.get("op"), c.get("args") or {}, c.get("from")
            except (OSError, ValueError, AttributeError):
                op, args, sender = None, {}, None
            if sender not in (self.st.supervisor, USER_NAME, SYSTEM_SENDER):
                self.note("system", f"ignored control {p.name} from {sender!r}")
                rc = None
            else:
                rc = self._apply(op, args if isinstance(args, dict) else {})
            self._unlink(p)
            if rc is not None:
                return rc
        return None

    @staticmethod
    def _unlink(p: Path) -> None:
        for _ in range(50):
            try:
                p.unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:
                time.sleep(0.02)

    def _apply(self, op: str | None, args: dict) -> int | None:
        st = self.st
        self.note("system", f"control: {op}", op=op, args=args)
        if op == "set":
            model, effort = args.get("model") or None, args.get("effort") or None
            if self.driver.set_model(model, effort):
                if model:
                    st.model, st.model_source = model, "user"
                if effort:
                    st.effort, st.effort_source = effort, "user"
            else:
                self._system(f"{self.name}: {st.adapter} could not switch to model={model} effort={effort}")
        elif op == "interrupt":
            self.driver.interrupt()
        elif op == "stop":
            return self._finish("DONE", "stopped")
        elif op == "handoff":
            return self._finish("HANDED_OFF", "handed_off")
        elif op == "pause":
            st.paused = True
        elif op == "resume":
            st.paused, st.user_active_until = False, 0.0
            self.bus.release(self.name)
        elif op == "release":
            self.forced.update(m.id for m in self.bus.held(self.name))
            self.bus.release(self.name)
        else:
            self.note("system", f"unknown control op {op!r}")
        return None

    # -- inbox ------------------------------------------------------------------------
    def _at_cap(self) -> bool:
        total, per = running_counts(self.runs)
        max_provider = _int(self.spec.get("max_workers"), 2)
        max_total = _int(os.environ.get("FLEET_MAX_WORKERS_TOTAL"), 4)
        return per.get(self.st.provider, 0) >= max_provider or total >= max_total

    def _inbox(self, now: float) -> int | None:
        """Deliver what the rules allow. Returns an exit code when the worker
        failed (a wake refused for rate or auth reasons), else None."""
        st = self.st
        wake_waiting = False
        for m in self.bus.fetch(self.name):
            if self._awaited(m, now):
                continue   # a fleet_ask in the worker's turn is waiting for exactly this
            forced = m.id in self.forced
            rule_msg = replace(m, sender=USER_NAME, broadcast=False) if forced else m
            running = self.driver.running
            action = decide_delivery(st, rule_msg, now=now, driver_running=running, at_cap=False)
            if action == "start_turn" and self._at_cap():
                action = "queue_wake"
            if action == "drop":
                continue
            if action == "hold":
                if self.bus.hold(self.name, [m.id]):
                    why = "paused" if st.paused else ("user active" if now < st.user_active_until else "idle")
                    self.note("held", f"held {m.id} from {m.sender} ({why})", id=m.id, sender=m.sender, why=why)
                    if why == "user active" and m.sender == st.supervisor and not self.user_hold_noted:
                        self.user_hold_noted = True
                        self._system(f"{self.name}: the user is active in its session, so your message is "
                                     f"held until they have been quiet for {self.quiet:.0f}s "
                                     "(or release it now).")
                continue
            if action == "queue_wake":
                wake_waiting = True
                if not st.wake_queued:
                    st.wake_queued = True
                    self._system(f"{self.name}: wake queued: at cap. Your message starts its next turn "
                                 "when a worker slot frees.")
                continue
            # Take the message before injecting it: once taken, no inbox read or
            # ask can have it too, and a message someone else took isn't injected.
            if not self.bus.take(self.name, m.id):
                continue
            text = format_injection(m)
            if action == "steer":
                if not self.driver.steer(text):
                    self.bus.untake(self.name, m.id)
                    break   # the turn ended underneath: decided again next tick
            else:
                try:
                    st.turn_id = self.driver.start_turn(text)
                except DriverError as e:
                    self.bus.untake(self.name, m.id)
                    kind, why = self._diagnose(e.kind, str(e), e.model)
                    if kind in ERROR_STATUS:   # rate or auth: as for the brief's turn
                        return self._fail(kind, why)
                    if kind == "plan":
                        why = f"{why} — {PLAN_ADVICE}"
                    self._wake_refused(m, DriverError(why, kind=kind, code=e.code))
                    continue
                st.status, st.last_activity, st.wake_queued = "RUNNING", time.time(), False
                self.last_event = time.monotonic()   # a new turn: the stall clock starts now
            settled = self.bus.settle(self.name, m.id)
            self.forced.discard(m.id)
            self.note("delivered", f"{m.id} from {m.sender} ({action})", id=m.id, sender=m.sender, how=action,
                      acked=settled)
            if action == "start_turn" and self.bus.held(self.name):
                self.bus.release(self.name)   # held peer messages can now steer the woken turn
        else:   # every message was decided: a wake still queued is one still waiting
            if not wake_waiting:
                st.wake_queued = False
        return None

    def _awaited(self, m: Message, now: float) -> bool:
        """Whether `m` answers a question this worker asked less than the ask
        window ago: its fleet_ask may still be polling for it, so the pilot
        leaves it alone until then (after that it is delivered as usual)."""
        if m.kind != "answer" or not m.in_reply_to:
            return False
        q = self.bus.logged(m.in_reply_to)
        return (q is not None and q.get("from") == self.name and q.get("kind") == "question"
                and now - float(q.get("ts") or 0) < self.ask_window)

    def _wake_refused(self, m: Message, e: DriverError) -> None:
        """The harness refused the turn a message was to start: tell the
        supervisor once and hold the message (a `release` retries it), rather
        than retrying it every tick."""
        self.forced.discard(m.id)
        self.bus.hold(self.name, [m.id])
        self.note("held", f"held {m.id} from {m.sender} (the turn it would start was refused)",
                  id=m.id, sender=m.sender, why="start_refused", error=str(e))
        self._system(f"{self.name}: could not start a turn for message {m.id} from {m.sender}: {e}. "
                     "The message is held; release it to retry.")


def run_pilot(task_dir: Path) -> int:
    return Pilot(Path(task_dir)).run()
