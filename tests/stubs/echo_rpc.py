"""Stub JSON-RPC server over stdio for the fleetlib peer tests.

Methods: echo (emits a `tick` notification first, answers with params), fail
(error -32000), ask (server->client request `confirm`, returns the client's
answer), hang (never answers), noise (writes a non-JSON line first), frag
(answers as a 3-fragment text message after pinging the client),
pong_seen (whether the pong for the last ping came back).

Default transport is one JSON object per line. `--websocket` makes it a
WebSocket server over stdio (client frames masked, server frames unmasked);
`--websocket-reject` answers the Upgrade with HTTP 400.
"""
import base64
import hashlib
import json
import struct
import sys

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
rin = sys.stdin.buffer
rout = sys.stdout.buffer


def _exact(n):
    buf = b""
    while len(buf) < n:
        chunk = rin.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


class Lines:
    pong_seen = False

    def recv(self):
        while True:
            line = rin.readline()
            if not line:
                return None
            line = line.strip()
            if line:
                return json.loads(line.decode("utf-8"))

    def send(self, obj):
        rout.write(json.dumps(obj).encode("utf-8") + b"\n")
        rout.flush()

    def send_raw_line(self, text):
        rout.write(text.encode("utf-8") + b"\n")
        rout.flush()

    def frag(self, obj):
        self.send(obj)

    def ping_and_wait(self):
        pass


class WS:
    def __init__(self):
        self.pong_seen = False

    def handshake(self, reject):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            c = rin.read(1)
            if not c:
                sys.exit(0)
            head += c
        if reject:
            rout.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            rout.flush()
            sys.exit(0)
        key = None
        for line in head.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        rout.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        rout.flush()

    def _frame(self, opcode, payload, fin=True):
        b0 = (0x80 if fin else 0) | opcode
        n = len(payload)
        if n < 126:
            hdr = struct.pack("!BB", b0, n)
        elif n < 65536:
            hdr = struct.pack("!BBH", b0, 126, n)
        else:
            hdr = struct.pack("!BBQ", b0, 127, n)
        rout.write(hdr + payload)
        rout.flush()

    def _read_frame(self):
        h = _exact(2)
        if h is None:
            return None
        fin, opcode = bool(h[0] & 0x80), h[0] & 0x0F
        masked, n = bool(h[1] & 0x80), h[1] & 0x7F
        if n == 126:
            n = struct.unpack("!H", _exact(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", _exact(8))[0]
        mask = _exact(4) if masked else None
        payload = _exact(n) if n else b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv(self):
        while True:
            fr = self._read_frame()
            if fr is None:
                return None
            fin, opcode, payload = fr
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self._frame(0xA, payload)
            elif opcode == 0xA:
                self.pong_seen = True
            elif opcode == 0x1:
                return json.loads(payload.decode("utf-8"))

    def send(self, obj):
        self._frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def send_raw_line(self, text):
        self._frame(0x1, text.encode("utf-8"))

    def ping_and_wait(self):
        self.pong_seen = False
        self._frame(0x9, b"ping-payload")
        fr = self._read_frame()
        self.pong_seen = bool(fr and fr[1] == 0xA and fr[2] == b"ping-payload")

    def frag(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        a, b = len(data) // 3, 2 * len(data) // 3
        self._frame(0x1, data[:a], fin=False)
        self._frame(0x0, data[a:b], fin=False)
        self._frame(0x0, data[b:], fin=True)


def main():
    ws = "--websocket" in sys.argv
    t = WS() if ws else Lines()
    if ws:
        t.handshake("--websocket-reject" in sys.argv)
    while True:
        msg = t.recv()
        if msg is None:
            return
        if "method" not in msg:
            continue  # stray response
        mid, method, params = msg.get("id"), msg["method"], msg.get("params")
        if method == "echo":
            t.send({"jsonrpc": "2.0", "method": "tick", "params": {}})
            t.send({"jsonrpc": "2.0", "id": mid, "result": params})
        elif method == "fail":
            t.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "boom", "data": {"x": 1}}})
        elif method == "ask":
            t.send({"jsonrpc": "2.0", "id": "srv-1", "method": "confirm", "params": {"what": "go"}})
            resp = t.recv()
            result = resp.get("result", {"error": resp.get("error")}) if resp else None
            t.send({"jsonrpc": "2.0", "id": mid, "result": result})
        elif method == "bad_error":
            t.send({"jsonrpc": "2.0", "id": mid, "error": {"code": None, "message": "x"}})
        elif method == "hang":
            continue
        elif method == "noise":
            t.send_raw_line("this is not json")
            t.send({"jsonrpc": "2.0", "id": mid, "result": True})
        elif method == "frag":
            t.ping_and_wait()
            t.frag({"jsonrpc": "2.0", "id": mid, "result": "fragmented ✓ message across three frames"})
        elif method == "pong_seen":
            t.send({"jsonrpc": "2.0", "id": mid, "result": bool(t.pong_seen)})
        elif mid is not None:
            t.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no such method"}})


main()
