"""Normalized per-worker event log (events.jsonl): one JSON object per line."""
from __future__ import annotations

import json
import time
from pathlib import Path

EVENT_TYPES = ("session", "turn_started", "turn_completed", "agent_message", "tool",
               "usage", "error", "user_turn", "delivered", "held", "system")


class EventLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def emit(self, type: str, text: str = "", **data) -> dict:
        if type not in EVENT_TYPES:
            raise ValueError(f"unknown event type {type!r}")
        ev = {"ts": time.time(), "type": type, "text": text, "data": data}
        line = json.dumps(ev, ensure_ascii=False) + "\n"
        # One write call per line keeps O_APPEND appends from interleaving.
        with open(self.path, "ab") as f:
            f.write(line.encode("utf-8"))
        return ev
