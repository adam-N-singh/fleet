import json
import os
import subprocess
import sys

import pytest

from fleetlib.bus import Bus
from fleetlib.events import EventLog
from fleetlib.state import (STATUSES, WorkerState, effective_status, find_task,
                            next_name, pid_alive, read_state, running_counts,
                            write_state)


def mk(name="codex-1", **kw):
    base = dict(name=name, task_id="t-" + name, provider="codex", adapter="codex",
                model="m", effort="high", model_source="default",
                effort_source="default", supervisor="claude-1")
    base.update(kw)
    return WorkerState(**base)


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_state_roundtrip_atomic(tmp_path):
    st = mk(status="RUNNING", pilot_pid=os.getpid(), session_id="s1",
            usage={"input_tokens": 3, "output_tokens": 4}, quota={"used": 0.5})
    write_state(tmp_path, st)
    assert read_state(tmp_path) == st
    st.status = "IDLE"
    write_state(tmp_path, st)
    assert read_state(tmp_path).status == "IDLE"
    # no temp files left behind
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
    assert "STARTING" in STATUSES and "INCOMPLETE" in STATUSES
    d = WorkerState.__dataclass_fields__
    assert mk().usage == {"input_tokens": 0, "output_tokens": 0} and mk().quota == {}
    assert mk().usage is not mk().usage and d["mode"].default == "private"


def test_effective_status_dead_pilot_is_incomplete():
    for s in ("RUNNING", "IDLE", "STARTING"):
        assert effective_status(mk(status=s, pilot_pid=dead_pid())) == "INCOMPLETE"
        assert effective_status(mk(status=s, pilot_pid=None)) == "INCOMPLETE"
    assert effective_status(mk(status="RUNNING", pilot_pid=os.getpid())) == "RUNNING"
    # terminal statuses are left alone
    assert effective_status(mk(status="DONE", pilot_pid=dead_pid())) == "DONE"


def test_idle_timeout_stays_idle():
    st = mk(status="IDLE", pilot_pid=dead_pid(), pilot_exit_reason="idle_timeout")
    assert effective_status(st) == "IDLE"


def test_next_name_never_reuses(tmp_path):
    bus = Bus(tmp_path / "bus")
    assert next_name(bus, "codex") == "codex-1"
    for n in ("codex-1", "codex-3", "grok-9"):
        bus.register(n, {})
    assert next_name(bus, "codex") == "codex-4"
    assert next_name(bus, "grok") == "grok-10"


def test_running_counts_ignores_idle_live_tasks(tmp_path):
    runs = tmp_path / "runs"
    def live(name, **kw):
        d = runs / name
        d.mkdir(parents=True)
        write_state(d, mk(name, **kw))
    live("a", status="RUNNING", pilot_pid=os.getpid())
    live("b", status="IDLE", pilot_pid=os.getpid())
    live("c", status="RUNNING", pilot_pid=dead_pid())  # INCOMPLETE
    live("d", status="RUNNING", pilot_pid=os.getpid(), provider="grok")
    # one-shot: alive pid, no exit-code -> running; with exit-code -> not
    for name, pid, rc in (("o1", os.getpid(), False), ("o2", os.getpid(), True),
                          ("o3", dead_pid(), False)):
        d = runs / name
        d.mkdir()
        (d / "pid").write_text(str(pid))
        (d / "meta.json").write_text(json.dumps({"provider": "codex"}))
        if rc:
            (d / "exit-code").write_text("0")
    assert running_counts(runs) == (3, {"codex": 2, "grok": 1})
    assert running_counts(tmp_path / "missing") == (0, {})
    assert find_task(runs, "b") == runs / "b"
    assert find_task(runs, "o1") is None and find_task(runs, "zzz") is None


def test_pid_alive_self_and_dead():
    assert pid_alive(os.getpid())
    assert not pid_alive(dead_pid())
    assert not pid_alive(None) and not pid_alive(0)


def test_event_log_emit(tmp_path):
    log = EventLog(tmp_path / "events.jsonl")
    ev = log.emit("session", session_id="s1")
    log.emit("agent_message", "héllo")
    lines = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines[0] == ev and lines[0]["data"] == {"session_id": "s1"}
    assert lines[1]["text"] == "héllo" and lines[1]["data"] == {}
    with pytest.raises(ValueError):
        log.emit("bogus")


def test_running_counts_counts_starting_like_running(tmp_path):
    runs = tmp_path / "runs"
    for name, status in (("s", "STARTING"), ("r", "RUNNING"), ("i", "IDLE")):
        d = runs / name
        d.mkdir(parents=True)
        write_state(d, mk(name, status=status, pilot_pid=os.getpid()))
    assert running_counts(runs) == (2, {"codex": 2})


def test_oneshot_prefers_windows_pid_file(tmp_path):
    """Git Bash's $! is an MSYS pid; fleet-dispatch.sh also records the
    Windows pid (winpid), which is the one Python can check."""
    runs = tmp_path / "runs"
    d = runs / "o1"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"provider": "codex"}))
    (d / "pid").write_text(str(dead_pid()))
    (d / "winpid").write_text(str(os.getpid()))
    want = (1, {"codex": 1}) if os.name == "nt" else (0, {})
    assert running_counts(runs) == want


def test_claim_name_gives_concurrent_starts_distinct_names(tmp_path):
    import threading
    from fleetlib.state import claim_name
    root = tmp_path / "bus"
    names = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def run():
        barrier.wait()
        n = claim_name(Bus(root), "codex", {"supervisor": "claude-1"})
        with lock:
            names.append(n)

    ts = [threading.Thread(target=run) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert sorted(names) == [f"codex-{i}" for i in range(1, 7)]
    assert claim_name(Bus(root), "codex", {}) == "codex-7"
