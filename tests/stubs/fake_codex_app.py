"""Fake Codex CLI for tests (run as `python fake_codex_app.py ...`).

argv:
  --version                    prints a version line
  app-server daemon start      exits 0 (FAKE_CODEX_DAEMON=fail: exits 1)
  app-server proxy             JSON-RPC as WebSocket text frames over stdio, after
                               an HTTP Upgrade, like the real proxy to the daemon
                               (FAKE_CODEX_PROXY=fail: exits 1 before the handshake)
  app-server                   line-delimited JSON-RPC on stdio (private mode)

Both servers answer `initialize` and the read-only inspection methods from the
results recorded in tests/fixtures/codex_app/*.json, open threads
(`thread/start`, `thread/resume`) and run turns by replaying the recorded
`turn_*.jsonl` notification streams with this thread's and turn's ids:

- `turn/start` answers at once with the recorded result (a new turn id), then
  replays the turn's fixture. An `"out"` line in the fixture (a `turn/steer` or
  `turn/interrupt` the probe sent) makes the replay wait for that request from
  the client; the recorded `result_of` line answers it at the recorded point.
- `turn/steer` on a turn that isn't active, or with another `expectedTurnId`,
  gets the recorded rejection: -32600 "no active turn to steer".

FAKE_CODEX_SCRIPT=<json file> scripts the turns:
  {"turns": [<turn>, ...],        one per turn/start in order; the last repeats
   "other_client_turn": true,     after the thread opens, replay
                                  other_client_turn.jsonl (a turn another
                                  client started on this thread)
   "other_client_after": N}       ... or replay it right after our Nth turn
                                  completes (the user types into an idle worker)
  <turn> keys, all optional:
    "fixture": "turn_simple.jsonl"   which recording to replay
    "final": "text"                  replaces the final agentMessage text
    "error_info", "error_message"    replace codexErrorInfo / message in the
                                     recording's `error` and failed turn
    "retry_error": {codexErrorInfo, message}
                                     an `error` with willRetry true after
                                     turn/started (informational)
    "approval": "<method>"           a server->client approval request after
                                     turn/started (the answer is logged)
    "stale_steer": true              the turn ends server-side but its
                                     turn/completed is held until a steer has
                                     been rejected as stale (the race)
    "die": true                      exit right after turn/started
    "cut": "systemError" | <method>  end the replay right after the thread's
                                     systemError status change, or after the
                                     first notification of that method: the
                                     turn never completes
    "reject": {code, message}        answer the turn/start with this error
                                     (defaults -32000 "turn/start rejected"); run nothing
  A steer the turn takes replaces the recorded steer text, and the final
  message becomes "STEERED: <text>".

Other env:
  FAKE_CODEX_FAIL=<method>     that one method answers with an error
  FAKE_CODEX_LOG=<file>        appends every client request (and every answer
                               to a server request) as one JSON line
  FAKE_CODEX_ENV_LOG=<file>    appends {argv, names, fleet} per invocation:
                               the env var names and the FLEET_* values
"""
import base64
import hashlib
import itertools
import json
import os
import queue
import struct
import sys
import threading
import time
import uuid
from pathlib import Path

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "codex_app"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
METHODS = {
    "model/list": "model_list",
    "config/read": "config_read",
    "account/read": "account_read",
    "account/rateLimits/read": "rate_limits",
    "skills/list": "skills_list",
    "mcpServerStatus/list": "mcp_status",
    "plugin/list": "plugin_list",
    "hooks/list": "hooks_list",
}
STEP = 0.002   # pause between replayed notifications
WAIT = 15.0    # longest wait for a client request the recording expects
NO_ACTIVE_TURN = {"code": -32600, "message": "no active turn to steer", "data": None}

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


def input_text(params):
    return "".join(i.get("text", "") for i in (params or {}).get("input") or [] if i.get("type") == "text")


# -- transports ----------------------------------------------------------------

def _exact(n):
    buf = b""
    while len(buf) < n:
        chunk = rin.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


class Lines:
    def __init__(self):
        self.wlock = threading.Lock()

    def recv(self):
        while True:
            line = rin.readline()
            if not line:
                return None
            line = line.strip()
            if line:
                return json.loads(line.decode("utf-8"))

    def send(self, obj):
        with self.wlock:
            rout.write(json.dumps(obj).encode("utf-8") + b"\n")
            rout.flush()


class WS:
    """Server side of the proxy's WebSocket over stdio (frames from the client
    are masked, ours are not)."""

    def __init__(self):
        self.wlock = threading.Lock()

    def handshake(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            c = rin.read(1)
            if not c:
                sys.exit(0)
            head += c
        key = ""
        for line in head.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        with self.wlock:
            rout.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Accept: %s\r\n"
                        "x-codex-websocket-max-unfragmented-message-bytes: 16777216\r\n\r\n" % accept).encode())
            rout.flush()

    def _frame(self, opcode, payload):
        n = len(payload)
        if n < 126:
            hdr = struct.pack("!BB", 0x80 | opcode, n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x80 | opcode, 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x80 | opcode, 127, n)
        with self.wlock:
            rout.write(hdr + payload)
            rout.flush()

    def _read_frame(self):
        h = _exact(2)
        if h is None:
            return None
        opcode = h[0] & 0x0F
        masked, n = bool(h[1] & 0x80), h[1] & 0x7F
        if n == 126:
            n = struct.unpack("!H", _exact(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _exact(8))[0]
        mask = _exact(4) if masked else None
        payload = _exact(n) if n else b""
        if payload is None:
            return None
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    def recv(self):
        while True:
            fr = self._read_frame()
            if fr is None:
                return None
            opcode, payload = fr
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self._frame(0xA, payload)
            elif opcode == 0x1:
                return json.loads(payload.decode("utf-8"))

    def send(self, obj):
        self._frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


# -- the app-server ------------------------------------------------------------

class Turn:
    def __init__(self, tid, spec):
        self.id = tid
        self.spec = spec
        self.active = True
        self.requests = queue.Queue()   # turn/steer and turn/interrupt for this turn
        self.rejected = threading.Event()


class Server:
    def __init__(self, transport, mode):
        self.t = transport
        self.mode = mode
        self.log = os.environ.get("FAKE_CODEX_LOG")
        self.fail = os.environ.get("FAKE_CODEX_FAIL", "")
        path = os.environ.get("FAKE_CODEX_SCRIPT")
        self.script = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
        self.turn_specs = self.script.get("turns") or [{}]
        self.turns_started = 0
        self.turns_completed = 0
        self.thread_id = None
        self.cur = None
        self.lock = threading.Lock()
        self.srv_ids = itertools.count(1)

    # io
    def record(self, obj):
        if self.log:
            append_json(self.log, {**obj, "mode": self.mode})

    def result(self, mid, res):
        self.t.send({"jsonrpc": "2.0", "id": mid, "result": res})

    def error(self, mid, err):
        self.t.send({"jsonrpc": "2.0", "id": mid, "error": err})

    def notify(self, method, params):
        self.t.send({"jsonrpc": "2.0", "method": method, "params": params})

    def serve(self):
        while True:
            msg = self.t.recv()
            if msg is None:
                return
            if "method" not in msg:  # the client's answer to one of our requests
                self.record({"response": msg.get("id"), "result": msg.get("result"), "error": msg.get("error")})
                continue
            mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
            if mid is None:
                continue  # `initialized`
            self.record({"method": method, "params": params})
            self.handle(mid, method, params)

    def handle(self, mid, method, params):
        if method == self.fail:
            self.error(mid, {"code": -32000, "message": f"{method} failed"})
        elif method == "initialize":
            self.result(mid, load("private/initialize.json" if self.mode == "private" else "initialize.json")["result"])
        elif method in METHODS:
            self.result(mid, load(f"{METHODS[method]}.json")["result"])
        elif method == "thread/start":
            res = load("thread_start.json")["result"]
            self.thread_id = res["thread"]["id"]
            self.result(mid, res)
            self.after_open()
        elif method == "thread/resume":
            rec = load("thread_resume.json")
            self.thread_id = params.get("threadId") or rec["params"]["threadId"]
            self.result(mid, sub(rec["result"], {rec["params"]["threadId"]: self.thread_id}))
            self.after_open()
        elif method == "turn/start":
            self.start_turn(mid, params)
        elif method in ("turn/steer", "turn/interrupt"):
            self.turn_request(mid, method, params)
        else:
            self.error(mid, {"code": -32601, "message": f"no such method: {method}"})

    # threads and turns
    def after_open(self):
        if self.script.get("other_client_turn"):
            threading.Thread(target=self.replay_other_client, daemon=True).start()

    def replay_other_client(self):
        entries = [e for e in load_jsonl("other_client_turn.jsonl") if e.get("dir") == "in" and e.get("method")]
        subs = {entries[0]["params"]["threadId"]: self.thread_id}
        for e in entries:
            self.notify(e["method"], sub(e["params"], subs))
            time.sleep(STEP)

    def start_turn(self, mid, params):
        spec = self.turn_specs[min(self.turns_started, len(self.turn_specs) - 1)]
        self.turns_started += 1
        if spec.get("reject"):
            err = spec["reject"] if isinstance(spec["reject"], dict) else {}
            self.error(mid, {"code": err.get("code", -32000), "message": err.get("message", "turn/start rejected")})
            return
        entries = load_jsonl(spec.get("fixture", "turn_simple.jsonl"))
        started = next(e for e in entries if e.get("result_of") == "turn/start")
        fx_turn = started["result"]["turn"]["id"]
        tid = str(uuid.uuid4())
        with self.lock:
            if self.cur is not None and self.cur.active:
                self.error(mid, {"code": -32600, "message": "a turn is already active"})
                return
            turn = self.cur = Turn(tid, spec)
        subs = {entries[0]["params"]["threadId"]: params.get("threadId") or self.thread_id, fx_turn: tid}
        self.result(mid, sub(started["result"], subs))
        threading.Thread(target=self.replay, args=(turn, entries, subs), daemon=True).start()

    def turn_request(self, mid, method, params):
        req = {"id": mid, "method": method, "params": params}
        wanted = params.get("expectedTurnId") if method == "turn/steer" else params.get("turnId")
        with self.lock:
            cur = self.cur
            if cur is not None and cur.active and wanted == cur.id:
                cur.requests.put(req)
                return
        if method == "turn/interrupt":
            self.result(mid, {})
            return
        self.error(mid, NO_ACTIVE_TURN)
        if cur is not None and wanted == cur.id:
            cur.rejected.set()

    def wait_request(self, turn, method, aside):
        deadline = time.monotonic() + WAIT
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                req = turn.requests.get(timeout=left)
            except queue.Empty:
                return None
            if req["method"] == method:
                return req
            aside.append(req)  # answered when the turn ends

    def replay(self, turn, entries, subs):
        spec = turn.spec
        final_text = spec.get("final")
        final_id = None
        for e in entries:
            if e.get("method") == "turn/completed":
                msgs = [i for i in e["params"]["turn"].get("items") or [] if i.get("type") == "agentMessage"]
                final_id = msgs[-1]["id"] if msgs else None
        held, aside = {}, []
        delta_sent = completed = stale_waited = False
        for e in entries[1:]:
            if e.get("dir") == "out":
                if completed:
                    break
                req = self.wait_request(turn, e["method"], aside)
                if req is None:
                    continue
                held[e["method"]] = req
                if e["method"] == "turn/steer":
                    text = input_text(req["params"])
                    subs[input_text(e["params"])] = text
                    final_text = f"STEERED: {text}"
                continue
            if "result_of" in e:
                if e["result_of"] in held:
                    self.result(held.pop(e["result_of"])["id"], sub(e["result"], subs))
                continue
            method = e.get("method")
            if not method:
                continue
            params = sub(e["params"], subs)
            if spec.get("error_info") or spec.get("error_message"):
                err = params.get("error") if method == "error" else (
                    params["turn"].get("error") if method == "turn/completed" else None)
                if err:
                    err["codexErrorInfo"] = spec.get("error_info", err.get("codexErrorInfo"))
                    err["message"] = spec.get("error_message", err.get("message"))
            if final_text is not None and final_id:
                if method == "item/agentMessage/delta" and params.get("itemId") == final_id:
                    if delta_sent:
                        continue
                    params["delta"], delta_sent = final_text, True
                elif method == "item/completed" and params["item"].get("id") == final_id:
                    params["item"]["text"] = final_text
                elif method == "turn/completed":
                    for item in params["turn"].get("items") or []:
                        if item.get("id") == final_id:
                            item["text"] = final_text
            idle = method == "thread/status/changed" and params["status"].get("type") == "idle"
            if spec.get("stale_steer") and (idle or method == "turn/completed") and not stale_waited:
                stale_waited = True
                turn.rejected.wait(WAIT)   # hold the news of the turn's end until a steer misses it
            if method == "turn/completed" or (spec.get("stale_steer") and method == "item/completed"
                                              and params["item"].get("id") == final_id):
                with self.lock:
                    turn.active = False    # (stale_steer: over here before the client can know)
                completed = completed or method == "turn/completed"
            self.notify(method, params)
            if method == "turn/started":
                self.on_started(turn, params)
            cut = spec.get("cut")
            if cut and (cut == method or (cut == "systemError" and method == "thread/status/changed"
                                          and params["status"].get("type") == "systemError")):
                break
            time.sleep(STEP)
        with self.lock:
            turn.active = False
            if completed:
                self.turns_completed += 1
                other = self.turns_completed == self.script.get("other_client_after")
            else:
                other = False
        if other:
            threading.Thread(target=self.replay_other_client, daemon=True).start()
        leftovers = aside + list(held.values())
        while not turn.requests.empty():
            leftovers.append(turn.requests.get_nowait())
        for req in leftovers:  # requests the turn never took
            if req["method"] == "turn/interrupt":
                self.result(req["id"], {})
            else:
                self.error(req["id"], NO_ACTIVE_TURN)

    def on_started(self, turn, params):
        spec = turn.spec
        if spec.get("die"):
            os._exit(3)
        if spec.get("retry_error"):
            tmpl = next(e for e in load_jsonl("turn_model_not_found.jsonl") if e.get("method") == "error")["params"]
            err = {**tmpl["error"], **spec["retry_error"]}
            self.notify("error", {**tmpl, "error": err, "willRetry": True,
                                  "threadId": params["threadId"], "turnId": turn.id})
        if spec.get("approval"):
            self.t.send({"jsonrpc": "2.0", "id": f"srv-{next(self.srv_ids)}", "method": spec["approval"], "params": {
                "threadId": params["threadId"], "turnId": turn.id, "itemId": "item-approval-1",
                "startedAtMs": int(time.time() * 1000), "command": "git push", "reason": "fake approval request"}})


def main(argv):
    env_log = os.environ.get("FAKE_CODEX_ENV_LOG")
    if env_log:
        append_json(env_log, {"argv": argv, "names": sorted(os.environ),
                              "fleet": {k: v for k, v in os.environ.items() if k.upper().startswith("FLEET_")}})
    if "--version" in argv:
        print("codex-cli 0.165.0")
        return 0
    if argv[:1] != ["app-server"]:
        print("fake codex: unsupported arguments", file=sys.stderr)
        return 2
    rest = argv[1:]
    if rest[:2] == ["daemon", "start"]:
        if os.environ.get("FAKE_CODEX_DAEMON") == "fail":
            print("fake codex: daemon failed to start", file=sys.stderr)
            return 1
        print("app-server daemon running")
        return 0
    if rest == ["proxy"]:
        if os.environ.get("FAKE_CODEX_PROXY") == "fail":
            print("fake codex: no daemon to proxy to", file=sys.stderr)
            return 1
        ws = WS()
        ws.handshake()
        Server(ws, "shared").serve()
        return 0
    if not rest:
        Server(Lines(), "private").serve()
        return 0
    print("fake codex: unsupported arguments", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
