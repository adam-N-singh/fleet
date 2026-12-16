"""CodexDriver in shared mode when the daemon behind the proxy goes away
(a restart, often an auto-update) while the `codex app-server proxy` child
stays alive: the driver must notice, reconnect once and resume the thread.

The fake is tests/stubs/fake_codex_app.py wrapped by a small script written
here: it can, on command (a flag file the test creates), go mute (read and log
requests, answer nothing), close its stdout, or send a WebSocket close frame,
all with the process still running. The first proxy to see the flag consumes
it, so the proxy started by the reconnect behaves normally."""
import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import SCRIPTS
from driver_helpers import Events, read_jsonl, wait_until
from fleetlib.drivers import codex as codex_mod
from fleetlib.drivers.base import DriverError, WorkerSpec
from fleetlib.drivers.codex import CodexDriver

STUBS = Path(__file__).resolve().parent / "stubs"
FIX_THREAD = "01a25b84-ad8b-79c1-885e-85d4cab050c6"   # thread_start.json

WRAPPER = '''
import os, sys, threading, time
sys.path.insert(0, %r)
import fake_codex_app as f

FLAG = os.environ.get("FAKE_UPSTREAM_FLAG")
ONLY_RESUME = os.environ.get("FAKE_ONLY_RESUME") == "1"
SLOW_RESUME = float(os.environ.get("FAKE_SLOW_RESUME") or 0)
orig_handle, orig_after_open = f.Server.handle, f.Server.after_open


def handle(self, mid, method, params):
    self.last_method = method
    if getattr(self, "muted", False):
        return                      # logged by serve(), never answered
    if method == "thread/resume" and SLOW_RESUME:
        time.sleep(SLOW_RESUME)     # logged already: a test can act while the driver waits
    if method == "thread/loaded/list":   # the probe; the stub does not serve it
        self.result(mid, {"data": [self.thread_id], "nextCursor": None})
        return
    orig_handle(self, mid, method, params)


def after_open(self):
    if ONLY_RESUME and self.last_method != "thread/resume":
        return
    orig_after_open(self)


def watch_flag(server):
    taken = FLAG + ".taken"
    while True:
        time.sleep(0.05)
        try:
            os.replace(FLAG, taken)
        except OSError:
            continue
        mode = open(taken, encoding="utf-8").read().strip()
        server.muted = True
        if mode == "hangup":
            os.close(1)             # stdout ends (BufferedWriter.close() does not end it on Windows)
        elif mode == "close":
            server.t._frame(0x8, b"")
        return


orig_serve = f.Server.serve


def serve(self):
    if FLAG:
        threading.Thread(target=watch_flag, args=(self,), daemon=True).start()
    orig_serve(self)


f.Server.handle, f.Server.after_open, f.Server.serve = handle, after_open, serve
sys.exit(f.main(sys.argv[1:]))
''' % str(STUBS)


@pytest.fixture
def rc(tmp_path, monkeypatch):
    """make(script=None, **spec) -> (driver, events); .upstream(mode) makes the
    live proxy's upstream go away; .requests() reads what the fake logged."""
    wrapper = tmp_path / "wrapped_fake_codex.py"
    wrapper.write_text(WRAPPER, encoding="utf-8")
    monkeypatch.setenv("FLEET_CLI_CODEX", json.dumps([sys.executable, str(wrapper)]))
    for var in ("FLEET_CODEX_MODE", "FAKE_CODEX_DAEMON", "FAKE_CODEX_PROXY", "FAKE_CODEX_FAIL",
                "FAKE_CODEX_SCRIPT", "FAKE_ONLY_RESUME", "FAKE_SLOW_RESUME"):
        monkeypatch.delenv(var, raising=False)
    log, env_log, flag = tmp_path / "req.jsonl", tmp_path / "env.jsonl", tmp_path / "upstream.flag"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_ENV_LOG", str(env_log))
    monkeypatch.setenv("FAKE_UPSTREAM_FLAG", str(flag))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    # Windows tolerance: generous windows, a probe far quicker than the default minute
    monkeypatch.setenv("FLEET_CODEX_PROBE_INTERVAL", "1.0")
    monkeypatch.setattr(codex_mod, "PROBE_TIMEOUT", 1.5)
    repo = tmp_path / "repo"
    repo.mkdir()
    made = []

    def make(script=None, **over):
        if script is not None:
            p = tmp_path / f"script-{len(made)}.json"
            p.write_text(json.dumps(script), encoding="utf-8")
            monkeypatch.setenv("FAKE_CODEX_SCRIPT", str(p))
        fields = dict(name="codex-1", provider="codex", adapter="codex", cwd=str(repo), model=None,
                      effort=None, brief_text="do the thing", resume=None, supervisor="claude-ab12",
                      bus_root=str(tmp_path / "bus"), sandbox="workspace-write", python=sys.executable,
                      fleet_py=str(SCRIPTS / "fleet.py"))
        fields.update(over)
        ev = Events()
        d = CodexDriver(WorkerSpec(**fields), ev.emit, log_dir=tmp_path / "logs")
        made.append(d)
        return d, ev

    def upstream(mode):
        flag.write_text(mode, encoding="utf-8")
        assert wait_until(lambda: not flag.exists(), 5), "the fake never picked the flag up"

    yield SimpleNamespace(
        make=make, upstream=upstream, tmp=tmp_path,
        requests=lambda method=None: [r for r in read_jsonl(log) if method is None or r.get("method") == method],
        argvs=lambda: [e["argv"] for e in read_jsonl(env_log)])
    for d in made:
        d.close()


def _lost(e):
    return e["type"] == "system" and "lost" in e["text"] and "reconnecting" in e["text"]


def _back(e):
    return e["type"] == "system" and "reconnected" in e["text"]


# ---- watch hint -------------------------------------------------------------------

def test_shared_watch_hint_does_not_claim_the_desktop_app(rc):
    d, _ = rc.make()
    res = d.open()
    assert res.watch_hint == (f"join live in `codex agents` (thread {FIX_THREAD}); "
                              "the Codex desktop app lists it under Recents but can't join it live; continue there once the worker ends")


# ---- a dead upstream behind a live proxy ----------------------------------------------

def test_probe_detects_a_silent_upstream_and_reconnects(rc):
    d, ev = rc.make()
    d.open()
    old_proc = d._proc
    rc.upstream("mute")                     # the proxy stays up; nothing answers
    i, _ = ev.wait(_lost, timeout=20)
    ev.wait(_back, after=i + 1, timeout=30)
    assert d.alive and not d.running
    assert d._proc is not old_proc and d._proc.poll() is None
    assert wait_until(lambda: old_proc.poll() is not None, 5)     # the old proxy tree is gone
    argvs = rc.argvs()
    assert argvs.count(["app-server", "daemon", "start"]) == 2 and argvs.count(["app-server", "proxy"]) == 2
    assert len(rc.requests("thread/start")) == 1
    (resume,) = rc.requests("thread/resume")
    start = rc.requests("thread/start")[0]["params"]
    assert resume["params"]["threadId"] == FIX_THREAD
    # the same thread params: fleet MCP injection, sandbox, approval policy
    for k in ("cwd", "sandbox", "approvalPolicy", "config"):
        assert resume["params"][k] == start[k]
    assert resume["mode"] == "shared"
    # and the driver is usable on the new connection
    d.start_turn("hello again")
    ev.wait("turn_completed")


@pytest.mark.parametrize("how", ["hangup", "close"])
def test_proxy_that_closes_its_connection_but_lives_is_reconnected(rc, monkeypatch, how):
    monkeypatch.setenv("FLEET_CODEX_PROBE_INTERVAL", "3600")        # only the connection watch can notice
    d, ev = rc.make()
    d.open()
    old_proc = d._proc
    rc.upstream(how)                       # stdout ends / a WebSocket close frame; the process lives
    assert wait_until(lambda: d._peer.closed, 5)
    assert old_proc.poll() is None                    # the proxy process itself is still running
    i, _ = ev.wait(_lost, timeout=20)
    ev.wait(_back, after=i + 1, timeout=30)
    assert d.alive and len(rc.requests("thread/resume")) == 1
    assert ev.of("error") == []


def test_foreign_turn_on_the_new_connection_produces_takeover_events(rc, monkeypatch):
    monkeypatch.setenv("FAKE_ONLY_RESUME", "1")     # the other client's turn shows on the resumed thread only
    d, ev = rc.make({"other_client_turn": True})
    d.open()
    assert ev.of("user_turn") == []
    rc.upstream("mute")
    _, ut = ev.wait("user_turn", timeout=40)
    assert ut["text"] == "Reply with exactly: OTHER-CLIENT"
    _, done = ev.wait("turn_completed")
    assert done["text"] == "OTHER-CLIENT" and done["data"]["user"] is True
    assert [e for e in ev.of("system") if _back(e)]


def test_turn_running_on_the_lost_connection_is_ended_with_an_error(rc):
    d, ev = rc.make({"turns": [{"fixture": "turn_steer.jsonl"}]})
    d.open()
    tid = d.start_turn("Run a loop.")
    ev.wait("agent_message")
    assert d.running
    rc.upstream("mute")
    _, err = ev.wait("error", timeout=20)
    assert err["data"]["turn_id"] == tid and "lost" in err["text"]
    assert err["data"]["user"] is False             # our own turn
    assert not err["data"].get("exited")            # the worker itself lives on: it reconnects
    ev.wait(_back, timeout=30)
    assert d.alive and not d.running
    assert d.steer("anyone?") is False              # no stale turn bookkeeping


def test_lost_user_turn_is_marked_as_the_users(rc):
    # A turn typed into `codex agents` (not ours) running when the connection is lost: the
    # pilot only posts a notice for a failed user turn, it must not fail the worker.
    d, ev = rc.make()
    d.open()
    with d._lock:
        d._active = "user-turn-1"
    rc.upstream("mute")
    _, err = ev.wait("error", timeout=20)
    assert err["data"]["turn_id"] == "user-turn-1" and err["data"]["user"] is True
    assert not err["data"].get("exited")
    ev.wait(_back, timeout=30)


def test_probe_is_a_local_rpc_and_only_current_traffic_counts_as_life(rc):
    assert codex_mod.PROBE_METHOD == "thread/loaded/list"
    d, _ = rc.make()
    d.open()
    d._last_rx = 0.0
    d._on_notification("warning", {"message": "x"}, d._gen - 1)   # an old connection's traffic
    assert d._last_rx == 0.0
    d._on_notification("warning", {"message": "x"})
    assert d._last_rx > 0.0


def test_stale_peer_traffic_is_ignored_after_a_reconnect(rc):
    d, ev = rc.make()
    d.open()
    rc.upstream("mute")
    ev.wait(_back, timeout=40)
    d._on_notification("warning", {"message": "from the old connection"}, 1)
    d._on_notification("warning", {"message": "from the new connection"})
    assert wait_until(lambda: any("new connection" in e["text"] for e in ev.of("system")), 5)
    assert not any("old connection" in e["text"] for e in ev.of("system"))


# ---- failed reconnects end the worker through the death path ----------------------------

def test_failed_thread_resume_kills_the_driver_and_names_the_step(rc, monkeypatch):
    d, ev = rc.make()
    d.open()
    monkeypatch.setenv("FAKE_CODEX_FAIL", "thread/resume")    # open used thread/start; only the reconnect resumes
    rc.upstream("mute")
    _, err = ev.wait("error", timeout=40)
    assert "thread/resume" in err["text"] and err["data"]["step"] == "thread/resume"
    assert wait_until(lambda: not d.alive, 10)
    assert not d.running
    with pytest.raises(DriverError):
        d.start_turn("again")
    # dead as the reconnect fails; the death path (teardown, the exit event) follows on the processor
    assert wait_until(lambda: any(e["type"] == "system" and e["data"].get("exited") for e in ev.items), 10)   # the death path ran
    assert not any(_back(e) for e in ev.items)


def test_a_turn_waiting_out_a_failed_resume_is_refused_not_sent(rc, monkeypatch):
    # A start_turn blocked on the lock during the reconnect gets it as soon as
    # the failed reconnect lets go, before the death path runs. The thread was
    # never resumed on the new connection, so the turn must be refused there.
    d, ev = rc.make()
    d.open()
    late = []
    lost = d._upstream_lost

    def upstream_lost(peer, why):
        ok = lost(peer, why)
        if not ok:   # the moment the lock is free again
            try:
                late.append(d.start_turn("late"))
            except DriverError as e:
                late.append(e)
        return ok

    monkeypatch.setattr(d, "_upstream_lost", upstream_lost)
    monkeypatch.setenv("FAKE_CODEX_FAIL", "thread/resume")
    rc.upstream("mute")
    assert wait_until(lambda: late, 40)
    assert isinstance(late[0], DriverError), f"turn/start went out: {late[0]!r}"
    assert rc.requests("turn/start") == []


def test_close_during_a_reconnect_reports_no_failure(rc, monkeypatch):
    # close() tears the new connection down while the reconnect waits on its
    # thread/resume. That resume fails because we are closing, not because the
    # daemon is gone: nothing to report.
    d, ev = rc.make()
    d.open()
    monkeypatch.setenv("FAKE_SLOW_RESUME", "3")
    rc.upstream("mute")
    assert wait_until(lambda: rc.requests("thread/resume"), 40)
    d.close()
    assert wait_until(lambda: _probe_threads() == [], 10)
    assert not [e for e in ev.items if "could not reconnect" in e["text"]]


def test_an_unexpected_error_in_the_reconnect_ends_the_worker_and_says_so(rc, monkeypatch):
    # Anything the reconnect does not expect (here kill_tree failing) must take
    # the death path with its reason, not end the probe thread silently.
    d, ev = rc.make()
    d.open()

    def broken_kill_tree(proc):
        raise OSError("taskkill is not there")

    monkeypatch.setattr(codex_mod, "kill_tree", broken_kill_tree)
    rc.upstream("mute")
    _, err = ev.wait("error", timeout=20)
    assert "could not reconnect" in err["text"] and "taskkill is not there" in err["text"]
    assert err["data"]["exited"] is True
    assert wait_until(lambda: not d.alive, 10)
    assert wait_until(lambda: any(e["type"] == "system" and e["data"].get("exited") for e in ev.items), 10)   # the death path ran


def test_failed_daemon_start_kills_the_driver_and_names_the_step(rc, monkeypatch):
    d, ev = rc.make()
    d.open()
    monkeypatch.setenv("FAKE_CODEX_DAEMON", "fail")
    rc.upstream("mute")
    _, err = ev.wait("error", timeout=40)
    assert err["data"]["step"] == "daemon start" and "daemon start" in err["text"]
    assert wait_until(lambda: not d.alive, 10)
    assert wait_until(lambda: any(e["type"] == "system" and e["data"].get("exited") for e in ev.items), 10)
    assert len(rc.requests("thread/resume")) == 0


# ---- RPC timeouts probe at once; nothing is resent ---------------------------------------------

def test_turn_start_timeout_probes_immediately_and_never_resends(rc, monkeypatch):
    monkeypatch.setenv("FLEET_CODEX_PROBE_INTERVAL", "3600")        # only the timeout can trigger the probe
    monkeypatch.setattr(codex_mod, "RPC_TIMEOUT", 1.5)
    d, ev = rc.make()
    d.open()
    rc.upstream("mute")
    with pytest.raises(DriverError, match="timed out"):
        d.start_turn("do not lose me")
    i, _ = ev.wait(_lost, timeout=20)
    ev.wait(_back, after=i + 1, timeout=30)
    assert len(rc.requests("turn/start")) == 1      # the one that timed out; never replayed
    assert ev.of("turn_started") == []
    assert d.alive and not d.running
    assert len(rc.requests("thread/resume")) == 1


@pytest.mark.parametrize("call", ["steer", "interrupt"])
def test_turn_rpc_timeout_probes_immediately(rc, monkeypatch, call):
    monkeypatch.setenv("FLEET_CODEX_PROBE_INTERVAL", "3600")
    monkeypatch.setattr(codex_mod, "TURN_RPC_TIMEOUT", 1.5)
    d, ev = rc.make({"turns": [{"fixture": "turn_steer.jsonl"}]})
    d.open()
    d.start_turn("Run a loop.")
    ev.wait("agent_message")
    rc.upstream("mute")
    if call == "steer":
        assert d.steer("hello") is False
    else:
        d.interrupt()
    ev.wait(_lost, timeout=20)
    ev.wait(_back, timeout=30)


# ---- the probe thread ---------------------------------------------------------------------------

def _probe_threads():
    return [t for t in threading.enumerate() if t.name.endswith("-probe") and t.is_alive()]


def test_probe_thread_is_a_daemon_and_close_stops_it(rc):
    d, _ = rc.make()
    d.open()
    (t,) = _probe_threads()
    assert t.daemon
    d.close()
    assert wait_until(lambda: not t.is_alive(), 5)
    assert _probe_threads() == []


def test_no_probe_thread_in_private_mode(rc, monkeypatch):
    monkeypatch.setenv("FLEET_CODEX_MODE", "private")
    d, _ = rc.make()
    d.open()
    assert _probe_threads() == []


def test_a_healthy_connection_is_probed_and_left_alone(rc):
    d, ev = rc.make()
    d.open()
    n0 = len(rc.requests("thread/loaded/list"))
    assert wait_until(lambda: len(rc.requests("thread/loaded/list")) >= n0 + 2, 10)
    assert not [e for e in ev.of("system") if "lost" in e["text"]]
    assert rc.requests("thread/resume") == []
