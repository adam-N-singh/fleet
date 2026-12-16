#!/usr/bin/env python3
"""Record the Grok Build ACP protocol on this machine (spike tool, Task 4).

  probe_grok_acp.py --no-leader|--leader --out tests/fixtures/grok
                    [--texts] [--scenarios ...] [--model M --effort E] [--hold SECONDS] [--agent NAME]

Spawns `grok agent [--leader|--no-leader] --plugin-dir <temp plugin> stdio` with FLEET_ROLE=worker /
FLEET_AGENT=probe-1 in its environment, injects echo_mcp.py twice (`fleet_probe` with FLEET_* env,
`inherit_echo` with none), and records every message in order (`dir`: out|in) per scenario:

  setmodel  session/set_config_option (model, reasoning_effort) and session/set_model
  simple    the model calls echo_env on the injected MCP server (explicit env)
  midturn   a second session/prompt sent 4 s into a running turn
  env       env inheritance: a shell command printing FLEET_AGENT; echo_env on project-level
            (.mcp.json, .cursor/mcp.json) and env-less injected servers; harness variable NAMES
            in the shell; what the temp plugin's UserPromptSubmit hook saw (hook_env.json)
  envnames  env_names (variable names only) of the injected servers, with and without env
  cancel    session/cancel during a running turn
  join      (leader) a second ACP client lists, resumes/loads and prompts our session
  other     hold the session open (leader mode) so the user can type into it elsewhere
  resume    close our client, then session/resume the session from a new client

Permission requests are answered with the narrowest allow option (allow_once). Fixtures are
scrubbed (scrub() below). Uses a little of the user's Grok quota.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "skills" / "fleet-delegation" / "scripts"))
sys.path.insert(0, str(HERE))

from fleetlib.jsonrpc import RpcError, kill_tree, spawn_peer  # noqa: E402
from fleetlib.paths import cli_argv  # noqa: E402
from probe_codex_app import Recorder, scrub as _scrub  # noqa: E402

ECHO_MCP = HERE / "echo_mcp.py"
MACHINE_KEYS = re.compile(r"^(hostname|agentId|agentInstanceId|machineId|deviceId|userId|teamId|orgId)$", re.I)
# Grok's tool search lists every MCP namespace the user has connected; keep that out of fixtures.
NAMESPACES = re.compile(r"(Available namespaces: )[^\"\\\n]*")
# Accounts connected through Cursor show up as MCP namespaces named user-<Service>.
CONNECTORS = re.compile(r"\buser-[A-Z][A-Za-z0-9-]*")


def scrub(obj):
    """probe_codex_app.scrub plus machine identifiers Grok reports in _meta and the user's
    connected MCP namespaces."""
    if isinstance(obj, dict):
        if isinstance(obj.get("availableCommands"), list):
            # The user's whole skill/command catalogue: keep the shape, drop the list.
            cmds = obj["availableCommands"]
            obj = dict(obj, availableCommands=cmds[:2], availableCommands_total=len(cmds))
        return {k: ("<scrubbed>" if MACHINE_KEYS.match(str(k)) and isinstance(v, str) and v else scrub(v))
                for k, v in _scrub(obj).items()} if obj else obj
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    obj = _scrub(obj)
    if isinstance(obj, str):
        obj = CONNECTORS.sub("user-<redacted>", NAMESPACES.sub(r"\1<redacted>", obj))
    return obj


def scrub_text(text):
    return scrub(text)


def capture_texts(out, work):
    for cmd in ("whoami", "usage", "models", "inspect"):
        r = subprocess.run(cli_argv("grok") + [cmd], cwd=work, capture_output=True, timeout=120)
        text = r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")
        (out / f"{cmd}.txt").write_text(scrub_text(text), encoding="utf-8", newline="")
        print(cmd, "rc", r.returncode, flush=True)


HOOK_SCRIPT = '''\
import json, os, sys
raw = sys.stdin.read()
try:
    payload = json.loads(raw)
except ValueError:
    payload = {}
if not isinstance(payload, dict):
    payload = {}
rec = {k: os.environ.get(k) for k in ("FLEET_ROLE", "FLEET_AGENT", "FLEET_SUPERVISOR")}
rec["marker_names"] = sorted(k for k in os.environ if k.upper().startswith(("CLAUDE", "GROK", "CURSOR", "XAI")))
rec["payload_keys"] = sorted(payload)
rec["hook_event_name"] = payload.get("hook_event_name")
with open(LOG, "a", encoding="utf-8") as f:
    f.write(json.dumps(rec) + "\\n")
'''


def make_plugin(base, hook_log):
    """A Claude-format plugin (loaded with --plugin-dir, which loads only hooks) whose
    UserPromptSubmit hook records the FLEET_* values, harness variable NAMES and payload keys
    it sees: shows what plugin hooks inherit."""
    pdir = Path(base) / "fleetprobe-plugin"
    (pdir / ".claude-plugin").mkdir(parents=True)
    (pdir / ".claude-plugin" / "plugin.json").write_text(json.dumps(
        {"name": "fleetprobe", "version": "0.0.0", "description": "fleet spike probe"}), encoding="utf-8")
    script = pdir / "hook_env.py"
    script.write_text(f"LOG = {str(hook_log)!r}\n" + HOOK_SCRIPT, encoding="utf-8")
    cmd = f"{Path(sys.executable).as_posix()} {script.as_posix()}"
    (pdir / "hooks").mkdir()
    (pdir / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": cmd}]}]}}), encoding="utf-8")
    return pdir


def main():
    ap = argparse.ArgumentParser()
    lead = ap.add_mutually_exclusive_group(required=True)
    lead.add_argument("--leader", action="store_true")
    lead.add_argument("--no-leader", action="store_true")
    ap.add_argument("--out", required=True)
    ap.add_argument("--texts", action="store_true", help="also save scrubbed grok whoami/usage/models/inspect")
    ap.add_argument("--scenarios", default="setmodel,simple,midturn,env,cancel")
    ap.add_argument("--model", default="grok-4.6", help="model set via set_config_option before the prompts")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--hold", type=int, default=0, help="seconds to hold the session open (scenario other)")
    ap.add_argument("--agent", default="probe-1", help="FLEET_AGENT for the spawned client")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    scen = set(a.scenarios.split(","))
    tag = "leader" if a.leader else "private"

    tmp = Path(tempfile.mkdtemp(prefix="fleet-grok-probe-"))
    work = tmp / "repo"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    (work / "README.md").write_text("probe\n", encoding="utf-8")
    git = ["git", "-C", str(work), "-c", "user.email=p@p", "-c", "user.name=p"]
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "init"], check=True)
    if a.texts:
        capture_texts(out, work)

    hook_log = tmp / "hook_env.jsonl"
    plugin = make_plugin(tmp, hook_log)
    # Project-level compat servers with no env: show what Grok-spawned servers inherit.
    echo_def = {"command": sys.executable, "args": [str(ECHO_MCP)]}
    (work / ".mcp.json").write_text(json.dumps({"mcpServers": {"project_echo": echo_def}}), encoding="utf-8")
    (work / ".cursor").mkdir()
    (work / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"cursor_echo": echo_def}}),
                                               encoding="utf-8")
    rec = Recorder()

    def make_note_handler(r):
        return lambda method, params: r.add({"dir": "in", "method": method, "params": params})

    def make_req_handler(r):
        def on_req(method, params):
            r.add({"dir": "in", "server_request": method, "params": params})
            if method == "session/request_permission":
                opts = params.get("options") or []
                pick = next((o for o in opts if o.get("kind") == "allow_once"), None) or \
                    next((o for o in opts if str(o.get("kind", "")).startswith("allow")), None)
                if pick:
                    return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
                return {"outcome": {"outcome": "cancelled"}}
            raise RpcError(-32601, f"probe does not handle {method}")
        return on_req

    env = dict(os.environ, FLEET_ROLE="worker", FLEET_AGENT=a.agent, FLEET_SUPERVISOR="probe-sup",
               FLEET_BUS=str(tmp / "bus"))
    argv = cli_argv("grok") + ["agent", "--leader" if a.leader else "--no-leader",
                               "--plugin-dir", str(plugin), "stdio"]
    proc, peer = spawn_peer(argv, cwd=str(work), env=env, stderr_path=out / f"stderr-{tag}.log",
                            on_notification=make_note_handler(rec), on_request=make_req_handler(rec),
                            framing="lines")
    peer.start()

    def make_call(p, r):
        def call(method, params, timeout=600.0):
            r.add({"dir": "out", "method": method, "params": params})
            try:
                res = p.request(method, params, timeout=timeout)
                r.add({"dir": "in", "result_of": method, "result": res})
                return res
            except RpcError as e:
                r.add({"dir": "in", "error_of": method, "error": {"code": e.code, "message": str(e)}})
                return e
        return call

    call = make_call(peer, rec)

    def call_async(method, params, timeout=600.0):
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", call(method, params, timeout)), daemon=True)
        t.start()
        return t, box

    def jsonable(o):
        if isinstance(o, RpcError):
            return {"error": {"code": o.code, "message": o.message}}
        if isinstance(o, dict):
            return {k: jsonable(v) for k, v in o.items()}
        if isinstance(o, list):
            return [jsonable(v) for v in o]
        return o

    def save(name, obj):
        (out / name).write_text(json.dumps(scrub(jsonable(obj)), indent=2, ensure_ascii=False) + "\n",
                                encoding="utf-8")

    def save_jsonl(name, start):
        with open(out / name, "w", encoding="utf-8") as f:
            for m in rec.since(start):
                f.write(json.dumps(scrub(m), ensure_ascii=False) + "\n")

    def prompt(text):
        return {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}

    sid = None
    try:
        init_params = {"protocolVersion": 1,
                       "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                              "terminal": False},
                       "clientInfo": {"name": "fleet-probe", "version": "0"}}
        save(f"initialize{'_leader' if a.leader else ''}.json",
             {"argv_tail": argv[1:3], "params": init_params, "result": call("initialize", init_params, 120)})
        sn_params = {"cwd": str(work), "mcpServers": [{
            "name": "fleet_probe", "command": sys.executable, "args": [str(ECHO_MCP)],
            "env": [{"name": "FLEET_AGENT", "value": "probe-1"}, {"name": "FLEET_ROLE", "value": "worker"}]},
            # Same server injected with no env: does Grok's MCP spawner pass its own env through?
            {"name": "inherit_echo", "command": sys.executable, "args": [str(ECHO_MCP)], "env": []}]}
        sn = call("session/new", sn_params, 180)
        save(f"session_new{'_leader' if a.leader else ''}.json", {"params": sn_params, "result": sn})
        if not isinstance(sn, dict):
            print("session/new failed:", sn, flush=True)
            return 1
        sid = sn["sessionId"]
        print("SESSION", sid, flush=True)

        if "setmodel" in scen:
            s = rec.mark()
            r1 = call("session/set_config_option", {"sessionId": sid, "configId": "model", "value": a.model})
            r2 = call("session/set_config_option", {"sessionId": sid, "configId": "reasoning_effort",
                                                    "value": a.effort})
            r3 = call("session/set_config_option", {"sessionId": sid, "configId": "reasoning_effort",
                                                    "value": "no-such-effort"})
            r4 = call("session/set_model", {"sessionId": sid, "modelId": a.model})
            time.sleep(1)
            save("set_model.json", {"messages": rec.since(s), "set_model_result": r1, "effort_result": r2,
                                    "bad_effort": r3, "set_model_alt": r4})

        if "simple" in scen:
            s = rec.mark()
            call("session/prompt", prompt("Call the echo_env tool of the fleet_probe MCP server and reply "
                                          "with its output only."))
            time.sleep(1)
            save_jsonl("prompt_simple.jsonl", s)

        if "midturn" in scen:
            s = rec.mark()
            t1, b1 = call_async("session/prompt", prompt(
                "Run a shell loop that prints a number every 2 seconds up to 20, then reply DONE."))
            time.sleep(4)
            t2, b2 = call_async("session/prompt", prompt("Stop now and reply MIDTURN."))
            t1.join(600)
            t2.join(600)
            time.sleep(1)
            save_jsonl("prompt_midturn.jsonl", s)

        if "env" in scen:
            s = rec.mark()
            call("session/prompt", prompt("Run a shell command that prints the FLEET_AGENT environment "
                                          "variable and reply with its value only."))
            call("session/prompt", prompt("Call the echo_env tool of the project_echo MCP server (not "
                                          "fleet_probe) and reply with its output only. If it does not "
                                          "exist, say NOT AVAILABLE."))
            for server in ("inherit_echo", "cursor_echo"):
                call("session/prompt", prompt(f"Call the echo_env tool of the {server} MCP server (not "
                                              "fleet_probe) and reply with its output only. If it does not "
                                              "exist, say NOT AVAILABLE."))
            call("session/prompt", prompt("Run a shell command that lists only the NAMES (never the values) "
                                          "of environment variables whose names start with GROK, CURSOR, "
                                          "CLAUDE or XAI, one per line, and reply with that list."))
            time.sleep(1)
            save_jsonl("env_probe.jsonl", s)
            hooks_seen = [json.loads(ln) for ln in hook_log.read_text(encoding="utf-8").splitlines()] \
                if hook_log.exists() else []
            save("hook_env.json", {"note": "FLEET_* values, harness variable NAMES and payload keys seen by "
                                           "a --plugin-dir UserPromptSubmit hook, one entry per prompt; "
                                           "empty = the hook never ran",
                                   "entries": hooks_seen})

        if "envnames" in scen:
            # What env does a Grok-spawned MCP server get, with and without an explicit env?
            s = rec.mark()
            for server in ("inherit_echo", "fleet_probe"):
                call("session/prompt", prompt(f"Call the env_names tool of the {server} MCP server and reply "
                                              "with its output only."))
            time.sleep(1)
            save_jsonl("mcp_env_names.jsonl", s)

        if "cancel" in scen:
            s = rec.mark()
            t1, b1 = call_async("session/prompt", prompt(
                "Run a shell loop that prints a number every 2 seconds up to 30, then reply DONE."))
            time.sleep(6)
            rec.add({"dir": "out", "method": "session/cancel", "params": {"sessionId": sid}})
            peer.notify("session/cancel", {"sessionId": sid})
            t1.join(120)
            time.sleep(1)
            save_jsonl("prompt_cancel.jsonl", s)

        if "join" in scen and a.leader:
            # A second ACP client on the same leader lists, resumes and prompts our session:
            # does it see the session (#2), and does our client get that turn's updates (#7)?
            rec2 = Recorder()
            s = rec.mark()
            proc2, peer2 = spawn_peer(argv, cwd=str(work), env=env, stderr_path=out / "stderr-join.log",
                                      on_notification=make_note_handler(rec2),
                                      on_request=make_req_handler(rec2), framing="lines")
            peer2.start()
            call2 = make_call(peer2, rec2)
            try:
                call2("initialize", init_params, 120)
                call2("session/list", {"cwd": str(work)}, 60)
                res = call2("session/resume", {"sessionId": sid, "cwd": str(work), "mcpServers": []}, 120)
                if isinstance(res, RpcError):
                    call2("session/load", {"sessionId": sid, "cwd": str(work), "mcpServers": []}, 120)
                call2("session/prompt", {"sessionId": sid,
                                         "prompt": [{"type": "text", "text": "Reply with the word JOINED."}]})
                time.sleep(3)
            finally:
                peer2.close()
                kill_tree(proc2)
            save_jsonl("other_client_join.jsonl", s)
            with open(out / "other_client_own.jsonl", "w", encoding="utf-8") as f:
                for m in rec2.since(0):
                    f.write(json.dumps(scrub(m), ensure_ascii=False) + "\n")

        if "other" in scen and a.hold:
            print(f"HOLDING session {sid} for {a.hold}s — open `grok dashboard`, find it, type into it",
                  flush=True)
            s = rec.mark()
            end = time.time() + a.hold
            stop_file = out / "STOP"
            while time.time() < end and not stop_file.exists():
                time.sleep(1)
            if stop_file.exists():
                stop_file.unlink()
            save_jsonl("other_client.jsonl", s)

        if "resume" in scen:
            # Close our client entirely, then reattach to the same session from a new client,
            # the way a restarted pilot would.
            call("session/close", {"sessionId": sid}, 30)
            peer.close()
            kill_tree(proc)
            rec3 = Recorder()
            proc3, peer3 = spawn_peer(argv, cwd=str(work), env=env, stderr_path=out / f"stderr-resume-{tag}.log",
                                      on_notification=make_note_handler(rec3),
                                      on_request=make_req_handler(rec3), framing="lines")
            peer3.start()
            call3 = make_call(peer3, rec3)
            try:
                call3("initialize", init_params, 120)
                call3("session/list", {"cwd": str(work)}, 60)
                again = {"sessionId": sid, "cwd": str(work), "mcpServers": sn_params["mcpServers"]}
                res = call3("session/resume", again, 180)
                if isinstance(res, RpcError):
                    call3("session/load", again, 180)
                call3("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text":
                      "What was the first thing I asked you in this session? Then reply RESUMED."}]})
                time.sleep(1)
                call3("session/close", {"sessionId": sid}, 30)
            finally:
                peer3.close()
                kill_tree(proc3)
            with open(out / f"resume_{tag}.jsonl", "w", encoding="utf-8") as f:
                for m in rec3.since(0):
                    f.write(json.dumps(scrub(m), ensure_ascii=False) + "\n")
        return 0
    finally:
        if sid and not peer.closed:
            try:
                peer.request("session/close", {"sessionId": sid}, timeout=20)
            except RpcError:
                pass
        peer.close()
        kill_tree(proc)
        save_jsonl(f"all-{tag}.jsonl", 0)


if __name__ == "__main__":
    sys.exit(main())
