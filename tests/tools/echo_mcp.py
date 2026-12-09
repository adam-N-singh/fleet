#!/usr/bin/env python3
"""Minimal MCP stdio server for the protocol probes.

Exposes one tool, `echo_env`, that returns the FLEET_* identity variables the
server process was started with. The probes inject this server into a Codex
thread / Grok session and ask the model to call it, which shows whether the
injection worked and which identity the worker-side server sees.
"""
import json
import os
import sys

TOOL = {
    "name": "echo_env",
    "description": "Return the FLEET_AGENT and FLEET_ROLE environment variables of this server.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}


def reply(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:  # notification
            continue
        if method == "initialize":
            reply(msg_id, {
                "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "echo-mcp", "version": "0"},
            })
        elif method == "tools/list":
            reply(msg_id, {"tools": [TOOL]})
        elif method == "tools/call":
            env = {k: os.environ.get(k, "") for k in ("FLEET_AGENT", "FLEET_ROLE")}
            reply(msg_id, {"content": [{"type": "text", "text": json.dumps(env)}]})
        elif method == "ping":
            reply(msg_id, {})
        else:
            reply(msg_id, error={"code": -32601, "message": f"unknown method {method}"})


if __name__ == "__main__":
    main()
