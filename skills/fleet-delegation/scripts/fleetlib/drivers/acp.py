"""Plain-ACP pieces shared by the live drivers that speak the Agent Client
Protocol (JSON-RPC on stdio): the `initialize` payload, error classification by
text, usage and stop-reason mapping, the session params that inject the fleet
MCP server, the permission answer (allow-once, never allow-always), and the
configOptions reader. What differs per agent (queues, prompt ids, extensions)
stays in each driver.
"""
from __future__ import annotations

import re
from typing import Any

from ..inspectors import CLIENT_VERSION
from .base import WorkerSpec

# No rate or auth failure was recorded live (findings, "Errors"): classify by text.
RATE_RE = re.compile(r"rate.?limit|quota|usage limit|too many requests|\b429\b", re.I)
AUTH_RE = re.compile(r"authenticat|unauthori[sz]ed|not logged in|log ?in|subscription", re.I)

INITIALIZE = {"protocolVersion": 1,
              "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
              "clientInfo": {"name": "fleet", "version": CLIENT_VERSION}}


def classify_text(text: str | None) -> str:
    """rate | auth | other, by the error text. Rate wins over auth when both
    match ("usage limit of your subscription")."""
    text = text or ""
    if RATE_RE.search(text):
        return "rate"
    if AUTH_RE.search(text):
        return "auth"
    return "other"


def usage(u: Any, keys: dict[str, str]) -> dict[str, int]:
    """An agent's usage object -> the fleet's usage keys. `keys` maps each
    fleet key to the agent's field name; non-int values are skipped."""
    if not isinstance(u, dict):
        return {}
    return {k: u[v] for k, v in keys.items() if isinstance(u.get(v), int)}


def status(stop_reason: Any) -> str:
    return "interrupted" if stop_reason == "cancelled" else "completed"


def session_params(spec: WorkerSpec) -> dict:
    """session/new (or session/resume) params: the fleet MCP server with the
    worker's identity, since the agent starts MCP servers with a bare
    environment plus the entry's own env list."""
    identity = (("FLEET_ROLE", "worker"), ("FLEET_AGENT", spec.name), ("FLEET_SUPERVISOR", spec.supervisor),
                ("FLEET_BUS", spec.bus_root))
    params: dict[str, Any] = {"cwd": spec.cwd, "mcpServers": [{
        "name": "fleet",
        "command": spec.python,
        "args": [spec.fleet_py, "mcp"],
        "env": [{"name": k, "value": v} for k, v in identity],   # a name/value list, as recorded
    }]}
    if spec.resume:
        params = {"sessionId": spec.resume, **params}
    return params


def answer_permission(params: dict) -> tuple[dict, str, dict]:
    """A session/request_permission -> (response, system-event text, system-event
    data). The allow-once option is picked, as `--always-approve` would, never
    allow-always (R18); without one the request is cancelled."""
    call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    title = call.get("title") or call.get("kind") or "a tool call"
    options = [o for o in params.get("options") or [] if isinstance(o, dict)]
    pick = next((o for o in options if o.get("kind") == "allow_once"), None)
    data = {"method": "session/request_permission", "tool_call_id": call.get("toolCallId")}
    if pick is not None:
        return ({"outcome": {"outcome": "selected", "optionId": pick.get("optionId")}},
                f"allowed once: {title}",
                {**data, "outcome": "selected", "option_id": pick.get("optionId")})
    return ({"outcome": {"outcome": "cancelled"}},
            f"cancelled a permission request with no allow-once option: {title}",
            {**data, "outcome": "cancelled"})


def note_config(res: Any, effort_id: str) -> tuple[str | None, str | None, dict[str, str]]:
    """(current model, current value of `effort_id`, model id -> display name)
    from a result's configOptions; None where absent. A plan error names its
    model by the display names."""
    model: str | None = None
    effort: str | None = None
    names: dict[str, str] = {}
    opts = res.get("configOptions") if isinstance(res, dict) else None
    for opt in opts or []:
        if not isinstance(opt, dict):
            continue
        if opt.get("id") == "model":
            names.update({o["value"]: o.get("name") or "" for o in opt.get("options") or []
                          if isinstance(o, dict) and isinstance(o.get("value"), str)})
        if isinstance(opt.get("currentValue"), str):
            if opt.get("id") == "model":
                model = opt["currentValue"]
            elif opt.get("id") == effort_id:
                effort = opt["currentValue"]
    return model, effort, names
