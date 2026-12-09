"""Helpers shared by the live-driver tests (test_driver_*.py): an event sink
that records what a driver emits and lets a test wait for an event, a polling
wait with a deadline, and a JSON-lines reader for what the fakes log."""
import json
import threading
import time
from pathlib import Path

WAIT = 15.0


class Events:
    """The driver's emit sink: records events and lets a test wait for one."""

    def __init__(self):
        self.items = []
        self.cond = threading.Condition()

    def emit(self, type, text="", **data):
        ev = {"type": type, "text": text, "data": data}
        with self.cond:
            self.items.append(ev)
            self.cond.notify_all()
        return ev

    def of(self, type):
        with self.cond:
            return [e for e in self.items if e["type"] == type]

    def wait(self, pred, timeout=WAIT, after=0):
        """First event at index >= after matching pred (a type name or callable)."""
        test = (lambda e: e["type"] == pred) if isinstance(pred, str) else pred
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                for i, e in enumerate(self.items[after:], after):
                    if test(e):
                        return i, e
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no matching event; got {[e['type'] for e in self.items]}")
                self.cond.wait(left)


def wait_until(cond, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
