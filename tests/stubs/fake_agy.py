"""Fake Antigravity CLI for tests (run as `python fake_agy.py ...`, standard library only).

argv:
  --version                  prints tests/fixtures/antigravity/version.txt (or FAKE_AGY_VERSION)
  usage --json               prints usage.json (or the file named by FAKE_AGY_USAGE)
  mcp list                   prints mcp_list.txt (or the file named by FAKE_AGY_MCP_LIST)
  acp                        newline-delimited JSON-RPC (ACP) on stdio (see FAKE_AGY_NO_ACP)
  conversations clean -y <id>...
                             prints "Deleted <n> conversation(s)" (see FAKE_AGY_CLEAN_LOG and
                             FAKE_AGY_CLEAN_FAIL)

The agent answers from the results recorded in tests/fixtures/antigravity/ (probe_agy_acp.py):

- `initialize` -> initialize.json; `session/new` -> session_new.json; `session/resume` ->
  session_new.json with the requested sessionId; `session/close` -> {}; other methods -> -32601.
- `session/set_config_option`: `model` takes a value of the model option (configs.json[value] is the
  answer, whose thought_level is the model's default, followed by a `config_option_update` with the
  same configOptions); anything else answers -32602 "Unknown model ID: <value>". `thought_level`
  takes a value the current model's thought_level option offers (the answer is the current options
  with that currentValue); otherwise, or when the model has none, -32602 "Invalid params".
- `session/prompt` runs the next scripted prompt (the last one repeats), in this order:
  agent_thought_chunk (step-1); tool_call `call_<n>` (n = this prompt's 1-based number in the
  process); a session/request_permission request awaiting the answer; tool_call_update (completed
  when the answer selected an allow option, else failed); agent_message_chunk "ALL " and "DONE"
  (step-3); usage_update; then the result {stopReason: end_turn, usage}.
- `session/cancel` (a notification) ends the running prompt: tool_call_update failed if its tool is
  still open, then the result {stopReason: cancelled, usage}. With nothing running it is ignored.
- A `session/prompt` sent while one runs makes the running one return end_turn at once (with its
  usage, its tool left as it is); the new prompt then runs its own stream (a steer, as Antigravity does).

FAKE_AGY_SCRIPT=<json file> scripts the prompts:
  {"prompts": [<prompt>, ...]}       one per session/prompt in order; the last repeats
  <prompt> keys, all optional:
    "final": "text"                  replaces "ALL DONE" (still two chunks, split in the middle)
    "hold": true                     after the permission answer, wait for a cancel or a newer
                                     prompt before going on (before this prompt's tool_call_update)
    "no_permission": true            no permission request; the tool completes
    "permission_options": [...]      replaces the options of the permission request
    "error": {"code", "message"}     answer the session/prompt with this error; stream nothing
    "die": true                      exit 3 right after the tool_call

Other env:
  FAKE_AGY_FAIL=<method>      that method answers FAKE_AGY_ERROR (JSON {code, message};
                              default -32000 "<method> failed")
  FAKE_AGY_LOG=<file>         appends every client request ({method, params, cwd}), every
                              notification (the same plus "notification": true) and every answer to a
                              server request ({response, result, error}) as one JSON line
  FAKE_AGY_ENV_LOG=<file>     appends {argv, fleet, auto_update} per `acp` start: the argv after the
                              program, the FLEET_* values, AGY_CLI_DISABLE_AUTO_UPDATE (or null)
  FAKE_AGY_MCP_LIST=<file>    what `mcp list` prints instead of mcp_list.txt
  FAKE_AGY_USAGE=<file>       what `usage --json` prints instead of usage.json
  FAKE_AGY_VERSION=<text>     what `--version` prints instead of version.txt
  FAKE_AGY_NO_ACP=exit|hang   an agy without `acp`: `exit` prints an unknown-command line on stderr and
                              exits 1 at once; `hang` reads nothing and answers nothing (for 30 s)
  FAKE_AGY_CLEAN_LOG=<file>   appends {argv, auto_update} per `conversations clean` call
  FAKE_AGY_CLEAN_FAIL=1       `conversations clean` prints agy's not-found error for its first id on
                              stderr and exits 1
"""
import copy
import itertools
import json
import os
import sys
import threading
import time
from pathlib import Path

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "antigravity"
STEP = 0.002   # pause between streamed updates
WAIT = 15.0    # longest wait for the client (a permission answer, a held prompt's release)
USAGE = {"inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 50, "cachedWriteTokens": 0,
         "thoughtTokens": 7, "totalTokens": 170}
OPTIONS = [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
           {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]
INVALID_PARAMS = {"code": -32602, "message": "Invalid params"}

rin = sys.stdin.buffer
rout = sys.stdout.buffer


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def append_json(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


class Run:
    """One session/prompt being answered."""

    def __init__(self, mid, n, spec, sid):
        self.mid, self.n, self.spec, self.sid = mid, n, spec, sid
        self.cancelled = threading.Event()
        self.superseded = threading.Event()   # a newer prompt came in
        self.done = threading.Event()         # its result has gone out
        self.tool_open = False                # tool_call sent, no tool_call_update yet

    @property
    def call_id(self):
        return f"call_{self.n}"

    def stop(self):
        """How an interruption ends this run, or None."""
        if self.cancelled.is_set():
            return "cancelled"
        return "end_turn" if self.superseded.is_set() else None


class Agent:
    def __init__(self):
        self.log = os.environ.get("FAKE_AGY_LOG")
        self.fail = os.environ.get("FAKE_AGY_FAIL", "")
        err = os.environ.get("FAKE_AGY_ERROR")
        self.fail_error = json.loads(err) if err else None
        path = os.environ.get("FAKE_AGY_SCRIPT")
        self.specs = (json.loads(Path(path).read_text(encoding="utf-8")) if path else {}).get("prompts") or [{}]
        self.new = load("session_new.json")
        self.configs = load("configs.json")
        self.session_id = self.new["sessionId"]
        self.options = copy.deepcopy(self.new["configOptions"])
        self.prompts_seen = 0
        self.running = None
        self.wlock = threading.Lock()
        self.srv_ids = itertools.count(1)
        self.answers = {}   # our request id -> [Event, the client's answer]

    # io
    def send(self, obj):
        with self.wlock:
            rout.write(json.dumps(obj).encode("utf-8") + b"\n")
            rout.flush()

    def record(self, obj):
        if self.log:
            append_json(self.log, {**obj, "cwd": os.getcwd()})

    def result(self, mid, res):
        self.send({"jsonrpc": "2.0", "id": mid, "result": res})

    def error(self, mid, err):
        self.send({"jsonrpc": "2.0", "id": mid, "error": err})

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def update(self, sid, update):
        self.notify("session/update", {"sessionId": sid, "update": update})

    def serve(self):
        for raw in rin:
            raw = raw.strip()
            if not raw:
                continue
            msg = json.loads(raw.decode("utf-8"))
            mid, method = msg.get("id"), msg.get("method")
            if method is None:   # the client's answer to one of our requests
                self.record({"response": mid, "result": msg.get("result"), "error": msg.get("error")})
                slot = self.answers.get(mid)
                if slot:
                    slot[1] = msg
                    slot[0].set()
                continue
            if mid is None:
                self.record({"method": method, "params": msg.get("params"), "notification": True})
                if method == "session/cancel" and self.running is not None:
                    self.running.cancelled.set()
                continue
            self.record({"method": method, "params": msg.get("params")})
            self.handle(mid, method, msg.get("params") or {})

    def handle(self, mid, method, params):
        if method == self.fail:
            self.error(mid, self.fail_error or {"code": -32000, "message": f"{method} failed"})
        elif method == "initialize":
            self.result(mid, load("initialize.json"))
        elif method in ("session/new", "session/resume"):
            self.session_id = params.get("sessionId") if method == "session/resume" else self.new["sessionId"]
            self.options = copy.deepcopy(self.new["configOptions"])
            self.result(mid, {**self.new, "sessionId": self.session_id})
        elif method == "session/close":
            self.result(mid, {})
        elif method == "session/set_config_option":
            self.set_config(mid, params)
        elif method == "session/prompt":
            self.prompt(mid, params)
        else:
            self.error(mid, {"code": -32601, "message": f"no such method: {method}"})

    # settings
    def set_config(self, mid, params):
        cid, value = params.get("configId"), params.get("value")
        opts = {o["id"]: o for o in self.options}
        if cid == "model":
            if value not in self.configs:
                self.error(mid, {"code": -32602, "message": f"Unknown model ID: {value}"})
                return
            self.options = copy.deepcopy(self.configs[value]["configOptions"])
            self.result(mid, copy.deepcopy(self.configs[value]))
            self.update(self.session_id, {"sessionUpdate": "config_option_update",
                                          "configOptions": copy.deepcopy(self.options)})
        elif cid == "thought_level" and "thought_level" in opts \
                and value in [o["value"] for o in opts["thought_level"]["options"]]:
            opts["thought_level"]["currentValue"] = value
            self.result(mid, {"configOptions": copy.deepcopy(self.options)})
        else:
            self.error(mid, INVALID_PARAMS)

    # prompts
    def prompt(self, mid, params):
        self.prompts_seen += 1
        n = self.prompts_seen
        spec = self.specs[min(n - 1, len(self.specs) - 1)]
        if spec.get("error"):
            self.error(mid, spec["error"])
            return
        old = self.running
        if old is not None and not old.done.is_set():   # a steer: the running prompt ends first
            old.superseded.set()
            old.done.wait(WAIT)
        run = self.running = Run(mid, n, spec, params.get("sessionId") or self.session_id)
        threading.Thread(target=self.run_prompt, args=(run,), daemon=True).start()

    def tool(self, run, kind, status):
        self.update(run.sid, {"sessionUpdate": kind, "toolCallId": run.call_id, "name": "call_mcp_tool",
                              "status": status, "kind": "execute", "title": "MCP Tool echo"})

    def ask_permission(self, run):
        """The client's allow/deny decision, or None when the run is interrupted first."""
        options = run.spec.get("permission_options") or OPTIONS
        rid = f"srv-{next(self.srv_ids)}"
        slot = self.answers[rid] = [threading.Event(), None]
        call = {"sessionUpdate": "tool_call", "toolCallId": run.call_id, "name": "call_mcp_tool",
                "status": "pending", "kind": "execute", "title": "MCP Tool echo"}
        self.send({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission",
                   "params": {"sessionId": run.sid, "toolCall": call, "options": options}})
        deadline = time.monotonic() + WAIT
        while not slot[0].is_set() and not run.stop() and time.monotonic() < deadline:
            slot[0].wait(0.01)
        outcome = ((slot[1] or {}).get("result") or {}).get("outcome") or {}
        picked = next((o for o in options if o.get("optionId") == outcome.get("optionId")), {})
        return outcome.get("outcome") == "selected" and str(picked.get("kind", "")).startswith("allow")

    def run_prompt(self, run):
        try:
            ending = self.stream(run)
            if ending == "cancelled" and run.tool_open:
                self.tool(run, "tool_call_update", "failed")
            self.result(run.mid, {"stopReason": ending, "usage": USAGE})
        finally:
            run.done.set()

    def stream(self, run):
        """Send the prompt's updates; return how it ended: end_turn or cancelled."""
        spec = run.spec
        self.update(run.sid, {"sessionUpdate": "agent_thought_chunk",
                              "content": {"type": "text", "text": "Thinking."}, "messageId": "step-1"})
        self.tool(run, "tool_call", "in_progress")
        run.tool_open = True
        if spec.get("die"):
            os._exit(3)
        allowed = True
        if not spec.get("no_permission"):
            allowed = self.ask_permission(run)
        if spec.get("hold"):
            deadline = time.monotonic() + WAIT
            while not run.stop() and time.monotonic() < deadline:
                time.sleep(0.01)
        if run.stop():
            return run.stop()
        self.tool(run, "tool_call_update", "completed" if allowed else "failed")
        run.tool_open = False
        text = spec.get("final", "ALL DONE")
        for chunk in (text[:len(text) // 2], text[len(text) // 2:]):
            if run.stop():
                return run.stop()
            if chunk:
                self.update(run.sid, {"sessionUpdate": "agent_message_chunk",
                                      "content": {"type": "text", "text": chunk}, "messageId": "step-3"})
            time.sleep(STEP)
        self.update(run.sid, {"sessionUpdate": "usage_update", "used": USAGE["totalTokens"], "size": 1048576,
                              "_meta": {"antigravity": {"turnUsage": USAGE}}})
        return "end_turn"


def main(argv):
    if argv == ["--version"]:
        version = os.environ.get("FAKE_AGY_VERSION")
        sys.stdout.buffer.write(version.encode("utf-8") if version else (FIX / "version.txt").read_bytes())
    elif argv == ["usage", "--json"]:
        sys.stdout.buffer.write(Path(os.environ.get("FAKE_AGY_USAGE") or FIX / "usage.json").read_bytes())
    elif argv[:1] == ["acp"] and os.environ.get("FAKE_AGY_NO_ACP") == "hang":
        time.sleep(30)
    elif argv[:1] == ["acp"] and os.environ.get("FAKE_AGY_NO_ACP"):
        print('Error: unknown command "acp" for "agy"', file=sys.stderr)
        return 1
    elif argv == ["mcp", "list"]:
        sys.stdout.buffer.write(Path(os.environ.get("FAKE_AGY_MCP_LIST") or FIX / "mcp_list.txt").read_bytes())
    elif argv[:3] == ["conversations", "clean", "-y"] and len(argv) > 3:
        clean_log = os.environ.get("FAKE_AGY_CLEAN_LOG")
        if clean_log:
            append_json(clean_log, {"argv": argv, "auto_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE")})
        if os.environ.get("FAKE_AGY_CLEAN_FAIL"):
            print(f'Error: conversation "{argv[3]}" not found', file=sys.stderr)
            return 1
        print(f"Deleted {len(argv) - 3} conversation(s), reclaimed 416.0 KB.")
    elif argv[:1] == ["acp"]:
        env_log = os.environ.get("FAKE_AGY_ENV_LOG")
        if env_log:
            append_json(env_log, {"argv": argv, "auto_update": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
                                  "fleet": {k: v for k, v in os.environ.items() if k.upper().startswith("FLEET_")}})
        Agent().serve()
    else:
        print("fake agy: unsupported arguments", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
