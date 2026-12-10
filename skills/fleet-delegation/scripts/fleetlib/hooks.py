"""Claude Code plugin hooks: the supervisor's push channel (`fleet.py hook
<event>`, wired in hooks/hooks.json).

  post-tool-use       PostToolUse, every tool        unread bus messages
  user-prompt-submit  UserPromptSubmit               unread bus messages
  pre-agent           PreToolUse on Agent|Task       fit-check reminder

Each call reads the hook's JSON payload and returns the hook JSON to print, or
None to print nothing. Only a supervisor gets anything. A worker
(FLEET_ROLE=worker) and a process fleet doesn't know (role "none": Grok runs
Claude plugin hooks in its own sessions with Grok session ids, ruling R16) get
nothing, and nothing is recorded for them.

A hook call made inside a subagent carries agent_id, and its additionalContext
would land in the subagent's context. Those calls inject nothing and leave the
messages unread for the main thread's next tool call or prompt.

PostToolUse runs after every tool call in every session, so the path with
nothing unread stays cheap: this module imports no heavy fleetlib module, and
unread messages are found by listing directories before any file is parsed.
"""
from __future__ import annotations

import json
import os
import re
import sys
from typing import Mapping

from .bus import Bus, Message, _write_atomic, one_line, quote
from .identity import PID, Identity, identify, valid_session_id
from .paths import NotInRepo, bus_root, session_file

EVENTS = {"post-tool-use": "PostToolUse", "user-prompt-submit": "UserPromptSubmit",
          "pre-agent": "PreToolUse"}
MAX_BODY = 600
MAX_MESSAGES = 5
CUT = " … (full text: fleet_inbox)"
RELAY = "RELAY TO USER VERBATIM:"
RELAY_CUT = "RELAY TO USER (truncated: read it in full with fleet_inbox before relaying):"
LOOKUP_SUBAGENTS = {"Explore", "Plan", "claude-code-guide", "statusline-setup", "web-fetch"}
IMPLEMENTATION = re.compile(r"\b(implement|build|write|refactor|fix|add|create|migrate|port|test)\b",
                            re.IGNORECASE)
REMINDER = ("fleet: before handing implementation work to a subagent, run the fit check "
            "(fleet_recommend) and state your recommendation in one line; wait for the user only "
            "if it contradicts a harness they named or proposes handing off the whole task.")


def _warn(text: str) -> None:
    try:
        sys.stderr.write(f"fleet hook: {text}\n")
    except (OSError, ValueError):
        pass


def _output(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _in_subagent(payload: dict) -> bool:
    return bool(payload.get("agent_id"))


def _text(value: object) -> str:
    """A message field as text. The bus doesn't type-check what a file in
    from-<sender>/ carries: None is "", any other non-string its JSON."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return repr(value)


def _entry(m: Message) -> str:
    """One message: an unquoted header line, then every body line quoted (bus.quote),
    so only the header names a sender and kind. A for_user body that was cut is
    not labelled verbatim: Claude must read it in full before relaying it."""
    body = _text(m.body)
    cut = len(body) > MAX_BODY
    if cut:
        body = body[:MAX_BODY] + CUT
    reply = _text(m.in_reply_to)
    about = f"{_text(m.kind)}, id {m.id}" + (f", re {reply}" if reply else "")
    head = one_line(f"from {_text(m.sender)} ({about}):")
    if m.for_user:
        head = f"{RELAY_CUT if cut else RELAY} {head}"
    return f"{head}\n{quote(body)}"


def inbox_context(payload: dict, ident: Identity, bus: Bus, event: str) -> dict | None:
    """The supervisor's unread messages as `event`'s additionalContext, oldest
    first. At most MAX_MESSAGES are shown and marked read; the rest stay unread
    behind a `+<n> more (fleet_inbox)` line. None for anyone but a supervisor,
    inside a subagent, when the bus root has no agents/, or with nothing unread.

    Each entry's text is built before anything is marked read, so a malformed
    message can't fail the call after the batch was acked; then only the
    messages this call acked are shown (a concurrent fleet_inbox may take
    some). A message with an id the bus never writes (not a string) is left
    unread for fleet_inbox. What remains: the process failing to write stdout,
    or the hook timeout killing it, after the ack. That narrow window is
    accepted; fleet_inbox with unread_only=false shows those messages again."""
    if ident.role != "supervisor" or _in_subagent(payload):
        return None
    if not (bus.root / "agents").is_dir() or not bus.has_unread(ident.name):
        return None
    unread = bus.fetch(ident.name)
    first = unread[:MAX_MESSAGES]
    entries = {m.id: _entry(m) for m in first if isinstance(m.id, str)}
    claimed = set(bus.ack(ident.name, list(entries)))
    shown = [entries[mid] for mid in entries if mid in claimed]
    if not shown:
        return None
    n = len(shown)
    parts = [f"fleet: {n} new message{'' if n == 1 else 's'} on the bus (now marked read; "
             f"fleet_inbox with unread_only=false shows {'it' if n == 1 else 'them'} again)"]
    parts += shown
    if len(unread) > MAX_MESSAGES:
        parts.append(f"+{len(unread) - MAX_MESSAGES} more (fleet_inbox)")
    return _output(event, "\n\n".join(parts))


def agent_reminder(payload: dict, ident: Identity) -> dict | None:
    """PreToolUse context for an Agent/Task call that hands implementation work
    to a subagent. Never blocks: it only adds context."""
    if ident.role != "supervisor" or _in_subagent(payload):
        return None
    if payload.get("tool_name") not in ("Agent", "Task"):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    kind = tool_input.get("subagent_type")
    if kind is not None and (not isinstance(kind, str) or kind in LOOKUP_SUBAGENTS):
        return None
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str) or not IMPLEMENTATION.search(prompt):
        return None
    return _output("PreToolUse", REMINDER)


def identity(payload: dict, env: Mapping[str, str]) -> Identity:
    """Who this hook call is for, resolved as the MCP server resolves itself
    (identity.identify), with the payload's session id as the fallback the
    server takes from the by-pid file: so the inbox read here is the one the
    server's workers write to. The environment's CLAUDE_CODE_SESSION_ID wins
    over the payload's, which changes on /clear while the server's doesn't."""
    return identify(env, lambda: payload.get("session_id"), "session_id")[0]


def record_session(payload: dict, env: Mapping[str, str]) -> None:
    """Write payload["session_id"] to session_file(CLAUDE_PID), where the MCP
    server looks when it has no CLAUDE_CODE_SESSION_ID; only when the file
    says something else. Supervisors only. A no-op when CLAUDE_PID is unset or
    not all digits (Claude Code doesn't document it as a hook variable)."""
    sid = valid_session_id(payload.get("session_id"))
    pid = (env.get("CLAUDE_PID") or "").strip()
    if not sid or not PID.fullmatch(pid):
        return
    if identity(payload, env).role != "supervisor":
        return
    path = session_file(pid)
    line = sid + "\n"
    try:
        if path.read_text(encoding="utf-8") == line:
            return
    except (OSError, ValueError):
        pass
    _write_atomic(path, line.encode("utf-8"))


def _project_dir(payload: dict) -> str:
    """Where Claude Code started (the MCP server's cwd, hence the same bus),
    else the payload's cwd, else ours."""
    for value in (os.environ.get("CLAUDE_PROJECT_DIR"), payload.get("cwd")):
        if isinstance(value, str) and value:
            return value
    return os.getcwd()


def run(event: str, raw: bytes) -> dict | None:
    """One hook call in this process's environment: the hook JSON to print, or
    None. An unknown event or a payload that isn't a JSON object raises
    ValueError; so do bus and filesystem errors (fleet.py reports them on
    stderr, prints nothing and exits 0)."""
    hook_event = EVENTS.get(event)
    if hook_event is None:
        raise ValueError(f"unknown hook event {event!r}")
    try:
        payload = json.loads(raw)
    except ValueError as e:                     # also UnicodeDecodeError
        raise ValueError(f"hook input is not JSON ({e})") from None
    if not isinstance(payload, dict):
        raise ValueError("hook input is not a JSON object")
    env = os.environ
    ident = identity(payload, env)
    if ident.role != "supervisor":
        return None
    try:
        record_session(payload, env)
    except (OSError, RuntimeError) as e:        # RuntimeError: no home directory
        _warn(f"could not record the session id: {e}")
    if hook_event == "PreToolUse":
        return agent_reminder(payload, ident)
    try:
        root = bus_root(_project_dir(payload))
    except NotInRepo:
        return None
    if not (root / "agents").is_dir():          # no fleet here: never create a bus
        return None
    return inbox_context(payload, ident, Bus(root), hook_event)
