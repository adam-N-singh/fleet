"""Fake Codex CLI for inspect tests (run as `python fake_codex_app.py ...`).

`--version` prints a version line. `app-server` speaks line-delimited JSON-RPC
on stdio and answers `initialize` plus the read-only inspection methods with
the results recorded in tests/fixtures/codex_app/*.json. Anything else gets
-32601. Minimal on purpose; later tasks extend it with threads and turns.

FAKE_CODEX_FAIL=<method> makes that one method answer with an error.
"""
import json
import os
import sys
from pathlib import Path

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "codex_app"
METHODS = {
    "initialize": "initialize",
    "model/list": "model_list",
    "config/read": "config_read",
    "account/read": "account_read",
    "account/rateLimits/read": "rate_limits",
    "skills/list": "skills_list",
    "mcpServerStatus/list": "mcp_status",
    "plugin/list": "plugin_list",
    "hooks/list": "hooks_list",
}


def reply(obj):
    sys.stdout.buffer.write(json.dumps(obj).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def serve():
    fail = os.environ.get("FAKE_CODEX_FAIL", "")
    for raw in sys.stdin.buffer:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw.decode("utf-8"))
        mid, method = msg.get("id"), msg.get("method")
        if mid is None or method is None:
            continue  # notifications (`initialized`) and stray responses
        if method == fail:
            reply({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": f"{method} failed"}})
        elif method in METHODS:
            data = json.loads((FIX / f"{METHODS[method]}.json").read_text(encoding="utf-8"))
            reply({"jsonrpc": "2.0", "id": mid, "result": data["result"]})
        else:
            reply({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no such method: {method}"}})


def main(argv):
    if "--version" in argv:
        print("codex-cli 0.165.0")
    elif "app-server" in argv:
        serve()
    else:
        print("fake codex: unsupported arguments", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
