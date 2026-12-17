"""Messaging and control commands: the layer under the fleet CLI and the MCP server.

Every command takes the caller's Identity first and returns a plain dict, so
the CLI prints it and the MCP server serialises it. Workers may send, read
their own inbox, ask, `who` and watch; everything else is supervisor-only and
raises PermissionError("workers can't <op>") for a worker identity.

Control ops (set, interrupt, stop, handoff, pause, resume, release) are written
as control files for the worker's pilot. A worker whose pilot is not running
has nobody to read them, so `stop`, `handoff` and `release` act on the state
and the bus directly and the rest refuse.

`start` starts a worker the way fleet-dispatch.sh does; its refusals raise
pilot.StartRefused (exit code + the lines the scripts print).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import Iterator, TextIO

from .bus import Bus, Message, SendRefused, SYSTEM_SENDER, USER_NAME, one_line, quote
from .identity import NO_IDENTITY, Identity
from .paths import bus_root, find_bash, runs_dir
from .pilot import (LIVE_ADAPTERS, MAX_ASK_WAIT, TERMINAL, SCRIPTS_DIR, StartRefused, _load_registry,
                    format_status, start_live, write_control)
from .state import STATE_FILE, WorkerState, display_status, pid_alive, read_state, write_state

ORPHAN_SECONDS = 900
ASK_POLL = 0.2
PENDING_NOTE = "the answer will arrive as a pushed message"
DISPATCH_TIMEOUT = 180.0   # fleet-dispatch.sh waits ~10 s for a session id; this is the backstop
NO_BASH = "one-shot dispatch needs Git Bash (install Git for Windows) or a live provider"
_MESSAGE_FIELDS = {f.name for f in fields(Message)}
_KEY_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)(?: (.*))?$")
_SECTION = re.compile(r"^[A-Z][A-Z0-9_]*:")   # FINAL_MESSAGE:, ERRORS:, NEXT: ... (free text follows)


# -- plumbing ---------------------------------------------------------------------------

def _bus() -> Bus:
    return Bus(bus_root(os.getcwd()))


def _require_supervisor(ident: Identity, op: str) -> None:
    if ident.role != "supervisor":
        raise PermissionError(f"workers can't {op}" if ident.role == "worker" else NO_IDENTITY)


def _touch(bus: Bus, ident: Identity, *, read_only: bool = False) -> None:
    """Every command that reads or posts calls this first: role "none" (a
    process fleet doesn't know, e.g. a Grok hook or a plain terminal) gets no
    further, except into a read-only, non-consuming view (read_only: who,
    status, a worker's events, messages meant for the user), which records
    nothing."""
    if ident.role not in ("supervisor", "worker"):
        if read_only:
            return
        raise PermissionError(NO_IDENTITY)
    if ident.role == "supervisor":
        bus.touch_supervisor(ident.name)


def clamp_wait(seconds: float) -> float:
    try:
        return max(0.0, min(float(seconds), MAX_ASK_WAIT))
    except (TypeError, ValueError):
        return 0.0


def _orphan_seconds() -> float:
    try:
        return float(os.environ.get("FLEET_ORPHAN_SECONDS", ORPHAN_SECONDS))
    except ValueError:
        return float(ORPHAN_SECONDS)


def message_from_log(d: dict) -> Message:
    """A log.jsonl line carries an extra "post" key that Message.from_json
    rejects; keep only the fields Message has."""
    d = dict(d)
    d["sender"] = d.pop("from")
    return Message(**{k: v for k, v in d.items() if k in _MESSAGE_FIELDS})


def _msg_dict(m: Message) -> dict:
    return json.loads(m.to_json())


def _locate(bus: Bus, name: str) -> tuple[dict | None, Path | None]:
    """(registry record, task dir holding the worker's state.json)."""
    info = bus.agents().get(name)
    if info is None or info.get("role") == "supervisor":
        return None, None
    roots = [runs_dir(os.getcwd())]
    if info.get("cwd"):
        roots.append(runs_dir(info["cwd"]))
    task_id = info.get("task_id")
    for root in roots:
        if task_id and (root / task_id / STATE_FILE).is_file():
            return info, root / task_id
    for root in roots:  # no task_id recorded: search by name
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if (d / STATE_FILE).is_file():
                    try:
                        if read_state(d).name == name:
                            return info, d
                    except (OSError, ValueError, TypeError):
                        continue
    return info, None


def _pilot_alive(st: WorkerState) -> bool:
    return st.status not in TERMINAL and pid_alive(st.pilot_pid)


def _dead_text(name: str, st: WorkerState) -> str:
    return f"{name} is {display_status(st)} (pilot not running)"


def _is_orphan(agents: dict[str, dict], supervisor: str | None, started: float, now: float) -> bool:
    """No live process behind the supervisor and no recent activity from it. A
    supervisor with no record at all counts once the worker is old enough."""
    limit = _orphan_seconds()
    rec = agents.get(supervisor or "")
    if rec is None or rec.get("role") != "supervisor":
        return now - (started or 0) > limit
    if pid_alive(rec.get("pid")):
        return False
    return now - float(rec.get("last_seen") or 0) > limit


# -- messaging --------------------------------------------------------------------------

def _post(bus: Bus, ident: Identity, to: str, body: str, kind: str,
          in_reply_to: str | None, for_user: bool) -> tuple[list[Message] | None, dict | None]:
    try:
        return bus.post(ident, to, body, kind, in_reply_to=in_reply_to, for_user=for_user), None
    except SendRefused as e:
        return None, {"refused": e.reason}
    except ValueError as e:
        return None, {"refused": str(e)}


def _warn_dead(bus: Bus, recipients: list[str]) -> str | None:
    notes = []
    for r in dict.fromkeys(recipients):
        info, td = _locate(bus, r)
        if td is None:
            continue
        try:
            st = read_state(td)
        except (OSError, ValueError, TypeError):
            continue
        if not _pilot_alive(st):
            # Its inbox is never read again: a resumed session runs as a new
            # worker with a new name and its own inbox.
            notes.append(f"{r} is {display_status(st)} (pilot not running), so nothing will read this "
                         "message. Resuming its session starts a new worker under a new name: send it there.")
    return "; ".join(notes) or None


def send(ident: Identity, to: str, body: str, kind: str = "message",
         in_reply_to: str | None = None, for_user: bool = False) -> dict:
    bus = _bus()
    _touch(bus, ident)
    sent, refused = _post(bus, ident, to, body, kind, in_reply_to, for_user)
    if refused:
        return refused
    out: dict = {"sent": [m.id for m in sent], "to": sorted({m.to for m in sent})}
    warning = _warn_dead(bus, [m.to for m in sent])
    if warning:
        out["warning"] = warning
    return out


def inbox(ident: Identity, unread_only: bool = True) -> dict:
    """Unread messages, acked as they are returned. Only ids this call really
    claimed are returned: another consumer may have taken one in between."""
    bus = _bus()
    _touch(bus, ident)
    unread = bus.fetch(ident.name)
    claimed = set(bus.ack(ident.name, [m.id for m in unread]))
    msgs = [m for m in unread if m.id in claimed]
    if not unread_only:
        have = {m.id for m in unread}
        msgs += [m for m in bus.fetch(ident.name, include_read=True) if m.id not in have]
        msgs.sort(key=lambda m: m.id)
    return {"messages": [_msg_dict(m) for m in msgs], "count": len(msgs)}


def ask(ident: Identity, to: str, question: str, wait_seconds: float = 30) -> dict:
    bus = _bus()
    _touch(bus, ident)
    if to == "all":
        return {"refused": "ask needs one recipient, not 'all'"}
    sent, refused = _post(bus, ident, to, question, "question", None, False)
    if refused:
        return refused
    qid = sent[0].id
    warning = _warn_dead(bus, [sent[0].to])
    deadline = time.monotonic() + clamp_wait(wait_seconds)
    while True:
        for m in bus.fetch(ident.name):
            if m.kind == "answer" and m.in_reply_to == qid and bus.ack(ident.name, [m.id]):
                out = {"answer": m.body, "from": m.sender, "id": m.id, "question": qid}
                if warning:
                    out["warning"] = warning
                return out
        if time.monotonic() >= deadline:
            break
        time.sleep(min(ASK_POLL, max(0.0, deadline - time.monotonic())))
    out = {"pending": qid, "note": PENDING_NOTE}
    if warning:
        out["warning"] = warning
    return out


# -- who / status -----------------------------------------------------------------------

def _worker_row(info: dict, st: WorkerState | None, agents: dict[str, dict], now: float) -> dict:
    row = {"harness": info.get("adapter") or info.get("provider"), "model": "", "effort": "",
           "status": "UNKNOWN", "supervisor": info.get("supervisor"), "orphaned": False}
    started = info.get("registered") or 0
    if st is not None:
        row.update(harness=st.adapter, model=st.model, effort=st.effort, status=display_status(st),
                   supervisor=st.supervisor)
        started = st.started or started
    row["orphaned"] = (row["status"] not in TERMINAL + ("CLOSED",)
                       and _is_orphan(agents, row["supervisor"], started, now))
    return row


def who(ident: Identity) -> dict:
    bus = _bus()
    _touch(bus, ident, read_only=True)
    agents = bus.agents()
    now = time.time()
    rows = []
    for name, info in agents.items():
        if info.get("role") == "supervisor":
            rows.append({"name": name, "role": "supervisor", "last_seen": info.get("last_seen"),
                         "alive": pid_alive(info.get("pid"))})
            continue
        _, td = _locate(bus, name)
        st = None
        if td is not None:
            try:
                st = read_state(td)
            except (OSError, ValueError, TypeError):
                st = None
        rows.append({"name": name, "role": "worker", **_worker_row(info, st, agents, now)})
    return {"agents": rows, "you": ident.name}


def status(ident: Identity, name: str | None = None) -> dict:
    if ident.role == "worker" and name not in (None, ident.name):
        raise PermissionError("workers can't status other workers")
    bus = _bus()
    _touch(bus, ident, read_only=True)
    if name is None and ident.role == "worker":
        name = ident.name
    if name is None:
        rows = [r for r in who(ident)["agents"] if r["role"] == "worker"]
        return {"workers": rows}
    info, td = _locate(bus, name)
    if info is None:
        return {"error": f"unknown worker '{name}'"}
    if td is None:
        return {"error": f"{name} has no live state (not a live worker)"}
    st = read_state(td)
    return {"name": name, "status": display_status(st), "text": format_status(td),
            "state": asdict(st), "task_dir": str(td)}


# -- control ----------------------------------------------------------------------------

def _prepare(ident: Identity, name: str, op: str):
    """(bus, task_dir, state) for a control op, or an {"error"} dict."""
    _require_supervisor(ident, op)
    bus = _bus()
    _touch(bus, ident)
    info, td = _locate(bus, name)
    if info is None:
        return {"error": f"unknown worker '{name}'"}
    if td is None:
        return {"error": f"{name} has no live state (not a live worker)"}
    return bus, td, read_state(td)


def _not_owner(ident: Identity, name: str, st: WorkerState) -> dict | None:
    """The refusal for a control the worker's pilot would drop: it takes
    controls only from the worker's own supervisor (fleet_adopt changes that)."""
    if st.supervisor != ident.name:
        return {"error": f"{name} belongs to {st.supervisor}; use fleet_adopt if that supervisor is gone"}
    return None


def _control(ident: Identity, name: str, op: str, **args) -> dict:
    got = _prepare(ident, name, op)
    if isinstance(got, dict):
        return got
    _, td, st = got
    if not _pilot_alive(st):
        return {"error": _dead_text(name, st)}
    refused = _not_owner(ident, name, st)
    if refused:
        return refused
    write_control(td, op, ident.name, **args)
    return {"name": name, "op": op, "queued": True}


def _ledger_command(st: WorkerState) -> str:
    def q(s: str) -> str:
        return f'"{s}"' if " " in s else s
    return (f"{q(sys.executable)} {q(str(SCRIPTS_DIR / 'ledger.py'))} append --provider {st.provider} "
            f"--model '{st.model}' --effort '{st.effort}' --task-type <type> --outcome handed-off "
            f"--task-id {st.task_id}")


def _finish_directly(td: Path, st: WorkerState, status: str, reason: str) -> None:
    st.status, st.pilot_exit_reason, st.updated = status, reason, time.time()
    write_state(td, st)


def interrupt(ident: Identity, name: str) -> dict:
    return _control(ident, name, "interrupt")


def pause(ident: Identity, name: str) -> dict:
    return _control(ident, name, "pause")


def resume(ident: Identity, name: str) -> dict:
    return _control(ident, name, "resume")


def set_model(ident: Identity, name: str, model: str | None = None, effort: str | None = None) -> dict:
    got = _prepare(ident, name, "set")
    if isinstance(got, dict):
        return got
    _, td, st = got
    if not _pilot_alive(st):
        return {"error": _dead_text(name, st)}
    refused = _not_owner(ident, name, st)
    if refused:
        return refused
    if not model and not effort:
        return {"error": "set needs a model, an effort, or both"}
    from . import inspectors  # lazy: spawns the harness on a cache miss
    from .selection import resolve, validate
    snapshot = inspectors.inspect(st.adapter)
    # An effort alone is for the model the worker is running, not the CLI's
    # default one (an Orchestrator takes none). Only when the snapshot lists it:
    # a model it doesn't know keeps the old check.
    on = model or None
    if not on and st.model and any(isinstance(m, dict) and m.get("id") == st.model
                                   for m in (snapshot or {}).get("models") or []):
        on = st.model
    choice = resolve({}, task_type=None, model=on, effort=effort or None)
    errors = validate(choice, snapshot, harness=st.adapter)
    if errors:
        return {"error": "; ".join(errors)}
    args = {k: v for k, v in (("model", model), ("effort", effort)) if v}
    write_control(td, "set", ident.name, **args)
    out = {"name": name, "op": "set", "queued": True, **args}
    if choice.warnings:
        out["warnings"] = choice.warnings
    return out


def stop(ident: Identity, name: str) -> dict:
    got = _prepare(ident, name, "stop")
    if isinstance(got, dict):
        return got
    _, td, st = got
    if _pilot_alive(st):
        refused = _not_owner(ident, name, st)
        if refused:
            return refused
        write_control(td, "stop", ident.name)
        return {"name": name, "op": "stop", "queued": True}
    if st.status in TERMINAL:   # it already ended (FAILED, RATE_LIMITED, ...): keep why
        return {"name": name, "op": "stop", "status": st.status, "note": "pilot was not running; already ended"}
    _finish_directly(td, st, "DONE", "stopped")
    return {"name": name, "op": "stop", "status": "DONE", "note": "pilot was not running; state updated"}


def handoff(ident: Identity, name: str) -> dict:
    got = _prepare(ident, name, "handoff")
    if isinstance(got, dict):
        return got
    _, td, st = got
    out = {"name": name, "op": "handoff", "ledger": _ledger_command(st)}
    if _pilot_alive(st):
        refused = _not_owner(ident, name, st)
        if refused:
            return refused
        write_control(td, "handoff", ident.name)
        out["queued"] = True
    else:
        if st.status != "HANDED_OFF":
            _finish_directly(td, st, "HANDED_OFF", "handed_off")
        out.update(status="HANDED_OFF", note="pilot was not running; state updated")
    return out


def release(ident: Identity, name: str) -> dict:
    got = _prepare(ident, name, "release")
    if isinstance(got, dict):
        return got
    bus, td, st = got
    if _pilot_alive(st):
        refused = _not_owner(ident, name, st)
        if refused:
            return refused
        write_control(td, "release", ident.name)
        return {"name": name, "op": "release", "queued": True}
    return {"name": name, "op": "release", "released": bus.release(name),
            "note": "pilot was not running; held messages moved back to the inbox"}


def adopt(ident: Identity, name: str) -> dict:
    """Make the caller the worker's supervisor: rewrite it in the registry and
    state.json, and move the worker's pending messages (its own, and the fleet
    notices about it) from the old supervisor's inbox to the caller's."""
    got = _prepare(ident, name, "adopt")
    if isinstance(got, dict):
        return got
    bus, td, st = got
    old, new = st.supervisor, ident.name
    if old == new:
        return {"adopted": name, "from": old, "moved": 0, "note": "already supervised by you"}
    agents = bus.agents()
    out: dict = {"adopted": name, "from": old}
    if not _is_orphan(agents, old, st.started, time.time()):
        out["warning"] = f"{name}'s supervisor {old} is still active; it will no longer receive this worker's messages"
    info = dict(agents.get(name) or {})
    info["supervisor"] = new
    bus.register(name, info)
    for _ in range(5):  # the pilot saves its own copy of state.json; make sure ours stuck
        st = read_state(td)  # fresh: the pilot may have written since
        st.supervisor = new
        write_state(td, st)
        time.sleep(0.05)
        if read_state(td).supervisor == new:
            break
    else:
        out["warning"] = (out.get("warning", "") + f" the pilot kept overwriting {name}'s supervisor; "
                          "run adopt again").strip()
    # Everything the pilot (and the bus) posts about this worker carries its
    # task id; the worker's own replies carry its name as sender.
    out["moved"] = bus.move_pending(old, new, lambda m: m.sender == name or m.task == st.task_id)
    return out


# -- start ------------------------------------------------------------------------------

def _is_live(provider: str) -> bool:
    """fleet-dispatch.sh's test: "live": true on a codex, grok or antigravity
    adapter (`registry.py get` prints true for both true and "true")."""
    _, reg = _load_registry()
    entry = ((reg or {}).get("providers") or {}).get(provider)
    if not isinstance(entry, dict):
        return False
    live = entry.get("live")
    return (live is True or live == "true") and entry.get("adapter") in LIVE_ADAPTERS


def parse_key_lines(text: str) -> dict:
    """The `KEY value` lines fleet-dispatch.sh (and fleet-status.sh, for a
    worker that finished at once) print, as {"key": "value"}; a bare KEY
    (DISPATCHED) is True. Parsing stops at the first section header
    (FINAL_MESSAGE:, ERRORS:, NEXT: ...), whose free text could look like
    keys; "output" keeps the whole text."""
    out: dict = {}
    for line in text.splitlines():
        line = line.rstrip("\r")
        if _SECTION.match(line):
            break
        m = _KEY_LINE.match(line)
        if m and m.group(1).lower() not in out:
            out[m.group(1).lower()] = True if m.group(2) is None else m.group(2)
    prov = out.get("provider")   # the status block says "PROVIDER <p> MODEL <m>" on one line
    if isinstance(prov, str) and " MODEL " in prov and "model" not in out:
        out["provider"], out["model"] = prov.split(" MODEL ", 1)
    out["output"] = text
    return out


def _dispatch_one_shot(ident: Identity, provider: str, brief_text: str, *, model: str | None,
                       effort: str | None, task_type: str | None, cwd: str | None,
                       resume: str | None) -> dict:
    bash = find_bash()
    if not bash:
        raise StartRefused(2, [f"ERROR: {NO_BASH}"], kind="error")
    fd, brief = tempfile.mkstemp(prefix="fleet-brief-", suffix=".md")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(brief_text.encode("utf-8"))
        # forward slashes: Git Bash takes C:/... paths as they are
        argv = [bash, (SCRIPTS_DIR / "fleet-dispatch.sh").as_posix(), "--provider", provider,
                "--brief", Path(brief).as_posix()]
        for flag, value in (("--model", model), ("--effort", effort), ("--cwd", cwd),
                            ("--resume", resume), ("--task-type", task_type)):
            if value:
                argv += [flag, str(value)]
        # The script names the worker's supervisor with `fleet.py whoami`:
        # make that answer this identity, whatever the environment says.
        env = {k: v for k, v in os.environ.items() if k.upper() != "FLEET_ROLE"}
        env["FLEET_AGENT"] = ident.name
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, env=env,
                               timeout=DISPATCH_TIMEOUT, **kw)
        except subprocess.TimeoutExpired:
            raise StartRefused(1, [f"ERROR: fleet-dispatch.sh did not finish within {DISPATCH_TIMEOUT:g}s"],
                               kind="error") from None
        except OSError as e:
            raise StartRefused(2, [f"ERROR: could not run {bash}: {e}"], kind="error") from e
    finally:
        try:
            os.unlink(brief)   # the script copied it into the task dir
        except OSError:
            pass
    out = r.stdout.decode("utf-8", errors="replace")
    if r.returncode != 0:
        text = out + r.stderr.decode("utf-8", errors="replace")
        lines = [ln.rstrip("\r") for ln in text.splitlines() if ln.strip()]
        kind = "unavailable" if r.returncode in (3, 4) else "busy" if r.returncode == 5 else "error"
        raise StartRefused(r.returncode, lines or [f"ERROR: fleet-dispatch.sh exited {r.returncode}"],
                           kind=kind)
    res = parse_key_lines(out)
    res.setdefault("dispatched", False)   # no DISPATCHED line: it printed a status block instead
    return res


def start(ident: Identity, *, provider: str, brief_text: str, model: str | None = None,
          effort: str | None = None, task_type: str | None = None, cwd: str | None = None,
          resume: str | None = None) -> dict:
    """Start a worker on `provider`, as fleet-dispatch.sh would.

    A live provider runs pilot.start_live, the logic behind `fleet.py start`,
    and returns its DISPATCHED fields as lower-case keys plus "dispatched";
    one that failed before it had a session has dispatched False and
    "report", its status block. Any other provider runs fleet-dispatch.sh
    through Git Bash (find_bash) with the brief in a temp file, deleted
    afterwards, and returns the KEY value lines it printed (DISPATCHED as
    "dispatched": true) plus "output". Refusals raise StartRefused: exit code 2 bad input,
    1 no registry, 3/4 PROVIDER_UNAVAILABLE and 5 BUSY (the cascade signals)."""
    _require_supervisor(ident, "start workers")
    if not brief_text or not brief_text.strip():
        raise StartRefused(2, ["ERROR: the brief is empty"], kind="error")
    if _is_live(provider):
        res = start_live(ident, provider=provider, brief_text=brief_text, model=model or None,
                         effort=effort or None, task_type=task_type or None, cwd=cwd or None,
                         resume=resume or None)
        # failed before it had a session: not dispatched, and the status block
        # says why (the cascade signal), as `fleet.py start` prints it
        res["dispatched"] = not (res["status"] in TERMINAL and res["session"] == "pending")
        if not res["dispatched"]:
            res["report"] = format_status(res["task_dir"])
        return res
    return _dispatch_one_shot(ident, provider, brief_text, model=model or None, effort=effort or None,
                              task_type=task_type or None, cwd=cwd or None, resume=resume or None)


# -- watch ------------------------------------------------------------------------------

WATCH_CHARS = 200


def format_watch_line(m: Message) -> str:
    """Two lines for one message: an unquoted header (with "for_user" when it
    is set), then the body's first line quoted and cut at WATCH_CHARS, ending
    with how much was left out. It is a wake-up, not the message: the rest is
    read with fleet_inbox."""
    body = m.body if isinstance(m.body, str) else json.dumps(m.body)
    lines = body.splitlines() or [""]
    first = lines[0][:WATCH_CHARS]
    if len(lines) > 1:
        first += f" (+{len(lines) - 1} lines; read with fleet_inbox)"
    elif len(lines[0]) > WATCH_CHARS:
        first += f" (+{len(lines[0]) - WATCH_CHARS} chars; read with fleet_inbox)"
    kind = f"{m.kind}, for_user" if m.for_user else f"{m.kind}"
    head = one_line(f"[fleet] {time.strftime('%H:%M:%S', time.localtime(m.ts))} "
                    f"{m.sender} → {m.to} ({kind}):")
    return f"{head}\n{quote(first)}"


def iter_watch(ident: Identity, agent: str | None = None, *, poll: float = 0.5,
               stop: threading.Event | None = None, from_start: bool = False) -> Iterator[str]:
    """Formatted lines for messages as they arrive. agent=None is the caller's
    own inbox: a peek, so the hooks still push each message in full and
    fleet_inbox still returns it; each message prints once per watch run. A
    supervisor may name another agent's inbox (also not consumed) or "you":
    tail log.jsonl for messages meant for the user, acking nothing and
    skipping history unless from_start."""
    if ident.role == "worker" and agent not in (None, ident.name):
        raise PermissionError("workers can only watch their own inbox")
    bus = _bus()
    _touch(bus, ident, read_only=agent == USER_NAME)
    stop = stop or threading.Event()
    if agent in (None, ident.name):
        for m in bus.watch(ident.name, poll=poll, ack=False, stop=stop):
            yield format_watch_line(m)
    elif agent == USER_NAME:
        seen: set[str] = set()
        if not from_start:
            seen = {e.get("id") for e in bus._log_entries()}
        while not stop.is_set():
            for e in bus._log_entries():
                if e.get("id") in seen or not e.get("for_user"):
                    continue
                seen.add(e.get("id"))
                try:
                    yield format_watch_line(message_from_log(e))
                except (KeyError, TypeError):
                    continue
            stop.wait(poll)
    else:
        for m in bus.watch(agent, poll=poll, ack=False, stop=stop):
            yield format_watch_line(m)


def format_event_line(name: str, ev: dict) -> str:
    first = (str(ev.get("text") or "").splitlines() or [""])[0][:200]
    ts = ev.get("ts")
    ts = ts if isinstance(ts, (int, float)) else time.time()
    return f"[fleet] {time.strftime('%H:%M:%S', time.localtime(ts))} {name} {ev.get('type', '?')}: {first}"


def iter_watch_events(ident: Identity, name: str, *, poll: float = 0.5,
                      stop: threading.Event | None = None, from_start: bool = False) -> Iterator[str]:
    """Formatted lines for one worker's events.jsonl as it grows (its live
    activity, not its inbox). A supervisor may name any worker; a worker only
    itself. Starts at the end of the file unless from_start. Ends when `stop`
    is set, or once the worker has finished and its remaining events are
    printed. A missing file is waited for; a partly written last line is held
    back until its newline arrives."""
    if ident.role == "worker" and name != ident.name:
        raise PermissionError("workers can only watch themselves")
    bus = _bus()
    _touch(bus, ident, read_only=True)
    info, td = _locate(bus, name)
    if info is None:
        raise LookupError(f"unknown worker '{name}'")
    if td is None:
        raise LookupError(f"{name} has no live state (not a live worker)")
    stop = stop or threading.Event()
    path = td / "events.jsonl"
    pos = 0
    if not from_start and path.is_file():
        pos = path.stat().st_size
    pending = b""
    while True:
        finished = False
        try:
            finished = display_status(read_state(td)) in TERMINAL + ("CLOSED",)
        except (OSError, ValueError, TypeError):
            pass
        try:
            with open(path, "rb") as f:
                f.seek(pos)
                chunk = f.read()
        except OSError:
            chunk = b""
        pos += len(chunk)
        pending += chunk
        while b"\n" in pending:
            raw, pending = pending.split(b"\n", 1)
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(ev, dict):
                yield format_event_line(name, ev)
        if finished and not chunk:
            return
        if stop.is_set():
            return
        stop.wait(poll)


def watch(ident: Identity, agent: str | None = None, *, poll: float = 0.5,
          stop: threading.Event | None = None, out: TextIO | None = None,
          from_start: bool = False, name: str | None = None) -> None:
    """Print one line per message (or, with `name`, per event of that worker),
    flushed, until `stop` is set (CLI: Ctrl-C) or a watched worker finishes."""
    out = out or sys.stdout
    lines = (iter_watch_events(ident, name, poll=poll, stop=stop, from_start=from_start) if name
             else iter_watch(ident, agent, poll=poll, stop=stop, from_start=from_start))
    for line in lines:
        out.write(line + "\n")
        out.flush()
