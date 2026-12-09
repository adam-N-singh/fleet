"""Fake Grok CLI for inspect tests (run as `python fake_acp_agent.py ...`).

`--version` prints a version line; `inspect`, `models`, `whoami` and `usage`
print the recorded text from tests/fixtures/grok/. `agent ... stdio` speaks
line-delimited JSON-RPC (ACP) on stdio and answers `initialize`, `session/new`
and `session/close` from the recorded results. Minimal on purpose; later tasks
extend it with prompts and permissions.

FAKE_ACP_LOG=<file> appends every request received as one JSON line, so tests
can check what the client asked for (session cwd, MCP servers).
"""
import json
import os
import sys
from pathlib import Path

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "grok"


def reply(obj):
    sys.stdout.buffer.write(json.dumps(obj).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def serve():
    log = os.environ.get("FAKE_ACP_LOG")
    for raw in sys.stdin.buffer:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw.decode("utf-8"))
        mid, method = msg.get("id"), msg.get("method")
        if mid is None or method is None:
            continue
        if log:
            with open(log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"method": method, "params": msg.get("params"), "cwd": os.getcwd()}) + "\n")
        if method == "initialize":
            result = json.loads((FIX / "initialize.json").read_text(encoding="utf-8"))["result"]
        elif method == "session/new":
            result = json.loads((FIX / "session_new.json").read_text(encoding="utf-8"))["result"]
        elif method == "session/close":
            result = {"_meta": {"x.ai/closeOutcome": "closed"}}
        else:
            reply({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no such method: {method}"}})
            continue
        reply({"jsonrpc": "2.0", "id": mid, "result": result})


def main(argv):
    if "--version" in argv:
        print("grok 2.0.15")
    elif argv and argv[0] in ("inspect", "models", "whoami", "usage"):
        sys.stdout.buffer.write((FIX / f"{argv[0]}.txt").read_bytes())
    elif argv and argv[0] == "agent" and "stdio" in argv:
        serve()
    else:
        print("fake grok: unsupported arguments", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
