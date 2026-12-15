"""Harness-neutral driver contract: what a pilot holds to talk to one live worker.

A driver opens (or resumes) one vendor session, starts, steers and interrupts
turns, and reports what the harness says as fleet events through the `emit`
callable it was built with (the signature of `events.EventLog.emit`):

  session         the session is open; data.session_id, mode, watch
  turn_started    a turn this driver started; text = its input; data.turn_id, model, effort
  agent_message   a finished message from the agent; data.turn_id
  tool            a finished tool call or command; data.turn_id, item_type, status
  usage           data.input_tokens / output_tokens (session totals so far);
                  data.quota as well when the quota was just read
  turn_completed  a turn ended (completed or interrupted); text = final message;
                  data.turn_id, status, user (True when the driver didn't start it)
  user_turn       a turn the driver didn't start (someone typed into the session);
                  text = what they typed; data.turn_id
  error           the session failed; data.kind in ERROR_KINDS, data.code (raw),
                  data.message (the harness's own words)
  system          informational (fallbacks, denied approvals, retries, warnings)

Failures of a call (open, start_turn) raise DriverError; failures that happen
while a turn runs arrive as `error` events. Drivers never print to stdout.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

# plan: the user's plan does not include the model (not a rate limit: no cooldown)
ERROR_KINDS = ("rate", "auth", "plan", "other")
WORKER_VARS = ("FLEET_ROLE", "FLEET_AGENT", "FLEET_SUPERVISOR", "FLEET_BUS")


@dataclass
class WorkerSpec:
    name: str
    provider: str
    adapter: str
    cwd: str
    model: str | None
    effort: str | None
    brief_text: str
    resume: str | None
    supervisor: str
    bus_root: str
    sandbox: str
    python: str     # with fleet_py, the command of the fleet MCP server injected into the worker
    fleet_py: str


@dataclass
class OpenResult:
    session_id: str
    mode: Literal["shared", "private"]
    watch_hint: str


class DriverError(Exception):
    """A driver call failed. `kind` follows ERROR_KINDS. `model`: for a plan
    error, the model id it is about, when the driver is sure of it."""

    def __init__(self, message: str, *, kind: str = "other", code: object = None, model: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.model = model


class Driver(Protocol):
    def open(self) -> OpenResult:
        """Open the session (or resume spec.resume). Does not send the brief:
        the pilot calls start_turn(spec.brief_text)."""
        ...

    def start_turn(self, text: str, *, model: str | None = None, effort: str | None = None) -> str:
        """Start a turn while none runs; returns its id. A model or effort given
        here also applies to later turns."""
        ...

    def steer(self, text: str) -> bool:
        """Add text to the running turn. False when no turn runs or the turn
        ended underneath (the pilot re-decides the message)."""
        ...

    def interrupt(self) -> None: ...

    def set_model(self, model: str | None, effort: str | None) -> bool:
        """Use this model and/or effort from the next turn on (None keeps the
        current one). False when the harness can't change them."""
        ...

    def close(self) -> None:
        """Stop talking to the harness and end the processes this driver
        started. Idempotent."""
        ...

    @property
    def running(self) -> bool: ...

    @property
    def alive(self) -> bool: ...


def without_session_vars(base: Mapping[str, str]) -> dict[str, str]:
    """base minus the supervisor session's identity:
    - CLAUDECODE and every CLAUDE* variable except CLAUDE_CONFIG_DIR (ruling
      R17): a worker must not carry the Claude session's identity;
    - every ORCA_* variable: the Orca desktop app's global Grok hook reports
      a session's events to the Orca pane those name, so a worker started from
      a supervisor inside an Orca pane would report as that pane."""
    out = {}
    for k, v in base.items():
        up = k.upper()
        if up.startswith("CLAUDE") and up != "CLAUDE_CONFIG_DIR":
            continue
        if up.startswith("ORCA_"):
            continue
        out[k] = v
    return out


without_claude_vars = without_session_vars   # the name its first callers use


def worker_env(base: Mapping[str, str], *, name: str, supervisor: str, bus_root: str) -> dict[str, str]:
    """The environment of a process fleet launches for a worker: base without
    the supervisor session's variables (without_session_vars: Claude's and
    Orca's), with the worker's own FLEET_ROLE/AGENT/SUPERVISOR/BUS
    in place of any inherited ones."""
    env = {k: v for k, v in without_session_vars(base).items() if k.upper() not in WORKER_VARS}
    env.update({"FLEET_ROLE": "worker", "FLEET_AGENT": name, "FLEET_SUPERVISOR": supervisor,
                "FLEET_BUS": bus_root})
    return env
