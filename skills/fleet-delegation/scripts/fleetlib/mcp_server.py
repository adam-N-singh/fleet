"""The fleet MCP server (`fleet.py mcp`): stdio, newline-delimited JSON-RPC 2.0,
standard library only. It lives exactly as long as the client that started it.

Two kinds of client start one:
  - Claude Code, through the plugin manifest's mcpServers
    (launch/<OS>/fleet-mcp.cmd): a supervisor, offered every tool in the
    spec's table;
  - a live worker's own session, through its pilot's driver (`python fleet.py
    mcp` with FLEET_ROLE=worker, FLEET_AGENT, FLEET_SUPERVISOR, FLEET_BUS):
    a worker, offered fleet_send, fleet_inbox, fleet_ask and fleet_who only.

Identity is a security boundary (ruling R16). FLEET_ROLE=worker is read
first, then Grok's markers (role "none"). Supervisor tools need a positive
supervisor signal: FLEET_AGENT, CLAUDE_CODE_SESSION_ID, the session file the
hooks write for CLAUDE_PID, or CLAUDECODE=1 (then the name is "supervisor").
Grok starts MCP servers with a bare environment, so the plugin-level server
inside a Grok session has none of these: it lists no tools and refuses every
call. The session file may appear after startup (the hooks write it at the
first prompt), so until the identity is settled the server looks again on
each request and tells the client when its tool list changes.

stdout carries protocol messages only; diagnostics go to stderr.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping

from . import VERSION, commands
from .bus import Bus, SendRefused
from .identity import NO_IDENTITY, Identity, IdentityError, current_identity
from .paths import NotInRepo, bus_root, fleet_home
from .pilot import StartRefused

DEFAULT_PROTOCOL = "2025-06-18"
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"          # bus agent names
MESSAGE_ID_PATTERN = r"^\d{20}-[0-9a-f]{4}$"            # bus message ids
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PID = re.compile(r"[0-9]{1,10}")
POLL = 1.0     # seconds between looks for the session file, while it is awaited
DRAIN = 5.0    # at EOF, how long in-flight tool calls get to finish
UNIDENTIFIED = ("this Claude Code session couldn't be identified (no CLAUDE_CODE_SESSION_ID and no "
                "session file for CLAUDE_PID), so you act as 'supervisor'")
NONE = Identity("", "none", None)


def _log(text: str) -> None:
    try:
        sys.stderr.write(f"fleet mcp: {text}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


# -- identity ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Resolved:
    ident: Identity
    source: str    # the signal that decided it; fleet_who reports it
    final: bool    # False while a session file may still appear


def session_file(pid: str) -> Path:
    """Where the hooks record the session id of the Claude Code process `pid`."""
    return fleet_home() / "sessions" / "by-pid" / pid


def _session_id(value: str | None) -> str | None:
    value = (value or "").strip()
    return value if SESSION_ID.fullmatch(value) else None


def _session_from_file(pid: str) -> str | None:
    try:
        lines = session_file(pid).read_text(encoding="utf-8").splitlines()
    except (OSError, RuntimeError, ValueError):   # RuntimeError: no home directory
        return None
    return _session_id(lines[0] if lines else "")


def resolve_identity(env: Mapping[str, str] | None = None) -> Resolved:
    """This server's identity from its environment (see the module docstring).
    Anything malformed fails closed, to role "none"."""
    env = os.environ if env is None else env
    try:
        ident = current_identity(env)
    except IdentityError as e:
        return Resolved(NONE, f"invalid: {e}", True)
    if ident.role == "worker":
        if not re.fullmatch(NAME_PATTERN, ident.name):
            return Resolved(NONE, "invalid FLEET_AGENT", True)
        return Resolved(ident, "FLEET_ROLE", True)
    if ident.role == "none":
        return Resolved(ident, "GROK", True)
    if env.get("FLEET_AGENT"):
        if not re.fullmatch(NAME_PATTERN, ident.name):
            return Resolved(NONE, "invalid FLEET_AGENT", True)
        return Resolved(ident, "FLEET_AGENT", True)
    sid = _session_id(env.get("CLAUDE_CODE_SESSION_ID"))
    if sid:
        return Resolved(current_identity({}, session_id=sid), "CLAUDE_CODE_SESSION_ID", True)
    awaiting = False
    pid = (env.get("CLAUDE_PID") or "").strip()
    if PID.fullmatch(pid):
        sid = _session_from_file(pid)
        if sid:
            return Resolved(current_identity({}, session_id=sid), "CLAUDE_PID", True)
        awaiting = True
    if env.get("CLAUDECODE") == "1":
        return Resolved(Identity("supervisor", "supervisor", None), "CLAUDECODE", not awaiting)
    return Resolved(NONE, "", not awaiting)


# -- tools ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict
    required: tuple[str, ...]
    run: Callable[..., Any]        # run(ident, **arguments) -> dict
    workers: bool = False          # offered to workers too
    errors: dict = field(default_factory=dict)   # property -> what a bad value is called

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description,
                "inputSchema": {"type": "object", "properties": self.properties,
                                "required": list(self.required), "additionalProperties": False}}


def _s(description: str, **kw: Any) -> dict:
    return {"type": "string", "description": description, **kw}


def _name_arg(what: str = "the worker's name, e.g. codex-1 (see fleet_who)") -> dict:
    return {"name": _s(what, pattern=NAME_PATTERN)}


def _inspect(ident: Identity, harness: str | None = None, refresh: bool = False) -> dict:
    from . import inspectors   # lazy: spawns the harness on a cache miss
    if harness:
        return inspectors.inspect(harness, refresh=refresh)
    return {"snapshots": inspectors.inspect_all(refresh=refresh)}


def _recommend(ident: Identity, task: str, task_type: str, needs: list[str] | None = None) -> dict:
    from . import recommend
    parsed = recommend.parse_needs(",".join(needs or []))
    registry = recommend.load_registry()
    if registry is None:
        raise ValueError("no providers.json found (searched $FLEET_PROVIDERS, ./.fleet/, ~/.fleet/). "
                         "Run /fleet-init or copy config/providers.example.json.")
    import ledger   # scripts/ledger.py: the rows `ledger.py summary` reads
    _, rows = ledger.load_rows()
    ranked = recommend.recommend(task_type, parsed, task, registry, rows, os.getcwd())
    out = recommend.to_json(ranked, task_type=task_type, needs=parsed, text=task)
    out["table"] = recommend.format_table(ranked, task_type=task_type, needs=parsed, text=task)
    return out


def _control(op: str) -> Callable[..., dict]:
    return lambda ident, name: getattr(commands, op)(ident, name)


# Handlers look commands.* up at call time (tests patch them).
_TOOLS = [
    Tool("fleet_send",
         "Post a message on the fleet bus. `to` is an agent name (see fleet_who), 'supervisor' (yours), "
         "'you' (the user, relayed by your supervisor) or 'all'. To answer a message, pass its id as "
         "in_reply_to.",
         {"to": _s("recipient: an agent name, 'supervisor', 'you' or 'all'", pattern=NAME_PATTERN),
          "body": _s("the message text"),
          "kind": _s("what the message is", enum=["message", "question", "answer", "status"],
                     default="message"),
          "in_reply_to": _s("id of the message this answers", pattern=MESSAGE_ID_PATTERN)},
         ("to", "body"),
         lambda ident, to, body, kind="message", in_reply_to=None: commands.send(
             ident, to, body, kind=kind, in_reply_to=in_reply_to),
         workers=True, errors={"in_reply_to": "message id", "to": "agent name"}),
    Tool("fleet_inbox",
         "Read your unread fleet messages; they are marked read. unread_only=false also returns the "
         "ones already read.",
         {"unread_only": {"type": "boolean", "description": "only unread messages", "default": True}},
         (), lambda ident, unread_only=True: commands.inbox(ident, unread_only=unread_only), workers=True),
    Tool("fleet_ask",
         "Ask one agent a question and wait up to wait_seconds (at most 50) for the answer. If none "
         "comes in time you get the question's id; the answer then arrives later as a message.",
         {"to": _s("the agent to ask (not 'all')", pattern=NAME_PATTERN),
          "question": _s("the question"),
          "wait_seconds": {"type": "number", "description": "how long to wait for the answer",
                           "minimum": 0, "maximum": commands.MAX_ASK_WAIT, "default": 30}},
         ("to", "question"),
         lambda ident, to, question, wait_seconds=30: commands.ask(ident, to, question,
                                                                   wait_seconds=wait_seconds),
         workers=True, errors={"to": "agent name"}),
    Tool("fleet_who",
         "List the fleet's agents: workers (harness, model, effort, state, supervisor, orphaned) and "
         "supervisors. `you` is your own name.",
         {}, (), lambda ident: commands.who(ident), workers=True),
    Tool("fleet_inspect",
         "Capability snapshot of a harness: models with their efforts, tools, skills, MCP servers, "
         "plugins, hooks, quota. Without harness: codex, grok, claude and every registry provider. "
         "Cached 24 h; refresh=true inspects again.",
         {"harness": _s("codex, grok, claude, or a registry provider name", pattern=NAME_PATTERN),
          "refresh": {"type": "boolean", "description": "ignore the 24 h cache", "default": False}},
         (), _inspect, errors={"harness": "harness name"}),
    Tool("fleet_recommend",
         "Fit-check evidence for a task: every enabled harness x model pair, ranked, with gaps, track "
         "record, availability and cost. Evidence only: you decide and state the recommendation.",
         {"task": _s("the task, in a line or two (shown, never parsed)"),
          "task_type": _s("implement, tests, refactor, review, ..."),
          "needs": {"type": "array", "items": {"type": "string"},
                    "description": "requirements: mcp:<name>, tool:<name>, skill:<name>, model:<id>, "
                                   "context:<tokens>"}},
         ("task", "task_type"), _recommend),
    Tool("fleet_start",
         "Start a worker on a provider with this brief. A live provider (codex or grok with "
         "\"live\": true) runs as a live session you can message and steer; any other runs one-shot "
         "through fleet-dispatch.sh. Model and effort are validated against the harness. An error "
         "saying PROVIDER_UNAVAILABLE or BUSY means: try the next provider in the cascade.",
         {"provider": _s("registry provider name", pattern=NAME_PATTERN),
          "brief": _s("the full brief for the worker"),
          "model": _s("model id (default: the registry's, else the CLI's)"),
          "effort": _s("reasoning effort (default: the registry's, else the CLI's)"),
          "cwd": _s("directory the worker runs in, inside a git repo (default: this project)"),
          "task_type": _s("picks the registry's effort_by_task_type for live workers"),
          "resume": _s("vendor session/thread id to reattach to", pattern=NAME_PATTERN)},
         ("provider", "brief"),
         lambda ident, provider, brief, model=None, effort=None, cwd=None, task_type=None, resume=None:
             commands.start(ident, provider=provider, brief_text=brief, model=model, effort=effort,
                            task_type=task_type, cwd=cwd, resume=resume),
         errors={"provider": "provider name", "resume": "session id"}),
    Tool("fleet_set",
         "Change a live worker's model and/or effort from its next turn.",
         {**_name_arg(), "model": _s("model id"), "effort": _s("reasoning effort")},
         ("name",), lambda ident, name, model=None, effort=None: commands.set_model(
             ident, name, model=model, effort=effort), errors={"name": "worker name"}),
    Tool("fleet_status",
         "Live status of one worker (state, activity, usage, final message), or of every worker "
         "without name.",
         _name_arg("a worker's name (default: every worker)"), (),
         lambda ident, name=None: commands.status(ident, name), errors={"name": "worker name"}),
    Tool("fleet_interrupt", "Interrupt a live worker's current turn; its session stays open (IDLE).",
         _name_arg(), ("name",), _control("interrupt"), errors={"name": "worker name"}),
    Tool("fleet_stop", "End a live worker (DONE). Its vendor session stays in Codex's or Grok's history.",
         _name_arg(), ("name",), _control("stop"), errors={"name": "worker name"}),
    Tool("fleet_handoff",
         "Hand a worker's session to the user: fleet stops steering it and it is ledgered as handed-off.",
         _name_arg(), ("name",), _control("handoff"), errors={"name": "worker name"}),
    Tool("fleet_release", "Deliver the peer messages and broadcasts held for an idle worker.",
         _name_arg(), ("name",), _control("release"), errors={"name": "worker name"}),
    Tool("fleet_adopt",
         "Become a worker's supervisor, e.g. one whose supervisor session ended (orphaned in fleet_who).",
         _name_arg(), ("name",), _control("adopt"), errors={"name": "worker name"}),
    Tool("fleet_pause", "Hold your messages to a worker while the user works in its session.",
         _name_arg(), ("name",), _control("pause"), errors={"name": "worker name"}),
    Tool("fleet_resume", "Undo fleet_pause: your held messages to the worker are delivered again.",
         _name_arg(), ("name",), _control("resume"), errors={"name": "worker name"}),
]
TOOLS = {t.name: t for t in _TOOLS}


def tools_for(ident: Identity) -> list[dict]:
    """The tools/list entries for an identity: workers get the four messaging
    tools, supervisors all sixteen, role "none" nothing."""
    if ident.role == "supervisor":
        return [t.schema() for t in _TOOLS]
    if ident.role == "worker":
        return [t.schema() for t in _TOOLS if t.workers]
    return []


def check_args(tool: Tool, args: Any) -> dict:
    """The call's arguments checked against the tool's schema: unknown or
    missing ones, wrong types, enums and patterns are errors (ValueError);
    numbers are clamped to their range."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError(f"{tool.name}: arguments must be an object")
    unknown = sorted(set(args) - set(tool.properties))
    if unknown:
        raise ValueError(f"{tool.name} has no argument '{unknown[0]}'")
    for key in tool.required:
        if args.get(key) is None:
            raise ValueError(f"{tool.name} needs '{key}'")
    out = {}
    for key, value in args.items():
        if value is not None:
            out[key] = _check(tool, key, tool.properties[key], value)
    return out


def _check(tool: Tool, key: str, prop: dict, value: Any) -> Any:
    kind = prop["type"]
    if kind == "string":
        if not isinstance(value, str):
            raise ValueError(f"'{key}' must be a string")
        if "enum" in prop and value not in prop["enum"]:
            raise ValueError(f"'{key}' must be one of: {', '.join(prop['enum'])}")
        # ASCII: \d must not match other scripts' digits (ids end up in paths)
        if "pattern" in prop and not re.fullmatch(prop["pattern"], value, re.ASCII):
            what = tool.errors.get(key, "value")
            raise ValueError(f"'{key}' is not a valid {what}: {value[:80]!r}")
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"'{key}' must be true or false")
        return value
    if kind == "number":
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                raise ValueError(f"'{key}' must be a number") from None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            raise ValueError(f"'{key}' must be a number")
        if "minimum" in prop:
            value = max(value, prop["minimum"])
        if "maximum" in prop:
            value = min(value, prop["maximum"])
        return value
    if kind == "array":
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"'{key}' must be a list of strings")
        return value
    raise ValueError(f"'{key}': unsupported type {kind}")


def _tool_error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


# -- the server ----------------------------------------------------------------------------

class _RpcFail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Server:
    def __init__(self, stdout, resolve: Callable[[], Resolved], version: str):
        self._out = stdout
        self._text_out = isinstance(stdout, io.TextIOBase)
        self._resolve = resolve
        self._version = version
        self._wlock = threading.Lock()
        self._lock = threading.Lock()
        self._who: Resolved | None = None
        self._recorded: set[str] = set()     # supervisor names whose record carries our pid
        self._unrecorded: set[str] = set()   # names we could not record (logged once)
        self._listed: str | None = None      # role whose tools the client last listed
        self._announced = False
        self._inflight: set[threading.Thread] = set()
        self._stop = threading.Event()

    # ---- identity ------------------------------------------------------------
    def who(self) -> Resolved:
        with self._lock:
            if self._who is None or not self._who.final:
                new = self._resolve()
                if new != self._who:
                    _log(f"identity {new.ident.name or '(none)'} ({new.ident.role}"
                         f"{', from ' + new.source if new.source else ', no fleet signal'})")
                self._who = new
            return self._who

    def _record(self, ident: Identity) -> None:
        """Supervisor liveness for the orphan rule: our pid the first time a
        name is seen, last_seen on every call after."""
        if ident.role != "supervisor":
            return
        with self._lock:
            first = ident.name not in self._recorded
        try:
            Bus(bus_root(os.getcwd())).touch_supervisor(ident.name, pid=os.getpid() if first else None)
        except Exception as e:   # no repo here, unwritable bus, ...: the tools say why when used
            with self._lock:
                fresh = ident.name not in self._unrecorded
                self._unrecorded.add(ident.name)
            if fresh:
                _log(f"could not record supervisor {ident.name}: {e}")
            return
        with self._lock:
            self._recorded.add(ident.name)

    def _watch_identity(self) -> None:
        """While the identity is unsettled (a session file is awaited), look
        again every POLL seconds and announce a changed tool list."""
        while not self._stop.wait(POLL):
            r = self.who()
            with self._lock:
                changed = self._listed is not None and not self._announced and r.ident.role != self._listed
                if changed:
                    self._announced = True
            if changed:
                self._record(r.ident)
                self.send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            if r.final:
                return

    # ---- wire ----------------------------------------------------------------
    def send(self, msg: dict) -> None:
        data = json.dumps(msg, ensure_ascii=True, separators=(",", ":")) + "\n"   # ASCII: no raw newlines
        with self._wlock:
            try:
                self._out.write(data if self._text_out else data.encode("ascii"))
                self._out.flush()
            except (OSError, ValueError) as e:   # the client went away
                _log(f"could not write: {e}")
                self._stop.set()

    def _reply(self, mid: Any, result: Any = None, error: tuple[int, str] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": mid}
        if error is None:
            msg["result"] = result
        else:
            msg["error"] = {"code": error[0], "message": error[1]}
        self.send(msg)

    def run(self, stdin) -> None:
        if not self.who().final:
            threading.Thread(target=self._watch_identity, daemon=True).start()
        try:
            while not self._stop.is_set():
                line = stdin.readline()
                if not line:
                    break
                if isinstance(line, str):
                    line = line.encode("utf-8", errors="replace")
                line = line.strip()
                if not line:
                    continue
                try:
                    self._dispatch(line)
                except Exception:   # never let one message end the server
                    _log("error handling a message:\n" + traceback.format_exc())
        finally:
            self._stop.set()
            deadline = time.monotonic() + DRAIN
            with self._lock:
                pending = list(self._inflight)
            for t in pending:
                t.join(max(0.0, deadline - time.monotonic()))

    def _dispatch(self, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            _log("ignored a line that is not JSON")
            return
        if not isinstance(msg, dict):
            _log("ignored a message that is not a JSON object")
            return
        method, mid = msg.get("method"), msg.get("id")
        if not isinstance(method, str):
            return   # a response: this server sends no requests
        if mid is None:
            return   # a notification (initialized, cancelled, ...): nothing to do
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            self._reply(mid, error=(-32602, "params must be an object"))
            return
        if method == "tools/call":   # own thread: fleet_ask may wait, fleet_start takes seconds
            t = threading.Thread(target=self._call, args=(mid, params), daemon=True)
            with self._lock:
                self._inflight.add(t)
            t.start()
            return
        try:
            self._reply(mid, self._handle(method, params))
        except _RpcFail as e:
            self._reply(mid, error=(e.code, e.message))
        except Exception as e:
            _log(f"{method} failed:\n" + traceback.format_exc())
            self._reply(mid, error=(-32603, f"{type(e).__name__}: {e}"))

    def _handle(self, method: str, params: dict) -> Any:
        if method == "initialize":
            version = params.get("protocolVersion")
            r = self.who()
            self._record(r.ident)
            return {"protocolVersion": version if isinstance(version, str) and version else DEFAULT_PROTOCOL,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "fleet", "version": self._version}}
        if method == "ping":
            return {}
        if method == "tools/list":
            r = self.who()
            with self._lock:
                self._listed, self._announced = r.ident.role, False
            return {"tools": tools_for(r.ident)}
        raise _RpcFail(-32601, f"method not found: {method}")

    def _call(self, mid: Any, params: dict) -> None:
        try:
            self._reply(mid, self.call_tool(params.get("name"), params.get("arguments")))
        except Exception as e:
            _log("tools/call failed:\n" + traceback.format_exc())
            self._reply(mid, error=(-32603, f"{type(e).__name__}: {e}"))
        finally:
            with self._lock:
                self._inflight.discard(threading.current_thread())

    # ---- tools -----------------------------------------------------------------
    def call_tool(self, name: Any, args: Any) -> dict:
        r = self.who()
        ident = r.ident
        if ident.role not in ("supervisor", "worker"):
            return _tool_error(NO_IDENTITY)
        tool = TOOLS.get(name) if isinstance(name, str) else None
        if tool is None:
            return _tool_error(f"unknown tool {str(name)[:80]!r}")
        if ident.role != "supervisor" and not tool.workers:
            return _tool_error(f"workers can't use {tool.name}")
        self._record(ident)
        try:
            res = tool.run(ident, **check_args(tool, args))
        except StartRefused as e:
            return _tool_error("\n".join(e.lines) + f"\n(exit code {e.code})")
        except SendRefused as e:
            return _tool_error(e.reason)
        except (PermissionError, ValueError, NotInRepo, IdentityError) as e:
            return _tool_error(str(e) or type(e).__name__)
        except Exception as e:
            _log(f"{tool.name} failed:\n" + traceback.format_exc())
            return _tool_error(f"{type(e).__name__}: {e}")
        if isinstance(res, dict):
            bad = res.get("error") or res.get("refused")
            if bad:
                return _tool_error(str(bad))
            if tool.name == "fleet_who":
                res = {**res, "identity_source": r.source}
                if r.source == "CLAUDECODE":
                    res["note"] = UNIDENTIFIED
        return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, default=str)}]}


def serve(stdin, stdout, ident: Identity | None = None, *, version: str = VERSION) -> None:
    """Answer MCP requests from stdin on stdout until stdin ends. Streams are
    binary (text streams work too). `ident` fixes the identity; None resolves
    it from the environment (resolve_identity), again on each request until
    it is settled."""
    if ident is not None:
        fixed = Resolved(ident, "given", True)
        Server(stdout, lambda: fixed, version).run(stdin)
    else:
        Server(stdout, resolve_identity, version).run(stdin)


def _claim_stdio() -> tuple[BinaryIO, BinaryIO]:
    """The protocol streams, kept private: binary duplicates of fds 0 and 1
    (no CRLF translation on Windows). fd 0 then reads os.devnull and fd 1 goes
    to stderr, so neither a child process nor a stray print can take a request
    or write into the protocol stream."""
    sys.stdout.flush()
    in_fd, out_fd = os.dup(0), os.dup(1)   # not inheritable: children never see them
    if os.name == "nt":
        import msvcrt
        for fd in (in_fd, out_fd):
            msvcrt.setmode(fd, os.O_BINARY)
    null = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(null, 0)
        try:
            os.dup2(2, 1)
        except OSError:   # no usable stderr
            os.dup2(null, 1)
    finally:
        os.close(null)
    sys.stdout = sys.stderr
    return os.fdopen(in_fd, "rb"), os.fdopen(out_fd, "wb")


def run_stdio() -> int:
    """`fleet.py mcp`: serve this process's stdin/stdout."""
    stdin, stdout = _claim_stdio()
    try:
        serve(stdin, stdout)
    except KeyboardInterrupt:
        pass
    return 0
