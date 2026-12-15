"""fleetlib.drivers.grok: the Grok Build live driver against the fake ACP agent
(tests/stubs/fake_acp_agent.py), which replays the recorded
tests/fixtures/grok/prompt_*.jsonl streams."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import SCRIPTS
from driver_helpers import Events, read_jsonl, wait_until
from fleetlib.drivers import grok as grok_mod
from fleetlib.drivers.base import DriverError, WorkerSpec
from fleetlib.drivers.grok import GrokDriver
from fleetlib.inspectors import CLIENT_VERSION

STUBS = Path(__file__).resolve().parent / "stubs"
FAKE = STUBS / "fake_acp_agent.py"
FIX_SESSION = "41a24722-5419-45e3-85fc-23984d39f612"   # session_new.json
LEADER = ["agent", "--leader", "stdio"]
PRIVATE = ["agent", "--no-leader", "stdio"]


def allowed(e):
    return e["type"] == "system" and e["data"].get("outcome") == "selected"


class RunningProbe(Events):
    """Events that also note, at each agent_message, whether the driver said
    it was running."""

    driver = None

    def __init__(self):
        super().__init__()
        self.running_at = []

    def emit(self, type, text="", **data):
        if type == "agent_message" and self.driver is not None:
            self.running_at.append((text, self.driver.running))
        return super().emit(type, text, **data)


@pytest.fixture
def grok(tmp_path, monkeypatch):
    """make(script=None, events=None, **spec_overrides) -> (driver, events);
    every driver is closed at teardown. .requests() / .notifications() /
    .answers() / .envs() read what the fake recorded."""
    monkeypatch.setenv("FLEET_CLI_GROK", json.dumps([sys.executable, str(FAKE)]))
    for var in ("FLEET_GROK_MODE", "FAKE_ACP_LEADER", "FAKE_ACP_FAIL", "FAKE_ACP_ERROR", "FAKE_ACP_SCRIPT"):
        monkeypatch.delenv(var, raising=False)
    log, env_log = tmp_path / "fake-requests.jsonl", tmp_path / "fake-env.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_ENV_LOG", str(env_log))
    repo = tmp_path / "repo"
    repo.mkdir()
    made = []

    def make(script=None, events=None, **over):
        if script is not None:
            p = tmp_path / f"script-{len(made)}.json"
            p.write_text(json.dumps(script), encoding="utf-8")
            monkeypatch.setenv("FAKE_ACP_SCRIPT", str(p))
        fields = dict(name="grok-1", provider="grok", adapter="grok", cwd=str(repo), model=None,
                      effort=None, brief_text="do the thing", resume=None, supervisor="claude-ab12",
                      bus_root=str(tmp_path / "bus"), sandbox="workspace-write", python=sys.executable,
                      fleet_py=str(SCRIPTS / "fleet.py"))
        fields.update(over)
        ev = events if events is not None else Events()
        d = GrokDriver(WorkerSpec(**fields), ev.emit, log_dir=tmp_path / "logs")
        made.append(d)
        return d, ev

    def requests(method=None):
        return [r for r in read_jsonl(log) if "method" in r and not r.get("notification")
                and (method is None or r["method"] == method)]

    def notifications(method=None):
        return [r for r in read_jsonl(log) if r.get("notification") and (method is None or r["method"] == method)]

    yield SimpleNamespace(make=make, requests=requests, notifications=notifications,
                          answers=lambda: [r for r in read_jsonl(log) if "response" in r],
                          envs=lambda: read_jsonl(env_log), repo=repo, tmp=tmp_path)
    for d in made:
        d.close()


def test_classify_grok_error_messages():
    assert grok_mod.classify("Authentication required") == "auth"
    assert grok_mod.classify("Subscription required") == "auth"
    assert grok_mod.classify("Unauthorized") == "auth"
    assert grok_mod.classify("You are not logged in. Run `grok login`.") == "auth"
    assert grok_mod.classify("Rate limit exceeded, try again later") == "rate"
    assert grok_mod.classify("You've hit your usage limit") == "rate"
    assert grok_mod.classify("HTTP 429 Too Many Requests") == "rate"
    assert grok_mod.classify("Monthly quota exhausted") == "rate"
    assert grok_mod.classify("Invalid params") == "other"
    assert grok_mod.classify("context of 14290 tokens is too long") == "other"
    assert grok_mod.classify("") == "other"


# ---- open, modes, injection ------------------------------------------------------

def test_grok_open_shared_and_first_turn_completes(grok, capfd):
    d, ev = grok.make({"prompts": [{"final": "ALL DONE"}]})
    res = d.open()
    assert res.mode == "shared" and res.session_id == FIX_SESSION
    assert res.watch_hint == f"join after fleet_handoff: grok --resume {FIX_SESSION} (from {grok.repo})"
    assert d.alive and not d.running
    tid = d.start_turn("Call the echo_env tool.")
    assert d.running
    _, done = ev.wait("turn_completed")
    assert done["text"] == "ALL DONE" and done["data"]["turn_id"] == tid
    assert done["data"]["status"] == "completed" and done["data"]["user"] is False
    assert done["data"]["prompt_id"] and done["data"]["prompt_id"] != tid
    types = [e["type"] for e in ev.items]
    assert types[0] == "session" and types.index("turn_started") < types.index("turn_completed")
    session = ev.items[0]["data"]
    assert session["session_id"] == FIX_SESSION and session["mode"] == "shared" and session["resumed"] is False
    msgs = [e["text"] for e in ev.of("agent_message")]
    assert msgs[0].startswith("I'll inspect") and msgs[-1] == "ALL DONE"
    assert {e["data"]["turn_id"] for e in ev.of("agent_message")} == {tid}
    tools = {e["text"]: e["data"] for e in ev.of("tool")}
    assert tools["fleet_probe__echo_env"]["status"] == "completed"
    assert tools["fleet_probe__echo_env"]["turn_id"] == tid
    _, usage = ev.wait("usage")
    assert usage["data"]["input_tokens"] == 172590 and usage["data"]["output_tokens"] == 184
    assert ev.of("user_turn") == [] and ev.of("error") == []
    assert not d.running
    assert [e["argv"] for e in grok.envs()] == [LEADER]
    (init,) = grok.requests("initialize")
    assert init["params"] == {"protocolVersion": 1,
                              "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                     "terminal": False},
                              "clientInfo": {"name": "fleet", "version": CLIENT_VERSION}}
    (prompt,) = grok.requests("session/prompt")
    assert prompt["mode"] == "shared"
    assert prompt["params"] == {"sessionId": FIX_SESSION,
                                "prompt": [{"type": "text", "text": "Call the echo_env tool."}]}
    assert capfd.readouterr().out == ""     # drivers never print to stdout


def test_grok_private_fallback_when_leader_fails(grok, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_LEADER", "fail")
    d, ev = grok.make({"prompts": [{"final": "PRIVATE"}]})
    res = d.open()
    assert res.mode == "private" and res.session_id == FIX_SESSION
    assert res.watch_hint == f"fleet-run.cmd watch grok-1; afterwards: grok -r {FIX_SESSION}"
    assert any("private" in e["text"] for e in ev.of("system"))
    assert [e["argv"] for e in grok.envs()] == [LEADER, PRIVATE]
    d.start_turn("hello")
    assert ev.wait("turn_completed")[1]["text"] == "PRIVATE"
    assert grok.requests("session/prompt")[0]["mode"] == "private"


def test_grok_private_fallback_when_leader_session_new_fails(grok, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_LEADER", "session/new")
    d, ev = grok.make()
    assert d.open().mode == "private"
    assert [r["mode"] for r in grok.requests("session/new")] == ["shared", "private"]
    assert any("private" in e["text"] for e in ev.of("system"))


def test_grok_private_mode_env_skips_leader(grok, monkeypatch):
    monkeypatch.setenv("FLEET_GROK_MODE", "private")
    d, ev = grok.make()
    assert d.open().mode == "private"
    assert [e["argv"] for e in grok.envs()] == [PRIVATE]
    assert ev.of("system") == []


def test_grok_mcp_injection_shape(grok):
    d, _ = grok.make()
    d.open()
    (req,) = grok.requests("session/new")
    assert req["params"] == {"cwd": str(grok.repo), "mcpServers": [{
        "name": "fleet",
        "command": sys.executable,
        "args": [str(SCRIPTS / "fleet.py"), "mcp"],
        "env": [{"name": "FLEET_ROLE", "value": "worker"}, {"name": "FLEET_AGENT", "value": "grok-1"},
                {"name": "FLEET_SUPERVISOR", "value": "claude-ab12"},
                {"name": "FLEET_BUS", "value": str(grok.tmp / "bus")}]}]}
    assert Path(req["cwd"]).resolve() == grok.repo.resolve()   # the agent runs in the worker's cwd


def test_grok_spawn_env_is_worker_env(grok, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(grok.tmp / "claude"))
    monkeypatch.setenv("FLEET_AGENT", "claude-sess")
    monkeypatch.setenv("FLEET_ROLE", "supervisor")
    d, _ = grok.make()
    d.open()
    (env,) = grok.envs()
    assert not [n for n in env["names"] if n.upper().startswith(("CLAUDE_CODE", "CLAUDECODE"))]
    assert any(n.upper() == "CLAUDE_CONFIG_DIR" for n in env["names"])
    fleet = {k.upper(): v for k, v in env["fleet"].items()}
    assert fleet["FLEET_ROLE"] == "worker" and fleet["FLEET_AGENT"] == "grok-1"
    assert fleet["FLEET_SUPERVISOR"] == "claude-ab12" and fleet["FLEET_BUS"] == str(grok.tmp / "bus")


def test_grok_open_failure_raises_and_cleans_up(grok, monkeypatch):
    monkeypatch.setenv("FLEET_GROK_MODE", "private")
    monkeypatch.setenv("FAKE_ACP_FAIL", "session/new")
    d, _ = grok.make()
    with pytest.raises(DriverError, match="session/new") as ei:
        d.open()
    assert ei.value.kind == "other"
    assert not d.alive and not d.running
    d.close()
    d.close()


def test_grok_resume_uses_session_resume(grok):
    d, ev = grok.make(resume="sess-x")
    res = d.open()
    assert res.session_id == "sess-x" and res.mode == "shared"
    assert grok.requests("session/new") == []
    (req,) = grok.requests("session/resume")
    p = req["params"]
    assert p["sessionId"] == "sess-x" and p["cwd"] == str(grok.repo)
    # a resumed session gets the same fleet server, with this worker's identity
    (server,) = p["mcpServers"]
    assert server["name"] == "fleet" and {"name": "FLEET_AGENT", "value": "grok-1"} in server["env"]
    session = ev.of("session")[0]["data"]
    assert session["session_id"] == "sess-x" and session["resumed"] is True
    d.start_turn("continue")
    ev.wait("turn_completed")
    assert grok.requests("session/prompt")[0]["params"]["sessionId"] == "sess-x"


def test_grok_resume_held_by_another_client_raises(grok, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_FAIL", "session/resume")
    monkeypatch.setenv("FAKE_ACP_ERROR", json.dumps({"code": -32600, "message": "Invalid request"}))
    d, _ = grok.make(resume="sess-x")
    with pytest.raises(DriverError) as ei:
        d.open()
    assert ei.value.code == -32600 and "sess-x" in str(ei.value)
    # the session is held elsewhere; a private agent would not fix that
    assert [e["argv"] for e in grok.envs()] == [LEADER]
    assert not d.alive


# ---- turns -------------------------------------------------------------------------

def test_grok_set_model_uses_set_config_option(grok):
    d, ev = grok.make(model="grok-4.6", effort="low")
    d.open()
    sets = [r["params"] for r in grok.requests("session/set_config_option")]
    assert sets == [{"sessionId": FIX_SESSION, "configId": "model", "value": "grok-4.6"},
                    {"sessionId": FIX_SESSION, "configId": "reasoning_effort", "value": "low"}]
    assert d.set_model("grok-4.7", "xhigh") is True
    assert d.set_model(None, "no-such-effort") is False          # -32602, as recorded
    assert any("no-such-effort" in e["text"] for e in ev.of("system"))
    d.start_turn("one", model="grok-4.6", effort="medium")
    i, _ = ev.wait("turn_completed")
    pairs = [(r["params"]["configId"], r["params"]["value"]) for r in grok.requests("session/set_config_option")]
    assert pairs == [("model", "grok-4.6"), ("reasoning_effort", "low"), ("model", "grok-4.7"),
                     ("reasoning_effort", "xhigh"), ("reasoning_effort", "no-such-effort"),
                     ("model", "grok-4.6"), ("reasoning_effort", "medium")]
    assert grok.requests()[-1]["method"] == "session/prompt"     # applied before the prompt
    started = ev.of("turn_started")[0]["data"]
    assert (started["model"], started["effort"]) == ("grok-4.6", "medium")
    # an effort the model doesn't offer: the turn doesn't start
    with pytest.raises(DriverError):
        d.start_turn("two", effort="no-such-effort")
    assert len(grok.requests("session/prompt")) == 1
    # Grok keeps the settings for the session: a later turn sends none
    n_sets = len(grok.requests("session/set_config_option"))
    d.start_turn("three")
    ev.wait("turn_completed", after=i + 1)
    assert len(grok.requests("session/set_config_option")) == n_sets
    assert ev.of("turn_started")[-1]["data"]["model"] == "grok-4.6"


def test_grok_start_turn_refused_while_running(grok):
    d, ev = grok.make({"prompts": [{"fixture": "prompt_cancel.jsonl"}]})
    d.open()
    d.start_turn("loop")
    assert d.running
    with pytest.raises(DriverError):
        d.start_turn("another")
    # The fake logs what it reads in order: once the cancel sent next is in its
    # log, any second prompt sent before it would be too.
    d.interrupt()
    assert wait_until(lambda: grok.notifications("session/cancel"))
    assert len(grok.requests("session/prompt")) == 1


def test_grok_steer_queues_mid_turn_prompt(grok):
    probe = RunningProbe()
    d, ev = grok.make({"prompts": [{"fixture": "prompt_midturn.jsonl"},
                                   {"fixture": "prompt_midturn.jsonl", "segment": 1}]}, events=probe)
    probe.driver = d
    d.open()
    tid = d.start_turn("Run a shell loop that prints a number every 2 seconds up to 20, then reply DONE.")
    steer = "Stop now and reply MIDTURN — ünïcode ✓"
    assert d.steer(steer) is True
    assert d.running
    _, done = ev.wait("turn_completed")
    # one turn_completed, after both prompts returned, with the last one's final text
    assert done["text"] == "MIDTURN" and done["data"]["turn_id"] == tid
    assert done["data"]["status"] == "completed" and done["data"]["user"] is False
    assert done["data"]["usage"]["input_tokens"] == 181928 + 62314
    assert [t for t, _ in probe.running_at][-2:] == ["DONE", "MIDTURN"]
    assert all(running for _, running in probe.running_at)
    assert not d.running
    assert ev.of("user_turn") == []               # our own steer is not someone else's turn
    first, second = (r["params"] for r in grok.requests("session/prompt"))
    assert second == {"sessionId": FIX_SESSION, "prompt": [{"type": "text", "text": steer}]}
    assert not wait_until(lambda: len(ev.of("turn_completed")) > 1, timeout=0.3)


def test_grok_steer_without_a_turn_returns_false(grok):
    d, _ = grok.make()
    d.open()
    assert d.steer("anyone?") is False
    assert grok.requests("session/prompt") == []


def test_grok_interrupt(grok):
    d, ev = grok.make({"prompts": [{"fixture": "prompt_cancel.jsonl"}]})
    d.open()
    tid = d.start_turn("Run a loop.")
    ev.wait(allowed)          # the turn's permission request: it is mid-flight
    d.interrupt()
    _, done = ev.wait("turn_completed")
    assert done["data"]["status"] == "interrupted" and done["data"]["turn_id"] == tid
    assert [n["params"] for n in grok.notifications("session/cancel")] == [{"sessionId": FIX_SESSION}]
    assert not d.running
    d.interrupt()   # nothing running: a no-op
    assert len(grok.notifications("session/cancel")) == 1


def test_grok_interrupt_cancels_a_queued_prompt_when_it_starts(grok):
    d, ev = grok.make({"prompts": [{"fixture": "prompt_cancel.jsonl"}]})
    d.open()
    tid = d.start_turn("Run a loop.")
    ev.wait(allowed)
    assert d.steer("then do this too") is True
    d.interrupt()
    _, done = ev.wait("turn_completed")
    assert done["data"]["status"] == "interrupted" and done["data"]["turn_id"] == tid
    assert len(grok.requests("session/prompt")) == 2
    assert len(grok.notifications("session/cancel")) == 2
    assert len(ev.of("turn_completed")) == 1 and not d.running


def test_grok_permission_auto_allow_only_allow_option(grok):
    no_once = [{"optionId": "always-allow", "name": "always allow", "kind": "allow_always"},
               {"optionId": "reject-once", "name": "reject once", "kind": "reject_once"},
               {"optionId": "reject-always", "name": "reject always", "kind": "reject_always"}]
    d, ev = grok.make({"prompts": [{}, {"permission_options": no_once}]})
    d.open()
    d.start_turn("Call the echo_env tool.")
    i, _ = ev.wait("turn_completed")
    d.start_turn("Again.")
    ev.wait("turn_completed", after=i + 1)
    answers = grok.answers()
    assert [a["result"] for a in answers] == [{"outcome": {"outcome": "selected", "optionId": "allow-once"}},
                                              {"outcome": {"outcome": "cancelled"}}]
    assert all(a["error"] is None for a in answers)
    notes = [e for e in ev.of("system") if e["data"].get("outcome")]
    assert [n["data"]["outcome"] for n in notes] == ["selected", "cancelled"]
    assert "fleet_probe__echo_env" in notes[0]["text"] and "allow" in notes[0]["text"]


@pytest.mark.parametrize("script, said", [
    ({"other_client_turn": "Reply with exactly: OTHER-CLIENT"}, "Reply with exactly: OTHER-CLIENT"),
    ({"other_client_turn": True}, ""),                                  # announced without its text
    ({"other_client_turn": True, "other_client_quiet": True}, ""),      # only its chunks show it
])
def test_grok_other_client_turn_emits_user_turn(grok, script, said):
    d, ev = grok.make(script)
    d.open()
    _, ut = ev.wait("user_turn")
    assert ut["text"] == said
    _, done = ev.wait("turn_completed")
    assert done["text"] == "OTHER-CLIENT" and done["data"]["user"] is True
    assert done["data"]["turn_id"] == ut["data"]["turn_id"]
    assert ev.of("turn_started") == []
    assert not d.running
    # our own turn afterwards is ours, not a user turn
    tid = d.start_turn("hello")
    _, mine = ev.wait(lambda e: e["type"] == "turn_completed" and e["data"]["turn_id"] == tid)
    assert mine["data"]["user"] is False and len(ev.of("user_turn")) == 1


def test_grok_other_client_turn_ends_when_the_queue_empties(grok):
    """A foreign prompt whose turn_completed/prompt_complete never come is over
    once the queue shows no running prompt: the worker is not left RUNNING."""
    d, ev = grok.make({"other_client_turn": "Reply with exactly: OTHER-CLIENT", "other_client_unfinished": True})
    d.open()
    _, ut = ev.wait("user_turn")
    _, done = ev.wait("turn_completed")
    assert done["data"]["user"] is True and done["data"]["turn_id"] == ut["data"]["turn_id"]
    assert wait_until(lambda: not d.running, 5)
    tid = d.start_turn("hello")    # and our own turn runs as usual afterwards
    _, mine = ev.wait(lambda e: e["type"] == "turn_completed" and e["data"]["turn_id"] == tid)
    assert mine["data"]["user"] is False


# ---- errors, death, close --------------------------------------------------------

def test_grok_auth_error_classified(grok, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_FAIL", "session/new")
    monkeypatch.setenv("FAKE_ACP_ERROR", json.dumps({"code": -32000, "message": "Subscription required"}))
    d, _ = grok.make()
    with pytest.raises(DriverError) as ei:
        d.open()
    assert ei.value.kind == "auth" and ei.value.code == -32000 and "Subscription required" in str(ei.value)
    assert [e["argv"] for e in grok.envs()] == [LEADER]     # the account, not the leader: no private retry
    assert not d.alive and not d.running


def test_grok_prompt_errors_classified(grok):
    d, ev = grok.make({"prompts": [{"error": {"code": -32000, "message": "Subscription required"}},
                                   {"error": {"code": -32000, "message": "Rate limit exceeded"}}]})
    d.open()
    tid = d.start_turn("hello")
    i, err = ev.wait("error")
    assert err["data"]["kind"] == "auth" and err["data"]["code"] == -32000
    assert err["data"]["message"] == "Subscription required" and err["text"] == "Subscription required"
    assert err["data"]["turn_id"] == tid
    assert wait_until(lambda: not d.running) and d.alive
    d.start_turn("again")
    _, err2 = ev.wait("error", after=i + 1)
    assert err2["data"]["kind"] == "rate" and err2["data"]["message"] == "Rate limit exceeded"
    assert ev.of("turn_completed") == []


def test_grok_death_sets_alive_false(grok):
    d, ev = grok.make({"prompts": [{"die": True}]})
    d.open()
    tid = d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "other" and err["data"]["turn_id"] == tid
    assert err["data"]["exited"] is True and "exit" in err["text"]
    assert not d.alive and not d.running
    with pytest.raises(DriverError):
        d.start_turn("again")
    assert d.steer("anyone?") is False
    assert not wait_until(lambda: len(ev.of("error")) > 1, timeout=0.3)


def test_grok_close_is_idempotent_and_ends_the_process(grok):
    d, _ = grok.make()
    d.open()
    proc = d._proc
    d.close()
    assert proc.poll() is not None
    assert [r["params"] for r in grok.requests("session/close")] == [{"sessionId": FIX_SESSION}]
    assert not d.alive and not d.running
    d.close()


# ---- a model the plan excludes (T18 fix 3) -------------------------------------

NOT_INCLUDED = ("Claude Haiku 5.5 is not included in your weekly usage: "
                "Buy credits or switch to a Grok model to continue.")
PLAN_ERROR = {"code": -32003, "message": "Rate limited",
              "data": {"message": NOT_INCLUDED, "failure": "usage_pricing_required"}}


def test_classify_plan_from_error_data():
    assert grok_mod.classify("Rate limited") == "rate"
    assert grok_mod.classify("Rate limited", {"message": NOT_INCLUDED}) == "plan"
    assert grok_mod.classify("Rate limited", {"message": "Slow down"}) == "rate"
    assert grok_mod.classify("Rate limited", None) == "rate"
    assert grok_mod.classify(NOT_INCLUDED) == "plan"


def test_grok_prompt_error_data_makes_it_a_plan_error(grok):
    d, ev = grok.make({"prompts": [{"error": PLAN_ERROR}]})
    d.open()
    d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "plan" and err["data"]["code"] == -32003
    assert err["data"]["message"] == NOT_INCLUDED and err["text"] == NOT_INCLUDED
    assert err["data"]["raw"] == "Rate limited"


NAMES = {"default": "Auto", "grok-4.7": "Grok 4.7", "gpt-5.5": "GPT-5.5", "claude-haiku-5-5": "Claude Haiku 5.5",
         "gpt-5.3-codex": "Codex 5.3"}


def test_named_model_finds_the_id_a_plan_sentence_names():
    assert grok_mod.named_model(NOT_INCLUDED, NAMES) == "claude-haiku-5-5"            # by display name
    assert grok_mod.named_model("Error: Codex 5.3 is not included in your weekly usage", NAMES) == "gpt-5.3-codex"
    assert grok_mod.named_model("GPT 5.5 is not included in your weekly usage", NAMES) == "gpt-5.5"  # spelling
    assert grok_mod.named_model("gpt-5.5 is not included in your usage", {}, also=("gpt-5.5",)) == "gpt-5.5"
    # unsure: nothing
    assert grok_mod.named_model("Mystery 9 is not included in your weekly usage", NAMES) is None
    assert grok_mod.named_model("Rate limited", NAMES) is None
    assert grok_mod.named_model("", NAMES) is None


def test_grok_plan_error_names_the_model_it_is_about(grok):
    d, ev = grok.make({"prompts": [{"error": PLAN_ERROR}]})
    d.open()                     # the session is on grok-4.7; the error is about Claude Haiku 5.5
    d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["model"] == "claude-haiku-5-5"


def test_grok_plan_error_naming_an_unknown_model_names_none(grok):
    unknown = {**PLAN_ERROR, "data": {"message": "Mystery 9 is not included in your weekly usage: Buy credits."}}
    d, ev = grok.make({"prompts": [{"error": unknown}]})
    d.open()
    d.start_turn("hello")
    _, err = ev.wait("error")
    assert err["data"]["kind"] == "plan" and err["data"]["model"] is None


def test_grok_open_plan_error_names_the_model_it_set(grok, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_FAIL", "session/set_config_option")
    monkeypatch.setenv("FAKE_ACP_ERROR", json.dumps(PLAN_ERROR))
    d, _ = grok.make(model="claude-haiku-5-5")
    with pytest.raises(DriverError) as ei:
        d.open()
    assert ei.value.kind == "plan" and ei.value.model == "claude-haiku-5-5"
    assert NOT_INCLUDED in str(ei.value)
    assert not d.alive


def test_grok_open_plan_error_about_another_model_names_none(grok, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_FAIL", "session/set_config_option")
    monkeypatch.setenv("FAKE_ACP_ERROR", json.dumps(
        {**PLAN_ERROR, "data": {"message": "Mystery 9 is not included in your weekly usage: Buy credits."}}))
    d, _ = grok.make(model="gpt-5.5")
    with pytest.raises(DriverError) as ei:
        d.open()
    assert ei.value.kind == "plan" and ei.value.model is None     # unsure: not gpt-5.5


def test_driver_errors_name_no_model_by_default():
    assert DriverError("x").model is None


def test_probe_timeout_holds_when_a_grandchild_holds_the_pipes(monkeypatch, tmp_path):
    import json as _json, sys as _sys, time as _time
    stub = Path(__file__).resolve().parent / "stubs" / "fake_acp_agent.py"
    monkeypatch.setenv("FLEET_CLI_GROK", _json.dumps([_sys.executable, str(stub)]))
    monkeypatch.setenv("FLEET_GROK_PROBE_TIMEOUT", "1.5")
    monkeypatch.setenv("FAKE_ACP_ONESHOT", _json.dumps({"grandchild": 12, "sleep": 12,
                                                        "stderr": "x is not included in your usage\n"}))
    t0 = _time.monotonic()
    assert grok_mod.probe_plan_exclusion("some-model", str(tmp_path)) is None
    assert _time.monotonic() - t0 < 8     # bounded by the timeout, not by the grandchild's 12 s
