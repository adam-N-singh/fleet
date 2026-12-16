"""File-per-message bus shared by the supervisor, pilots, MCP server, hooks and CLI.

Layout under the bus root:
  agents/<name>.json                       registry
  inbox/<name>/from-<sender>/<id>.json     unread (folder name must match "from")
  inbox/<name>/read|held|rejected/         acked / parked / forged
  inbox/<name>/inflight/<id>.json          claimed by the worker's pilot while it injects
  log.jsonl, log.lock                      append-only log guarded by an exclusive lock

Processes never share a handle: every write is tmp + os.replace, and the log
(plus the hop/send-cap reads) is serialised through one cross-process lock.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterator

from .identity import Identity

if os.name == "nt":
    import msvcrt
else:
    import fcntl

KINDS = {"message", "question", "answer", "status", "user", "system"}
SYSTEM_SENDER = "fleet"
USER_NAME = "you"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ID_RE = re.compile(r"[0-9]{20}-[0-9a-f]{4}")   # what _next_id issues; nothing else is a message id
# Names the bus gives a meaning of its own: never an agent's.
RESERVED_NAMES = frozenset({USER_NAME, SYSTEM_SENDER, "all", "supervisor"})
_LOCK_DEADLINE = 30.0


class SendRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Message:
    id: str
    ts: float
    sender: str
    to: str
    kind: str
    body: str
    task: str | None = None
    in_reply_to: str | None = None
    hops: int = 0
    for_user: bool = False
    broadcast: bool = False   # a fan-out copy of a post to "all" (False in JSON written before it existed)

    def to_json(self) -> str:
        d = asdict(self)
        d["from"] = d.pop("sender")
        return json.dumps(d, ensure_ascii=False)

    @classmethod
    def from_json(cls, s: str | bytes) -> "Message":
        d = json.loads(s)
        d["sender"] = d.pop("from")
        return cls(**d)


def quote(text: str) -> str:
    """A message body as text a model reads: every line prefixed "> ", an empty
    line ">". Lines are split with str.splitlines(), so \\r, \\x0b, \\x0c,
    \\x1c-\\x1e, \\x85, \\u2028 and \\u2029 count as breaks too. Rendered
    messages then have exactly one unprefixed line, their header, and a body
    can't forge a header or a relay block of its own."""
    return "\n".join(f"> {line}" if line else ">" for line in (text.splitlines() or [""]))


def one_line(text: str) -> str:
    """A header made of message fields, kept on one line whatever a field holds."""
    return " ".join(text.splitlines())


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(f"invalid agent name {name!r}")
    return name


def valid_id(mid: object) -> bool:
    """A message id as the bus issues it. Checked before an id reaches a glob
    or a path, and on every message file read."""
    return isinstance(mid, str) and _ID_RE.fullmatch(mid) is not None


def _replace_retry(src: Path, dst: Path) -> bool:
    """os.replace that rides out Windows sharing violations (a concurrent
    reader holds the file). Returns False only if src vanished (lost a race);
    a persistent PermissionError is raised, never swallowed."""
    for attempt in range(100):
        try:
            os.replace(src, dst)
            return True
        except FileNotFoundError:
            return False
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.02)
    return False


@contextlib.contextmanager
def file_lock(path: Path, what: str) -> Iterator[None]:
    """Hold an exclusive cross-process lock on `path` (created if missing) for
    the with-block. Separate opens conflict even within one process, so it
    also serialises threads. On Windows it gives up after _LOCK_DEADLINE with
    TimeoutError ("could not lock <what>")."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    deadline = time.monotonic() + _LOCK_DEADLINE
    try:
        if os.name == "nt":
            while True:
                os.lseek(fd, 0, 0)
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # retries ~10 s itself
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"could not lock {what}")
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _claim(src: Path, dst: Path) -> bool:
    """Move src to dst so that exactly one of several racing callers wins.
    os.replace is NOT exclusive on Windows (a loser holding a handle opened
    before the winner's rename can "succeed" onto the same file), so claim with
    a hard link, which fails for everyone but the first, then drop src."""
    for attempt in range(100):
        try:
            os.link(src, dst)
            break
        except (FileNotFoundError, FileExistsError):
            return False
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.02)
        except OSError:  # filesystem without hard links
            return _replace_retry(src, dst)
    for attempt in range(100):
        try:
            os.unlink(src)
            return True
        except FileNotFoundError:
            return True
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.02)
    return True


def _token_hex(nbytes: int) -> str:
    """secrets.token_hex without importing secrets, which pulls in random and
    hashlib and slows every hook: the same os.urandom bytes as the same hex."""
    return os.urandom(nbytes).hex()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{_token_hex(2)}.tmp")
    tmp.write_bytes(data)
    _replace_retry(tmp, path)


class Bus:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # ---- lock -----------------------------------------------------------
    def _lock(self) -> contextlib.AbstractContextManager[None]:
        return file_lock(self.root / "log.lock", "the bus log")

    def _log_entries(self) -> Iterator[dict]:
        try:
            raw = (self.root / "log.jsonl").read_bytes()
        except FileNotFoundError:
            return
        for line in raw.split(b"\n"):
            if not line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue

    def _append_log(self, msg: Message, post_id: str, pilot: bool = False) -> None:
        d = json.loads(msg.to_json())
        d["post"] = post_id  # shared by every recipient of one post() call
        if pilot:
            d["pilot"] = True   # posted by the worker's pilot, not the worker: off its send cap
        with open(self.root / "log.jsonl", "ab") as f:
            f.write(json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n")

    def _next_id(self) -> str:
        """Strictly increasing id; call only while holding the lock. The
        Windows clock can tick at 15.6 ms, so remember the last ns issued."""
        seq = self.root / "log.seq"
        try:
            last = int(seq.read_bytes() or b"0")
        except (OSError, ValueError):
            last = 0
        ns = max(time.time_ns(), last + 1)
        seq.write_bytes(str(ns).encode("ascii"))
        return f"{ns:020d}-{_token_hex(2)}"

    # ---- registry -------------------------------------------------------
    def register(self, name: str, info: dict) -> None:
        _check_name(name)
        _write_atomic(self.root / "agents" / f"{name}.json",
                      json.dumps(info, ensure_ascii=False).encode("utf-8"))

    def claim(self, name: str, info: dict) -> bool:
        """Register `name` only if no agent has ever had it. Exactly one of
        several racing callers gets True. The file is complete before it
        appears: written to a temp file, then hard-linked into place (a link
        fails when the name exists, unlike os.replace on Windows). The
        reserved names (you, fleet, all, supervisor) are never claimed."""
        _check_name(name)
        if name in RESERVED_NAMES:
            raise ValueError(f"{name!r} is a reserved bus name")
        dest = self.root / "agents" / f"{name}.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{name}.{os.getpid()}.{_token_hex(4)}.claim")
        tmp.write_bytes(json.dumps(info, ensure_ascii=False).encode("utf-8"))
        try:
            try:
                os.link(tmp, dest)
                return True
            except FileExistsError:
                return False
            except OSError:  # filesystem without hard links: exclusive create
                try:
                    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
                except FileExistsError:
                    return False
                with os.fdopen(fd, "wb") as f:
                    f.write(tmp.read_bytes())
                return True
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def agents(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        d = self.root / "agents"
        if not d.is_dir():
            return out
        for p in sorted(d.glob("*.json")):
            try:
                out[p.stem] = json.loads(p.read_bytes())
            except (OSError, ValueError):
                continue
        return out

    def touch_supervisor(self, name: str, pid: int | None = None) -> None:
        """Record that supervisor `name` is active now (agents/<name>.json with
        role "supervisor" and last_seen). An existing pid is kept unless a new
        one is given; a worker's record is never overwritten."""
        info = self.agents().get(name) or {}
        if info.get("role") == "worker":
            return
        info.update(role="supervisor", last_seen=time.time())
        if pid:
            info["pid"] = pid
        self.register(name, info)

    def move_pending(self, old: str, new: str, match: Callable[[Message], bool]) -> int:
        """Re-point unread messages in `old`'s inbox that satisfy `match` to
        `new`'s inbox (same id, "to" rewritten). Returns how many moved."""
        n = 0
        with self._lock():
            for p in sorted(self._inbox(old).glob("from-*/*.json")):
                try:
                    msg = Message.from_json(p.read_bytes())
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if msg.sender != p.parent.name[len("from-"):] or not match(msg):
                    continue
                msg.to = new
                _write_atomic(self._inbox(new) / f"from-{_check_name(msg.sender)}" / p.name,
                              msg.to_json().encode("utf-8"))
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                n += 1
        return n

    # ---- sending --------------------------------------------------------
    def _recipients(self, sender: Identity, to: str, for_user: bool) -> tuple[list[str], bool]:
        sup = sender.supervisor
        if to == USER_NAME and sender.role == "worker" and sup:
            to, for_user = sup, True
        elif for_user and sup:
            to = sup
        elif to == "supervisor":
            if not sup:
                raise SendRefused("no supervisor to send to")
            to = sup
        if to == "all":
            names = [n for n in self.agents() if n != sender.name]
            if not names:
                raise SendRefused("no other agents registered")
            return names, for_user
        _check_name(to)
        if to != USER_NAME and to != sup and to not in self.agents():
            raise SendRefused(f"unknown recipient '{to}'")
        return [to], for_user

    def _deliver(self, msg: Message, post_id: str | None = None, pilot: bool = False) -> str:
        """Lock must be held. Assigns the id, writes the inbox file, logs."""
        msg.id = self._next_id()
        _write_atomic(self.root / "inbox" / msg.to / f"from-{msg.sender}" / f"{msg.id}.json",
                      msg.to_json().encode("utf-8"))
        pid = post_id or msg.id
        self._append_log(msg, pid, pilot)
        return pid

    def _notify_supervisor(self, sender: Identity, text: str) -> None:
        if not sender.supervisor:
            return
        self._system(sender.supervisor, f"{sender.name}: {text}",
                     task=self.agents().get(sender.name, {}).get("task_id"))

    def _system(self, to: str, body: str, task: str | None = None) -> None:
        msg = Message(id="", ts=time.time(), sender=SYSTEM_SENDER, to=to,
                      kind="system", body=body, task=task)
        with self._lock():
            self._deliver(msg)

    def post(self, sender: Identity, to: str, body: str, kind: str = "message", *,
             task: str | None = None, in_reply_to: str | None = None,
             for_user: bool = False, pilot: bool = False) -> list[Message]:
        """pilot=True: the worker's pilot posting on the worker's account
        (turn-end status, notices). Such posts skip the send cap and don't use
        the worker's allowance; they still count hops."""
        _check_name(sender.name)
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if in_reply_to and not valid_id(in_reply_to):
            # rendered into a one-line message header: only a bus-issued id may go there
            raise ValueError("in_reply_to must be a message id as the bus issues it")
        recipients, for_user = self._recipients(sender, to, for_user)
        exempt = sender.role == "supervisor" or sender.name in (USER_NAME, SYSTEM_SENDER)
        max_hops = _env_int("FLEET_MAX_HOPS", 6)
        cap = _env_int("FLEET_SEND_CAP", 20)
        window = _env_int("FLEET_SEND_WINDOW", 600)
        refusal: str | None = None
        sent: list[Message] = []
        with self._lock():
            hops = 0
            if in_reply_to and not exempt:
                for e in self._log_entries():
                    if e.get("id") == in_reply_to:
                        hops = int(e.get("hops", 0)) + 1
                        break
            if hops > max_hops:
                refusal = f"hop limit {max_hops} reached"
            elif not exempt and not pilot:
                cutoff = time.time() - window
                recent = len({e.get("post") or e.get("id") for e in self._log_entries()
                              if e.get("from") == sender.name and e.get("ts", 0) > cutoff
                              and not e.get("pilot")})
                if recent >= cap:
                    refusal = f"send cap {cap} per {window // 60} min reached"
            if refusal is None:
                post_id = None
                for r in recipients:
                    msg = Message(id="", ts=time.time(), sender=sender.name, to=r,
                                  kind=kind, body=body, task=task, in_reply_to=in_reply_to,
                                  hops=hops, for_user=for_user, broadcast=to == "all")
                    post_id = self._deliver(msg, post_id, pilot)
                    sent.append(msg)
        if refusal is not None:
            self._notify_supervisor(sender, f"message to '{to}' refused: {refusal}")
            raise SendRefused(refusal)
        return sent

    # ---- receiving ------------------------------------------------------
    def _inbox(self, name: str) -> Path:
        return self.root / "inbox" / _check_name(name)

    def _find(self, name: str, mid: str) -> Path | None:
        if not valid_id(mid):   # never glob a caller's string
            return None
        for p in self._inbox(name).glob(f"from-*/{mid}.json"):
            return p
        return None

    def _skip(self, name: str, path: Path, why: str) -> None:
        """A message file no reader may act on: say so on stderr, then move it
        to rejected/ (which tells the supervisor) so it isn't met again."""
        print(f"fleet: skipped {path.parent.name}/{path.name} in {name}'s inbox: {why}", file=sys.stderr)
        self._reject(name, path, why)

    def _reject(self, name: str, path: Path, why: str) -> None:
        dest = self._inbox(name) / "rejected" / f"{path.parent.name}__{path.name}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock():
            claimed = _claim(path, dest)
        if not claimed:
            return  # someone else already handled it
        info = self.agents().get(name, {})
        sup = info.get("supervisor") or name
        self._system(sup, f"rejected a message in {name}'s inbox ({why}); moved to rejected/",
                     task=info.get("task_id"))

    def has_unread(self, name: str) -> bool:
        """Whether `name` may have unread messages, from directory listings
        alone: no message file is opened (the hooks call this after every tool
        call). A missing inbox is False; any other OSError is raised."""
        try:
            senders = os.scandir(self._inbox(name))
        except FileNotFoundError:
            return False
        with senders:
            for d in senders:
                if not (d.name.startswith("from-") and d.is_dir()):
                    continue
                try:
                    files = os.scandir(d.path)
                except FileNotFoundError:
                    continue
                with files:
                    if any(f.name.endswith(".json") for f in files):
                        return True
        return False

    def fetch(self, name: str, *, include_read: bool = False) -> list[Message]:
        """Unread messages (plus read/ ones with include_read), in id order. A
        file whose id is not a bus id, isn't its own file name, or repeats an
        id already met is skipped with a warning (and moved to rejected/)."""
        out: list[Message] = []
        seen: set[str] = set()
        inbox = self._inbox(name)
        for p in sorted(inbox.glob("from-*/*.json")):
            folder = p.parent.name[len("from-"):]
            try:
                msg = Message.from_json(p.read_bytes())
            except FileNotFoundError:
                continue
            except PermissionError:
                continue
            except (ValueError, KeyError, TypeError):
                self._reject(name, p, f"unreadable file in from-{folder}")
                continue
            except OSError:
                continue
            if msg.sender != folder:
                self._reject(name, p, f"file in from-{folder} claims to be from {msg.sender}")
                continue
            if not valid_id(msg.id) or msg.id != p.stem:
                self._skip(name, p, f"its id {msg.id!r} is not a message id matching its file name")
                continue
            if msg.id in seen:
                self._skip(name, p, f"duplicate message id {msg.id}")
                continue
            seen.add(msg.id)
            out.append(msg)
        if include_read:
            for p in (inbox / "read").glob("*.json"):
                try:
                    msg = Message.from_json(p.read_bytes())
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if valid_id(msg.id) and msg.id == p.stem and msg.id not in seen:
                    seen.add(msg.id)
                    out.append(msg)
        return sorted(out, key=lambda m: m.id)

    def _move(self, name: str, ids: list[str], sub: str) -> list[str]:
        """Returns the ids this call actually moved; ids already claimed by
        another consumer are omitted. Sharing violations are retried, then raised."""
        dest_dir = self._inbox(name) / sub
        dest_dir.mkdir(parents=True, exist_ok=True)
        moved = []
        # Under the bus lock so ack vs hold of one id cannot both win (the
        # hard-link claim is only exclusive per destination).
        with self._lock():
            for mid in ids:
                src = self._find(name, mid)
                if src is not None and _claim(src, dest_dir / f"{mid}.json"):
                    moved.append(mid)
        return moved

    def ack(self, name: str, ids: list[str]) -> list[str]:
        return self._move(name, list(ids), "read")

    def hold(self, name: str, ids: list[str]) -> list[str]:
        return self._move(name, list(ids), "held")

    # A worker's pilot delivers a message exactly once: it takes the message
    # (unread -> inflight/, exclusive, so no inbox read or ask can have it too),
    # injects it, then settles it (-> read/) or, if the injection failed,
    # untakes it (-> unread again). recover() untakes whatever a pilot left.
    def take(self, name: str, mid: str) -> bool:
        return bool(self._move(name, [mid], "inflight"))

    def settle(self, name: str, mid: str) -> bool:
        if not valid_id(mid):
            return False
        inbox = self._inbox(name)
        (inbox / "read").mkdir(parents=True, exist_ok=True)
        with self._lock():
            return _claim(inbox / "inflight" / f"{mid}.json", inbox / "read" / f"{mid}.json")

    def untake(self, name: str, mid: str) -> bool:
        if not valid_id(mid):
            return False
        src = self._inbox(name) / "inflight" / f"{mid}.json"
        try:
            sender = _check_name(Message.from_json(src.read_bytes()).sender)
        except (OSError, ValueError, KeyError, TypeError):
            return False
        dest = self._inbox(name) / f"from-{sender}" / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock():
            return _claim(src, dest)

    def recover(self, name: str) -> int:
        """Put every message left in flight back in the inbox, unread."""
        return sum(self.untake(name, p.stem) for p in sorted((self._inbox(name) / "inflight").glob("*.json")))

    def held(self, name: str) -> list[Message]:
        out = []
        for p in (self._inbox(name) / "held").glob("*.json"):
            try:
                msg = Message.from_json(p.read_bytes())
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if valid_id(msg.id):
                out.append(msg)
        return sorted(out, key=lambda m: m.id)

    def logged(self, mid: str) -> dict | None:
        """The log entry of message `mid` (its first recipient's), or None."""
        if not valid_id(mid):
            return None
        for e in self._log_entries():
            if e.get("id") == mid:
                return e
        return None

    def release(self, name: str) -> int:
        n = 0
        for p in sorted((self._inbox(name) / "held").glob("*.json")):
            try:
                msg = Message.from_json(p.read_bytes())
                dest = self._inbox(name) / f"from-{_check_name(msg.sender)}" / p.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with self._lock():
                    if p.exists() and _claim(p, dest):
                        n += 1
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return n

    def watch(self, name: str, *, poll: float = 0.5, ack: bool = True,
              stop: threading.Event | None = None) -> Iterator[Message]:
        """Yield messages as they arrive. With ack=True a message is claimed
        (moved to read/) just before it is yielded and only yielded if this call
        won the claim, so racing consumers see each message exactly once. With
        ack=False nothing is moved; each id is yielded once per watch call."""
        stop = stop or threading.Event()
        seen: set[str] = set()
        while not stop.is_set():
            for msg in self.fetch(name):
                if ack:
                    if not self.ack(name, [msg.id]):
                        continue
                elif msg.id in seen:
                    continue
                seen.add(msg.id)
                yield msg
                if stop.is_set():
                    return
            stop.wait(poll)
