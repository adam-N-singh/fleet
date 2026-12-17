"""Live pilots end to end: `fleet.py start` launches a detached pilot that
drives the fake Codex app-server (tests/stubs/fake_codex_app.py) or the fake
Grok ACP agent (tests/stubs/fake_acp_agent.py), and talks to the supervisor
over a temporary bus. Every test runs in its own git repo and bus; every pilot
it starts is stopped (or killed) at teardown."""
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import SCRIPTS
from driver_helpers import read_jsonl, wait_until
from fleetlib.bus import Bus, Message
from fleetlib.identity import Identity
from fleetlib.pilot import format_injection, write_control
from fleetlib.state import effective_status, pid_alive, read_state, running_counts

STUBS = Path(__file__).resolve().parent / "stubs"
FAKE_CODEX = STUBS / "fake_codex_app.py"
FAKE_ACP = STUBS / "fake_acp_agent.py"
FAKE_AGY = STUBS / "fake_agy.py"
FIX_THREAD = "01a25b84-ad8b-79c1-885e-85d4cab050c6"   # codex_app/thread_start.json
SUP = "claude-ab12"
SUPERVISOR = Identity(SUP, "supervisor", None)
BRIEF = "Do the stub task."

REGISTRY = {
    "providers": {
        "codex": {"enabled": True, "adapter": "codex", "access": "subscription", "live": True,
                  "default_model": "gpt-6.1-sol", "default_effort": "low",
                  "effort_by_task_type": {"review": "high"}, "max_workers": 2},
        "grok": {"enabled": True, "adapter": "grok", "access": "subscription", "live": True,
                 "max_workers": 2},
        "agy": {"enabled": True, "adapter": "antigravity", "access": "subscription", "live": True,
                "max_workers": 1},
    }
}


@pytest.fixture(scope="module")
def shared_home(tmp_path_factory):
    """One HOME per module, so each harness is inspected once (24 h cache)."""
    return tmp_path_factory.mktemp("home")


def _kill_tree(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    else:
        for kill in (lambda: os.killpg(pid, signal.SIGKILL), lambda: os.kill(pid, signal.SIGKILL)):
            try:
                kill()
                return
            except OSError:
                continue


class Live:
    def __init__(self, tmp_path, home):
        self.tmp = tmp_path
        self.home = home
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(git + ["add", "-A"], cwd=self.repo, check=True)
        subprocess.run(git + ["commit", "-qm", "init"], cwd=self.repo, check=True)
        self.runs = self.repo / ".fleet-runs"
        self.bus_root = tmp_path / "bus"
        self.codex_log = tmp_path / "fake-codex.jsonl"
        self.acp_log = tmp_path / "fake-acp.jsonl"
        self.agy_log = tmp_path / "fake-agy.jsonl"
        self.reg_path = tmp_path / "providers.json"
        self.registry(REGISTRY)
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("FLEET_", "CLAUDE", "FAKE_"))}
        env.update({
            "HOME": str(home), "USERPROFILE": str(home),
            "FLEET_PROVIDERS": str(self.reg_path), "FLEET_BUS": str(self.bus_root),
            "CLAUDE_CODE_SESSION_ID": "ab12cd34-0000",
            "FLEET_CLI_CODEX": json.dumps([sys.executable, str(FAKE_CODEX)]),
            "FLEET_CLI_GROK": json.dumps([sys.executable, str(FAKE_ACP)]),
            "FLEET_CLI_AGY": json.dumps([sys.executable, str(FAKE_AGY)]),
            "FAKE_CODEX_LOG": str(self.codex_log), "FAKE_ACP_LOG": str(self.acp_log),
            "FAKE_AGY_LOG": str(self.agy_log),
            "FLEET_PILOT_TICK": "0.1", "FLEET_COOLDOWN_SECONDS": "600",
        })
        self.env = env
        self.task_dirs = []
        self.bus = Bus(self.bus_root)

    # -- setup -----------------------------------------------------------------
    def registry(self, reg):
        self.reg_path.write_text(json.dumps(reg), encoding="utf-8")

    def script(self, obj, var="FAKE_CODEX_SCRIPT"):
        p = self.tmp / f"script-{len(list(self.tmp.glob('script-*')))}.json"
        p.write_text(json.dumps(obj), encoding="utf-8")
        self.env[var] = str(p)
        return str(p)

    # -- driving ---------------------------------------------------------------
    def start(self, *args, env=None, brief=BRIEF, provider="codex"):
        e = dict(self.env)
        e.update(env or {})
        argv = [sys.executable, str(SCRIPTS / "fleet.py"), "start", "--provider", provider]
        if brief is not None:
            argv += ["--brief-text", brief]
        r = subprocess.run(argv + list(args), cwd=self.repo, env=e, capture_output=True, text=True,
                           encoding="utf-8", timeout=90)
        m = re.search(r"^TASK(?:_ID)? (\S+)$", r.stdout, re.M)   # DISPATCHED, or a status block
        if m:
            self.task_dirs.append(self.runs / m.group(1))
        return r

    def started(self, *args, **kw):
        r = self.start(*args, **kw)
        assert r.returncode == 0 and "DISPATCHED" in r.stdout, r.stdout + r.stderr
        return self.task_dirs[-1], r

    def state(self, td):
        return read_state(td)

    def status(self, td):
        return effective_status(read_state(td))

    def wait_status(self, td, want, timeout=20):
        ok = wait_until(lambda: self.status(td) == want, timeout)
        assert ok, f"status {self.status(td)}, wanted {want}; events: {self.event_types(td)}"

    def events(self, td, type=None):
        return [e for e in read_jsonl(td / "events.jsonl") if type is None or e["type"] == type]

    def event_types(self, td):
        return [e["type"] for e in self.events(td)]

    def control(self, td, op, **args):
        write_control(td, op, SUP, **args)

    def post(self, to, body, sender=SUPERVISOR, kind="message"):
        return self.bus.post(sender, to, body, kind)[0]

    def sup_inbox(self, kind=None, sender=None):
        return [m for m in self.bus.fetch(SUP)
                if (kind is None or m.kind == kind) and (sender is None or m.sender == sender)]

    def wait_turns_done(self, td, n, sender="codex-1"):
        """Wait until the pilot has finished n turns. Its status message for a
        turn goes out as it handles that turn's end; IDLE alone may still be
        the state from before the latest turn was saved as RUNNING."""
        ok = wait_until(lambda: len(self.sup_inbox(kind="status", sender=sender)) >= n)
        assert ok, f"{len(self.sup_inbox(kind='status', sender=sender))} turns done, wanted {n}"
        self.wait_status(td, "IDLE")

    def codex(self, method):
        return [r for r in read_jsonl(self.codex_log) if r.get("method") == method]

    def codex_inputs(self, method):
        return ["".join(i.get("text", "") for i in r["params"].get("input") or [])
                for r in self.codex(method)]

    def pilot_gone(self, td, timeout=10):
        return wait_until(lambda: not pid_alive(self.state(td).pilot_pid), timeout)

    def teardown(self):
        for td in self.task_dirs:
            try:
                st = read_state(td)
            except (OSError, ValueError):
                continue
            if not pid_alive(st.pilot_pid):
                continue
            try:
                write_control(td, "stop", SUP)
            except OSError:
                pass
            if not wait_until(lambda: not pid_alive(st.pilot_pid), 5):
                _kill_tree(st.pilot_pid)


@pytest.fixture
def live(tmp_path, shared_home):
    lv = Live(tmp_path, shared_home)
    try:
        yield lv
    finally:
        lv.teardown()


def field(out, key):
    m = re.search(rf"^{key} (.*)$", out, re.M)
    return m.group(1) if m else None


# -- start ---------------------------------------------------------------------

def test_start_prints_dispatched_block_with_sources(live):
    live.script({"turns": [{}]})
    td, r = live.started("--task-type", "review")
    out = r.stdout
    lines = out.strip().splitlines()
    assert lines[0] == "DISPATCHED"
    assert [ln.split(" ", 1)[0] for ln in lines] == [
        "DISPATCHED", "TASK_ID", "PROVIDER", "NAME", "MODEL", "EFFORT", "SESSION", "MODE", "WATCH", "LOG", "CHECK"]
    tid = field(out, "TASK_ID")
    assert td.name == tid
    assert field(out, "PROVIDER") == "codex"
    assert field(out, "NAME") == "codex-1"
    assert field(out, "MODEL") == "gpt-6.1-sol (source: registry:default_model)"
    assert field(out, "EFFORT") == "high (source: registry:effort_by_task_type)"
    assert field(out, "SESSION") == FIX_THREAD
    assert field(out, "MODE") == "shared"
    assert "`codex agents`" in field(out, "WATCH") and "lists it under Recents" in field(out, "WATCH")
    assert field(out, "LOG") == str(td / "events.jsonl")
    assert field(out, "CHECK") == f"bash {SCRIPTS / 'fleet-status.sh'} {tid}"
    assert r.stderr == ""

    meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
    assert meta["live"] is True and meta["format"] == "fleet" and meta["adapter"] == "codex"
    assert meta["task_id"] == tid and meta["provider"] == "codex" and meta["model"] == "gpt-6.1-sol"
    assert isinstance(meta["started"], int)
    pre = (td / "pre-state").read_text(encoding="utf-8").splitlines()
    assert pre[0].startswith("revision ") and pre[1] == "branch " + subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=live.repo, capture_output=True,
        text=True).stdout.strip()
    spec = json.loads((td / "spec.json").read_text(encoding="utf-8"))
    assert spec["name"] == "codex-1" and spec["brief_text"] == BRIEF and spec["supervisor"] == SUP
    assert spec["effort"] == "high" and spec["model"] == "gpt-6.1-sol"
    st = live.state(td)
    assert st.name == "codex-1" and st.supervisor == SUP and st.pilot_pid
    assert st.model_source == "registry:default_model" and st.effort_source == "registry:effort_by_task_type"
    assert live.bus.agents()["codex-1"]["supervisor"] == SUP
    # The brief is the first turn, with the resolved model and effort.
    assert wait_until(lambda: live.codex("turn/start"))
    first = live.codex("turn/start")[0]["params"]
    assert first["model"] == "gpt-6.1-sol" and first["effort"] == "high"
    assert live.codex_inputs("turn/start")[0] == BRIEF

    # A second worker gets the next name; user choices win and say so.
    td2, r2 = live.started("--model", "gpt-6-luna", "--effort", "max")
    assert field(r2.stdout, "NAME") == "codex-2"
    assert field(r2.stdout, "MODEL") == "gpt-6-luna (source: user)"
    assert field(r2.stdout, "EFFORT") == "max (source: user)"


def test_invalid_effort_refused_before_launch(live):
    r = live.start("--effort", "bogus")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "ERROR: effort 'bogus' is not supported" in r.stderr
    assert "DISPATCHED" not in r.stdout
    assert not live.runs.exists() or not [d for d in live.runs.iterdir() if d.is_dir()]
    assert live.bus.agents() == {}


def test_invalid_model_refused_with_valid_list(live):
    r = live.start("--model", "gpt-nope")
    assert r.returncode == 2
    assert "ERROR: model 'gpt-nope' is not offered by codex. Valid:" in r.stderr
    assert "gpt-6.1-terra" in r.stderr


def test_worker_identity_cannot_start(live):
    r = live.start(env={"FLEET_ROLE": "worker", "FLEET_AGENT": "grok-3", "FLEET_SUPERVISOR": SUP})
    assert r.returncode == 2
    assert "ERROR: workers can't start workers" in r.stderr
    assert not live.runs.exists() or not [d for d in live.runs.iterdir() if d.is_dir()]
    assert live.bus.agents() == {}


def test_worker_identity_cannot_run_pilot(tmp_path):
    """A worker's shell must not reopen an existing task dir: that would start
    a turn, i.e. a worker starting a worker."""
    td = tmp_path / ".fleet-runs" / "t1"
    td.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "FLEET_"))}
    env.update(FLEET_ROLE="worker", FLEET_AGENT="codex-1", FLEET_SUPERVISOR=SUP,
               FLEET_BUS=str(tmp_path / "bus"))
    r = subprocess.run([sys.executable, str(SCRIPTS / "fleet.py"), "pilot", "--task-dir", str(td)],
                       capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert "ERROR: workers can't start workers" in r.stderr
    assert sorted(p.name for p in td.iterdir()) == []         # nothing was opened or written
    assert not (tmp_path / "bus").exists()


# -- turns and messages --------------------------------------------------------

def test_turn_completion_messages_supervisor_and_goes_idle(live):
    final = "F" * 350 + "TAIL"
    live.script({"turns": [{"final": final}]})
    td, _ = live.started()
    live.wait_status(td, "IDLE")
    st = live.state(td)
    assert st.turn_id is None and st.last_activity > 0
    msgs = live.sup_inbox(kind="status", sender="codex-1")
    assert len(msgs) == 1
    assert "F" * 300 in msgs[0].body and "TAIL" not in msgs[0].body and "F" * 301 not in msgs[0].body
    assert msgs[0].task == td.name
    types = live.event_types(td)
    assert types.index("session") < types.index("turn_started") < types.index("turn_completed")


def test_supervisor_message_steers_running_turn_once(live):
    live.script({"turns": [{"fixture": "turn_steer.jsonl"}]})
    td, _ = live.started()
    live.wait_status(td, "RUNNING")
    m = live.post("codex-1", "Stop and say STEERED")
    live.wait_status(td, "IDLE")
    want = format_injection(m)
    assert live.codex_inputs("turn/steer") == [want]
    assert live.codex_inputs("turn/start") == [BRIEF]
    assert live.bus.fetch("codex-1") == []          # acked
    delivered = [e for e in live.events(td, "delivered") if e["data"].get("id") == m.id]
    assert len(delivered) == 1 and delivered[0]["data"]["how"] == "steer"
    status = live.sup_inbox(kind="status", sender="codex-1")
    assert len(status) == 1 and "STEERED: [fleet] from claude-ab12" in status[0].body


def test_message_racing_turn_end_delivered_exactly_once(live):
    # The first turn ends server-side before the pilot learns of it: the steer
    # is rejected as stale, and the message becomes the next turn's input.
    live.script({"turns": [{"stale_steer": True}, {}]})
    td, _ = live.started()
    assert wait_until(lambda: live.events(td, "agent_message"))
    m = live.post("codex-1", "late news")
    want = format_injection(m)
    assert wait_until(lambda: len(live.codex("turn/start")) == 2)
    live.wait_turns_done(td, 2)
    assert want in live.codex_inputs("turn/steer")       # the race happened
    assert live.codex_inputs("turn/start") == [BRIEF, want]
    delivered = [e for e in live.events(td, "delivered") if e["data"].get("id") == m.id]
    assert len(delivered) == 1 and delivered[0]["data"]["how"] == "start_turn"
    assert live.bus.fetch("codex-1") == []


def test_peer_message_to_idle_is_held_then_release_delivers(live):
    live.script({"turns": [{}]})
    td, _ = live.started()
    live.wait_status(td, "IDLE")
    live.bus.register("grok-9", {"supervisor": SUP})
    m = live.post("codex-1", "peer news", sender=Identity("grok-9", "worker", SUP))
    assert wait_until(lambda: live.state(td).held_count == 1)
    assert [h.id for h in live.bus.held("codex-1")] == [m.id]
    time.sleep(0.5)
    assert len(live.codex("turn/start")) == 1              # the wake rule: a peer never wakes it
    live.control(td, "release")
    assert wait_until(lambda: len(live.codex("turn/start")) == 2)
    assert live.codex_inputs("turn/start")[1] == format_injection(m)
    live.wait_turns_done(td, 2)
    # held_count is recounted on the pilot's next tick, just after IDLE is saved.
    assert wait_until(lambda: live.state(td).held_count == 0)
    assert live.bus.held("codex-1") == []


def test_user_turn_holds_supervisor_messages_until_quiet(live):
    live.env["FLEET_USER_QUIET"] = "1"
    live.script({"turns": [{}], "other_client_after": 1})
    td, _ = live.started()
    assert wait_until(lambda: live.sup_inbox(kind="user", sender="you"))
    user_msg = live.sup_inbox(kind="user", sender="you")[0]
    assert "codex-1" in user_msg.body and user_msg.task == td.name
    m = live.post("codex-1", "after the user")
    assert wait_until(lambda: [e for e in live.events(td, "held") if e["data"].get("id") == m.id], 5)
    def notices():   # posted just after the held event is logged
        return [s for s in live.sup_inbox(kind="system") if "held" in s.body and "codex-1" in s.body]
    assert wait_until(notices, 5)
    assert wait_until(lambda: len(live.codex("turn/start")) == 2, 10)
    assert len(notices()) == 1   # once per quiet period, however many ticks it was held
    assert live.codex_inputs("turn/start")[1] == format_injection(m)
    held_at = next(e["ts"] for e in live.events(td, "held") if e["data"].get("id") == m.id)
    done_at = next(e["ts"] for e in live.events(td, "delivered") if e["data"].get("id") == m.id)
    assert done_at > held_at
    live.wait_status(td, "IDLE")


def test_pause_holds_supervisor_until_resume_then_handoff(live):
    live.script({"turns": [{}]})
    td, _ = live.started()
    live.wait_status(td, "IDLE")
    live.control(td, "pause")
    assert wait_until(lambda: live.state(td).paused)
    m = live.post("codex-1", "while paused")
    assert wait_until(lambda: live.state(td).held_count == 1)
    time.sleep(0.4)
    assert len(live.codex("turn/start")) == 1
    live.control(td, "resume")
    assert wait_until(lambda: len(live.codex("turn/start")) == 2)
    assert live.codex_inputs("turn/start")[1] == format_injection(m)
    live.wait_turns_done(td, 2)
    live.control(td, "handoff")
    live.wait_status(td, "HANDED_OFF")
    assert live.pilot_gone(td)
    assert live.state(td).pilot_exit_reason == "handed_off"


# -- failures ------------------------------------------------------------------

def test_worker_crash_marks_incomplete_and_notifies(live):
    live.script({"turns": [{"die": True}]})
    td, _ = live.started()
    assert wait_until(lambda: live.events(td, "turn_started"))
    live.wait_status(td, "INCOMPLETE", timeout=2.5)
    assert live.pilot_gone(td, 5)
    st = live.state(td)
    assert st.status == "INCOMPLETE" and st.pilot_exit_reason
    notes = [s for s in live.sup_inbox(kind="system") if "codex-1" in s.body]
    assert notes and notes[-1].task == td.name


def test_failure_before_a_session_prints_status_not_dispatched(live):
    live.script({"turns": [{}]})
    r = live.start(env={"FAKE_CODEX_FAIL": "thread/start"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DISPATCHED" not in r.stdout
    assert re.search(r"^STATUS (FAILED|INCOMPLETE)$", r.stdout, re.M), r.stdout
    assert re.search(r"^TASK \S+-codex-1$", r.stdout, re.M)
    td = live.task_dirs[-1]
    assert live.pilot_gone(td, 5)
    assert live.state(td).session_id in (None, "")


def test_rejected_wake_is_reported_once_and_held(live):
    live.script({"turns": [{}, {"reject": {"code": -32000, "message": "turn/start refused by the server"}}]})
    td, _ = live.started()
    live.wait_status(td, "IDLE")
    m = live.post("codex-1", "wake up")

    def notes():
        return [s for s in live.sup_inbox(kind="system") if m.id in s.body]
    assert wait_until(notes, 5)
    assert "turn/start refused by the server" in notes()[0].body and notes()[0].task == td.name
    assert wait_until(lambda: [x.id for x in live.bus.held("codex-1")] == [m.id], 5)
    n = len(live.events(td))
    time.sleep(1.0)                         # ten ticks: no retry, no event per tick
    assert len(live.events(td)) == n
    assert len(notes()) == 1 and len(live.codex("turn/start")) == 2
    assert live.status(td) == "IDLE" and pid_alive(live.state(td).pilot_pid)
    # A release retries it (once).
    live.control(td, "release")
    assert wait_until(lambda: len(notes()) == 2, 5)
    assert len(live.codex("turn/start")) == 3
    assert wait_until(lambda: [x.id for x in live.bus.held("codex-1")] == [m.id], 5)


class _RefusingDriver:
    """In-process stand-in: idle, and every start_turn raises `err`."""
    running = False
    alive = True

    def __init__(self, err):
        self.err, self.closed = err, False

    def start_turn(self, text, **kw):
        raise self.err

    def steer(self, text):
        return False

    def interrupt(self):
        pass

    def close(self):
        self.closed = True


@pytest.mark.parametrize("kind,want", [("rate", "RATE_LIMITED"), ("auth", "AUTH_ERROR")])
def test_wake_start_turn_rate_or_auth_error_fails_the_worker(tmp_path, monkeypatch, kind, want):
    from fleetlib.drivers.base import DriverError
    from fleetlib.pilot import Pilot
    from fleetlib.state import WorkerState, write_state
    monkeypatch.setenv("FLEET_COOLDOWN_SECONDS", "600")
    bus = Bus(tmp_path / "bus")
    bus.register("codex-1", {"role": "worker", "supervisor": SUP})
    td = tmp_path / "runs" / "t-codex-1"
    td.mkdir(parents=True)
    (td / "spec.json").write_text(json.dumps({"name": "codex-1", "bus_root": str(bus.root), "provider": "codex",
                                              "adapter": "codex", "max_workers": 2}), encoding="utf-8")
    write_state(td, WorkerState(name="codex-1", task_id=td.name, provider="codex", adapter="codex", model="",
                                effort="", model_source="cli default", effort_source="cli default",
                                supervisor=SUP, status="IDLE", started=time.time(), updated=time.time(),
                                last_activity=time.time()))
    p = Pilot(td)
    p.st = read_state(td)
    p.driver = _RefusingDriver(DriverError("no can do", kind=kind))
    m = bus.post(SUPERVISOR, "codex-1", "wake up")[0]
    assert p._tick() == 1
    st = read_state(td)
    assert st.status == want and "no can do" in (st.error or "")
    assert p.driver.closed
    assert (td.parent / "cooldown-codex").exists() == (kind == "rate")
    notes = [x for x in bus.fetch(SUP) if x.kind == "system"]
    assert len(notes) == 1 and "codex-1" in notes[0].body
    assert [x.id for x in bus.fetch("codex-1")] == [m.id]   # not acked: it was never delivered


def test_rate_error_writes_cooldown_and_status(live):
    live.script({"turns": [{"fixture": "turn_model_not_found.jsonl", "error_info": "usageLimitExceeded",
                            "error_message": "You've hit your usage limit."}]})
    td, _ = live.started()
    live.wait_status(td, "RATE_LIMITED")
    until = int((live.runs / "cooldown-codex").read_text(encoding="utf-8").strip())
    assert abs(until - (time.time() + 600)) < 60
    assert live.pilot_gone(td)
    st = live.state(td)
    assert "usage limit" in (st.error or "")
    notes = [s for s in live.sup_inbox(kind="system") if "codex-1" in s.body]
    assert notes and "usage limit" in notes[-1].body
    # The cooldown blocks the next start like the one-shot path does.
    r = live.start()
    assert r.returncode == 4
    assert r.stdout.startswith("PROVIDER_UNAVAILABLE codex: rate_limited (cooldown active")


def test_idle_timeout_closes_pilot_status_idle(live):
    live.env["FLEET_IDLE_TIMEOUT"] = "2"
    live.script({"turns": [{}]})
    td, _ = live.started()
    live.wait_status(td, "IDLE")
    assert live.pilot_gone(td, 10)
    st = live.state(td)
    assert st.pilot_exit_reason == "idle_timeout"
    assert effective_status(st) == "IDLE"


def test_idle_workers_dont_count_toward_cap(live):
    reg = json.loads(json.dumps(REGISTRY))
    reg["providers"]["codex"]["max_workers"] = 1
    live.registry(reg)
    live.script({"turns": [{}]})
    td1, _ = live.started()
    live.wait_status(td1, "IDLE")
    assert running_counts(live.runs) == (0, {})
    hold = live.script({"turns": [{"fixture": "turn_interrupt.jsonl"}]})
    td2, r2 = live.started(env={"FAKE_CODEX_SCRIPT": hold})
    assert field(r2.stdout, "NAME") == "codex-2"
    live.wait_status(td2, "RUNNING")
    assert running_counts(live.runs) == (1, {"codex": 1})
    r3 = live.start()
    assert r3.returncode == 5
    assert r3.stdout.startswith("BUSY codex: 1 workers running (provider max 1)")
    live.control(td2, "interrupt")
    live.wait_status(td2, "IDLE")
    assert running_counts(live.runs) == (0, {})


def test_wake_queued_at_cap_until_a_slot_frees(live):
    reg = json.loads(json.dumps(REGISTRY))
    reg["providers"]["codex"]["max_workers"] = 1
    live.registry(reg)
    live.script({"turns": [{}]})
    td1, _ = live.started()
    live.wait_status(td1, "IDLE")
    hold = live.script({"turns": [{"fixture": "turn_interrupt.jsonl"}]})
    td2, _ = live.started(env={"FAKE_CODEX_SCRIPT": hold})
    live.wait_status(td2, "RUNNING")
    m = live.post("codex-1", "when you can")
    assert wait_until(lambda: live.state(td1).wake_queued)
    time.sleep(0.5)   # several ticks: still queued, one notice, no turn
    notices = [s for s in live.sup_inbox(kind="system") if "wake queued: at cap" in s.body]
    assert len(notices) == 1 and "codex-1" in notices[0].body
    assert format_injection(m) not in live.codex_inputs("turn/start")
    assert [x.id for x in live.bus.fetch("codex-1")] == [m.id]     # not acked while queued
    live.control(td2, "interrupt")
    assert wait_until(lambda: format_injection(m) in live.codex_inputs("turn/start"))
    live.wait_turns_done(td1, 2)
    assert not live.state(td1).wake_queued
    assert live.bus.fetch("codex-1") == []


def test_full_lifecycle(live):
    live.script({"turns": [{"fixture": "turn_steer.jsonl"}, {}]})
    td, _ = live.started()
    live.wait_status(td, "RUNNING")
    steer = live.post("codex-1", "steer it")
    live.wait_status(td, "IDLE")
    live.control(td, "set", effort="xhigh")
    assert wait_until(lambda: not list((td / "control").glob("*.json")))
    wake = live.post("codex-1", "wake up")
    assert wait_until(lambda: len(live.codex("turn/start")) == 2)
    live.wait_turns_done(td, 2)
    assert live.codex("turn/start")[1]["params"]["effort"] == "xhigh"
    assert live.state(td).effort == "xhigh"
    live.control(td, "stop")
    live.wait_status(td, "DONE")
    assert live.pilot_gone(td)
    assert live.state(td).pilot_exit_reason == "stopped"
    inputs = [(r["method"], "".join(i.get("text", "") for i in r["params"]["input"]))
              for r in read_jsonl(live.codex_log) if r.get("method") in ("turn/start", "turn/steer")]
    assert inputs == [("turn/start", BRIEF), ("turn/steer", format_injection(steer)),
                      ("turn/start", format_injection(wake))]
    statuses = live.sup_inbox(kind="status", sender="codex-1")
    assert len(statuses) == 2
    assert live.bus.fetch("codex-1") == []


def test_resume_reattaches(live):
    live.script({"turns": [{}]})
    td, r = live.started("--resume", "th_x")
    assert field(r.stdout, "SESSION") == "th_x"
    assert live.state(td).session_id == "th_x"
    resumes = live.codex("thread/resume")
    assert resumes and resumes[0]["params"]["threadId"] == "th_x"
    assert not live.codex("thread/start")
    assert wait_until(lambda: live.codex_inputs("turn/start") == [BRIEF])
    live.wait_status(td, "IDLE")


def test_grok_lifecycle(live):
    live.script({"prompts": [{"final": "grok did it"}]}, var="FAKE_ACP_SCRIPT")
    td, r = live.started(provider="grok")
    assert field(r.stdout, "NAME") == "grok-1"
    assert field(r.stdout, "MODE") == "shared"
    live.wait_status(td, "IDLE")
    msgs = live.sup_inbox(kind="status", sender="grok-1")
    assert msgs and "grok did it" in msgs[0].body
    live.control(td, "stop")
    live.wait_status(td, "DONE")
    assert live.pilot_gone(td)


def test_antigravity_lifecycle(live):
    live.script({"prompts": [{"final": "agy did it"}]}, var="FAKE_AGY_SCRIPT")
    td, r = live.started(provider="agy")
    assert field(r.stdout, "NAME") == "agy-1"
    assert field(r.stdout, "MODE") == "private"
    assert "agy --conversation" in field(r.stdout, "WATCH")
    live.wait_status(td, "IDLE")
    msgs = live.sup_inbox(kind="status", sender="agy-1")
    assert msgs and "agy did it" in msgs[0].body
    live.control(td, "stop")
    live.wait_status(td, "DONE")
    assert live.pilot_gone(td)


def test_antigravity_registry_effort_dropped_for_orchestrator(live):
    reg = json.loads(json.dumps(REGISTRY))
    reg["providers"]["agy"]["default_effort"] = "high"
    live.registry(reg)
    live.script({"prompts": [{}]}, var="FAKE_AGY_SCRIPT")
    td, r = live.started("--model", "gemini-pro-orchestrator", provider="agy")
    warns = [ln for ln in r.stdout.splitlines() if ln.startswith("WARN")]
    assert any("dropped: gemini-pro-orchestrator takes no effort" in w for w in warns), r.stdout
    live.wait_status(td, "IDLE")
    sent = [x for x in read_jsonl(live.agy_log) if x.get("method") == "session/set_config_option"]
    assert sent and all(x["params"].get("configId") != "thought_level" for x in sent), sent


def _agy_status(live, td):
    r = subprocess.run([sys.executable, str(SCRIPTS / "fleet.py"), "status", "--task-dir", str(td)],
                       cwd=live.repo, env=live.env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_antigravity_effort_dropped_by_a_model_switch_shows_in_state(live):
    live.script({"prompts": [{}]}, var="FAKE_AGY_SCRIPT")
    td, _ = live.started("--model", "gemini-4-neon", "--effort", "xhigh", provider="agy")
    live.wait_turns_done(td, 1, sender="agy-1")
    assert (live.state(td).effort, live.state(td).effort_source) == ("xhigh", "user")
    live.control(td, "set", model="claude-sonnet-5-5")     # sonnet takes low, medium, high
    assert wait_until(lambda: live.state(td).model == "claude-sonnet-5-5" and live.state(td).effort == "medium")
    st = live.state(td)
    assert (st.model_source, st.effort_source) == ("user", "cli default")
    assert "--model 'claude-sonnet-5-5' --effort 'medium'" in _agy_status(live, td)


def test_antigravity_model_switched_but_effort_refused_state_follows_the_session(live):
    live.script({"prompts": [{}]}, var="FAKE_AGY_SCRIPT")
    td, _ = live.started("--model", "gemini-4-neon", "--effort", "low", provider="agy")
    live.wait_turns_done(td, 1, sender="agy-1")
    live.control(td, "set", model="claude-sonnet-5-5", effort="xhigh")   # the model switches, xhigh is refused
    assert wait_until(lambda: live.state(td).model == "claude-sonnet-5-5")
    st = live.state(td)
    assert (st.effort, st.effort_source) == ("medium", "cli default")
    assert wait_until(lambda: [m for m in live.sup_inbox(kind="system") if "could not switch" in m.body])
    assert "--model 'claude-sonnet-5-5' --effort 'medium'" in _agy_status(live, td)


def test_antigravity_model_switch_without_a_chosen_effort_state_follows_the_session(live):
    # Found live: after a model-only switch the state kept the old effort
    # ("high" on an Orchestrator, which takes none).
    live.script({"prompts": [{}]}, var="FAKE_AGY_SCRIPT")
    td, _ = live.started("--model", "gemini-4-neon", "--effort", "xhigh", provider="agy")
    live.wait_turns_done(td, 1, sender="agy-1")
    live.control(td, "set", model="claude-sonnet-5-5")     # xhigh is dropped: the session runs medium
    assert wait_until(lambda: live.state(td).model == "claude-sonnet-5-5" and live.state(td).effort == "medium")
    live.control(td, "set", model="gemini-pro-orchestrator")   # no effort is chosen any more
    assert wait_until(lambda: live.state(td).model == "gemini-pro-orchestrator" and live.state(td).effort == "")
    live.control(td, "set", model="claude-opus-5-5")
    assert wait_until(lambda: live.state(td).model == "claude-opus-5-5" and live.state(td).effort == "medium")
    assert live.state(td).effort_source == "cli default"
    assert "--model 'claude-opus-5-5' --effort 'medium'" in _agy_status(live, td)


def test_antigravity_start_keeps_the_registry_models_source_and_shows_the_effort_run(live):
    reg = json.loads(json.dumps(REGISTRY))
    reg["providers"]["agy"]["default_model"] = "gemini-4-carbon"
    live.registry(reg)
    live.script({"prompts": [{}]}, var="FAKE_AGY_SCRIPT")
    td, _ = live.started(provider="agy")                      # no model or effort asked for
    live.wait_turns_done(td, 1, sender="agy-1")
    assert wait_until(lambda: live.state(td).effort == "high")  # what the session runs
    st = live.state(td)
    assert (st.model, st.model_source) == ("gemini-4-carbon", "registry:default_model")
    assert st.effort_source == "cli default"


def test_antigravity_mcp_name_clash_warns(live, tmp_path):
    listing = tmp_path / "mcp_list.txt"
    listing.write_text("NAME   TYPE   STATUS   COMMAND/URL\nfleet  stdio  enabled  npx fleet-mcp\n", encoding="utf-8")
    home = tmp_path / "fresh-home"   # the inspect snapshot is cached per HOME: this one has none yet
    home.mkdir()
    live.script({"prompts": [{}]}, var="FAKE_AGY_SCRIPT")
    live.env.update(HOME=str(home), USERPROFILE=str(home))
    td, r = live.started(provider="agy", env={"FAKE_AGY_MCP_LIST": str(listing)})
    assert any("already has an MCP server named 'fleet'" in ln for ln in r.stdout.splitlines()
               if ln.startswith("WARN")), r.stdout


def test_grok_rate_error_in_steered_prompt_reported_once_with_cooldown(live):
    # Prompt 1 (the brief) succeeds; the steered prompt, queued behind it,
    # fails with a rate error when it comes to run. Grok emits that error and
    # the turn's turn_completed back to back.
    live.script({"prompts": [{"fixture": "prompt_midturn.jsonl"},
                             {"fail": {"code": -32000, "message": "Rate limit exceeded"}}]},
                var="FAKE_ACP_SCRIPT")
    td, _ = live.started(provider="grok")
    live.wait_status(td, "RUNNING")
    live.post("grok-1", "one more thing")

    def notes():
        return [s for s in live.sup_inbox(kind="system") if "Rate limit exceeded" in s.body]
    assert wait_until(notes, 15)
    live.wait_status(td, "IDLE")            # the turn itself ended normally
    time.sleep(0.5)                         # several ticks: still exactly one notice
    assert len(notes()) == 1 and "grok-1" in notes()[0].body and notes()[0].task == td.name
    until = int((live.runs / "cooldown-grok").read_text(encoding="utf-8").strip())
    assert abs(until - (time.time() + 600)) < 60
    assert live.status(td) == "IDLE" and pid_alive(live.state(td).pilot_pid)
    assert live.sup_inbox(kind="status", sender="grok-1")


# -- status --------------------------------------------------------------------

def test_status_reports_live_task(live):
    live.script({"turns": [{"final": "all done here"}]})
    td, _ = live.started()
    live.wait_status(td, "IDLE")
    r = subprocess.run([sys.executable, str(SCRIPTS / "fleet.py"), "status", "--task-dir", str(td)],
                       cwd=live.repo, env=live.env, capture_output=True, text=True, encoding="utf-8")
    out = r.stdout
    assert r.returncode == 0, r.stderr
    assert field(out, "TASK") == td.name
    assert field(out, "NAME") == "codex-1"
    assert field(out, "PROVIDER") == "codex MODEL gpt-6.1-sol"
    assert field(out, "SESSION") == FIX_THREAD
    assert field(out, "MODE") == "shared"
    assert field(out, "STATUS") == "IDLE"
    assert field(out, "HELD") == "0"
    assert "FINAL_MESSAGE:\nall done here" in out
    assert "ledger.py append --provider codex --model 'gpt-6.1-sol' --effort 'low'" in out
    assert re.search(r"^QUOTA \{", out, re.M)


def test_start_records_supervisor_liveness(live):
    live.script({"turns": [{}]})
    before = time.time()
    live.started()
    rec = live.bus.agents()[SUP]    # a refused start returns before this touch; see the agents() == {} tests
    assert rec["role"] == "supervisor" and before - 1 <= rec["last_seen"] <= time.time()


# ---- exactly-once delivery to a worker (I5) ------------------------------------------------

class _StubDriver:
    """In-process stand-in that records what the pilot injects. `on_steer`
    runs inside steer(), while the pilot holds the message."""

    def __init__(self, running=True, steer_ok=True, on_steer=None):
        self.running, self.alive, self.steer_ok, self.on_steer = running, True, steer_ok, on_steer
        self.steered, self.started, self.interrupted, self.closed = [], [], 0, False

    def start_turn(self, text, **kw):
        self.started.append(text)
        self.running = True
        return "turn-x"

    def steer(self, text):
        if self.on_steer:
            self.on_steer()
        if self.steer_ok:
            self.steered.append(text)
        return self.steer_ok

    def interrupt(self):
        self.interrupted += 1

    def close(self):
        self.closed = True


def _inproc(tmp_path, driver, status="RUNNING", **spec):
    """A Pilot over a fresh bus and task dir, driven by hand (p._tick())."""
    from fleetlib.pilot import Pilot
    from fleetlib.state import WorkerState, write_state
    bus = Bus(tmp_path / "bus")
    bus.register("codex-1", {"role": "worker", "supervisor": SUP})
    bus.register("grok-1", {"role": "worker", "supervisor": SUP})
    td = tmp_path / "runs" / "t-codex-1"
    td.mkdir(parents=True)
    (td / "spec.json").write_text(json.dumps({"name": "codex-1", "bus_root": str(bus.root), "provider": "codex",
                                              "adapter": "codex", "max_workers": 2, **spec}), encoding="utf-8")
    now = time.time()
    write_state(td, WorkerState(name="codex-1", task_id=td.name, provider="codex", adapter="codex", model="",
                                effort="", model_source="cli default", effort_source="cli default",
                                supervisor=SUP, status=status, started=now, updated=now, last_activity=now,
                                turn_id="turn-0" if status == "RUNNING" else None))
    p = Pilot(td)
    p.st = read_state(td)
    p.driver = driver
    return p, bus, td


def _ask(bus):
    """What fleet_ask does from inside the worker's running turn."""
    return bus.post(Identity("codex-1", "worker", SUP), "supervisor", "which port?", kind="question")[0]


def test_answer_to_a_pending_ask_goes_to_the_ask_only(tmp_path):
    d = _StubDriver(running=True)
    p, bus, _ = _inproc(tmp_path, d)
    q = _ask(bus)
    a = bus.post(SUPERVISOR, "codex-1", "8080", kind="answer", in_reply_to=q.id)[0]
    assert p._tick() is None
    assert d.steered == [] and [m.id for m in bus.fetch("codex-1")] == [a.id]   # left for the ask
    assert bus.ack("codex-1", [a.id]) == [a.id]                                 # the ask's poll claims it
    assert p._tick() is None and d.steered == []


def test_unclaimed_answer_after_the_ask_window_is_injected_once(tmp_path):
    d = _StubDriver(running=True)
    p, bus, _ = _inproc(tmp_path, d)
    p.ask_window = 1.5                            # wide: a slow runner must still tick inside it
    q = _ask(bus)
    a = bus.post(SUPERVISOR, "codex-1", "8080", kind="answer", in_reply_to=q.id)[0]
    assert p._tick() is None and d.steered == []
    time.sleep(1.7)
    p._tick()
    p._tick()
    assert d.steered == [format_injection(a)]
    assert bus.fetch("codex-1") == [] and [m.id for m in bus.fetch("codex-1", include_read=True)] == [a.id]


def test_steer_failure_leaves_the_message_unread(tmp_path):
    d = _StubDriver(running=True, steer_ok=False)
    p, bus, _ = _inproc(tmp_path, d)
    m = bus.post(SUPERVISOR, "codex-1", "change course")[0]
    assert p._tick() is None
    assert [x.id for x in bus.fetch("codex-1")] == [m.id]
    assert list((bus.root / "inbox" / "codex-1").glob("inflight/*.json")) == []
    d.steer_ok = True
    p._tick()
    assert d.steered == [format_injection(m)] and bus.fetch("codex-1") == []


def test_a_message_the_pilot_holds_is_not_returned_by_inbox(tmp_path):
    seen = {}

    def inbox_read():   # what commands.inbox / an ask's poll do, mid-steer
        seen["fetch"] = [x.id for x in bus.fetch("codex-1")]
        seen["ack"] = bus.ack("codex-1", [m.id])

    d = _StubDriver(running=True, on_steer=inbox_read)
    p, bus, _ = _inproc(tmp_path, d)
    m = bus.post(SUPERVISOR, "codex-1", "steer")[0]
    p._tick()
    assert seen == {"fetch": [], "ack": []}
    assert d.steered == [format_injection(m)]
    assert [x.id for x in bus.fetch("codex-1", include_read=True)] == [m.id]


def test_a_message_another_reader_took_is_not_injected(tmp_path, monkeypatch):
    d = _StubDriver(running=True)
    p, bus, _ = _inproc(tmp_path, d)
    m = bus.post(SUPERVISOR, "codex-1", "steer")[0]
    fetch = bus.fetch

    def racing_fetch(name, **kw):   # the inbox read wins between the pilot's fetch and its claim
        got = fetch(name, **kw)
        bus.ack(name, [m.id])
        return got

    monkeypatch.setattr(p.bus, "fetch", racing_fetch)
    p._tick()
    assert d.steered == [] and d.started == []


def test_wake_refused_by_rate_error_returns_the_message_unread(tmp_path):
    from fleetlib.drivers.base import DriverError
    p, bus, _ = _inproc(tmp_path, _RefusingDriver(DriverError("slow down", kind="rate")), status="IDLE")
    m = bus.post(SUPERVISOR, "codex-1", "wake up")[0]
    assert p._tick() == 1
    assert [x.id for x in bus.fetch("codex-1")] == [m.id]
    assert list((bus.root / "inbox" / "codex-1").glob("inflight/*.json")) == []


def test_pilot_start_recovers_messages_left_in_flight(tmp_path):
    """A pilot that died mid-delivery left a message in inflight/: the next
    pilot for the worker puts it back in the inbox, unread, before anything."""
    p, bus, td = _inproc(tmp_path, None, adapter="nope")
    m = bus.post(SUPERVISOR, "codex-1", "half delivered")[0]
    assert bus.take("codex-1", m.id)
    p.st = None
    p.run()                       # the driver can't be made: the pilot ends INCOMPLETE
    assert [x.id for x in bus.fetch("codex-1")] == [m.id]
    assert read_state(td).status == "INCOMPLETE"


def test_turn_end_status_posts_are_not_capped(tmp_path, monkeypatch):
    """I4: the pilot's own turn-end reports don't count against the worker."""
    monkeypatch.setenv("FLEET_SEND_CAP", "3")
    d = _StubDriver(running=True)
    p, bus, _ = _inproc(tmp_path, d)
    for i in range(5):
        p._on_event({"type": "turn_completed", "text": f"done {i}", "data": {}})
    assert [m.body for m in bus.fetch(SUP) if m.kind == "status"] == [f"done {i}" for i in range(5)]
    w = Identity("codex-1", "worker", SUP)
    for i in range(3):
        bus.post(w, "grok-1", f"own {i}")
    with pytest.raises(Exception, match="send cap 3"):
        bus.post(w, "grok-1", "own 3")


# ---- stall watchdog (I6) ---------------------------------------------------------------------

def test_stalled_running_worker_is_interrupted_and_marked_incomplete(tmp_path):
    d = _StubDriver(running=True)
    p, bus, td = _inproc(tmp_path, d)
    p.stall_timeout = 1.5                         # wide: a slow runner must still tick inside it
    assert p._tick() is None                      # just started: not stalled
    time.sleep(1.7)
    assert p._tick() == 1                         # INCOMPLETE ends the pilot like a failure
    st = read_state(td)
    assert st.status == "INCOMPLETE" and st.pilot_exit_reason == "stalled"
    assert d.interrupted == 1 and d.closed
    notes = [m.body for m in bus.fetch(SUP) if m.kind == "system"]
    assert notes == ["codex-1 stalled: no activity for 0 min; marked INCOMPLETE"]


def test_any_driver_event_resets_the_stall_clock(tmp_path):
    d = _StubDriver(running=True)
    p, bus, td = _inproc(tmp_path, d)
    p.stall_timeout = 0.3
    for _ in range(6):                            # 0.6 s of usage/tool events, 0.1 s apart
        time.sleep(0.1)
        p._driver_emit("usage" if _ % 2 else "tool", "", input_tokens=1)
        assert p._tick() is None
    assert read_state(td).status == "RUNNING" and d.interrupted == 0


def test_idle_worker_is_not_a_stall(tmp_path):
    d = _StubDriver(running=False)
    p, bus, td = _inproc(tmp_path, d, status="IDLE")
    p.stall_timeout = 0.1
    time.sleep(0.2)
    assert p._tick() is None and read_state(td).status == "IDLE"


@pytest.mark.parametrize("value,want", [(None, 3600.0), ("120", 120.0), ("soon", 3600.0), ("", 3600.0)])
def test_stall_timeout_env(tmp_path, monkeypatch, value, want):
    if value is None:
        monkeypatch.delenv("FLEET_STALL_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("FLEET_STALL_TIMEOUT", value)
    p, _, _ = _inproc(tmp_path, _StubDriver())
    assert p.stall_timeout == want


def test_a_wake_after_a_long_idle_starts_the_stall_clock_afresh(tmp_path):
    d = _StubDriver(running=False)
    p, bus, td = _inproc(tmp_path, d, status="IDLE")
    p.stall_timeout = 0.5
    p.last_event = time.monotonic() - 1000        # idle for ages
    bus.post(SUPERVISOR, "codex-1", "wake up")
    assert p._tick() is None
    assert d.started and read_state(td).status == "RUNNING" and d.interrupted == 0


# ---- launch_detached on Windows: break away from the parent's job (M10) ----------------------

BREAKAWAY = 0x01000000          # CREATE_BREAKAWAY_FROM_JOB
DETACHED_FLAGS = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW


def _fake_popen(monkeypatch, *failures):
    """Popen that raises the given exceptions on its first calls, then succeeds.
    Records each call's keyword arguments."""
    from fleetlib import pilot as pilot_mod
    calls, left = [], list(failures)

    class Proc:
        pid = 4242

    def popen(argv, **kw):
        calls.append(kw)
        if left:
            raise left.pop(0)
        return Proc()

    monkeypatch.setattr(pilot_mod.subprocess, "Popen", popen)
    return pilot_mod, calls


def _winerror(code, cls=OSError):
    e = cls(13 if code == 5 else 2, "simulated")
    e.winerror = code
    return e


def test_launch_detached_breaks_away_from_the_job_on_windows(tmp_path, monkeypatch):
    pilot_mod, calls = _fake_popen(monkeypatch)
    monkeypatch.setattr(pilot_mod, "_WINDOWS", True)
    assert pilot_mod.launch_detached(["x"], cwd=tmp_path, env={}, log_path=tmp_path / "p.log") == 4242
    assert len(calls) == 1
    assert calls[0]["creationflags"] == DETACHED_FLAGS | BREAKAWAY
    assert "start_new_session" not in calls[0]


def test_launch_detached_retries_without_breakaway_when_the_job_forbids_it(tmp_path, monkeypatch):
    pilot_mod, calls = _fake_popen(monkeypatch, _winerror(5, PermissionError))
    monkeypatch.setattr(pilot_mod, "_WINDOWS", True)
    assert pilot_mod.launch_detached(["x"], cwd=tmp_path, env={}, log_path=tmp_path / "p.log") == 4242
    assert [c["creationflags"] for c in calls] == [DETACHED_FLAGS | BREAKAWAY, DETACHED_FLAGS]


def test_launch_detached_other_errors_are_not_retried(tmp_path, monkeypatch):
    pilot_mod, calls = _fake_popen(monkeypatch, _winerror(2, FileNotFoundError))
    monkeypatch.setattr(pilot_mod, "_WINDOWS", True)
    with pytest.raises(FileNotFoundError):
        pilot_mod.launch_detached(["x"], cwd=tmp_path, env={}, log_path=tmp_path / "p.log")
    assert len(calls) == 1


def test_launch_detached_access_denied_twice_is_raised(tmp_path, monkeypatch):
    pilot_mod, calls = _fake_popen(monkeypatch, _winerror(5, PermissionError), _winerror(5, PermissionError))
    monkeypatch.setattr(pilot_mod, "_WINDOWS", True)
    with pytest.raises(PermissionError):
        pilot_mod.launch_detached(["x"], cwd=tmp_path, env={}, log_path=tmp_path / "p.log")
    assert len(calls) == 2


def test_launch_detached_posix_starts_through_sh_in_a_new_session(tmp_path, monkeypatch):
    from fleetlib import pilot as pilot_mod
    calls = []

    class Sh:
        returncode = 0

        def communicate(self, timeout=None):
            return b"4242\n", None

    def popen(argv, **kw):
        calls.append((argv, kw))
        return Sh()

    monkeypatch.setattr(pilot_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(pilot_mod, "_WINDOWS", False)
    assert pilot_mod.launch_detached(["x", "y"], cwd=tmp_path, env={}, log_path=tmp_path / "p.log") == 4242
    argv, kw = calls[0]
    assert argv[:2] == ["/bin/sh", "-c"] and argv[-2:] == ["x", "y"]
    assert kw.get("start_new_session") is True and "creationflags" not in kw


@pytest.mark.skipif(os.name == "nt", reason="POSIX process reaping")
def test_launch_detached_posix_pilot_is_not_our_child_so_it_never_lingers(tmp_path):
    # As our child, a finished pilot stays a zombie until we reap it, and
    # pid_alive (kill(pid, 0)) would call it alive. CI on Linux caught this.
    from fleetlib import pilot as pilot_mod
    from fleetlib.state import pid_alive
    log = tmp_path / "p.log"
    pid = pilot_mod.launch_detached([sys.executable, "-c", "print('hello from the pilot')"],
                                    cwd=tmp_path, env=dict(os.environ), log_path=log)
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    assert wait_until(lambda: not pid_alive(pid), timeout=10)
    assert wait_until(lambda: "hello from the pilot" in log.read_text(), timeout=5)


# -- a model the user's Grok plan excludes (T18 fix 3) --------------------------------

NOT_INCLUDED = ("Error: Claude Haiku 5.5 is not included in your weekly usage: "
                "Buy credits or switch to a Grok model to continue.")
RATED = {"code": -32003, "message": "Rate limited"}
PLAN_DATA = {"code": -32003, "message": "Rate limited",
             "data": {"message": "Claude Haiku 5.5 is not included in your weekly usage: Buy credits or "
                                 "switch to a Grok model to continue.", "failure": "usage_pricing_required"}}


def _oneshot(live, **spec):
    """A fake one-shot `grok -p`, in a HOME of its own: an excluded model is remembered per user."""
    live.home = live.tmp / "home"
    live.home.mkdir(exist_ok=True)
    live.env.update(HOME=str(live.home), USERPROFILE=str(live.home))
    live.env["FAKE_ACP_ONESHOT"] = json.dumps(spec)
    live.env["FAKE_ACP_ONESHOT_LOG"] = str(live.tmp / "oneshot.jsonl")
    return live.tmp / "oneshot.jsonl"


def _plan_notes(live):
    return [s for s in live.sup_inbox(kind="system") if "weekly usage" in s.body]


def test_grok_plan_error_in_the_error_data_needs_no_probe(live):
    log = _oneshot(live, stderr=NOT_INCLUDED)
    live.script({"prompts": [{"error": PLAN_DATA}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    assert wait_until(lambda: _plan_notes(live), 15)
    live.wait_status(td, "IDLE")
    assert not (live.runs / "cooldown-grok").exists()
    assert not log.exists()                      # the error said it: nothing to probe
    note = _plan_notes(live)[0].body
    assert "not included in your weekly usage" in note and "grok-*" in note and "buy credits" in note
    assert pid_alive(live.state(td).pilot_pid)


def test_grok_rate_error_probe_finds_the_plan_exclusion(live):
    log = _oneshot(live, stderr=NOT_INCLUDED, code=1)
    live.script({"prompts": [{"error": RATED}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    assert wait_until(lambda: _plan_notes(live), 15)
    live.wait_status(td, "IDLE")                 # not RATE_LIMITED: the worker lives on
    assert not (live.runs / "cooldown-grok").exists()
    assert NOT_INCLUDED in _plan_notes(live)[0].body       # the CLI's sentence, verbatim
    assert "grok-*" in _plan_notes(live)[0].body and "buy credits" in _plan_notes(live)[0].body
    assert pid_alive(live.state(td).pilot_pid) and live.state(td).status == "IDLE"
    (call,) = read_jsonl(log)
    assert call["argv"][:3] == ["-p", ".", "-m"] and call["argv"][3] == "gpt-5.5"
    assert Path(call["cwd"]).resolve() == live.repo.resolve()
    # the model is remembered as excluded
    rec = json.loads((live.home / ".fleet" / "harnesses" / "grok.excluded.json").read_text(encoding="utf-8"))
    assert "gpt-5.5" in rec["models"] and "not included in your" in rec["models"]["gpt-5.5"]["reason"]


def test_grok_plan_notice_says_to_send_the_brief_again(live):
    _oneshot(live)
    live.script({"prompts": [{"error": PLAN_DATA}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "claude-haiku-5-5", provider="grok")
    assert wait_until(lambda: _plan_notes(live), 15)
    note = _plan_notes(live)[0].body
    # the failed turn used the brief up: switching the model alone does nothing
    assert "fleet_set" in note and "then fleet_send the brief again" in note and "used it up" in note
    assert note.index("fleet_set") < note.index("fleet_send")


def test_grok_plan_notice_in_a_later_turn_names_its_message(live):
    _oneshot(live)
    live.script({"prompts": [{}, {"error": PLAN_DATA}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "claude-haiku-5-5", provider="grok")
    live.wait_status(td, "IDLE")
    live.post("grok-1", "now the tests")
    assert wait_until(lambda: _plan_notes(live), 15)
    note = _plan_notes(live)[0].body
    assert "then fleet_send the message that started that turn again" in note and "used it up" in note
    assert "the brief" not in note


def _excluded(live):
    p = live.home / ".fleet" / "harnesses" / "grok.excluded.json"
    return json.loads(p.read_text(encoding="utf-8"))["models"] if p.exists() else {}


def test_grok_plan_error_records_the_model_it_names_not_the_workers(live):
    # The worker started on gpt-5.5 (st.model), but the session ran Claude Haiku
    # 5.5, say after a switch in Grok's own UI: the error is about that one.
    _oneshot(live)
    live.script({"prompts": [{"error": PLAN_DATA}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    assert wait_until(lambda: _plan_notes(live), 15)
    live.wait_status(td, "IDLE")
    assert list(_excluded(live)) == ["claude-haiku-5-5"]


def test_grok_plan_error_naming_no_known_model_records_nothing(live):
    _oneshot(live)
    unknown = {**PLAN_DATA, "data": {"message": "Mystery 9 is not included in your weekly usage: Buy credits."}}
    live.script({"prompts": [{"error": unknown}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    assert wait_until(lambda: _plan_notes(live), 15)        # still reported
    live.wait_status(td, "IDLE")
    assert _excluded(live) == {}                             # unsure: nothing refused next time


def test_grok_plan_error_at_open_is_recorded(live):
    # set_config_option refuses the model: the session never opens
    _oneshot(live)
    live.env.update(FAKE_ACP_FAIL="session/set_config_option", FAKE_ACP_ERROR=json.dumps(PLAN_DATA))
    r = live.start("--model", "claude-haiku-5-5", provider="grok")
    assert "DISPATCHED" not in r.stdout, r.stdout + r.stderr
    td = live.task_dirs[-1]
    live.wait_status(td, "FAILED")
    assert list(_excluded(live)) == ["claude-haiku-5-5"]
    assert "not included in your weekly usage" in _excluded(live)["claude-haiku-5-5"]["reason"]
    notes = [s for s in live.sup_inbox(kind="system") if "not included" in s.body]
    assert notes and "grok-*" in notes[-1].body and "buy credits" in notes[-1].body
    # so the next start refuses it before launching anything
    r = live.start("--model", "claude-haiku-5-5", provider="grok")
    assert r.returncode == 2 and "--forget claude-haiku-5-5" in r.stderr, r.stdout + r.stderr


def test_grok_rate_error_with_real_rate_text_keeps_the_cooldown(live):
    _oneshot(live, stderr="Error: rate limit exceeded, try again in 20 minutes", code=1)
    live.script({"prompts": [{"error": RATED}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    live.wait_status(td, "RATE_LIMITED")
    until = int((live.runs / "cooldown-grok").read_text(encoding="utf-8").strip())
    assert abs(until - (time.time() + 600)) < 60
    assert not _plan_notes(live)


def test_grok_rate_error_with_a_probe_that_answers_keeps_the_cooldown(live):
    _oneshot(live, stdout="OK\n")
    live.script({"prompts": [{"error": RATED}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    live.wait_status(td, "RATE_LIMITED")
    assert (live.runs / "cooldown-grok").exists()


def test_grok_rate_error_with_a_probe_timeout_keeps_the_cooldown(live):
    _oneshot(live, stderr=NOT_INCLUDED, sleep=30)    # would say "not included", too late
    live.env["FLEET_GROK_PROBE_TIMEOUT"] = "2"
    live.script({"prompts": [{"error": RATED}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    live.wait_status(td, "RATE_LIMITED", timeout=30)
    assert (live.runs / "cooldown-grok").exists()


def test_grok_plan_probe_runs_once_per_worker_per_model(live):
    log = _oneshot(live, stderr=NOT_INCLUDED)
    live.script({"prompts": [{"error": RATED}, {"error": RATED}]}, var="FAKE_ACP_SCRIPT")
    td, _ = live.started("--model", "gpt-5.5", provider="grok")
    assert wait_until(lambda: len(_plan_notes(live)) >= 1, 15)
    live.wait_status(td, "IDLE")
    live.post("grok-1", "try once more")
    assert wait_until(lambda: len(_plan_notes(live)) >= 2, 15)
    assert len(read_jsonl(log)) == 1             # the second error reused the verdict
    assert not (live.runs / "cooldown-grok").exists()


def test_start_refuses_an_excluded_model(live, monkeypatch):
    _oneshot(live)      # a HOME of its own
    from fleetlib import inspectors
    monkeypatch.setenv("HOME", str(live.home))
    monkeypatch.setenv("USERPROFILE", str(live.home))   # record_excluded writes under it
    inspectors.record_excluded("grok", "gpt-5.5", "GPT 5.5 is not included in your weekly usage")
    r = live.start("--model", "gpt-5.5", provider="grok")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "ERROR: model 'gpt-5.5'" in r.stderr and "not included in your weekly usage" in r.stderr
    assert "DISPATCHED" not in r.stdout
