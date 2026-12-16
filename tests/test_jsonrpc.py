import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from fleetlib import jsonrpc
from fleetlib.jsonrpc import JsonRpcPeer, RpcError, kill_tree, spawn_peer

STUB = Path(__file__).resolve().parent / "stubs" / "echo_rpc.py"


class Harness:
    def __init__(self, tmp_path, *flags, on_request=None, framing="lines"):
        self.notes = []
        self.proc, self.peer = spawn_peer(
            [sys.executable, str(STUB), *flags],
            stderr_path=tmp_path / "logs" / "stub.err",
            on_notification=lambda m, p: self.notes.append((m, p)),
            on_request=on_request,
            framing=framing,
        )

    def stop(self):
        self.peer.close()
        kill_tree(self.proc)


@pytest.fixture
def make(tmp_path):
    made = []

    def _make(*flags, **kw):
        h = Harness(tmp_path, *flags, **kw)
        made.append(h)
        return h

    yield _make
    for h in made:
        h.stop()


def _lines(make, **kw):
    h = make(**kw)
    h.peer.start()
    return h


def _ws(make, *flags, **kw):
    h = make("--websocket", *flags, framing="websocket", **kw)
    h.peer.start()
    return h


def test_request_roundtrip_and_notifications_in_order(make):
    h = _lines(make)
    assert h.peer.request("echo", {"a": 1}, timeout=10) == {"a": 1}
    assert h.notes and h.notes[0][0] == "tick"
    assert not h.peer.closed


def test_error_raises_rpcerror(make):
    h = _lines(make)
    with pytest.raises(RpcError) as ei:
        h.peer.request("fail", timeout=10)
    assert ei.value.code == -32000


def test_server_to_client_request(make):
    h = _lines(make, on_request=lambda m, p: {"answer": m, "got": p})
    res = h.peer.request("ask", {"q": 1}, timeout=10)
    assert res["answer"] == "confirm"


def test_on_request_exception_becomes_internal_error(make):
    def boom(m, p):
        raise RuntimeError("nope")

    h = _lines(make, on_request=boom)
    res = h.peer.request("ask", timeout=10)
    assert res["error"]["code"] == -32603


def test_peer_exit_fails_pending(make):
    h = _lines(make)
    out = {}

    def call():
        try:
            h.peer.request("hang", timeout=30)
        except RpcError as e:
            out["e"] = e

    t = threading.Thread(target=call)
    t.start()
    time.sleep(0.5)
    t0 = time.time()
    h.proc.kill()
    t.join(5)
    assert time.time() - t0 < 2
    assert out["e"].code == -32099
    assert h.peer.closed
    with pytest.raises(RpcError):
        h.peer.request("echo", timeout=1)


def test_on_sent_and_waiting_without_timeout(make):
    # on_sent runs once the request is written, before its answer; timeout=None
    # waits until the answer comes or the peer goes away.
    h = _lines(make)
    order = []
    assert h.peer.request("echo", {"a": 1}, timeout=None, on_sent=lambda: order.append("sent")) == {"a": 1}
    assert order == ["sent"]
    sent, out = threading.Event(), {}

    def call():
        try:
            h.peer.request("hang", timeout=None, on_sent=sent.set)
        except RpcError as e:
            out["e"] = e

    t = threading.Thread(target=call)
    t.start()
    assert sent.wait(10)
    assert t.is_alive()     # still waiting: no timeout
    h.proc.kill()
    t.join(5)
    assert out["e"].code == jsonrpc.PEER_CLOSED


def test_utf8_and_newlines_in_strings(make):
    h = _lines(make)
    s = "ünïcødé\nline2 ✓"
    assert h.peer.request("echo", {"s": s}, timeout=10) == {"s": s}


def test_non_json_lines_go_to_log(make):
    h = _lines(make)
    h.peer.request("noise", timeout=10)
    assert any("not json" in l for l in h.peer.log)


def test_malformed_error_code_does_not_kill_reader(make, monkeypatch):
    crashes = []
    monkeypatch.setattr(threading, "excepthook", lambda a: crashes.append(a))
    h = _lines(make)
    t0 = time.time()
    with pytest.raises(RpcError) as ei:
        h.peer.request("bad_error", timeout=10)
    assert time.time() - t0 < 2
    assert ei.value.code == -32603
    assert h.peer.request("echo", {"a": 2}, timeout=10) == {"a": 2}
    assert not h.peer.closed
    assert crashes == []


def test_absurd_frame_length_shuts_down_and_fails_pending():
    import io
    import struct
    from fleetlib.jsonrpc import JsonRpcPeer
    frame = struct.pack("!BBQ", 0x81, 127, (1 << 63) - 1)
    peer = JsonRpcPeer(io.BytesIO(frame), io.BytesIO(), lambda m, p: None, framing="websocket")
    peer._started = True  # skip handshake; exercise the reader only
    slot = jsonrpc._Pending()
    peer._pending[1] = slot
    peer._read_loop()
    assert peer.closed
    assert slot.event.is_set() and slot.error.code == -32099


# --- websocket ------------------------------------------------------------

def test_websocket_roundtrip(make):
    h = _ws(make)
    assert h.peer.request("echo", {"a": 1}, timeout=10) == {"a": 1}
    assert h.notes and h.notes[0][0] == "tick"
    with pytest.raises(RpcError) as ei:
        h.peer.request("fail", timeout=10)
    assert ei.value.code == -32000


def test_websocket_large_message_64bit_length(make):
    h = _ws(make)
    s = "ü✓x" * 23334  # > 70,000 chars and well over 65,535 bytes
    assert len(s) > 70000
    assert h.peer.request("echo", {"s": s}, timeout=20) == {"s": s}


def test_websocket_fragments_and_ping(make):
    h = _ws(make)
    assert h.peer.request("frag", timeout=10) == "fragmented ✓ message across three frames"
    assert h.peer.request("pong_seen", timeout=10) is True


def test_websocket_server_request(make):
    h = _ws(make, on_request=lambda m, p: {"ok": True})
    assert h.peer.request("ask", timeout=10)["ok"] is True


def test_websocket_bad_handshake_raises(make):
    h = make("--websocket", "--websocket-reject", framing="websocket")
    with pytest.raises(ConnectionError, match="400"):
        h.peer.start()


def test_kill_tree_ends_process(tmp_path):
    # A parent that spawns a child; kill_tree must end the parent promptly.
    code = (
        "import subprocess,sys,time\n"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    t0 = time.time()
    kill_tree(proc, timeout=5)
    assert proc.poll() is not None
    assert time.time() - t0 < 10
    kill_tree(proc)  # idempotent on an exited process
