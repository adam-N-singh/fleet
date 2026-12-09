"""Who is this process: a supervisor (the Claude session) or a fleet worker."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal, Mapping


class IdentityError(Exception):
    pass


@dataclass(frozen=True)
class Identity:
    name: str
    role: Literal["supervisor", "worker"]
    supervisor: str | None


def current_identity(env: Mapping[str, str] = os.environ,
                     session_id: str | None = None) -> Identity:
    """FLEET_ROLE is checked before any other signal, so a worker launched
    from inside a Claude session never mistakes itself for the supervisor."""
    if env.get("FLEET_ROLE") == "worker":
        agent = env.get("FLEET_AGENT")
        if not agent:
            raise IdentityError("FLEET_ROLE=worker but FLEET_AGENT is not set")
        return Identity(agent, "worker", env.get("FLEET_SUPERVISOR") or None)
    if env.get("FLEET_AGENT"):
        return Identity(env["FLEET_AGENT"], "supervisor", None)
    sid = session_id or env.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        return Identity(f"claude-{sid[:4]}", "supervisor", None)
    return Identity("supervisor", "supervisor", None)
