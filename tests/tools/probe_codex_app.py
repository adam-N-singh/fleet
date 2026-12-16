#!/usr/bin/env python3
"""Record the Codex app-server protocol on this machine (spike tool, Task 3).

  probe_codex_app.py --mode shared|private --out tests/fixtures/codex_app
                     [--skip-turns] [--hold SECONDS] [--effort low]

shared  = `codex app-server proxy` (WebSocket over stdio to the daemon)
private = `codex app-server`        (line-delimited JSON)

Writes one scrubbed JSON file per read-only method and one JSONL transcript per
turn scenario (every message in order, with a `dir` field: out|in). Uses a
little of the user's Codex quota: three short turns at low effort.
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skills" / "fleet-delegation" / "scripts"))

from fleetlib.jsonrpc import RpcError, kill_tree, spawn_peer  # noqa: E402
from fleetlib.paths import cli_argv  # noqa: E402

ECHO_MCP = Path(__file__).resolve().parent / "echo_mcp.py"
HOME = str(Path.home())
SECRET_KEYS = re.compile(r"(email|token|secret|apikey|api_key|accountid|account_id|userid|user_id|"
                         r"orgid|org_id|organization|installationid|chatgptaccount|workspaceid)", re.I)
EMAIL = re.compile(r"[\w.%+-]+@[\w-]+\.[\w.-]+")
JWT = re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}")


def trim(obj, keep=5):
    """Fixtures stay small: long tool/plugin lists keep `keep` entries plus a total."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("tools", "plugins", "skills") and isinstance(v, (list, dict)) and len(v) > keep:
                items = list(v.items())[:keep] if isinstance(v, dict) else v[:keep]
                out[k] = dict(items) if isinstance(v, dict) else items
                out[k + "_total"] = len(v)
            else:
                out[k] = trim(v, keep)
        return out
    if isinstance(obj, list):
        return [trim(v, keep) for v in obj]
    return obj


HOME_RE = re.compile("|".join(re.escape(h) for h in sorted(
    {HOME, HOME.replace("\\", "/"), HOME.replace("\\", "\\\\")}, key=len, reverse=True)), re.I)


def scrub(obj):
    if isinstance(obj, dict):
        # Secrets are strings; containers and numbers under a matching key (tokenUsage,
        # inputTokens) are kept and walked, so usage data survives.
        return {scrub(k): ("<scrubbed>" if SECRET_KEYS.search(k) and isinstance(v, str) and v else scrub(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    if isinstance(obj, str):
        s = EMAIL.sub("<email>", obj)
        s = JWT.sub("<jwt>", s)
        return HOME_RE.sub("<HOME>", s)
    return obj


CONFIG_KEEP = ("model", "model_reasoning_effort", "model_provider", "approval_policy", "sandbox_mode",
               "profile", "mcp_servers", "features")


def shrink(name, obj):
    """Keep personal configuration out of fixtures: only the fields inspection reads."""
    res = obj.get("result")
    if not isinstance(res, dict):
        return obj
    if name == "config_read.json":
        cfg = res.get("config") or {}
        kept = {k: cfg[k] for k in CONFIG_KEEP if k in cfg}
        servers = {}
        for sname, sv in list((kept.get("mcp_servers") or {}).items())[:3]:
            sv = dict(sv)
            for k in ("env", "env_vars", "args", "http_headers", "env_http_headers", "cwd", "url"):
                if sv.get(k):
                    sv[k] = "<scrubbed>"
            servers[sname] = sv
        if "mcp_servers" in kept:
            kept["mcp_servers"] = servers
            kept["mcp_servers_total"] = len(cfg.get("mcp_servers") or {})
        origins = res.get("origins") or {}
        return {**obj, "result": {"config": kept, "origins": {k: origins[k] for k in ("model",) if k in origins},
                                  "_note": "reduced by probe_codex_app.shrink; other config keys omitted"}}
    if name == "mcp_status.json":
        out = []
        for sv in res.get("data") or []:
            tools = sv.get("tools") or {}
            items = list(tools.items()) if isinstance(tools, dict) else list(enumerate(tools))
            small = {}
            for k, t in items[:3]:
                t = dict(t) if isinstance(t, dict) else {"value": t}
                if isinstance(t.get("description"), str):
                    t["description"] = t["description"][:200]
                if "inputSchema" in t:
                    t["inputSchema"] = {"type": "object", "_note": "schema omitted"}
                for big in ("outputSchema", "_meta", "annotations"):
                    t.pop(big, None)
                small[str(k)] = t
            out.append({"name": sv.get("name"), "runtimeStatus": sv.get("runtimeStatus"),
                        "authStatus": sv.get("authStatus"), "toolsError": sv.get("toolsError"),
                        "pluginId": sv.get("pluginId"), "serverInfo": sv.get("serverInfo"),
                        "tools": small, "tools_total": sv.get("tools_total", len(items)),
                        "resources_total": len(sv.get("resources") or [])})
        return {**obj, "result": {"data": out, "nextCursor": res.get("nextCursor")}}
    return obj


class Recorder:
    """Collects every message in order; scenarios slice it by index."""

    def __init__(self):
        self.lock = threading.Lock()
        self.msgs = []
        self.cond = threading.Condition(self.lock)

    def add(self, entry):
        with self.cond:
            entry["t"] = round(time.time(), 3)
            self.msgs.append(entry)
            self.cond.notify_all()

    def mark(self):
        with self.lock:
            return len(self.msgs)

    def since(self, i):
        with self.lock:
            return list(self.msgs[i:])

    def wait_for(self, pred, start, timeout):
        end = time.time() + timeout
        with self.cond:
            while True:
                for m in self.msgs[start:]:
                    if pred(m):
                        return m
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(left)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["shared", "private"], required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--skip-turns", action="store_true")
    ap.add_argument("--hold", type=int, default=0, help="keep the last thread open N seconds")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--model", default=None, help="explicit model for thread/start and every turn")
    ap.add_argument("--scenarios", default="simple,steer,interrupt,other",
                    help="comma list of: simple, steer, interrupt, other (second client resumes the thread)")
    ap.add_argument("--mcp-approve", action="store_true",
                    help="mark the injected MCP server's tools approved (default_tools_approval_mode)")
    ap.add_argument("--keep-thread", action="store_true",
                    help="leave the probe thread in the user's Codex session list (default: archive it)")
    a = ap.parse_args()
    thread_id = None
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    work = Path(tempfile.mkdtemp(prefix="fleet-probe-"))
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    (work / "README.md").write_text("probe\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "-c", "user.email=p@p", "-c", "user.name=p", "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.email=p@p", "-c", "user.name=p", "commit", "-qm", "init"], check=True)

    rec = Recorder()

    def on_note(method, params):
        rec.add({"dir": "in", "method": method, "params": params})

    def on_req(method, params):
        rec.add({"dir": "in", "server_request": method, "params": params})
        return {"decision": "decline"}

    argv = cli_argv("codex") + (["app-server", "proxy"] if a.mode == "shared" else ["app-server"])
    framing = "websocket" if a.mode == "shared" else "lines"
    proc, peer = spawn_peer(argv, stderr_path=out / f"stderr-{a.mode}.log",
                            on_notification=on_note, on_request=on_req, framing=framing)
    peer.start()

    def call(method, params, timeout=120.0):
        rec.add({"dir": "out", "method": method, "params": params})
        try:
            res = peer.request(method, params, timeout=timeout)
            rec.add({"dir": "in", "result_of": method, "result": res})
            return res
        except RpcError as e:
            rec.add({"dir": "in", "error_of": method, "error": {"code": e.code, "message": str(e), "data": getattr(e, "data", None)}})
            return e

    def save(name, obj):
        (out / name).write_text(json.dumps(shrink(name, trim(scrub(obj))), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def save_jsonl(name, start):
        with open(out / name, "w", encoding="utf-8") as f:
            for m in rec.since(start):
                f.write(json.dumps(trim(scrub(m)), ensure_ascii=False) + "\n")

    try:
        init_params = {"clientInfo": {"name": "fleet-probe", "version": "0"}}
        save("initialize.json", {"mode": a.mode, "params": init_params, "result": call("initialize", init_params)})
        rec.add({"dir": "out", "method": "initialized"})
        peer.notify("initialized")

        reads = [
            ("model_list", "model/list", {}),
            ("skills_list", "skills/list", {"cwds": [str(work)]}),
            ("mcp_status", "mcpServerStatus/list", {"detail": "toolsAndAuthOnly"}),
            ("plugin_list", "plugin/list", {"cwds": [str(work)], "marketplaceKinds": ["local"]}),
            ("hooks_list", "hooks/list", {"cwds": [str(work)]}),
            ("config_read", "config/read", {"cwd": str(work)}),
            ("account_read", "account/read", {"refreshToken": False}),
            ("rate_limits", "account/rateLimits/read", {}),
        ]
        for name, method, params in reads:
            res = call(method, params)
            body = {"method": method, "params": params}
            body["error" if isinstance(res, RpcError) else "result"] = (
                {"code": res.code, "message": str(res)} if isinstance(res, RpcError) else res)
            save(f"{name}.json", body)
        if a.skip_turns:
            return 0

        mcp_cfg = {"mcp_servers": {"fleet_probe": {
            "command": sys.executable, "args": [str(ECHO_MCP)],
            "env": {"FLEET_AGENT": "probe-1", "FLEET_ROLE": "worker"}}}}
        if a.mcp_approve:
            mcp_cfg["mcp_servers"]["fleet_probe"]["default_tools_approval_mode"] = "approve"
        scen = set(a.scenarios.split(","))
        ts_params = {"cwd": str(work), "sandbox": "workspace-write", "approvalPolicy": "never", "config": mcp_cfg}
        if a.model:
            ts_params["model"] = a.model
        ts = call("thread/start", ts_params)
        save("thread_start.json", {"params": ts_params, "result": ts})
        thread_id = ts["thread"]["id"] if isinstance(ts, dict) and "thread" in ts else (ts or {}).get("threadId")
        print("THREAD", thread_id, flush=True)

        def text(t):
            return [{"type": "text", "text": t}]

        def turn_id_of(res, start):
            if isinstance(res, dict):
                t = res.get("turn") or {}
                if t.get("id"):
                    return t["id"]
            m = rec.wait_for(lambda m: m.get("method") == "turn/started", start, 30)
            return ((m or {}).get("params") or {}).get("turn", {}).get("id")

        def wait_done(start, timeout=300):
            return rec.wait_for(lambda m: m.get("method") == "turn/completed", start, timeout)

        if "simple" in scen:  # MCP injection: the model calls the injected echo_env tool
            s = rec.mark()
            call("turn/start", {"threadId": thread_id, "effort": a.effort, "model": a.model,
                                "input": text("Call the echo_env tool and reply with its output only.")})
            wait_done(s)
            save_jsonl("turn_simple.jsonl", s)

        if "steer" in scen:  # steer mid-turn, then a stale steer after completion
            s = rec.mark()
            r = call("turn/start", {"threadId": thread_id, "effort": a.effort, "model": a.model, "input": text(
                "Run a shell loop that prints a number every 2 seconds up to 20, then reply DONE.")})
            tid = turn_id_of(r, s)
            rec.wait_for(lambda m: str(m.get("method", "")).startswith("item/commandExecution/outputDelta")
                         or m.get("method") == "item/started", s, 90)
            time.sleep(3)
            call("turn/steer", {"threadId": thread_id, "expectedTurnId": tid,
                                "input": text("Stop now and reply STEERED.")})
            wait_done(s)
            call("turn/steer", {"threadId": thread_id, "expectedTurnId": tid, "input": text("stale steer")})
            time.sleep(2)
            save_jsonl("turn_steer.jsonl", s)

        if "interrupt" in scen:
            s = rec.mark()
            r = call("turn/start", {"threadId": thread_id, "effort": a.effort, "model": a.model, "input": text(
                "Run a shell loop that prints a number every 2 seconds up to 30, then reply DONE.")})
            tid = turn_id_of(r, s)
            time.sleep(6)
            call("turn/interrupt", {"threadId": thread_id, "turnId": tid})
            wait_done(s, 60)
            time.sleep(2)
            save_jsonl("turn_interrupt.jsonl", s)

        if "other" in scen and a.mode == "shared":
            # A second client joins the same thread through the daemon, lists loaded
            # threads and starts a turn; record what the first client sees.
            rec2 = Recorder()
            proc2, peer2 = spawn_peer(argv, stderr_path=out / "stderr-other.log",
                                      on_notification=lambda m, p: rec2.add({"dir": "in", "method": m, "params": p}),
                                      on_request=on_req, framing=framing)
            peer2.start()
            try:
                peer2.request("initialize", {"clientInfo": {"name": "fleet-probe-2", "version": "0"}})
                peer2.notify("initialized")
                save("thread_loaded_list.json", {"method": "thread/loaded/list",
                                                 "result": peer2.request("thread/loaded/list", {})})
                save("thread_resume.json", {"params": {"threadId": thread_id},
                                            "result": peer2.request("thread/resume", {"threadId": thread_id})})
                s = rec.mark()
                s2 = rec2.mark()
                peer2.request("turn/start", {"threadId": thread_id, "effort": a.effort, "model": a.model,
                                             "input": text("Reply with exactly: OTHER-CLIENT")})
                rec2.wait_for(lambda m: m.get("method") == "turn/completed", s2, 180)
                time.sleep(3)
                save_jsonl("other_client_turn.jsonl", s)
                with open(out / "other_client_own.jsonl", "w", encoding="utf-8") as f:
                    for m in rec2.since(s2):
                        f.write(json.dumps(trim(scrub(m)), ensure_ascii=False) + "\n")
            finally:
                peer2.close()
                kill_tree(proc2)

        if a.hold:
            print(f"HOLDING thread {thread_id} for {a.hold}s — type into it from another client now", flush=True)
            s = rec.mark()
            time.sleep(a.hold)
            save_jsonl("hold.jsonl", s)
        return 0
    finally:
        if thread_id and not a.keep_thread and not peer.closed:
            try:  # archiving is reversible (thread/unarchive); it keeps probe threads out of the app's list
                peer.request("thread/archive", {"threadId": thread_id}, timeout=30)
            except RpcError as e:
                print("archive failed:", e, flush=True)
        peer.close()
        kill_tree(proc)
        save_jsonl(f"all-{a.mode}.jsonl", 0)


if __name__ == "__main__":
    sys.exit(main())
