"""Who is this process: a supervisor (the Claude session), a fleet worker, or
nobody fleet knows (role "none")."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable, Literal, Mapping

NO_IDENTITY = "no fleet identity in this process"
# What the CLI says when a process with no identity tries more than reading.
NO_IDENTITY_CLI = ("no fleet identity: run this from Claude Code, or set FLEET_AGENT=<supervisor name> "
                   "(see fleet_who) to act as that supervisor from a terminal")
# A Claude Code session id fleet accepts (it becomes part of a bus name and of
# the by-pid session file), and a process id as CLAUDE_PID may carry it.
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PID = re.compile(r"[0-9]{1,10}")
AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")     # a bus agent name
# Set by Grok on the processes it runs for its own sessions (hooks). Grok runs
# Claude plugins' hooks with Claude-style payloads whose session_id is the
# *Grok* session, so without FLEET_ROLE=worker these mean "not fleet's".
GROK_MARKERS = ("GROK_SESSION_ID", "GROK_HOOK_EVENT")


class IdentityError(Exception):
    pass


def valid_session_id(value: object) -> str | None:
    """`value` stripped, if it is a session id fleet accepts; else None."""
    value = value.strip() if isinstance(value, str) else ""
    return value if SESSION_ID.fullmatch(value) else None


@dataclass(frozen=True)
class Identity:
    name: str
    role: Literal["supervisor", "worker", "none"]
    supervisor: str | None


NO_ONE = Identity("", "none", None)


def identify(env: Mapping[str, str],
             fallback: Callable[[], object] | None = None,
             fallback_source: str = "session_id") -> tuple[Identity, str]:
    """The supervisor-side identity and the signal that decided it, shared by
    the MCP server and the hooks so that both name the same supervisor (a
    worker's FLEET_SUPERVISOR is the server's name; the hooks read that inbox).
    In order:

      FLEET_ROLE=worker       the worker FLEET_AGENT names
      a Grok marker           role "none" (Grok's own sessions)
      FLEET_AGENT             a supervisor of that name
      CLAUDE_CODE_SESSION_ID  claude-<first 4 characters>
      fallback()              the same, from the caller's session id: the hooks
                              pass the payload's, the server the by-pid file's
      CLAUDECODE=1            "supervisor"

    Both read the environment of the same Claude Code process, which keeps
    CLAUDE_CODE_SESSION_ID across /clear while the payload's session id
    changes; so the environment wins. Anything malformed fails closed, to
    role "none"; with no signal at all the source is ""."""
    if env.get("FLEET_ROLE") == "worker":
        agent = env.get("FLEET_AGENT")
        if not agent:
            return NO_ONE, "invalid: FLEET_ROLE=worker but FLEET_AGENT is not set"
        if not AGENT_NAME.fullmatch(agent):
            return NO_ONE, "invalid FLEET_AGENT"
        return Identity(agent, "worker", env.get("FLEET_SUPERVISOR") or None), "FLEET_ROLE"
    if any(env.get(k) for k in GROK_MARKERS):
        return NO_ONE, "GROK"
    agent = env.get("FLEET_AGENT")
    if agent:
        if not AGENT_NAME.fullmatch(agent):
            return NO_ONE, "invalid FLEET_AGENT"
        return Identity(agent, "supervisor", None), "FLEET_AGENT"
    sid = valid_session_id(env.get("CLAUDE_CODE_SESSION_ID"))
    if sid:
        return Identity(f"claude-{sid[:4]}", "supervisor", None), "CLAUDE_CODE_SESSION_ID"
    sid = valid_session_id(fallback()) if fallback is not None else None
    if sid:
        return Identity(f"claude-{sid[:4]}", "supervisor", None), fallback_source
    if env.get("CLAUDECODE") == "1":
        return Identity("supervisor", "supervisor", None), "CLAUDECODE"
    return NO_ONE, ""


def _session_for_pid(env: Mapping[str, str]) -> str | None:
    """The session id the hooks recorded for CLAUDE_PID (the MCP server's fallback)."""
    pid = (env.get("CLAUDE_PID") or "").strip()
    if not PID.fullmatch(pid):
        return None
    from .paths import session_file   # lazy: paths is only needed on this path
    try:
        lines = session_file(pid).read_text(encoding="utf-8").splitlines()
    except (OSError, RuntimeError, ValueError):   # RuntimeError: no home directory
        return None
    return lines[0] if lines else None


def current_identity(env: Mapping[str, str] = os.environ,
                     session_id: str | None = None) -> Identity:
    """The CLI's identity, by identify() with the MCP server's and the hooks'
    precedence; the fallback is `session_id` if given, else the session file
    for CLAUDE_PID. No positive signal is role "none" (a plain terminal, or a
    worker's shell under a Codex daemon fleet didn't start): the CLI then only
    reads (ruling I2.2). A malformed worker or agent variable raises."""
    ident, source = identify(env, lambda: session_id or _session_for_pid(env), "session_id")
    if source.startswith("invalid"):
        raise IdentityError(source.removeprefix("invalid: "))
    return ident
