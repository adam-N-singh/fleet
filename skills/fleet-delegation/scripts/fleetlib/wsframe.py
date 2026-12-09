"""Client side of RFC 6455 WebSocket framing over binary streams (no sockets:
the transport is the stdio of `codex app-server proxy`, which relays raw bytes
to the daemon's WebSocket listener)."""
from __future__ import annotations

import base64
import hashlib
import os
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_HEADER_LINES = 100
MAX_FRAME_BYTES = 1 << 30


def new_key() -> str:
    return base64.b64encode(os.urandom(16)).decode("ascii")


def expected_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


def handshake_request(key: str) -> bytes:
    return (
        "GET / HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode("ascii")


def read_exact(reader, n: int) -> bytes | None:
    """Exactly n bytes, or None on EOF before the first byte; raises
    EOFError on a stream that ends mid-read."""
    buf = bytearray()
    while len(buf) < n:
        chunk = reader.read(n - len(buf))
        if not chunk:
            if not buf:
                return None
            raise EOFError("stream ended mid-frame")
        buf += chunk
    return bytes(buf)


def check_handshake_response(reader, key: str) -> None:
    """Read the HTTP response head and verify 101 (+ accept, when present).
    Raises ConnectionError carrying the status line otherwise."""
    status = reader.readline()
    if not status:
        raise ConnectionError("websocket handshake failed: connection closed before a response")
    status_line = status.decode("latin-1").strip()
    headers: dict[str, str] = {}
    for _ in range(MAX_HEADER_LINES):
        line = reader.readline()
        if not line:
            raise ConnectionError(f"websocket handshake failed: truncated response ({status_line})")
        text = line.decode("latin-1").strip()
        if not text:
            break
        k, _, v = text.partition(":")
        headers[k.strip().lower()] = v.strip()
    else:
        raise ConnectionError(f"websocket handshake failed: header block too long ({status_line})")
    parts = status_line.split(None, 2)
    if len(parts) < 2 or parts[1] != "101":
        raise ConnectionError(f"websocket handshake failed: {status_line}")
    accept = headers.get("sec-websocket-accept")
    if accept is not None and accept != expected_accept(key):
        raise ConnectionError(f"websocket handshake failed: bad Sec-WebSocket-Accept ({status_line})")


def encode_frame(opcode: int, payload: bytes, *, fin: bool = True, mask: bool = True) -> bytes:
    n = len(payload)
    b0 = (0x80 if fin else 0) | opcode
    mbit = 0x80 if mask else 0
    if n < 126:
        head = struct.pack("!BB", b0, mbit | n)
    elif n < 65536:
        head = struct.pack("!BBH", b0, mbit | 126, n)
    else:
        head = struct.pack("!BBQ", b0, mbit | 127, n)
    if not mask:
        return head + payload
    key = os.urandom(4)
    # XOR via big ints: orders of magnitude faster than a per-byte loop.
    if n:
        pad = (key * (n // 4 + 1))[:n]
        payload = (int.from_bytes(payload, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")
    return head + key + payload


def read_frame(reader) -> tuple[bool, int, bytes] | None:
    """One frame as (fin, opcode, payload), or None on clean EOF."""
    h = read_exact(reader, 2)
    if h is None:
        return None
    fin, opcode = bool(h[0] & 0x80), h[0] & 0x0F
    masked, n = bool(h[1] & 0x80), h[1] & 0x7F
    if n == 126:
        n = struct.unpack("!H", read_exact_or_eof(reader, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", read_exact_or_eof(reader, 8))[0]
    if n > MAX_FRAME_BYTES:
        raise ValueError(f"websocket frame too large ({n} bytes)")
    key = read_exact_or_eof(reader, 4) if masked else None
    payload = read_exact_or_eof(reader, n) if n else b""
    if key and n:
        pad = (key * (n // 4 + 1))[:n]
        payload = (int.from_bytes(payload, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")
    return fin, opcode, payload


def read_exact_or_eof(reader, n: int) -> bytes:
    data = read_exact(reader, n)
    if data is None:
        raise EOFError("stream ended mid-frame")
    return data
