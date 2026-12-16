"""tests/stubs/fake_agy.py itself: the scripted Antigravity (`agy acp`) the driver, inspect and
pilot tests run against. The fake answers from the recordings in tests/fixtures/antigravity/."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import conftest  # noqa: F401  (puts fleetlib on sys.path)
from driver_helpers import read_jsonl, wait_until
from fleetlib.drivers.acp import INITIALIZE
from fleetlib.jsonrpc import RpcError, kill_tree, spawn_peer

HERE = Path(__file__).resolve().parent
FAKE = HERE / "stubs" / "fake_agy.py"
FIX = HERE / "fixtures" / "antigravity"
USAGE = {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 50, "cachedWriteTokens": 0,
         "thoughtTokens": 7, "totalTokens": 170}
WAIT = 15.0


class Client:
    """A client of one `fake_agy.py acp` process: records what the fake sends and answers its
    permission requests with the allow option (or `answer`'s choice)."""

    def __init__(self, tmp_path, env):
        self.updates, self.requests = [], []
        self.answer = "allow"
        self.cond = threading.Condition()
        self.proc, self.peer = spawn_peer(
            [sys.executable, str(FAKE), "acp"], cwd=tmp_path, env=env, stderr_path=tmp_path / "fake.err",
            on_notification=self.on_notification, on_request=self.on_request, framing="lines")
        self.peer.start()

    def on_notification(self, method, params):
        with self.cond:
            self.updates.append((method, params))
            self.cond.notify_all()

    def on_request(self, method, params):
        with self.cond:
            self.requests.append((method, params))
            self.cond.notify_all()
        if method != "session/request_permission":
            raise RpcError(-32601, method)
        return {"outcome": {"outcome": "selected", "optionId": self.answer}}

    def kinds(self):
        with self.cond:
            return [p["update"]["sessionUpdate"] + ":" + str(p["update"].get("status") or p["update"].get("messageId") or "")
                    for m, p in self.updates if m == "session/update"]

    def texts(self):
        with self.cond:
            return [p["update"]["content"]["text"] for m, p in self.updates
                    if m == "session/update" and p["update"]["sessionUpdate"] == "agent_message_chunk"]

    def wait_for(self, cond, what="condition"):
        with self.cond:
            if not self.cond.wait_for(cond, WAIT):
                raise AssertionError(f"timed out waiting for {what}; got {self.kinds()}")

    def open(self, cwd="."):
        self.peer.request("initialize", INITIALIZE, timeout=WAIT)
        self.sid = self.peer.request("session/new", {"cwd": str(cwd), "mcpServers": []}, timeout=WAIT)["sessionId"]
        return self.sid

    def prompt_async(self, text="go"):
        box = {}

        def run():
            try:
                box["result"] = self.peer.request(
                    "session/prompt", {"sessionId": self.sid, "prompt": [{"type": "text", "text": text}]}, timeout=WAIT)
            except RpcError as e:
                box["error"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, box

    def prompt(self, text="go"):
        t, box = self.prompt_async(text)
        t.join(WAIT)
        assert not t.is_alive(), "session/prompt never answered"
        if "error" in box:
            raise box["error"]
        return box["result"]

    def set_config(self, config_id, value):
        return self.peer.request("session/set_config_option",
                                 {"sessionId": self.sid, "configId": config_id, "value": value}, timeout=WAIT)

    def close(self):
        self.peer.close()
        kill_tree(self.proc)


@pytest.fixture
def agy(tmp_path, monkeypatch):
    """make(script=None, **env) -> Client on a fresh fake; closed at teardown."""
    for var in ("FAKE_AGY_SCRIPT", "FAKE_AGY_FAIL", "FAKE_AGY_ERROR", "FAKE_AGY_LOG", "FAKE_AGY_ENV_LOG",
                "FAKE_AGY_MCP_LIST", "AGY_CLI_DISABLE_AUTO_UPDATE"):
        monkeypatch.delenv(var, raising=False)
    made = []

    def make(script=None, **env):
        e = dict(os.environ, **env)
        if script is not None:
            path = tmp_path / "script.json"
            path.write_text(json.dumps(script), encoding="utf-8")
            e["FAKE_AGY_SCRIPT"] = str(path)
        c = Client(tmp_path, e)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def options(result):
    return {o["id"]: o for o in result["configOptions"]}


def test_fake_agy_set_model_resets_thought_level(agy):
    c = agy()
    c.open()
    res = options(c.set_config("model", "claude-opus-5-5"))
    assert res["model"]["currentValue"] == "claude-opus-5-5"
    assert res["thought_level"]["currentValue"] == "medium"
    assert [o["value"] for o in res["thought_level"]["options"]] == ["low", "medium", "high"]
    # the same options go out as a config_option_update, after the answer
    c.wait_for(lambda: any(p["update"]["sessionUpdate"] == "config_option_update" for _, p in c.updates),
               "config_option_update")
    update = next(p["update"] for _, p in c.updates if p["update"]["sessionUpdate"] == "config_option_update")
    assert update["configOptions"] == c.set_config("model", "claude-opus-5-5")["configOptions"]
    # a model without a thinking level has no such option
    assert "thought_level" not in options(c.set_config("model", "gemini-pro-orchestrator"))


def test_fake_agy_thought_level(agy):
    c = agy()
    c.open()
    c.set_config("model", "claude-opus-5-5")
    res = options(c.set_config("thought_level", "high"))
    assert res["thought_level"]["currentValue"] == "high"
    assert res["model"]["currentValue"] == "claude-opus-5-5"
    for value in ("xhigh", "no-such-level"):   # claude-opus-5-5 offers low, medium, high
        with pytest.raises(RpcError) as e:
            c.set_config("thought_level", value)
        assert (e.value.code, e.value.message) == (-32602, "Invalid params")
    c.set_config("model", "gemini-pro-orchestrator")   # no thought_level option at all
    with pytest.raises(RpcError) as e:
        c.set_config("thought_level", "low")
    assert (e.value.code, e.value.message) == (-32602, "Invalid params")


def test_fake_agy_unknown_model(agy):
    c = agy()
    c.open()
    with pytest.raises(RpcError) as e:
        c.set_config("model", "no-such-model")
    assert (e.value.code, e.value.message) == (-32602, "Unknown model ID: no-such-model")


def test_fake_agy_default_prompt_stream(agy):
    c = agy()
    c.open()
    res = c.prompt()
    assert res == {"stopReason": "end_turn", "usage": USAGE}
    updates = [p["update"] for m, p in c.updates if m == "session/update"]
    assert [u["sessionUpdate"] for u in updates] == [
        "agent_thought_chunk", "tool_call", "tool_call_update", "agent_message_chunk", "agent_message_chunk",
        "usage_update"]
    thought, call, done, first, second, usage = updates
    assert thought["messageId"] == "step-1"
    assert call == {"sessionUpdate": "tool_call", "toolCallId": "call_1", "name": "call_mcp_tool",
                    "status": "in_progress", "kind": "execute", "title": "MCP Tool echo"}
    assert done == {**call, "sessionUpdate": "tool_call_update", "status": "completed"}
    assert (first["content"]["text"], second["content"]["text"]) == ("ALL ", "DONE")
    assert first["messageId"] == second["messageId"] == "step-3"
    assert usage["_meta"]["antigravity"]["turnUsage"] == USAGE
    # the permission request: allow-once and deny options, for that tool call
    (method, params), = c.requests
    assert method == "session/request_permission"
    assert params["toolCall"]["toolCallId"] == "call_1" and params["toolCall"]["status"] == "pending"
    assert params["options"] == [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                 {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]
    # a second prompt gets the next tool call id
    c.prompt()
    assert [p["update"]["toolCallId"] for _, p in c.updates if p["update"]["sessionUpdate"] == "tool_call"] \
        == ["call_1", "call_2"]


def test_fake_agy_denied_tool_fails(agy):
    c = agy()
    c.open()
    c.answer = "deny"
    assert c.prompt()["stopReason"] == "end_turn"
    done = [p["update"] for _, p in c.updates if p["update"]["sessionUpdate"] == "tool_call_update"]
    assert [u["status"] for u in done] == ["failed"]


def test_fake_agy_script_keys(agy):
    c = agy({"prompts": [{"final": "HELLO", "no_permission": True},
                         {"permission_options": [{"optionId": "always", "name": "Always", "kind": "allow_always"}]},
                         {"error": {"code": -32000, "message": "quota exhausted"}}]})
    c.open()
    c.prompt()
    assert c.requests == [] and c.texts() == ["HE", "LLO"]
    c.answer = "always"
    c.prompt()
    assert [o["optionId"] for o in c.requests[0][1]["options"]] == ["always"]
    with pytest.raises(RpcError) as e:   # the last prompt repeats
        c.prompt()
    assert (e.value.code, e.value.message) == (-32000, "quota exhausted")
    with pytest.raises(RpcError):
        c.prompt()


def test_fake_agy_second_prompt_ends_the_first_with_end_turn(agy):
    c = agy({"prompts": [{"hold": True}, {"final": "SECOND"}]})
    c.open()
    t1, first = c.prompt_async("one")
    c.wait_for(lambda: c.requests, "the first prompt's permission request")
    assert not first, "a held prompt must not return by itself"
    t2, second = c.prompt_async("two")
    t1.join(WAIT)
    assert first["result"] == {"stopReason": "end_turn", "usage": USAGE}
    t2.join(WAIT)
    assert second["result"] == {"stopReason": "end_turn", "usage": USAGE}
    assert c.texts() == ["SEC", "OND"]
    # the held prompt's tool is left as it was: its call_1 never got an update; call_2 ran its own stream
    updates = [p["update"] for _, p in c.updates if p["update"]["sessionUpdate"].startswith("tool_call")]
    assert [(u["sessionUpdate"], u["toolCallId"], u["status"]) for u in updates] == [
        ("tool_call", "call_1", "in_progress"), ("tool_call", "call_2", "in_progress"),
        ("tool_call_update", "call_2", "completed")]


def test_fake_agy_cancel(agy):
    c = agy({"prompts": [{"hold": True}, {}]})
    c.open()
    t, box = c.prompt_async()
    c.wait_for(lambda: c.requests, "the permission request")
    c.peer.notify("session/cancel", {"sessionId": c.sid})
    t.join(WAIT)
    assert box["result"] == {"stopReason": "cancelled", "usage": USAGE}
    done = [p["update"] for _, p in c.updates if p["update"]["sessionUpdate"] == "tool_call_update"]
    assert [(u["toolCallId"], u["status"]) for u in done] == [("call_1", "failed")]
    c.peer.notify("session/cancel", {"sessionId": c.sid})   # nothing running: ignored
    assert c.prompt()["stopReason"] == "end_turn"


def test_fake_agy_session_methods(agy):
    c = agy()
    c.peer.request("initialize", INITIALIZE, timeout=WAIT)
    new = json.loads((FIX / "session_new.json").read_text(encoding="utf-8"))
    assert c.peer.request("session/new", {"cwd": ".", "mcpServers": []}, timeout=WAIT) == new
    resumed = c.peer.request("session/resume", {"sessionId": "abc", "cwd": ".", "mcpServers": []}, timeout=WAIT)
    assert resumed == {**new, "sessionId": "abc"}
    assert c.peer.request("session/close", {"sessionId": "abc"}, timeout=WAIT) == {}
    with pytest.raises(RpcError) as e:
        c.peer.request("session/fork", {}, timeout=WAIT)
    assert e.value.code == -32601


def test_fake_agy_fail_and_logs(agy, tmp_path):
    log, env_log = tmp_path / "log.jsonl", tmp_path / "env.jsonl"
    c = agy(FAKE_AGY_LOG=str(log), FAKE_AGY_ENV_LOG=str(env_log), FAKE_AGY_FAIL="session/resume",
            FAKE_AGY_ERROR='{"code": -32001, "message": "no such session"}',
            FLEET_AGENT="w1", AGY_CLI_DISABLE_AUTO_UPDATE="true")
    c.open()
    with pytest.raises(RpcError) as e:
        c.peer.request("session/resume", {"sessionId": "x"}, timeout=WAIT)
    assert (e.value.code, e.value.message) == (-32001, "no such session")
    c.prompt()
    c.peer.notify("session/cancel", {"sessionId": c.sid})
    wait_until(lambda: any(r.get("notification") for r in read_jsonl(log)))
    records = read_jsonl(log)
    assert [r["method"] for r in records if "method" in r and not r.get("notification")] == [
        "initialize", "session/new", "session/resume", "session/prompt"]
    assert any(r.get("notification") and r["method"] == "session/cancel" for r in records)
    (answer,) = [r for r in records if "response" in r]
    assert answer["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    (start,) = read_jsonl(env_log)
    assert start["argv"] == ["acp"] and start["fleet"]["FLEET_AGENT"] == "w1" and start["auto_update"] == "true"


def test_fake_agy_die(agy):
    c = agy({"prompts": [{"die": True}]})
    c.open()
    with pytest.raises(RpcError):
        c.prompt()
    assert c.proc.wait(WAIT) == 3
    assert "tool_call:in_progress" in c.kinds()


def test_fake_agy_cli(tmp_path):
    def run(*args, **env):
        r = subprocess.run([sys.executable, str(FAKE), *args], capture_output=True, text=True,
                           env=dict(os.environ, **env), cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        return r.stdout.replace("\r\n", "\n")

    def fixture(name):
        return (FIX / name).read_text(encoding="utf-8").replace("\r\n", "\n")

    assert run("--version") == fixture("version.txt")
    assert run("usage", "--json") == fixture("usage.json")
    assert run("mcp", "list") == fixture("mcp_list.txt")
    other = tmp_path / "mcp.txt"
    other.write_text("NAME  TYPE\n", encoding="utf-8")
    assert run("mcp", "list", FAKE_AGY_MCP_LIST=str(other)) == "NAME  TYPE\n"
    r = subprocess.run([sys.executable, str(FAKE), "bogus"], capture_output=True, text=True)
    assert r.returncode == 2
