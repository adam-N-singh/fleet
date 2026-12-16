"""fleetlib.drivers: worker env, and the Codex live driver against the fake
app-server (tests/stubs/fake_codex_app.py), which replays the recorded
tests/fixtures/codex_app/turn_*.jsonl streams."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import SCRIPTS
from driver_helpers import Events, read_jsonl, wait_until
from fleetlib.drivers import codex as codex_mod
from fleetlib.drivers.base import DriverError, WorkerSpec, without_claude_vars, without_session_vars, worker_env
from fleetlib.drivers.codex import CodexDriver

STUBS = Path(__file__).resolve().parent / "stubs"
FAKE = STUBS / "fake_codex_app.py"
FIX_THREAD = "01a25b84-ad8b-79c1-885e-85d4cab050c6"   # thread_start.json
MODEL_NOT_FOUND = "The 'gpt-6.2-sol' model is not supported when using Codex with a ChatGPT account."


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """make(script=None, **spec_overrides) -> (driver, events); every driver is
    closed at teardown. .requests() / .envs() read what the fake recorded."""
    monkeypatch.setenv("FLEET_CLI_CODEX", json.dumps([sys.executable, str(FAKE)]))
    for var in ("FLEET_CODEX_MODE", "FAKE_CODEX_DAEMON", "FAKE_CODEX_PROXY", "FAKE_CODEX_FAIL",
                "FAKE_CODEX_SCRIPT"):
        monkeypatch.delenv(var, raising=False)
    log, env_log = tmp_path / "fake-requests.jsonl", tmp_path / "fake-env.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_ENV_LOG", str(env_log))
    home = tmp_path / "home"      # the shared daemon logs under ~/.fleet/logs
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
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

    def requests(method=None):
        reqs = read_jsonl(log)
        return [r for r in reqs if method is None or r.get("method") == method]

    yield SimpleNamespace(make=make, requests=requests, envs=lambda: read_jsonl(env_log), repo=repo,
                          tmp=tmp_path)
    for d in made:
        d.close()


# ---- worker env (ruling R17) ---------------------------------------------------

def test_worker_env_strips_claude_vars():
    base = {"PATH": "/bin", "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_CODE_MESSAGING_TOKEN": "t",
            "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/c", "FLEET_AGENT": "claude-xyz",
            "FLEET_ROLE": "supervisor", "FLEET_MAX_HOPS": "4"}
    env = worker_env(base, name="codex-3", supervisor="claude-ab12", bus_root="/bus")
    assert [k for k in env if k.startswith("CLAUDE")] == ["CLAUDE_CONFIG_DIR"]
    assert env["FLEET_ROLE"] == "worker" and env["FLEET_AGENT"] == "codex-3"
    assert env["FLEET_SUPERVISOR"] == "claude-ab12" and env["FLEET_BUS"] == "/bus"
    assert env["PATH"] == "/bin" and env["FLEET_MAX_HOPS"] == "4"
    assert base["FLEET_AGENT"] == "claude-xyz"   # input untouched


def test_worker_env_strips_orca_vars():
    # The Orca desktop app's global Grok hook reports every session event to
    # the Orca pane named by these; a worker must never report as that pane.
    base = {"PATH": "/bin", "ORCA_PANE_KEY": "pane-1", "ORCA_AGENT_HOOK_TOKEN": "tok",
            "ORCA_AGENT_HOOK_PORT": "4000", "orca_lower": "x", "MY_ORCA_VAR": "kept"}
    env = worker_env(base, name="grok-1", supervisor="claude-ab12", bus_root="/bus")
    assert not [k for k in env if k.upper().startswith("ORCA_")]
    assert env["MY_ORCA_VAR"] == "kept" and env["PATH"] == "/bin"
    assert base["ORCA_PANE_KEY"] == "pane-1"   # input untouched
    assert without_claude_vars(base) == without_session_vars(base)
    assert "ORCA_PANE_KEY" not in without_claude_vars(base)   # the old name filters them too


def test_classify_codex_error_info():
    assert codex_mod.classify("usageLimitExceeded") == "rate"
    assert codex_mod.classify("rateLimitExceeded") == "rate"
    assert codex_mod.classify("sessionBudgetExceeded") == "rate"
    assert codex_mod.classify("unauthorized") == "auth"
    assert codex_mod.classify("modelNotFound") == "other"
    assert codex_mod.classify({"httpConnectionFailed": {"httpStatusCode": 429}}) == "other"
    assert codex_mod.classify(None) == "other"


# ---- open, modes, injection ------------------------------------------------------

def test_open_shared_and_first_turn_completes(codex, capfd):
    d, ev = codex.make({"turns": [{"final": "ALL DONE"}]})
    res = d.open()
    assert res.mode == "shared" and res.session_id == FIX_THREAD
    assert res.watch_hint == (f"join live in `codex agents` (thread {FIX_THREAD}); "
                              "the Codex desktop app lists it under Recents but can't join it live; continue there once the worker ends")
    assert d.alive and not d.running
    tid = d.start_turn("Call the echo_env tool.")
    _, done = ev.wait("turn_completed")
    assert done["text"] == "ALL DONE" and done["data"]["turn_id"] == tid
    assert done["data"]["status"] == "completed" and done["data"]["user"] is False
    types = [e["type"] for e in ev.items]
    assert types[0] == "session" and types.index("turn_started") < types.index("turn_completed")
    session = ev.items[0]["data"]
    assert session["session_id"] == FIX_THREAD and session["mode"] == "shared"
    assert "usage" in types and "tool" in types and "agent_message" in types
    assert not wait_until(lambda: d.running, timeout=0.1)
    argvs = [e["argv"] for e in codex.envs()]
    assert ["app-server", "daemon", "start"] in argvs and ["app-server", "proxy"] in argvs
    assert ["app-server"] not in argvs
    assert codex.requests("turn/start")[0]["mode"] == "shared"
    assert capfd.readouterr().out == ""     # drivers never print to stdout


def test_daemon_log_is_per_user_not_in_the_task_dir(codex):
    # The daemon outlives the task and may inherit the log handle: a log in the
    # task's directory would keep that directory locked on Windows.
    d, _ = codex.make({"turns": [{"final": "x"}]})
    assert d.open().mode == "shared"
    home_log = codex.tmp / "home" / ".fleet" / "logs" / "codex-daemon.log"
    assert home_log.is_file() and "daemon running" in home_log.read_text(encoding="utf-8")
    assert not (codex.tmp / "logs" / "codex-daemon.log").exists()


def test_private_fallback_when_daemon_fails(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_DAEMON", "fail")
    d, ev = codex.make({"turns": [{"final": "PRIVATE"}]})
    res = d.open()
    assert res.mode == "private" and res.session_id == FIX_THREAD
    assert res.watch_hint == f"fleet-run.cmd watch codex-1; afterwards: codex resume {FIX_THREAD}"
    assert any("private" in e["text"] for e in ev.of("system"))
    argvs = [e["argv"] for e in codex.envs()]
    assert ["app-server", "proxy"] not in argvs and ["app-server"] in argvs
    d.start_turn("hello")
    assert ev.wait("turn_completed")[1]["text"] == "PRIVATE"
    assert codex.requests("turn/start")[0]["mode"] == "private"


def test_private_fallback_when_proxy_fails(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_PROXY", "fail")
    d, ev = codex.make()
    assert d.open().mode == "private"
    argvs = [e["argv"] for e in codex.envs()]
    assert argvs.index(["app-server", "proxy"]) < argvs.index(["app-server"])
    assert any("private" in e["text"] for e in ev.of("system"))


def test_private_mode_env_skips_daemon(codex, monkeypatch):
    monkeypatch.setenv("FLEET_CODEX_MODE", "private")
    d, ev = codex.make()
    assert d.open().mode == "private"
    argvs = [e["argv"] for e in codex.envs()]
    assert argvs == [["app-server"]]
    assert ev.of("system") == []


def test_mcp_injection_params(codex):
    d, _ = codex.make()
    d.open()
    (req,) = codex.requests("thread/start")
    p = req["params"]
    assert p["cwd"] == str(codex.repo) and p["sandbox"] == "workspace-write"
    assert p["approvalPolicy"] == "never" and "model" not in p
    worker = {"FLEET_ROLE": "worker", "FLEET_AGENT": "codex-1", "FLEET_SUPERVISOR": "claude-ab12",
              "FLEET_BUS": str(codex.tmp / "bus")}
    assert p["config"] == {
        "mcp_servers": {"fleet": {
            "command": sys.executable,
            "args": [str(SCRIPTS / "fleet.py"), "mcp"],
            "env": worker,
            "default_tools_approval_mode": "approve"}},
        # the worker's shell commands run as the worker too: a shared daemon's
        # environment may be the user's own (ruling I2.1)
        "shell_environment_policy": {"set": worker}}


def test_spawn_envs_worker_for_proxy_and_bare_for_daemon(codex, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(codex.tmp / "claude"))
    monkeypatch.setenv("FLEET_AGENT", "claude-sess")
    monkeypatch.setenv("FLEET_ROLE", "supervisor")
    d, _ = codex.make(model="gpt-6.1-terra")
    d.open()
    envs = {tuple(e["argv"]): e for e in codex.envs()}
    daemon = envs[("app-server", "daemon", "start")]
    assert not [n for n in daemon["names"] if n.upper().startswith(("FLEET_", "CLAUDE_CODE", "CLAUDECODE"))]
    assert daemon["fleet"] == {}
    assert any(n.upper() == "CLAUDE_CONFIG_DIR" for n in daemon["names"])
    proxy = envs[("app-server", "proxy")]
    assert not [n for n in proxy["names"] if n.upper().startswith(("CLAUDE_CODE", "CLAUDECODE"))]
    fleet = {k.upper(): v for k, v in proxy["fleet"].items()}
    assert fleet["FLEET_ROLE"] == "worker" and fleet["FLEET_AGENT"] == "codex-1"
    assert fleet["FLEET_SUPERVISOR"] == "claude-ab12" and fleet["FLEET_BUS"] == str(codex.tmp / "bus")
    assert codex.requests("thread/start")[0]["params"]["model"] == "gpt-6.1-terra"


def test_thread_start_failure_raises_and_cleans_up(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_FAIL", "thread/start")
    d, _ = codex.make()
    with pytest.raises(DriverError, match="thread/start"):
        d.open()
    assert not d.alive and not d.running
    d.close()
    d.close()


def test_resume_uses_thread_resume(codex):
    d, ev = codex.make(resume="th_x")
    res = d.open()
    assert res.session_id == "th_x"
    assert codex.requests("thread/start") == []
    (req,) = codex.requests("thread/resume")
    p = req["params"]
    assert p["threadId"] == "th_x"
    # a resumed thread is held to the same sandbox, approval policy and fleet server
    assert p["sandbox"] == "workspace-write" and p["approvalPolicy"] == "never"
    assert p["config"]["mcp_servers"]["fleet"]["env"]["FLEET_AGENT"] == "codex-1"
    assert p["config"]["shell_environment_policy"]["set"] == {
        "FLEET_ROLE": "worker", "FLEET_AGENT": "codex-1", "FLEET_SUPERVISOR": "claude-ab12",
        "FLEET_BUS": str(codex.tmp / "bus")}
    assert ev.of("session")[0]["data"]["session_id"] == "th_x"
    d.start_turn("continue")
    ev.wait("turn_completed")
    assert codex.requests("turn/start")[0]["params"]["threadId"] == "th_x"


# ---- turns -------------------------------------------------------------------------

def test_per_turn_model_effort(codex):
    d, ev = codex.make({"turns": [{}, {}]}, model="gpt-6.1-terra", effort="low")
    d.open()
    d.start_turn("one", model="gpt-6-luna", effort="max")
    i, _ = ev.wait("turn_completed")
    assert d.set_model("gpt-6.1-sol", "high") is True
    d.start_turn("two")
    ev.wait("turn_completed", after=i + 1)
    first, second = (r["params"] for r in codex.requests("turn/start"))
    assert (first["model"], first["effort"]) == ("gpt-6-luna", "max")
    assert (second["model"], second["effort"]) == ("gpt-6.1-sol", "high")
    assert first["input"] == [{"type": "text", "text": "one"}]
    assert ev.of("turn_started")[0]["data"]["model"] == "gpt-6-luna"


def test_start_turn_refused_while_running(codex):
    d, ev = codex.make({"turns": [{"fixture": "turn_steer.jsonl"}]})
    d.open()
    d.start_turn("loop")
    ev.wait("agent_message")
    assert d.running
    with pytest.raises(DriverError):
        d.start_turn("another")
    assert len(codex.requests("turn/start")) == 1


def test_steer_running_turn(codex):
    d, ev = codex.make({"turns": [{"fixture": "turn_steer.jsonl"}]})
    d.open()
    tid = d.start_turn("Run a loop.")
    ev.wait("agent_message")     # "I'll run the loop now." - the turn is mid-flight
    assert d.running
    assert d.steer("Stop and say ünïcode ✓") is True
    _, done = ev.wait("turn_completed")
    assert "Stop and say ünïcode ✓" in done["text"]
    (req,) = codex.requests("turn/steer")
    assert req["params"]["expectedTurnId"] == tid and req["params"]["threadId"] == FIX_THREAD
    assert req["params"]["input"] == [{"type": "text", "text": "Stop and say ünïcode ✓"}]
    assert not d.running


def test_steer_stale_turn_returns_false(codex):
    # The turn has ended on the server but its turn/completed hasn't reached us:
    # the steer carries the stale expectedTurnId and is rejected with -32600.
    d, ev = codex.make({"turns": [{"stale_steer": True}]})
    d.open()
    tid = d.start_turn("hello")
    ev.wait(lambda e: e["type"] == "agent_message" and e["data"].get("phase") == "final_answer")
    assert d.running
    assert d.steer("too late") is False
    ev.wait("turn_completed")
    (req,) = codex.requests("turn/steer")
    assert req["params"]["expectedTurnId"] == tid
    assert not [e for e in ev.of("system") if "steer" in e["text"]]   # -32600 is expected, not noise
    assert d.steer("idle now") is False                                 # nothing running: no request
    assert len(codex.requests("turn/steer")) == 1


def test_interrupt(codex):
    d, ev = codex.make({"turns": [{"fixture": "turn_interrupt.jsonl"}]})
    d.open()
    tid = d.start_turn("Run a loop.")
    ev.wait("agent_message")
    d.interrupt()
    _, done = ev.wait("turn_completed")
    assert done["data"]["status"] == "interrupted" and done["data"]["turn_id"] == tid
    (req,) = codex.requests("turn/interrupt")
    assert req["params"] == {"threadId": FIX_THREAD, "turnId": tid}
    assert not d.running
    d.interrupt()   # nothing running: a no-op
    assert len(codex.requests("turn/interrupt")) == 1


def test_other_client_turn_emits_user_turn(codex):
    d, ev = codex.make({"other_client_turn": True})
    d.open()
    _, ut = ev.wait("user_turn")
    assert ut["text"] == "Reply with exactly: OTHER-CLIENT"
    _, done = ev.wait("turn_completed")
    assert done["text"] == "OTHER-CLIENT" and done["data"]["user"] is True
    assert done["data"]["turn_id"] == ut["data"]["turn_id"]
    assert ev.of("turn_started") == []
    assert not d.running


def test_approval_request_denied(codex):
    d, ev = codex.make({"turns": [{"approval": "item/commandExecution/requestApproval"}]})
    d.open()
    d.start_turn("push it")
    _, sysev = ev.wait(lambda e: e["type"] == "system" and "approval" in e["text"])
    assert sysev["data"]["method"] == "item/commandExecution/requestApproval"
    ev.wait("turn_completed")
    assert wait_until(lambda: any("response" in r for r in codex.requests()))
    (answer,) = [r for r in codex.requests() if "response" in r]
    assert answer["result"] == {"decision": "decline"} and answer["error"] is None


# ---- errors, usage, death --------------------------------------------------------

def test_model_not_found_classified(codex):
    d, ev = codex.make({"turns": [{"fixture": "turn_model_not_found.jsonl"}]})
    d.open()
    tid = d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "other" and err["data"]["code"] == "modelNotFound"
    assert err["data"]["message"] == MODEL_NOT_FOUND and err["text"] == MODEL_NOT_FOUND
    assert err["data"]["turn_id"] == tid
    assert ev.of("turn_completed") == []
    assert not d.running and d.alive


def test_system_error_then_completed_reports_one_error(codex, monkeypatch):
    """The recorded order: systemError, error, turn/completed(failed). The
    turn's end comes from turn/completed; the systemError grace adds nothing."""
    monkeypatch.setattr(codex_mod, "SYSTEM_ERROR_GRACE", 0.3)
    d, ev = codex.make({"turns": [{"fixture": "turn_model_not_found.jsonl"}]})
    d.open()
    d.start_turn("hello")
    ev.wait("error")
    import time
    time.sleep(1.0)
    assert len(ev.of("error")) == 1 and not d.running


@pytest.mark.parametrize("cut,kind,code,text", [
    ("error", "rate", "usageLimitExceeded", "You've hit your usage limit."),   # the error came, the end didn't
    ("systemError", "other", None, "system error"),                            # nothing after the status
])
def test_system_error_without_turn_completed_ends_the_turn_failed(codex, monkeypatch, cut, kind, code, text):
    monkeypatch.setattr(codex_mod, "SYSTEM_ERROR_GRACE", 0.3)
    d, ev = codex.make({"turns": [{"fixture": "turn_model_not_found.jsonl", "cut": cut,
                                   "error_info": "usageLimitExceeded",
                                   "error_message": "You've hit your usage limit."}]})
    d.open()
    tid = d.start_turn("hello")
    _, err = ev.wait("error", timeout=10)
    assert err["data"]["kind"] == kind and err["data"]["code"] == code and err["data"]["turn_id"] == tid
    assert text in err["text"]
    assert wait_until(lambda: not d.running, 5) and d.alive
    assert ev.of("turn_completed") == []
    d.start_turn("again")   # the thread takes a new turn: the failed one is over


def test_rate_error_classified(codex):
    msg = "You've hit your usage limit. Try again later."
    d, ev = codex.make({"turns": [{"fixture": "turn_model_not_found.jsonl",
                                   "error_info": "usageLimitExceeded", "error_message": msg}]})
    d.open()
    d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "rate" and err["data"]["code"] == "usageLimitExceeded"
    assert err["data"]["message"] == msg


def test_will_retry_error_is_informational(codex):
    d, ev = codex.make({"turns": [{"retry_error": {"codexErrorInfo": "serverOverloaded",
                                                   "message": "Server overloaded; retrying"}}]})
    d.open()
    d.start_turn("hello")
    ev.wait("turn_completed")
    assert ev.of("error") == []
    (note,) = [e for e in ev.of("system") if e["data"].get("will_retry")]
    assert "Server overloaded" in note["text"] and note["data"]["code"] == "serverOverloaded"


def test_quota_emitted_after_turn(codex):
    d, ev = codex.make()
    d.open()
    i_open, opened = ev.wait(lambda e: e["type"] == "usage" and "quota" in e["data"])
    assert opened["data"]["quota"]["primary"]["used_percent"] == 4
    d.start_turn("hello")
    i_done, _ = ev.wait("turn_completed")
    _, after = ev.wait(lambda e: e["type"] == "usage" and "quota" in e["data"], after=i_done + 1)
    q = after["data"]["quota"]
    assert q["primary"]["used_percent"] == 4 and q["secondary"]["window_minutes"] == 10080
    assert after["data"]["output_tokens"] > 0 and after["data"]["input_tokens"] > 0
    assert len(codex.requests("account/rateLimits/read")) == 2


def test_server_death_sets_alive_false(codex):
    d, ev = codex.make({"turns": [{"die": True}]})
    d.open()
    tid = d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "other" and err["data"]["turn_id"] == tid
    assert err["data"]["exited"] is True and "exit" in err["text"]
    assert not d.alive and not d.running
    with pytest.raises(DriverError):
        d.start_turn("again")
    assert d.steer("anyone?") is False


def test_close_is_idempotent_and_ends_the_process(codex):
    d, _ = codex.make()
    d.open()
    proc = d._proc
    d.close()
    assert proc.poll() is not None
    assert not d.alive and not d.running
    d.close()
