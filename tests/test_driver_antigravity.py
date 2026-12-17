"""fleetlib.drivers.antigravity: the Antigravity live driver against the scripted
fake `agy acp` (tests/stubs/fake_agy.py), which answers from the recordings in
tests/fixtures/antigravity/."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import SCRIPTS  # noqa: F401  (puts fleetlib on sys.path)
from driver_helpers import Events, read_jsonl, wait_until
from fleetlib.drivers import acp
from fleetlib.drivers import antigravity as agy_mod
from fleetlib.drivers.antigravity import AntigravityDriver
from fleetlib.drivers.base import DriverError, WorkerSpec
from fleetlib.jsonrpc import PEER_CLOSED, TIMEOUT

STUBS = Path(__file__).resolve().parent / "stubs"
FAKE = STUBS / "fake_agy.py"
FIX_SESSION = "50be478d-95f3-434e-a7f1-373daa9d233d"   # session_new.json


def allowed(e):
    return e["type"] == "system" and e["data"].get("outcome") == "selected"


class RunningProbe(Events):
    """Events that also note, at each event the turn produces, whether the
    driver said it was running."""

    driver = None
    WATCHED = ("system", "tool", "agent_message")

    def __init__(self):
        super().__init__()
        self.running_at = []

    def emit(self, type, text="", **data):
        if type in self.WATCHED and self.driver is not None:
            self.running_at.append((type, text, self.driver.running))
        return super().emit(type, text, **data)


@pytest.fixture
def agy(tmp_path, monkeypatch):
    """make(script=None, events=None, **spec_overrides) -> (driver, events);
    every driver is closed at teardown. .requests() / .notifications() /
    .answers() / .envs() / .configs() read what the fake recorded."""
    monkeypatch.setenv("FLEET_CLI_AGY", json.dumps([sys.executable, str(FAKE)]))
    for var in ("FAKE_AGY_FAIL", "FAKE_AGY_ERROR", "FAKE_AGY_SCRIPT", "FAKE_AGY_MCP_LIST", "FAKE_AGY_NO_ACP",
                "FAKE_AGY_VERSION", "FAKE_AGY_USAGE"):
        monkeypatch.delenv(var, raising=False)
    log, env_log = tmp_path / "fake-requests.jsonl", tmp_path / "fake-env.jsonl"
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.setenv("FAKE_AGY_ENV_LOG", str(env_log))
    repo = tmp_path / "repo"
    repo.mkdir()
    made = []

    def make(script=None, events=None, **over):
        if script is not None:
            p = tmp_path / f"script-{len(made)}.json"
            p.write_text(json.dumps(script), encoding="utf-8")
            monkeypatch.setenv("FAKE_AGY_SCRIPT", str(p))
        fields = dict(name="agy-1", provider="antigravity", adapter="antigravity", cwd=str(repo), model=None,
                      effort=None, brief_text="do the thing", resume=None, supervisor="claude-ab12",
                      bus_root=str(tmp_path / "bus"), sandbox="workspace-write", python=sys.executable,
                      fleet_py=str(SCRIPTS / "fleet.py"))
        fields.update(over)
        ev = events if events is not None else Events()
        d = AntigravityDriver(WorkerSpec(**fields), ev.emit, log_dir=tmp_path / "logs")
        made.append(d)
        return d, ev

    def requests(method=None):
        return [r for r in read_jsonl(log) if "method" in r and not r.get("notification")
                and (method is None or r["method"] == method)]

    def notifications(method=None):
        return [r for r in read_jsonl(log) if r.get("notification") and (method is None or r["method"] == method)]

    def configs():
        return [(r["params"]["configId"], r["params"]["value"]) for r in requests("session/set_config_option")]

    yield SimpleNamespace(make=make, requests=requests, notifications=notifications, configs=configs,
                          answers=lambda: [r for r in read_jsonl(log) if "response" in r],
                          envs=lambda: read_jsonl(env_log), repo=repo, tmp=tmp_path)
    for d in made:
        d.close()


# ---- open ----------------------------------------------------------------------------

def test_open_and_first_turn_completes(agy, capfd):
    d, ev = agy.make()
    res = d.open()
    assert res.mode == "private" and res.session_id == FIX_SESSION
    assert res.watch_hint == (f"fleet-run.cmd watch agy-1; after fleet_handoff: agy --conversation {FIX_SESSION} "
                              f"(from {agy.repo}). Don't open it while fleet runs it.")
    session = ev.of("session")[0]
    assert session["data"]["session_id"] == FIX_SESSION and session["data"]["mode"] == "private"
    assert session["data"]["watch"] == res.watch_hint and session["data"]["resumed"] is False
    assert d.alive and not d.running
    tid = d.start_turn("hi")
    assert tid.startswith("turn-") and len(tid) == len("turn-") + 12
    _, done = ev.wait("turn_completed")
    assert done["text"] == "ALL DONE" and done["data"]["turn_id"] == tid
    assert done["data"]["status"] == "completed" and done["data"]["user"] is False
    assert done["data"]["stop_reason"] == "end_turn"
    assert "ALL DONE" in [e["text"] for e in ev.of("agent_message")]
    assert {e["data"]["turn_id"] for e in ev.of("agent_message")} == {tid}
    tools = {e["text"]: e["data"] for e in ev.of("tool")}
    assert tools["MCP Tool echo"]["status"] == "completed" and tools["MCP Tool echo"]["turn_id"] == tid
    perm = [e for e in ev.of("system") if e["data"].get("outcome")]
    assert len(perm) == 1 and perm[0]["data"]["outcome"] == "selected" and perm[0]["data"]["option_id"] == "allow"
    assert perm[0]["data"]["turn_id"] == tid
    _, usage = ev.wait("usage")
    u = usage["data"]
    assert u["input_tokens"] == 100 and u["reasoning_output_tokens"] == 7
    assert u["cached_input_tokens"] == 50 and u["total_tokens"] == 170
    assert ev.of("error") == []
    assert not d.running
    (init,) = agy.requests("initialize")
    assert init["params"] == acp.INITIALIZE
    (prompt,) = agy.requests("session/prompt")
    assert prompt["params"] == {"sessionId": FIX_SESSION, "prompt": [{"type": "text", "text": "hi"}]}
    assert capfd.readouterr().out == ""     # drivers never print to stdout


def test_spawn_env_and_argv(agy, monkeypatch):
    monkeypatch.setenv("FLEET_AGENT", "claude-sess")
    monkeypatch.setenv("FLEET_ROLE", "supervisor")
    d, _ = agy.make()
    d.open()
    (env,) = agy.envs()
    assert env["argv"][-1] == "acp"
    assert env["auto_update"] == "true"
    fleet = {k.upper(): v for k, v in env["fleet"].items()}
    assert fleet["FLEET_ROLE"] == "worker" and fleet["FLEET_AGENT"] == "agy-1"
    assert (agy.tmp / "logs" / "agy-acp.err").exists()


def test_mcp_injection_shape(agy):
    d, _ = agy.make()
    d.open()
    (req,) = agy.requests("session/new")
    assert req["params"] == acp.session_params(d.spec)
    assert Path(req["cwd"]).resolve() == agy.repo.resolve()   # the agent runs in the worker's cwd


def test_open_applies_model_then_effort(agy):
    d, ev = agy.make(model="claude-opus-5-5", effort="low")
    d.open()
    assert agy.configs() == [("model", "claude-opus-5-5"), ("thought_level", "low")]
    d.start_turn("hi")
    ev.wait("turn_completed")
    started = ev.of("turn_started")[0]["data"]
    assert started["model"] == "claude-opus-5-5" and started["effort"] == "low"


def test_open_unknown_model_raises_and_cleans_up(agy):
    d, _ = agy.make(model="no-such-model")
    with pytest.raises(DriverError) as ei:
        d.open()
    assert ei.value.kind == "other" and ei.value.code == -32602
    assert not d.alive and not d.running
    d.close()
    d.close()


def test_open_auth_error_is_auth(agy, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_FAIL", "session/new")
    monkeypatch.setenv("FAKE_AGY_ERROR", json.dumps({"code": -32000, "message": "Authentication required"}))
    d, _ = agy.make()
    with pytest.raises(DriverError) as ei:
        d.open()
    assert ei.value.kind == "auth" and ei.value.code == -32000
    assert not d.alive


def test_open_without_the_cli_raises(agy, monkeypatch):
    def missing(name):
        raise FileNotFoundError(f"{name} not found on PATH")

    monkeypatch.setattr(agy_mod, "cli_argv", missing)
    d, _ = agy.make()
    with pytest.raises(DriverError, match="^antigravity: agy not found on PATH$"):
        d.open()


@pytest.mark.parametrize("mode,what,code", [("exit", "exited before it answered initialize", PEER_CLOSED),
                                            ("hang", "did not answer initialize", TIMEOUT)])
def test_open_with_an_agy_without_acp_says_what_it_needs(agy, monkeypatch, mode, what, code):
    monkeypatch.setenv("FAKE_AGY_NO_ACP", mode)
    monkeypatch.setattr(agy_mod, "RPC_TIMEOUT", 1.0)
    d, _ = agy.make()
    with pytest.raises(DriverError) as ei:
        d.open()
    log = agy.tmp / "logs" / "agy-acp.err"
    assert str(ei.value) == (f"antigravity initialize failed: `agy acp` {what}; live workers and model "
                             f"inspection need agy 1.5+ (tested on 1.5.32); see {log}")
    assert ei.value.kind == "other" and ei.value.code == code
    assert not d.alive and not d.running


def test_resume_uses_session_resume_and_reapplies_config(agy):
    d, ev = agy.make(resume="sid-9", model="gemini-4-carbon", effort="medium")
    res = d.open()
    assert res.session_id == "sid-9" and res.mode == "private"
    assert agy.requests("session/new") == []
    (req,) = agy.requests("session/resume")
    assert req["params"]["sessionId"] == "sid-9" and req["params"] == acp.session_params(d.spec)
    assert agy.configs() == [("model", "gemini-4-carbon"), ("thought_level", "medium")]
    assert [r["method"] for r in agy.requests()][-3:] == ["session/resume", "session/set_config_option",
                                                          "session/set_config_option"]
    assert ev.of("session")[0]["data"]["resumed"] is True


# ---- turns ---------------------------------------------------------------------------

def test_steer_completes_once(agy):
    probe = RunningProbe()
    d, ev = agy.make({"prompts": [{"hold": True}, {"final": "FIRST SECOND"}]}, events=probe)
    probe.driver = d
    d.open()
    tid = d.start_turn("first")
    ev.wait(allowed)          # the first prompt is held after its permission answer
    assert d.steer("also SECOND") is True
    assert d.running
    _, done = ev.wait("turn_completed")
    assert done["text"] == "FIRST SECOND" and done["data"]["turn_id"] == tid
    assert done["data"]["status"] == "completed" and done["data"]["user"] is False
    assert done["data"]["usage"]["input_tokens"] == 200      # both prompts
    # the first prompt's result (end_turn, at once) did not end the turn: every
    # event the second prompt produced came while the driver said it was running
    assert [t for t, _, _ in probe.running_at].count("system") == 2
    assert ("tool", "MCP Tool echo", True) in probe.running_at
    assert ("agent_message", "FIRST SECOND", True) in probe.running_at
    assert all(running for _, _, running in probe.running_at)
    assert not d.running
    first, second = (r["params"] for r in agy.requests("session/prompt"))
    assert second == {"sessionId": FIX_SESSION, "prompt": [{"type": "text", "text": "also SECOND"}]}
    assert not wait_until(lambda: len(ev.of("turn_completed")) > 1, timeout=0.3)


def test_a_steered_prompts_result_does_not_split_the_next_message(agy):
    # Antigravity may answer the superseded prompt while the steer's message
    # streams: that result must not cut the message in two.
    d, ev = agy.make()
    d._turn, d._outstanding = "turn-x", {1, 2}

    def chunk(text):
        d._update({"sessionUpdate": "agent_message_chunk", "messageId": "m-2",
                   "content": {"type": "text", "text": text}}, 0)

    chunk("FIRST ")
    d._result(1, {"stopReason": "end_turn", "usage": {}}, None)
    chunk("SECOND")
    d._result(2, {"stopReason": "end_turn", "usage": {}}, None)
    assert [e["text"] for e in ev.of("agent_message")] == ["FIRST SECOND"]
    (done,) = ev.of("turn_completed")
    assert done["text"] == "FIRST SECOND" and done["data"]["turn_id"] == "turn-x"


def test_steer_without_a_turn_returns_false(agy):
    d, _ = agy.make()
    d.open()
    assert d.steer("anyone?") is False
    assert agy.requests("session/prompt") == []


def test_interrupt_ends_the_turn_interrupted(agy):
    d, ev = agy.make({"prompts": [{"hold": True}]})
    d.open()
    tid = d.start_turn("loop")
    ev.wait(allowed)
    d.interrupt()
    assert wait_until(lambda: agy.notifications("session/cancel"))
    _, done = ev.wait("turn_completed")
    assert done["data"]["turn_id"] == tid
    assert done["data"]["status"] == "interrupted" and done["data"]["stop_reason"] == "cancelled"
    (tool,) = ev.of("tool")
    assert tool["data"]["status"] == "failed"
    assert [n["params"] for n in agy.notifications("session/cancel")] == [{"sessionId": FIX_SESSION}]
    assert not d.running
    d.interrupt()   # nothing running: a no-op
    assert len(agy.notifications("session/cancel")) == 1


def test_start_turn_refused_while_running(agy):
    d, ev = agy.make({"prompts": [{"hold": True}]})
    d.open()
    d.start_turn("loop")
    assert d.running
    with pytest.raises(DriverError):
        d.start_turn("another")
    d.interrupt()
    ev.wait("turn_completed")
    assert len(agy.requests("session/prompt")) == 1


# ---- model and effort ------------------------------------------------------------------

def test_set_model_and_effort_apply_at_once(agy):
    d, ev = agy.make()
    d.open()
    assert d.set_model("gemini-4-hydrogen", "xhigh") is True
    assert agy.configs() == [("model", "gemini-4-hydrogen"), ("thought_level", "xhigh")]
    d.start_turn("hi")
    ev.wait("turn_completed")
    started = ev.of("turn_started")[0]["data"]
    assert started["model"] == "gemini-4-hydrogen" and started["effort"] == "xhigh"


def test_set_model_to_a_model_without_the_effort_drops_it(agy):
    d, ev = agy.make(model="gemini-4-neon", effort="xhigh")
    d.open()
    assert d.set_model("claude-sonnet-5-5", None) is True
    assert agy.configs() == [("model", "gemini-4-neon"), ("thought_level", "xhigh"), ("model", "claude-sonnet-5-5")]
    (drop,) = [e for e in ev.of("system") if "effort_dropped" in e["data"]]
    assert drop["data"]["effort_dropped"] == "xhigh" and drop["data"]["model"] == "claude-sonnet-5-5"
    assert drop["data"]["effort"] == "medium"     # what the session now runs
    assert drop["text"] == "effort xhigh dropped: claude-sonnet-5-5 takes low, medium, high"
    d.start_turn("hi")
    ev.wait("turn_completed")
    started = ev.of("turn_started")[0]["data"]
    assert started["model"] == "claude-sonnet-5-5" and started["effort"] == "medium"
    # the drop left no chosen effort: the next switch carries nothing and drops nothing
    assert d.set_model("gemini-pro-orchestrator", None) is True
    assert [e for e in ev.of("system") if "effort_dropped" in e["data"]] == [drop]
    assert agy.configs()[3:] == [("model", "gemini-pro-orchestrator")]


def test_set_model_reapplies_an_effort_the_new_model_takes(agy):
    d, ev = agy.make(model="gemini-4-neon", effort="low")
    d.open()
    assert d.set_model("gemini-4-carbon", None) is True
    assert agy.configs()[2:] == [("model", "gemini-4-carbon"), ("thought_level", "low")]
    assert [e for e in ev.of("system") if "effort_dropped" in e["data"]] == []


def test_set_model_without_a_chosen_effort_leaves_the_new_models_default(agy):
    d, ev = agy.make()          # no effort chosen: the session's initial default is no choice
    d.open()
    assert d.set_model("claude-sonnet-5-5", None) is True
    assert agy.configs() == [("model", "claude-sonnet-5-5")]
    assert [e for e in ev.of("system") if "effort_dropped" in e["data"]] == []
    d.start_turn("hi")
    ev.wait("turn_completed")
    started = ev.of("turn_started")[0]["data"]
    assert started["model"] == "claude-sonnet-5-5" and started["effort"] == "medium"
    assert d.set_model("gemini-pro-orchestrator", None) is True
    assert [e for e in ev.of("system") if "effort_dropped" in e["data"]] == []


def test_set_model_without_a_chosen_effort_reports_what_the_session_runs(agy):
    # Found live: with no effort chosen the switch sends only the model, and
    # the session's level (agy's pick for the new model) must still be reported.
    d, ev = agy.make()
    d.open()
    assert d.set_model("claude-sonnet-5-5", None) is True
    (changed,) = [e for e in ev.of("system") if e["data"].get("model_changed")]
    assert changed["text"] == "switched to claude-sonnet-5-5; it runs effort medium"
    assert changed["data"]["model"] == "claude-sonnet-5-5" and changed["data"]["effort"] == "medium"
    assert d.set_model("gemini-pro-orchestrator", None) is True
    last = [e for e in ev.of("system") if e["data"].get("model_changed")][-1]
    assert last["text"] == "switched to gemini-pro-orchestrator; it takes no effort"
    assert last["data"]["model"] == "gemini-pro-orchestrator" and last["data"]["effort"] is None


def test_set_model_with_an_effort_reports_no_extra_switch_event(agy):
    d, ev = agy.make(model="gemini-4-neon", effort="low")
    d.open()
    assert d.set_model("gemini-4-carbon", None) is True       # the chosen low is set again
    assert d.set_model("claude-opus-5-5", "high") is True     # an explicit effort
    assert [e for e in ev.of("system") if e["data"].get("model_changed")] == []


def test_set_model_carries_an_effort_set_later(agy):
    d, ev = agy.make()
    d.open()
    assert d.set_model(None, "low") is True
    assert d.set_model("claude-opus-5-5", None) is True
    assert agy.configs() == [("thought_level", "low"), ("model", "claude-opus-5-5"), ("thought_level", "low")]


def test_set_model_switched_but_effort_refused_says_the_model_changed(agy):
    d, ev = agy.make(model="gemini-4-neon", effort="low")
    d.open()
    assert d.set_model("claude-sonnet-5-5", "xhigh") is False
    (sys_ev,) = [e for e in ev.of("system") if "could not" in e["text"]]
    assert sys_ev["text"] == ("antigravity could not set thought_level to xhigh; "
                              "the model did change to claude-sonnet-5-5")
    assert sys_ev["data"]["model"] == "claude-sonnet-5-5" and sys_ev["data"]["effort"] == "medium"
    assert sys_ev["data"]["model_changed"] is True and sys_ev["data"]["code"] == -32602
    # the session runs the new model's default effort: no chosen effort is left to carry
    assert d.set_model("gemini-4-carbon", None) is True
    assert agy.configs()[-1] == ("model", "gemini-4-carbon")


def test_explicit_effort_the_model_lacks_fails(agy):
    d, ev = agy.make(model="gemini-pro-orchestrator")
    d.open()
    assert d.set_model(None, "low") is False
    (sys_ev,) = [e for e in ev.of("system") if "could not" in e["text"]]
    assert sys_ev["text"] == "antigravity could not set thought_level to low"
    assert sys_ev["data"]["code"] == -32602
    with pytest.raises(DriverError):
        d.start_turn("hi", effort="low")
    assert agy.requests("session/prompt") == []


# ---- permissions, errors, death, close -------------------------------------------------

def test_permission_without_allow_once_is_cancelled(agy):
    d, ev = agy.make({"prompts": [{"permission_options": [{"optionId": "a", "kind": "allow_always"}]}]})
    d.open()
    d.start_turn("hi")
    ev.wait("turn_completed")
    (answer,) = agy.answers()
    assert answer["result"] == {"outcome": {"outcome": "cancelled"}}
    (tool,) = ev.of("tool")
    assert tool["data"]["status"] == "failed"
    assert [e["data"]["outcome"] for e in ev.of("system") if e["data"].get("outcome")] == ["cancelled"]


def test_prompt_error_is_classified(agy):
    d, ev = agy.make({"prompts": [{"error": {"code": -32000, "message": "Quota exhausted for Gemini Models"}}]})
    d.open()
    tid = d.start_turn("hi")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "rate" and err["data"]["code"] == -32000
    assert err["text"] == "Quota exhausted for Gemini Models" and err["data"]["turn_id"] == tid
    assert err["data"]["user"] is False
    assert wait_until(lambda: not d.running) and d.alive
    assert ev.of("turn_completed") == []


def test_death_mid_turn(agy):
    d, ev = agy.make({"prompts": [{"die": True}]})
    d.open()
    tid = d.start_turn("hi")
    _, err = ev.wait("error")
    assert err["data"]["exited"] is True and err["data"]["turn_id"] == tid
    assert wait_until(lambda: not d.alive) and not d.running
    assert d.steer("anyone?") is False


def test_close_is_idempotent_and_sends_session_close(agy):
    d, _ = agy.make()
    d.open()
    proc = d._proc
    d.close()
    assert proc.poll() is not None
    assert [r["params"] for r in agy.requests("session/close")] == [{"sessionId": FIX_SESSION}]
    assert not d.alive and not d.running
    d.close()
    assert len(agy.requests("session/close")) == 1


def test_classify():
    assert agy_mod.classify("Authentication required") == "auth"
    assert agy_mod.classify("RESOURCE_EXHAUSTED") == "rate"
    assert agy_mod.classify("Unknown model ID: x") == "other"
    assert agy_mod.classify("Internal error", {"message": "Resource has been exhausted"}) == "rate"
    assert agy_mod.classify("") == "other" and agy_mod.classify(None) == "other"
