"""The fleet MCP server (`fleet.py mcp`): spawned as a subprocess and spoken to
over stdio the way an MCP client does, with a temp HOME, bus, registry and
repo. Every server env is built from scratch (PATH and the OS basics, like
Grok gives MCP servers), plus what each test adds."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import SCRIPTS
from driver_helpers import wait_until
from fleetlib import commands, mcp_server
from fleetlib.bus import Bus
from fleetlib.identity import Identity
from fleetlib.jsonrpc import RpcError, kill_tree, spawn_peer
from fleetlib.paths import find_bash
from fleetlib.state import effective_status, pid_alive, read_state

FLEET_PY = SCRIPTS / "fleet.py"
STUBS = Path(__file__).resolve().parent / "stubs"
PROTOCOL = "2025-06-18"
WAIT = 30.0
SID = "abcd1234-0000-1111-2222-333344445555"
SUP = "claude-abcd"
NO_IDENTITY = "no fleet identity in this process"

WORKER_TOOLS = {"fleet_send", "fleet_inbox", "fleet_ask", "fleet_who"}
SUPERVISOR_TOOLS = WORKER_TOOLS | {
    "fleet_inspect", "fleet_recommend", "fleet_start", "fleet_set", "fleet_status", "fleet_interrupt",
    "fleet_stop", "fleet_handoff", "fleet_release", "fleet_adopt", "fleet_pause", "fleet_resume"}


def _git(*args, cwd):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


def _posix(p) -> str:
    return Path(p).as_posix()


class Client:
    """One MCP client session against one spawned server."""

    def __init__(self, proc, peer, err_path):
        self.proc, self.peer, self.err_path = proc, peer, err_path
        self.notes = []
        self.cond = threading.Condition()

    def on_note(self, method, params):
        with self.cond:
            self.notes.append((method, params))
            self.cond.notify_all()

    def wait_note(self, method, timeout=WAIT):
        deadline = time.monotonic() + timeout
        with self.cond:
            while not any(m == method for m, _ in self.notes):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no {method}; got {self.notes}")
                self.cond.wait(left)

    def request(self, method, params=None, timeout=WAIT):
        return self.peer.request(method, params, timeout=timeout)

    def init(self):
        res = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                          "clientInfo": {"name": "pytest", "version": "0"}})
        self.peer.notify("notifications/initialized")
        return res

    def tools(self):
        return {t["name"]: t for t in self.request("tools/list")["tools"]}

    def call(self, name, args=None, timeout=WAIT):
        return self.request("tools/call", {"name": name, "arguments": args or {}}, timeout=timeout)

    def ok(self, name, args=None, timeout=WAIT):
        res = self.call(name, args, timeout)
        assert not res.get("isError"), res
        assert [c["type"] for c in res["content"]] == ["text"]
        return json.loads(res["content"][0]["text"])

    def err(self, name, args=None, timeout=WAIT):
        res = self.call(name, args, timeout)
        assert res.get("isError") is True, res
        return res["content"][0]["text"]

    def stderr(self):
        try:
            return self.err_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def close(self):
        self.peer.close()   # closes the server's stdin: it exits on EOF
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            kill_tree(self.proc)


class Fleet:
    """A temp project: git repo, HOME, bus, runs dir, registry; spawns servers."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.home = tmp / "home"
        self.home.mkdir()
        self.repo = tmp / "repo"
        self.repo.mkdir()
        _git("init", "-q", cwd=self.repo)
        _git("commit", "--allow-empty", "-q", "-m", "init", cwd=self.repo)
        self.bus_dir = tmp / "bus"
        self.registry = tmp / "providers.json"
        self.clients = []

    @property
    def bus(self):
        return Bus(self.bus_dir)

    def os_basics(self) -> dict:
        """PATH and the OS basics only, built from scratch (never os.environ minus keys)."""
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home), "USERPROFILE": str(self.home)}
        if os.name == "nt":
            for k in ("SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "TEMP", "TMP", "WINDIR",
                      "PROGRAMFILES", "LOCALAPPDATA", "APPDATA"):
                if os.environ.get(k):
                    env[k] = os.environ[k]
        else:
            for k in ("LANG", "TMPDIR"):
                if os.environ.get(k):
                    env[k] = os.environ[k]
        return env

    def env(self, **extra) -> dict:
        env = self.os_basics()
        env.update(FLEET_BUS=str(self.bus_dir), FLEET_PROVIDERS=str(self.registry))
        env.update(extra)
        return env

    def supervisor_env(self, **extra):
        return self.env(CLAUDE_CODE_SESSION_ID=SID, **extra)

    def worker_env(self, name="codex-1", **extra):
        return self.env(FLEET_ROLE="worker", FLEET_AGENT=name, FLEET_SUPERVISOR=SUP, **extra)

    def write_registry(self, providers):
        self.registry.write_text(json.dumps({"providers": providers}), encoding="utf-8")

    def spawn(self, env, argv=None) -> Client:
        argv = argv or [sys.executable, str(FLEET_PY), "mcp"]
        err = self.tmp / f"mcp-{len(self.clients)}.err"
        holder = {}
        proc, peer = spawn_peer(argv, cwd=self.repo, env=env, stderr_path=err,
                                on_notification=lambda m, p: holder["c"].on_note(m, p))
        client = holder["c"] = Client(proc, peer, err)
        self.clients.append(client)
        peer.start()
        return client

    def started(self, env, argv=None) -> Client:
        c = self.spawn(env, argv)
        c.init()
        return c

    def register_worker(self, name="codex-1", sup=SUP):
        self.bus.register(name, {"role": "worker", "provider": "codex", "adapter": "codex",
                                 "supervisor": sup, "cwd": str(self.repo), "registered": time.time()})

    def close(self):
        for c in self.clients:
            c.close()


@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path)
    yield f
    f.close()


# ---- listing and identity ---------------------------------------------------------------

def test_initialize_and_list_supervisor_tools(fleet):
    c = fleet.spawn(fleet.supervisor_env())
    res = c.init()
    assert res["protocolVersion"] == PROTOCOL
    version = subprocess.run([sys.executable, str(FLEET_PY), "version"], capture_output=True,
                             text=True, check=True).stdout.strip()
    assert res["serverInfo"] == {"name": "fleet", "version": version.removeprefix("fleet ")}
    assert "tools" in res["capabilities"]
    tools = c.tools()
    assert set(tools) == SUPERVISOR_TOOLS and len(tools) == 16
    for t in tools.values():
        assert t["description"]
        assert t["inputSchema"]["type"] == "object"
    ask = tools["fleet_ask"]["inputSchema"]
    assert ask["properties"]["wait_seconds"]["maximum"] == 50
    assert set(ask["required"]) == {"to", "question"}
    assert set(tools["fleet_start"]["inputSchema"]["required"]) == {"provider", "brief"}
    assert {"provider", "brief", "model", "effort", "cwd"} <= set(tools["fleet_start"]["inputSchema"]["properties"])
    assert set(tools["fleet_recommend"]["inputSchema"]["required"]) == {"task", "task_type"}
    assert tools["fleet_who"]["inputSchema"]["properties"] == {}
    # the server recorded itself as the supervisor, with its pid (orphan checks)
    rec = fleet.bus.agents()[SUP]
    assert rec["role"] == "supervisor" and pid_alive(rec["pid"])
    seen = rec["last_seen"]
    time.sleep(0.05)
    assert c.ok("fleet_who")["you"] == SUP
    assert fleet.bus.agents()[SUP]["last_seen"] > seen
    assert not c.peer.log, c.peer.log    # stdout carried JSON-RPC messages only


def test_initialize_echoes_other_protocol_versions(fleet):
    c = fleet.spawn(fleet.supervisor_env())
    res = c.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                   "clientInfo": {"name": "old", "version": "0"}})
    assert res["protocolVersion"] == "2024-11-05"


def test_worker_env_lists_only_worker_tools(fleet):
    c = fleet.started(fleet.worker_env(CLAUDE_CODE_SESSION_ID=SID, CLAUDECODE="1"))
    tools = c.tools()
    assert set(tools) == WORKER_TOOLS
    assert c.ok("fleet_who")["you"] == "codex-1"
    rec = fleet.bus.agents().get("codex-1")
    assert rec is None or rec.get("role") != "supervisor"   # a worker never records itself as one
    assert SUP not in fleet.bus.agents()


def test_worker_calling_supervisor_tool_is_error(fleet):
    fleet.register_worker("codex-2")
    c = fleet.started(fleet.worker_env())
    assert "workers can't" in c.err("fleet_start", {"provider": "codex", "brief": "x"})
    assert "workers can't" in c.err("fleet_stop", {"name": "codex-2"})
    assert "workers can't" in c.err("fleet_inspect")
    assert c.request("ping") == {}


def test_bare_env_lists_no_tools(fleet):
    # Grok starts every stdio MCP server with a bare env: no FLEET_*, CLAUDE*, GROK*.
    c = fleet.started(fleet.os_basics())
    assert c.tools() == {}
    assert c.err("fleet_who") == NO_IDENTITY
    assert c.err("fleet_send", {"to": "codex-1", "body": "x"}) == NO_IDENTITY
    assert c.err("fleet_start", {"provider": "codex", "brief": "x"}) == NO_IDENTITY
    assert not (fleet.home / ".fleet" / "bus").exists()   # it recorded nobody anywhere


@pytest.mark.parametrize("marker", ["GROK_SESSION_ID", "GROK_HOOK_EVENT"])
def test_grok_markers_list_no_tools(fleet, marker):
    c = fleet.started(fleet.env(**{marker: "grok-session"}, CLAUDE_CODE_SESSION_ID=SID, CLAUDECODE="1"))
    assert c.tools() == {}
    assert c.err("fleet_who") == NO_IDENTITY
    assert fleet.bus.agents() == {}


def test_session_id_from_pid_file(fleet):
    by_pid = fleet.home / ".fleet" / "sessions" / "by-pid"
    by_pid.mkdir(parents=True)
    (by_pid / "4242").write_text(SID + "\n", encoding="utf-8")
    c = fleet.started(fleet.env(CLAUDE_PID="4242"))
    assert set(c.tools()) == SUPERVISOR_TOOLS
    who = c.ok("fleet_who")
    assert who["you"] == SUP
    assert who["identity_source"] == "CLAUDE_PID"


def test_pid_file_written_later_announces_tools(fleet):
    # Claude Code lists tools at startup; the hooks write the session file at
    # the first prompt. The server notices and tells the client to re-list.
    c = fleet.started(fleet.env(CLAUDE_PID="4343"))
    assert c.tools() == {}
    assert c.err("fleet_who") == NO_IDENTITY
    by_pid = fleet.home / ".fleet" / "sessions" / "by-pid"
    by_pid.mkdir(parents=True)
    (by_pid / "4343").write_text("beef5678-0000\n", encoding="utf-8")
    c.wait_note("notifications/tools/list_changed")
    assert set(c.tools()) == SUPERVISOR_TOOLS
    assert c.ok("fleet_who")["you"] == "claude-beef"


def test_claudecode_alone_is_an_unidentified_supervisor(fleet):
    c = fleet.started(fleet.env(CLAUDECODE="1"))
    assert set(c.tools()) == SUPERVISOR_TOOLS
    who = c.ok("fleet_who")
    assert who["you"] == "supervisor"
    assert who["identity_source"] == "CLAUDECODE"
    assert "couldn't be identified" in who["note"]


def test_unsafe_session_ids_are_not_identities(fleet):
    by_pid = fleet.home / ".fleet" / "sessions" / "by-pid"
    by_pid.mkdir(parents=True)
    (by_pid / "77").write_text("../../evil\n", encoding="utf-8")
    c = fleet.started(fleet.env(CLAUDE_CODE_SESSION_ID="../x", CLAUDE_PID="77"))
    assert c.tools() == {}
    c2 = fleet.started(fleet.env(CLAUDE_PID="../4242"))
    assert c2.tools() == {}


# ---- messaging -------------------------------------------------------------------------

def test_send_then_inbox_via_mcp(fleet):
    fleet.register_worker("codex-1")
    sup = fleet.started(fleet.supervisor_env())
    wrk = fleet.started(fleet.worker_env("codex-1"))
    sent = sup.ok("fleet_send", {"to": "codex-1", "body": "please rebase"})
    assert sent["to"] == ["codex-1"] and len(sent["sent"]) == 1
    got = wrk.ok("fleet_inbox")
    assert got["count"] == 1
    (m,) = got["messages"]
    assert (m["from"], m["body"], m["kind"]) == (SUP, "please rebase", "message")
    assert wrk.ok("fleet_inbox")["count"] == 0      # read means read
    reply = wrk.ok("fleet_send", {"to": "supervisor", "body": "done ✓", "kind": "answer",
                                  "in_reply_to": m["id"]})
    assert reply["to"] == [SUP]
    (r,) = sup.ok("fleet_inbox")["messages"]
    assert (r["from"], r["body"], r["in_reply_to"], r["hops"]) == ("codex-1", "done ✓", m["id"], 1)
    assert len(sup.ok("fleet_inbox", {"unread_only": False})["messages"]) == 1


def test_bad_arguments_are_tool_errors(fleet):
    fleet.register_worker("codex-1")
    c = fleet.started(fleet.supervisor_env())
    for bad in ("../../etc/passwd", "1234", "x" * 20 + "-abcd", "00000000000000000001-ABCD",
                "١" * 20 + "-abcd", "00000000000000000001-abcd\n"):   # Arabic-Indic digits; newline
        assert "in_reply_to" in c.err("fleet_send", {"to": "codex-1", "body": "x", "in_reply_to": bad})
    assert "unknown recipient 'nobody'" in c.err("fleet_send", {"to": "nobody", "body": "x"})
    assert "to" in c.err("fleet_send", {"to": "../codex-1", "body": "x"})
    assert "body" in c.err("fleet_send", {"to": "codex-1"})
    assert "kind" in c.err("fleet_send", {"to": "codex-1", "body": "x", "kind": "system"})
    assert "bogus" in c.err("fleet_send", {"to": "codex-1", "body": "x", "bogus": 1})
    assert "unread_only" in c.err("fleet_inbox", {"unread_only": "yes"})
    assert "name" in c.err("fleet_stop", {"name": "../codex-1"})
    assert "unknown worker 'ghost'" in c.err("fleet_status", {"name": "ghost"})
    assert "unknown tool" in c.err("fleet_nope")
    assert fleet.bus.fetch("codex-1") == []     # nothing was posted by a refused call


def test_ask_answered_via_mcp(fleet):
    fleet.register_worker("codex-1")
    sup = fleet.started(fleet.supervisor_env())
    wrk = fleet.started(fleet.worker_env("codex-1"))
    out = {}
    asker = threading.Thread(target=lambda: out.update(
        res=sup.ok("fleet_ask", {"to": "codex-1", "question": "which file?", "wait_seconds": 500},
                   timeout=60)))
    t0 = time.monotonic()
    asker.start()
    msgs = []
    assert wait_until(lambda: msgs.extend(wrk.ok("fleet_inbox")["messages"]) or msgs, timeout=WAIT)
    (q,) = msgs
    assert q["kind"] == "question"
    wrk.ok("fleet_send", {"to": "supervisor", "body": "src/app.py", "kind": "answer", "in_reply_to": q["id"]})
    asker.join(60)
    assert out["res"]["answer"] == "src/app.py" and out["res"]["from"] == "codex-1"
    assert time.monotonic() - t0 < 50


def test_ask_wait_seconds_clamped(tmp_path, monkeypatch):
    """The MCP boundary clamps wait_seconds to 0..50 before fleetlib.commands.ask."""
    monkeypatch.setenv("FLEET_BUS", str(tmp_path / "bus"))
    seen = []

    def fake_ask(ident, to, question, wait_seconds=30):
        seen.append(wait_seconds)
        return {"pending": "00000000000000000001-abcd", "note": commands.PENDING_NOTE}

    monkeypatch.setattr(commands, "ask", fake_ask)
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "t"}}}]
    for i, w in enumerate((500, -5, 12.5, "7", None), start=2):
        args = {"to": "codex-1", "question": "q?"}
        if w is not None:
            args["wait_seconds"] = w
        lines.append({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                      "params": {"name": "fleet_ask", "arguments": args}})
    stdin = io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in lines))
    stdout = io.BytesIO()
    mcp_server.serve(stdin, stdout, Identity(SUP, "supervisor", None))
    replies = {r["id"]: r for r in map(json.loads, stdout.getvalue().splitlines())}
    assert all(not replies[i]["result"].get("isError") for i in range(2, 7)), replies
    assert sorted(seen) == [0, 7, 12.5, 30, 50]     # tool calls run concurrently: any order
    schema = next(t for t in mcp_server.tools_for(Identity(SUP, "supervisor", None))
                  if t["name"] == "fleet_ask")["inputSchema"]
    assert schema["properties"]["wait_seconds"]["maximum"] == 50


def test_server_exits_when_the_client_closes_stdin(fleet):
    c = fleet.started(fleet.supervisor_env())
    assert c.request("ping") == {}
    c.peer.close()
    assert c.proc.wait(15) == 0
    assert "Traceback" not in c.stderr()


def test_parse_key_lines():
    out = "DISPATCHED\nTASK_ID 20261209-x\nPROVIDER codex\nSESSION th_1\nMODE exclusive\n"
    res = commands.parse_key_lines(out)
    assert res["dispatched"] is True
    assert (res["task_id"], res["provider"], res["session"], res["mode"]) == ("20261209-x", "codex", "th_1",
                                                                              "exclusive")
    assert res["output"] == out
    block = ("TASK t1\nPROVIDER codex MODEL m1\nSTATUS FAILED\nERRORS:\nNAME evil\nSTATUS DONE\n")
    res = commands.parse_key_lines(block)
    assert (res["task"], res["provider"], res["model"], res["status"]) == ("t1", "codex", "m1", "FAILED")
    assert "name" not in res and "dispatched" not in res    # free text after a section header is not keys


def test_tools_for_roles():
    assert {t["name"] for t in mcp_server.tools_for(Identity("codex-1", "worker", SUP))} == WORKER_TOOLS
    assert {t["name"] for t in mcp_server.tools_for(Identity(SUP, "supervisor", None))} == SUPERVISOR_TOOLS
    assert mcp_server.tools_for(Identity("", "none", None)) == []


# ---- start -------------------------------------------------------------------------------

def _snapshot_cache(home, harness, models, default_model):
    d = home / ".fleet" / "harnesses"
    d.mkdir(parents=True, exist_ok=True)
    snap = {"harness": harness, "version": "test", "default_model": default_model, "default_effort": "",
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "auth": {}, "quota": {}, "models": models, "tools": [], "skills": [], "mcp_servers": [],
            "plugins": [], "hooks": [], "agents": [], "sources": [], "errors": []}
    (d / f"{harness}.json").write_text(json.dumps(snap), encoding="utf-8")


def test_start_validation_error_is_tool_error_not_crash(fleet):
    fleet.write_registry({"codex": {"enabled": True, "adapter": "codex", "live": True,
                                    "access": "subscription", "max_workers": 2}})
    _snapshot_cache(fleet.home, "codex", [{"id": "m1", "efforts": ["low", "high"]}], "m1")
    env = fleet.supervisor_env(FLEET_CLI_CODEX=json.dumps([sys.executable, str(STUBS / "fake_codex_app.py")]))
    c = fleet.started(env)
    text = c.err("fleet_start", {"provider": "codex", "brief": "do it", "effort": "ultra"})
    assert "ERROR: effort 'ultra' is not supported by m1" in text
    assert "exit code 2" in text
    assert "brief is empty" in c.err("fleet_start", {"provider": "codex", "brief": "   "})
    assert "provider" in c.err("fleet_start", {"brief": "do it"})
    # not a live provider: fleet-dispatch.sh's own refusal (or, without bash, why it can't run)
    ghost = c.err("fleet_start", {"provider": "ghost", "brief": "do it"})
    if find_bash():
        assert "provider 'ghost' not in registry" in ghost and "exit code 1" in ghost
    else:
        assert commands.NO_BASH in ghost
    assert c.request("ping") == {}
    runs = fleet.repo / ".fleet-runs"
    assert not runs.exists() or not [p for p in runs.iterdir() if p.is_dir()]


def test_start_live_worker_then_stop_via_mcp(fleet):
    """A live provider starts through pilot.start_live (the fake Codex app
    server), shows up in fleet_who, and fleet_stop ends it."""
    fleet.write_registry({"codex": {"enabled": True, "adapter": "codex", "live": True, "access": "subscription",
                                    "default_model": "gpt-6.1-sol", "default_effort": "low", "max_workers": 2}})
    script = fleet.tmp / "codex-script.json"
    script.write_text(json.dumps({"turns": [{}]}), encoding="utf-8")
    env = fleet.supervisor_env(FLEET_CLI_CODEX=json.dumps([sys.executable, str(STUBS / "fake_codex_app.py")]),
                               FAKE_CODEX_SCRIPT=str(script), FAKE_CODEX_LOG=str(fleet.tmp / "codex.jsonl"),
                               FLEET_PILOT_TICK="0.1")
    c = fleet.started(env)
    pilot = None
    try:
        res = c.ok("fleet_start", {"provider": "codex", "brief": "Do the stub task."}, timeout=120)
        assert res["dispatched"] is True and res["status"] != "FAILED", res
        assert (res["provider"], res["name"], res["model"]) == ("codex", "codex-1", "gpt-6.1-sol")
        assert res["session"] == "01a25b84-ad8b-79c1-885e-85d4cab050c6"   # codex_app/thread_start.json
        td = Path(res["task_dir"])
        pilot = read_state(td).pilot_pid
        who = {a["name"]: a for a in c.ok("fleet_who")["agents"]}
        assert who["codex-1"]["supervisor"] == SUP and who[SUP]["role"] == "supervisor"
        stopped = c.ok("fleet_stop", {"name": "codex-1"})
        assert stopped["name"] == "codex-1"
        assert wait_until(lambda: effective_status(read_state(td)) == "DONE", timeout=WAIT)
        assert wait_until(lambda: not pid_alive(pilot), timeout=WAIT)
    finally:
        if pilot and pid_alive(pilot):
            kill_tree_pid(pilot)


def kill_tree_pid(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


@pytest.mark.skipif(find_bash() is None, reason="needs bash (Git Bash on Windows)")
def test_start_one_shot_provider_runs_dispatch_sh(fleet):
    # Not live (no "live": true): fleet_start runs fleet-dispatch.sh with the
    # existing codex stub (tests/stubs/codex) first on PATH.
    fleet.write_registry({"codex": {"enabled": True, "adapter": "codex", "access": "subscription",
                                    "default_model": "", "max_workers": 2}})
    tmpdir = fleet.tmp / "server-tmp"
    tmpdir.mkdir()
    env = fleet.supervisor_env(PATH=str(STUBS) + os.pathsep + os.environ.get("PATH", ""),
                               FLEET_PYTHON=_posix(sys.executable), FLEET_BASH=find_bash(),
                               TEMP=str(tmpdir), TMP=str(tmpdir), TMPDIR=str(tmpdir))
    c = fleet.started(env)
    brief = "# Task: do the stub thing\n"
    res = c.ok("fleet_start", {"provider": "codex", "brief": brief}, timeout=120)
    assert res["dispatched"] is True
    assert res["provider"] == "codex"
    task_dir = fleet.repo / ".fleet-runs" / res["task_id"]
    assert (task_dir / "brief.md").read_text(encoding="utf-8") == brief
    assert res["session"] == "th_stub1"
    assert "DISPATCHED" in res["output"]
    assert list(tmpdir.iterdir()) == []          # the temp brief was deleted
    assert wait_until(lambda: (task_dir / "exit-code").exists(), timeout=WAIT)


# ---- protocol robustness -----------------------------------------------------------------

def test_bad_input_never_crashes_the_server(fleet):
    c = fleet.started(fleet.supervisor_env())
    c.peer._write_raw(b"this is not json\n")
    c.peer._write_raw(b"[1, 2, 3]\n")
    c.peer._write_raw(b'{"jsonrpc": "2.0", "method": "notifications/whatever"}\n')
    c.peer.notify("notifications/cancelled", {"requestId": 99})
    with pytest.raises(RpcError) as e:
        c.request("resources/list")
    assert e.value.code == -32601
    with pytest.raises(RpcError) as e:
        c.request("tools/call", ["not", "an", "object"])
    assert e.value.code == -32602
    assert c.request("ping") == {}
    assert c.proc.poll() is None
    assert set(c.tools()) == SUPERVISOR_TOOLS
    assert not c.peer.log, c.peer.log    # every line the server wrote was a JSON-RPC message


# ---- launch --------------------------------------------------------------------------------
# The plugin manifest's command is what Claude Code runs for the fleet server:
# ${CLAUDE_PLUGIN_ROOT}/.../launch/${OS:-posix}/fleet-mcp.cmd. Windows sets
# OS=Windows_NT (a batch file, run through cmd); macOS and Linux leave OS unset
# (a #!/bin/sh script, exec'd directly with no shell).

PLUGIN_ROOT = SCRIPTS.parents[2]
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand(text: str, env: dict) -> str:
    """${VAR} and ${VAR:-default} (default when VAR is unset or empty), the
    expansion Claude Code documents for MCP server commands and args."""
    def one(m):
        value = env.get(m.group(1))
        if value:
            return value
        if m.group(2) is None:
            raise KeyError(m.group(1))
        return m.group(2)
    return _VAR.sub(one, text)


def plugin_server() -> dict:
    manifest = json.loads((PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    return manifest["mcpServers"]["fleet"]


def plugin_command(root: Path = PLUGIN_ROOT, extra=()) -> list[str] | str:
    """The plugin's fleet server command on this platform, expanded the way
    Claude Code does, as a client would spawn it: POSIX exec's the path with
    no shell; Windows runs it through cmd /d /s /c (as Node does for .cmd)."""
    server = plugin_server()
    env = {"CLAUDE_PLUGIN_ROOT": str(root), "OS": os.environ.get("OS", "")}
    command = expand(server["command"], env)
    args = [expand(a, env) for a in server["args"]] + list(extra)
    if os.name != "nt":
        return [command, *args]
    comspec = os.environ.get("COMSPEC") or "cmd.exe"
    return f'"{comspec}" /d /s /c ""{command}"' + "".join(f" {a}" for a in args) + '"'


def test_plugin_manifest_declares_the_server():
    assert plugin_server() == {
        "command": "${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/launch/${OS:-posix}/fleet-mcp.cmd",
        "args": []}
    assert not (PLUGIN_ROOT / ".mcp.json").exists()   # it would also load as a project config here
    argv = plugin_command()
    launcher = Path(argv[0] if os.name != "nt" else argv.split('""', 1)[1].split('"', 1)[0])
    want = "Windows_NT" if os.environ.get("OS") == "Windows_NT" else "posix"
    assert launcher.parent.name == want and launcher.is_file()
    if os.name != "nt":
        assert os.access(launcher, os.X_OK)
    win = SCRIPTS / "launch" / "Windows_NT" / "fleet-mcp.cmd"
    posix = SCRIPTS / "launch" / "posix" / "fleet-mcp.cmd"
    assert win.read_bytes().startswith(b"@echo off\n")       # nothing echoed before echo is off
    assert posix.read_bytes().startswith(b"#!/bin/sh\n")
    staged = subprocess.run(["git", "ls-files", "-s", "--", str(posix)], cwd=PLUGIN_ROOT,
                            capture_output=True, text=True, check=True).stdout
    assert staged.startswith("100755 "), staged             # executable as committed


def _copy_plugin(dest: Path) -> Path:
    shutil.copytree(SCRIPTS, dest / "skills" / "fleet-delegation" / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(PLUGIN_ROOT / ".claude-plugin", dest / ".claude-plugin")
    return dest


@pytest.mark.parametrize("where", ["repo", "path with spaces"])
def test_launch_via_fleet_run_cmd(fleet, where):
    """The manifest's launcher, started the way an MCP client starts it,
    reaches fleet-run.cmd and serves: on Windows through cmd with the
    mixed-slash path ${CLAUDE_PLUGIN_ROOT} expands to, on POSIX by exec'ing
    the script directly. stdout carries the protocol only."""
    root = PLUGIN_ROOT if where == "repo" else _copy_plugin(fleet.tmp / "my plugins" / "fleet")
    c = fleet.spawn(fleet.supervisor_env(FLEET_PYTHON=sys.executable), plugin_command(root))
    res = c.init()
    assert res["serverInfo"]["name"] == "fleet"
    assert set(c.tools()) == SUPERVISOR_TOOLS
    assert c.ok("fleet_who")["you"] == SUP
    assert not c.peer.log, c.peer.log


def test_launcher_passes_the_exit_code_through(fleet):
    r = subprocess.run(plugin_command(extra=["--bogus"]), cwd=fleet.repo,
                       env=fleet.supervisor_env(FLEET_PYTHON=sys.executable),
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    assert r.returncode == 2, r
    assert r.stdout == b""
    assert b"unrecognized arguments: --bogus" in r.stderr
