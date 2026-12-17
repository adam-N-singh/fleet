#!/usr/bin/env python3
"""Record Antigravity's `agy` fixtures on this machine (Task 3). Sends no prompt, so it
uses no model quota.

  probe_agy_acp.py --out tests/fixtures/antigravity [--agy PATH]

--agy is the argv prefix to run (default: paths.cli_argv("agy")). In a temporary folder, with
AGY_CLI_DISABLE_AUTO_UPDATE=true, it runs `agy --version`, `agy usage --json` and `agy acp`,
and over ACP sends `initialize` (drivers.acp.INITIALIZE), `session/new` {cwd, mcpServers: []},
`session/set_config_option` model=<id> for every model option, then `session/close`. Writes:

  version.txt       stdout of `agy --version`
  usage.json        stdout of `agy usage --json`
  initialize.json   the result of initialize
  session_new.json  the result of session/new
  configs.json      {"<model id>": <result of set_config_option model=id>}

Everything is scrubbed first (scrub() below): emails -> <EMAIL>, the temporary folder -> <CWD>,
the home folder -> <HOME> (both slash styles, JSON-escaped too). `agy mcp list` is not recorded:
tests/fixtures/antigravity/mcp_list.txt is written by hand with one neutral row, because the real
output lists the user's own servers.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "skills" / "fleet-delegation" / "scripts"))

from fleetlib.drivers.acp import INITIALIZE  # noqa: E402
from fleetlib.jsonrpc import RpcError, kill_tree, spawn_peer  # noqa: E402
from fleetlib.paths import cli_argv  # noqa: E402

EMAIL = re.compile(r"[\w.%+-]+@[\w-]+\.[\w.-]+")


def variants(path):
    """A folder's spellings in text: as is, with forward slashes, and JSON-escaped."""
    p = str(path)
    return {p, p.replace("\\", "/"), p.replace("\\", "\\\\")}


def make_scrub(*folders):
    """scrub(text): each (folder, placeholder) pair replaces every spelling of the folder,
    longest first, case-insensitively; then emails."""
    pairs = sorted(((v, tag) for folder, tag in folders for v in variants(folder)),
                   key=lambda p: len(p[0]), reverse=True)
    rules = [(re.compile(re.escape(v), re.I), tag) for v, tag in pairs]

    def scrub(text):
        for rx, tag in rules:
            text = rx.sub(tag, text)
        return EMAIL.sub("<EMAIL>", text)
    return scrub


def refuse(method, params):
    raise RpcError(-32601, f"probe does not handle {method}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--agy", help="argv prefix of agy as a JSON array or one path (default: cli_argv('agy'))")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    if a.agy:
        agy = json.loads(a.agy) if a.agy.lstrip().startswith("[") else [a.agy]
    else:
        agy = cli_argv("agy")

    work = Path(tempfile.mkdtemp(prefix="fleet-agy-probe-"))
    scrub = make_scrub((work, "<CWD>"), (Path.home(), "<HOME>"))
    env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="true")

    def save_text(name, text):
        (out / name).write_text(scrub(text), encoding="utf-8", newline="")

    def save_json(name, obj):
        save_text(name, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")

    try:
        for name, args in (("version.txt", ["--version"]), ("usage.json", ["usage", "--json"])):
            r = subprocess.run(agy + args, cwd=work, env=env, capture_output=True, timeout=120)
            save_text(name, r.stdout.decode("utf-8", "replace"))
            print(name, "rc", r.returncode, flush=True)
            if r.returncode:
                return 1

        proc, peer = spawn_peer(agy + ["acp"], cwd=work, env=env, stderr_path=work / "agy-acp.err",
                                on_notification=lambda method, params: None,
                                on_request=refuse,
                                framing="lines")
        peer.start()
        sid = None
        try:
            init = peer.request("initialize", INITIALIZE, timeout=120)
            save_json("initialize.json", init)
            new = peer.request("session/new", {"cwd": str(work), "mcpServers": []}, timeout=180)
            save_json("session_new.json", new)
            sid = new["sessionId"]
            model = next(o for o in new["configOptions"] if o["id"] == "model")
            configs = {}
            for opt in model["options"]:
                configs[opt["value"]] = peer.request(
                    "session/set_config_option",
                    {"sessionId": sid, "configId": "model", "value": opt["value"]}, timeout=60)
            save_json("configs.json", configs)
            print("models", len(configs), flush=True)
            peer.request("session/close", {"sessionId": sid}, timeout=30)
            sid = None
        finally:
            if sid:
                try:
                    peer.request("session/close", {"sessionId": sid}, timeout=20)
                except (RpcError, TimeoutError):
                    pass
            peer.close()
            kill_tree(proc)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
