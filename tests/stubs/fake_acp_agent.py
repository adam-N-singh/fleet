"""Fake Grok CLI for tests (run as `python fake_acp_agent.py ...`).

argv:
  --version                          prints a version line
  inspect | models | whoami | usage  print the recorded text from tests/fixtures/grok/
  agent [--leader|--no-leader] stdio line-delimited JSON-RPC (ACP) on stdio

The agent answers `initialize`, `session/new`, `session/resume`, `session/close`
and `session/set_config_option` from the results recorded in
tests/fixtures/grok/, and runs prompts by replaying the recorded
`prompt_*.jsonl` streams with this session's and prompt's ids:

- Each `session/prompt` gets a new prompt id. One prompt runs at a time; one
  sent while another runs is queued and runs right after it (finding #3).
  `_x.ai/queue/changed` reports the queue in the recorded shapes: running id
  only for a prompt started from idle, the entry (id, text) for a queued one,
  and running id plus runningText when a queued prompt starts.
- A prompt's stream is one segment of a recording: the lines up to and
  including a `session/prompt` result. An "out" `session/prompt` line inside it
  waits for the client's next prompt; an "out" `session/cancel` line waits for
  the client's cancel. A recorded `session/request_permission` is sent to the
  client and its answer awaited (and logged).
- `session/cancel` (a notification) ends the running prompt with the recorded
  cancelled ending (prompt_cancel.jsonl): turn_completed stop_reason
  "cancelled", prompt_complete, then the result {stopReason: "cancelled"}.
- `session/set_config_option`: `model` takes a recorded model id (the effort
  stays if the new model offers it, else becomes its default); `reasoning_effort`
  takes one of the current model's recorded efforts. Anything else answers
  -32602 "Invalid params" (finding #4).

FAKE_ACP_SCRIPT=<json file> scripts the prompts:
  {"prompts": [<prompt>, ...],        one per session/prompt in order; the last repeats
   "other_client_turn": true | "<text>",
                                      after the session opens, run a prompt the client
                                      never sent (prompt_simple.jsonl, final text
                                      "OTHER-CLIENT"), announced with runningText when
                                      a text is given, with its id only otherwise
   "other_client_quiet": true,        ... and with no `_x.ai/queue/changed` at all
   "other_client_unfinished": true}   ... and without its turn_completed and prompt_complete
                                      (only the queue going empty says it ended)
  <prompt> keys, all optional:
    "fixture": "prompt_simple.jsonl"   which recording to replay
    "segment": 0                       which of its prompts (prompt_midturn.jsonl has two)
    "final": "text"                    replaces the final agent message text
    "permission_options": [...]        replaces the options of the recorded permission request
    "error": {"code", "message"}       answer the session/prompt with this error; run nothing
    "fail": {"code", "message"}        queue it like any prompt, and answer it with this
                                       error when it comes to run (after the one before it)
    "die": true                        exit right after the prompt starts

Other env:
  FAKE_ACP_LEADER=fail        `agent --leader` exits 1 at once (no usable leader)
  FAKE_ACP_LEADER=<method>    with `--leader`, that method answers an error
  FAKE_ACP_FAIL=<method>      that method answers FAKE_ACP_ERROR (JSON {code, message};
                              default -32000 "<method> failed")
  FAKE_ACP_LOG=<file>         appends every client request ({method, params, cwd, mode}),
                              every notification (the same plus "notification": true) and
                              every answer to a server request ({response, result, error})
                              as one JSON line
  FAKE_ACP_ONESHOT=<json>     `grok -p <text> -m <model>` (the one-shot CLI) prints {"stdout", "stderr"}
                              (default nothing), spawns a {"grandchild"} sleeper holding its stdout, sleeps {"sleep"} seconds first and exits {"code"} (0)
  FAKE_ACP_ONESHOT_LOG=<file> appends {argv, cwd} per one-shot run
  FAKE_ACP_ENV_LOG=<file>     appends {argv, names, fleet} per `agent` invocation: the env
                              var names and the FLEET_* values
"""
import copy
import itertools
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "grok"
STEP = 0.002   # pause between replayed notifications
WAIT = 15.0    # longest wait for a client message the recording expects
INVALID_PARAMS = {"code": -32602, "message": "Invalid params"}
OTHER_TEXT = "Reply with exactly: OTHER-CLIENT"

rin = sys.stdin.buffer
rout = sys.stdout.buffer


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def load_jsonl(name):
    return [json.loads(line) for line in (FIX / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def append_json(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def sub(obj, subs):
    """obj with every occurrence of each key string replaced by its value."""
    text = json.dumps(obj, ensure_ascii=False)
    for old, new in subs.items():
        text = text.replace(json.dumps(old, ensure_ascii=False)[1:-1], json.dumps(new, ensure_ascii=False)[1:-1])
    return json.loads(text)


def segments(name):
    """A recording split into one list per prompt, each ending with its result."""
    segs, cur = [], []
    for e in load_jsonl(name):
        cur.append(e)
        if e.get("result_of") == "session/prompt":
            segs.append(cur)
            cur = []
    return segs


def is_chunk(e):
    return (e.get("method") == "session/update"
            and (e["params"].get("update") or {}).get("sessionUpdate") == "agent_message_chunk")


def final_run(entries):
    """Indices of the last run of agent_message_chunk lines (the final message)."""
    idx = [i for i, e in enumerate(entries) if is_chunk(e)]
    if not idx:
        return []
    run = [idx[-1]]
    while run[0] - 1 >= 0 and is_chunk(entries[run[0] - 1]):
        run.insert(0, run[0] - 1)
    return run


def prompt_text(params):
    return "".join(i.get("text", "") for i in (params or {}).get("prompt") or [] if i.get("type") == "text")


REC_SESSION = load("session_new.json")["result"]["sessionId"]


class Turn:
    def __init__(self, mid, text, spec, *, client=True):
        self.mid = mid                  # the session/prompt to answer (None: another client's)
        self.pid = str(uuid.uuid4())
        self.text = text
        self.spec = spec
        self.client = client
        self.queued = False             # sent while another prompt ran or waited
        self.cancelled = threading.Event()
        self.ended = False              # its turn_completed has gone out


class Agent:
    def __init__(self, mode):
        self.mode = mode
        self.log = os.environ.get("FAKE_ACP_LOG")
        self.fail = os.environ.get("FAKE_ACP_FAIL", "")
        err = os.environ.get("FAKE_ACP_ERROR")
        self.fail_error = json.loads(err) if err else None
        leader = os.environ.get("FAKE_ACP_LEADER", "")
        self.leader_fail = leader if mode == "shared" and leader != "fail" else ""
        path = os.environ.get("FAKE_ACP_SCRIPT")
        self.script = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
        self.specs = self.script.get("prompts") or [{}]
        self.prompts_seen = 0
        new = load("session_new.json")["result"]
        self.models = {m["modelId"]: m for m in new["models"]["availableModels"]}
        self.model = new["models"]["currentModelId"]
        self.effort = next(o["currentValue"] for o in new["configOptions"] if o["id"] == "reasoning_effort")
        self.session_id = None
        self.wlock = threading.Lock()
        self.lock = threading.Condition()
        self.pending = []       # turns waiting to run
        self.running = None     # the turn running now
        self.runner = None
        self.srv_ids = itertools.count(1)
        self.answers = {}       # our request id -> [Event, the client's answer]

    # io
    def send(self, obj):
        with self.wlock:
            rout.write(json.dumps(obj).encode("utf-8") + b"\n")
            rout.flush()

    def record(self, obj):
        if self.log:
            append_json(self.log, {**obj, "cwd": os.getcwd(), "mode": self.mode})

    def result(self, mid, res):
        self.send({"jsonrpc": "2.0", "id": mid, "result": res})

    def error(self, mid, err):
        self.send({"jsonrpc": "2.0", "id": mid, "error": err})

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def ask(self, method, params):
        rid = f"srv-{next(self.srv_ids)}"
        slot = self.answers[rid] = [threading.Event(), None]
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        slot[0].wait(WAIT)

    def serve(self):
        for raw in rin:
            raw = raw.strip()
            if not raw:
                continue
            msg = json.loads(raw.decode("utf-8"))
            mid, method = msg.get("id"), msg.get("method")
            if method is None:  # the client's answer to one of our requests
                self.record({"response": mid, "result": msg.get("result"), "error": msg.get("error")})
                slot = self.answers.get(mid)
                if slot:
                    slot[1] = msg
                    slot[0].set()
                continue
            if mid is None:
                self.record({"method": method, "params": msg.get("params"), "notification": True})
                if method == "session/cancel":
                    self.cancel()
                continue
            self.record({"method": method, "params": msg.get("params")})
            self.handle(mid, method, msg.get("params") or {})

    def handle(self, mid, method, params):
        if method == self.fail:
            self.error(mid, self.fail_error or {"code": -32000, "message": f"{method} failed"})
        elif method == self.leader_fail:
            self.error(mid, {"code": -32000, "message": f"leader: {method} failed"})
        elif method == "initialize":
            self.result(mid, load("initialize_leader.json" if self.mode == "shared" else "initialize.json")["result"])
        elif method == "session/new":
            res = load("session_new.json")["result"]
            self.session_id = res["sessionId"]
            self.result(mid, res)
            self.after_open()
        elif method == "session/resume":
            self.session_id = params.get("sessionId")
            res = next(e["result"] for e in load_jsonl("resume.jsonl") if e.get("result_of") == "session/resume")
            self.result(mid, sub(res, {REC_SESSION: self.session_id}))
            self.after_open()
        elif method == "session/close":
            self.result(mid, {"_meta": {"x.ai/closeOutcome": "closed"}})
        elif method == "session/set_config_option":
            self.set_config(mid, params)
        elif method == "session/prompt":
            self.prompt(mid, params)
        else:
            self.error(mid, {"code": -32601, "message": f"no such method: {method}"})

    # settings
    def efforts(self, model):
        return [e["value"] for e in self.models[model].get("_meta", {}).get("reasoningEfforts") or []]

    def set_config(self, mid, params):
        cid, value = params.get("configId"), params.get("value")
        if cid == "model" and value in self.models:
            self.model = value
            if self.effort not in self.efforts(value):
                self.effort = next((e["value"] for e in self.models[value]["_meta"].get("reasoningEfforts") or []
                                    if e.get("default")), None)
        elif cid == "reasoning_effort" and value in self.efforts(self.model):
            self.effort = value
        else:
            self.error(mid, INVALID_PARAMS)
            return
        res = copy.deepcopy(load("set_model.json")["effort_result"])
        for opt in res["configOptions"]:
            if opt["id"] == "model":
                opt["currentValue"] = self.model
            elif opt["id"] == "reasoning_effort":
                opt["currentValue"] = self.effort
        self.result(mid, res)

    # prompts
    def after_open(self):
        other = self.script.get("other_client_turn")
        if other:
            text = other if isinstance(other, str) else OTHER_TEXT
            turn = Turn(None, text, {"final": "OTHER-CLIENT"}, client=False)
            turn.queued = isinstance(other, str)   # announce it with its text
            self.enqueue(turn)

    def prompt(self, mid, params):
        spec = self.specs[min(self.prompts_seen, len(self.specs) - 1)]
        self.prompts_seen += 1
        if spec.get("error"):
            self.error(mid, spec["error"])
            return
        self.enqueue(Turn(mid, prompt_text(params), spec))

    def quiet(self, turn):
        return not turn.client and self.script.get("other_client_quiet")

    def queue_changed(self, *, running=True, text=False):
        """Report the queue (call with self.lock held)."""
        p = {"sessionId": self.session_id,
             "entries": [{"id": t.pid, "version": 0, "kind": "prompt", "text": t.text, "position": i}
                         for i, t in enumerate(self.pending)]}
        if running and self.running is not None:
            p["runningPromptId"] = self.running.pid
            if text:
                p["runningText"] = self.running.text
            p["runningKind"] = "prompt"
        self.notify("_x.ai/queue/changed", p)

    def enqueue(self, turn):
        with self.lock:
            if self.running is not None or self.pending:
                turn.queued = True
            self.pending.append(turn)
            if self.running is not None:
                self.queue_changed()
            self.lock.notify_all()
            if self.runner is None:
                self.runner = threading.Thread(target=self.run_loop, daemon=True)
                self.runner.start()

    def cancel(self):
        with self.lock:
            turn = self.running
        if turn is not None:
            turn.cancelled.set()

    def run_loop(self):
        while True:
            with self.lock:
                while not self.pending:
                    self.lock.wait()
                turn = self.pending.pop(0)
                self.running = turn
                if not self.quiet(turn):
                    if turn.queued:
                        self.queue_changed(text=True)
                    self.queue_changed()
            if turn.spec.get("die"):
                os._exit(3)
            if turn.spec.get("fail"):
                with self.lock:
                    self.running = None
                self.error(turn.mid, turn.spec["fail"])
                continue
            try:
                self.replay(turn)
            finally:
                with self.lock:
                    self.running = None

    def wait_for(self, cond):
        deadline = time.monotonic() + WAIT
        while not cond() and time.monotonic() < deadline:
            time.sleep(0.01)

    def replay(self, turn):
        spec = turn.spec
        entries = segments(spec.get("fixture", "prompt_simple.jsonl"))[spec.get("segment", 0)]
        result = entries[-1]["result"]
        subs = {REC_SESSION: self.session_id, result["_meta"]["promptId"]: turn.pid}
        run = final_run(entries) if "final" in spec else []
        for i, e in enumerate(entries[:-1]):
            if turn.cancelled.is_set() and not turn.ended:
                self.end_cancelled(turn)
                return
            if e.get("dir") == "out":
                if i > 0 and e.get("method") == "session/prompt":
                    self.wait_for(lambda: self.pending or turn.cancelled.is_set())
                elif e.get("method") == "session/cancel":
                    self.wait_for(turn.cancelled.is_set)
                continue
            if i in run[1:]:
                continue
            if e.get("server_request"):
                if turn.client:
                    params = sub(e["params"], subs)
                    if e["server_request"] == "session/request_permission" and "permission_options" in spec:
                        params["options"] = spec["permission_options"]
                    self.ask(e["server_request"], params)
                continue
            method = e.get("method")
            if not method or method == "_x.ai/queue/changed":
                continue
            if not turn.client and self.script.get("other_client_unfinished") and (
                    method == "_x.ai/session/prompt_complete"
                    or (e["params"].get("update") or {}).get("sessionUpdate") == "turn_completed"):
                continue
            params = sub(e["params"], subs)
            if run and i == run[0]:
                params["update"]["content"]["text"] = spec["final"]
            self.notify(method, params)
            if (params.get("update") or {}).get("sessionUpdate") == "turn_completed":
                turn.ended = True
            time.sleep(STEP)
        self.finish(turn, sub(result, subs))

    def end_cancelled(self, turn):
        """The recorded ending of a cancelled prompt (prompt_cancel.jsonl)."""
        entries = segments("prompt_cancel.jsonl")[0]
        result = entries[-1]["result"]
        subs = {REC_SESSION: self.session_id, result["_meta"]["promptId"]: turn.pid}
        at = next(i for i, e in enumerate(entries) if e.get("method") == "session/cancel")
        for e in entries[at + 1:-1]:
            if e.get("method") and e["method"] != "_x.ai/queue/changed":
                self.notify(e["method"], sub(e["params"], subs))
        turn.ended = True
        self.finish(turn, sub(result, subs))

    def finish(self, turn, result):
        with self.lock:
            if not self.quiet(turn):
                self.queue_changed(running=False)
        if turn.mid is not None:
            self.result(turn.mid, result)


def main(argv):
    if "--version" in argv:
        print("grok 2.0.15")
    elif "-p" in argv:   # the one-shot CLI: the pilot's plan probe
        log = os.environ.get("FAKE_ACP_ONESHOT_LOG")
        if log:
            append_json(log, {"argv": argv, "cwd": os.getcwd()})
        spec = json.loads(os.environ.get("FAKE_ACP_ONESHOT") or "{}")
        if spec.get("grandchild"):   # a child that inherits stdout/stderr and outlives the CLI's kill
            subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({spec['grandchild']})"])
        time.sleep(spec.get("sleep", 0))
        sys.stdout.write(spec.get("stdout", ""))
        sys.stderr.write(spec.get("stderr", ""))
        return spec.get("code", 0)
    elif argv and argv[0] in ("inspect", "models", "whoami", "usage"):
        sys.stdout.buffer.write((FIX / f"{argv[0]}.txt").read_bytes())
    elif argv and argv[0] == "agent" and "stdio" in argv:
        env_log = os.environ.get("FAKE_ACP_ENV_LOG")
        if env_log:
            append_json(env_log, {"argv": argv, "names": sorted(os.environ),
                                  "fleet": {k: v for k, v in os.environ.items() if k.upper().startswith("FLEET_")}})
        leader = "--leader" in argv
        if leader and os.environ.get("FAKE_ACP_LEADER") == "fail":
            print("fake grok: no leader to attach to", file=sys.stderr)
            return 1
        Agent("shared" if leader else "private").serve()
    else:
        print("fake grok: unsupported arguments", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
