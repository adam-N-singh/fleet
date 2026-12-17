#!/usr/bin/env bash
# fleet-dispatch.sh — launch a background worker on any configured provider.
#
# Usage:
#   fleet-dispatch.sh --provider <name> --brief <file>
#                     [--model <override>] [--effort <level>] [--cwd <dir>]
#                     [--resume <session_id>] [--task-type <type>]
#
# A provider with "live": true in the registry and a codex, grok or
# antigravity adapter runs as a live worker instead (fleet.py start, same
# arguments): the output adds NAME, EFFORT, MODE and WATCH lines. --task-type
# picks the registry's effort_by_task_type for live workers; one-shot workers
# ignore it.
#
# Output (machine-readable, one field per line):
#   DISPATCHED + TASK_ID/PROVIDER/MODEL/SESSION/LOG/CHECK   worker running
#   PROVIDER_UNAVAILABLE <provider>: <reason>   binary missing / cooldown / disabled
#   BUSY <provider>: <reason>                   concurrency cap reached
#   ERROR: <reason>                             bad input
#   (a terminal STATUS block)                   worker finished within ~10s
#
# On PROVIDER_UNAVAILABLE or BUSY, the supervisor should try the next
# provider in the routing cascade, and only absorb the task when no
# providers remain.
#
# Environment overrides:
#   FLEET_RUNS_DIR (default .fleet-runs)   FLEET_MAX_WORKERS_TOTAL (default 4)
#   FLEET_PROVIDERS (registry path)        FLEET_CODEX_SANDBOX (default workspace-write)

set -euo pipefail

# Workers never start workers: refuse inside a fleet worker before anything is
# parsed or exported, on the one-shot and the live path alike.
if [[ "${FLEET_ROLE:-}" == "worker" ]]; then
  echo "ERROR: fleet-dispatch.sh refuses to run inside a fleet worker (FLEET_ROLE=worker): workers never start workers" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Resolve a working Python (skips Windows Store stubs; may set PY to "py -3").
# shellcheck source=lib/python.sh
source "$SCRIPT_DIR/lib/python.sh"; fleet_resolve_python
RUNS_DIR="${FLEET_RUNS_DIR:-.fleet-runs}"
MAX_TOTAL="${FLEET_MAX_WORKERS_TOTAL:-4}"

PROVIDER="" BRIEF="" MODEL="" EFFORT="" WORKDIR="$(pwd)" RESUME="" TASK_TYPE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --provider) PROVIDER="$2"; shift 2 ;;
    --brief)    BRIEF="$2";    shift 2 ;;
    --model)    MODEL="$2";    shift 2 ;;
    --effort)   EFFORT="$2";   shift 2 ;;
    --cwd)      WORKDIR="$2";  shift 2 ;;
    --resume)   RESUME="$2";   shift 2 ;;
    --task-type) TASK_TYPE="$2"; shift 2 ;;
    -h|--help)  grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done

REG="${PY} $SCRIPT_DIR/registry.py"

# ---------- preflight --------------------------------------------------------

[[ -n "$PROVIDER" ]] || { echo "ERROR: --provider <name> is required (see: ${PY} $SCRIPT_DIR/registry.py list)" >&2; exit 2; }
if [[ -z "$BRIEF" || ! -s "$BRIEF" ]]; then
  echo "ERROR: --brief <file> is required and must be a non-empty file" >&2; exit 2
fi
[[ -d "$WORKDIR" ]] || { echo "ERROR: --cwd $WORKDIR is not a directory" >&2; exit 2; }
if ! git -C "$WORKDIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "ERROR: $WORKDIR is not inside a git repository (required so worker changes stay reviewable)" >&2
  exit 2
fi

$REG path >/dev/null || exit 1

ENABLED="$($REG get "$PROVIDER" enabled false)"
if [[ "$ENABLED" != "true" ]]; then
  echo "PROVIDER_UNAVAILABLE $PROVIDER: disabled or not in registry. Try the next provider in the cascade."
  exit 3
fi

ADAPTER="$($REG get "$PROVIDER" adapter "")"
ADAPTER_FILE="$SCRIPT_DIR/adapters/$ADAPTER.sh"
if [[ ! -f "$ADAPTER_FILE" ]]; then
  echo "ERROR: adapter '$ADAPTER' for provider '$PROVIDER' not found at $ADAPTER_FILE" >&2
  exit 2
fi
# shellcheck source=/dev/null
source "$ADAPTER_FILE"

# Live workers: fleet.py start does the rest (CLI lookup, model/effort
# resolution and validation, cooldown, caps, launch) and prints the DISPATCHED
# block. This comes before the one-shot checks below: they look for the CLI on
# PATH only (agy's Windows install folder is not on a desktop-launched PATH, and
# FLEET_CLI_<NAME> may point at a stub) and refuse --resume for adapters whose
# one-shot runs cannot resume (agy's live worker can).
if [[ "$($REG get "$PROVIDER" live false)" == "true" && ( "$ADAPTER" == "codex" || "$ADAPTER" == "grok" || "$ADAPTER" == "antigravity" ) ]]; then
  LIVE_ARGS=(start --provider "$PROVIDER" --brief "$BRIEF" --cwd "$WORKDIR")
  [[ -n "$MODEL" ]] && LIVE_ARGS+=(--model "$MODEL")
  [[ -n "$EFFORT" ]] && LIVE_ARGS+=(--effort "$EFFORT")
  [[ -n "$RESUME" ]] && LIVE_ARGS+=(--resume "$RESUME")
  [[ -n "$TASK_TYPE" ]] && LIVE_ARGS+=(--task-type "$TASK_TYPE")
  exec ${PY} "$SCRIPT_DIR/fleet.py" "${LIVE_ARGS[@]}"
fi

if ! command -v "$ADAPTER_BIN" >/dev/null 2>&1; then
  echo "PROVIDER_UNAVAILABLE $PROVIDER: '$ADAPTER_BIN' CLI is not installed or not on PATH. Try the next provider in the cascade."
  exit 3
fi

if [[ -n "$RESUME" && "$ADAPTER_SUPPORTS_RESUME" != "yes" ]]; then
  echo "ERROR: provider '$PROVIDER' does not support resume. Dispatch a fresh brief that summarizes the prior round." >&2
  exit 2
fi

[[ -n "$MODEL" ]] || MODEL="$($REG get "$PROVIDER" default_model "")"

mkdir -p "$RUNS_DIR"
RUNS_DIR="$(cd "$RUNS_DIR" && pwd)"

# Per-provider rate-limit cooldown
COOLDOWN_FILE="$RUNS_DIR/cooldown-$PROVIDER"
if [[ -f "$COOLDOWN_FILE" ]]; then
  NOW="$(date +%s)"
  UNTIL="$(cat "$COOLDOWN_FILE" 2>/dev/null || echo 0)"
  if [[ "$UNTIL" =~ ^[0-9]+$ ]] && (( NOW < UNTIL )); then
    echo "PROVIDER_UNAVAILABLE $PROVIDER: rate_limited (cooldown active, $(( UNTIL - NOW ))s remaining). Try the next provider in the cascade."
    exit 4
  fi
fi

# Concurrency: per-provider cap from registry, plus a global cap. Running
# one-shot workers and RUNNING/STARTING live workers count; idle live
# workers don't.
MAX_PROVIDER="$($REG get "$PROVIDER" max_workers 2)"
LIVE_TOTAL=""
LIVE_PROVIDER=""
# (tr: Windows Python ends the line with CRLF, and `read` would keep the CR)
COUNTS="$(${PY} "$SCRIPT_DIR/fleet.py" counts --provider "$PROVIDER" --runs-dir "$RUNS_DIR" | tr -d '\r')" || COUNTS=""
read -r _ LIVE_TOTAL _ LIVE_PROVIDER <<< "$COUNTS" || true
if ! [[ "$LIVE_TOTAL" =~ ^[0-9]+$ && "$LIVE_PROVIDER" =~ ^[0-9]+$ ]]; then
  # Fail open (a broken count must not block every dispatch), but never silently.
  echo "WARN: could not count running workers; cap not enforced" >&2
  LIVE_TOTAL=0
  LIVE_PROVIDER=0
fi
if (( LIVE_PROVIDER >= MAX_PROVIDER )); then
  echo "BUSY $PROVIDER: $LIVE_PROVIDER workers running (provider max $MAX_PROVIDER). Try another provider or wait."
  exit 5
fi
if (( LIVE_TOTAL >= MAX_TOTAL )); then
  echo "BUSY fleet: $LIVE_TOTAL workers running across all providers (max $MAX_TOTAL). Wait for one to finish."
  exit 5
fi

# ---------- dispatch ---------------------------------------------------------

TASK_ID="$(date +%Y%m%d-%H%M%S)-$PROVIDER-$$"
TASK_DIR="$RUNS_DIR/$TASK_ID"
mkdir -p "$TASK_DIR"
cp "$BRIEF" "$TASK_DIR/brief.md"

# Snapshot the workspace state BEFORE the worker starts, so diff review can
# distinguish the worker's changes from anything that was already dirty.
{
  echo "revision $(git -C "$WORKDIR" rev-parse HEAD 2>/dev/null || echo unknown)"
  echo "branch $(git -C "$WORKDIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
  git -C "$WORKDIR" status --porcelain 2>/dev/null
} > "$TASK_DIR/pre-state" || true

# Worker identity tags (FLEET_ROLE is what the fleet tools check first).
SUPERVISOR_NAME="$(${PY} "$SCRIPT_DIR/fleet.py" whoami 2>/dev/null || echo supervisor)"
WORKER_BUS="${FLEET_BUS:-$(${PY} "$SCRIPT_DIR/fleet.py" whoami --bus --cwd "$WORKDIR" 2>/dev/null || true)}"

# The supervisor session's own identity stays behind: ORCA_* would make the
# worker report its events as the supervisor's Orca pane (Orca's global
# Grok hook).
drop_session_vars() {
  local v
  for v in $(compgen -e); do
    case "$v" in [Oo][Rr][Cc][Aa]_*) unset "$v" ;; esac
  done
}

CMD=()
CMD_STDIN="yes"
adapter_build_cmd "$MODEL" "$EFFORT" "$WORKDIR" "$RESUME" "$TASK_DIR/brief.md"

${PY} - "$TASK_DIR/meta.json" "$TASK_ID" "$PROVIDER" "$ADAPTER" "$MODEL" "$ADAPTER_EVENT_FORMAT" <<'PYEOF'
import json, sys, time
_, path, task_id, provider, adapter, model, fmt = sys.argv
json.dump({"task_id": task_id, "provider": provider, "adapter": adapter,
           "model": model, "format": fmt, "started": int(time.time())},
          open(path, "w"))
PYEOF
printf '%s\n' "${CMD[*]}" > "$TASK_DIR/command"

if [[ "$CMD_STDIN" == "yes" ]]; then
  (
    set +e
    cd "$WORKDIR"
    drop_session_vars
    export FLEET_ROLE=worker FLEET_AGENT="$PROVIDER-$TASK_ID" FLEET_SUPERVISOR="$SUPERVISOR_NAME"
    [[ -n "$WORKER_BUS" ]] && export FLEET_BUS="$WORKER_BUS"
    "${CMD[@]}" < "$TASK_DIR/brief.md" > "$TASK_DIR/events.jsonl" 2> "$TASK_DIR/stderr.log"
    echo "$?" > "$TASK_DIR/exit-code"
  ) >/dev/null 2>&1 &
else
  (
    set +e
    cd "$WORKDIR"
    drop_session_vars
    export FLEET_ROLE=worker FLEET_AGENT="$PROVIDER-$TASK_ID" FLEET_SUPERVISOR="$SUPERVISOR_NAME"
    [[ -n "$WORKER_BUS" ]] && export FLEET_BUS="$WORKER_BUS"
    "${CMD[@]}" > "$TASK_DIR/events.jsonl" 2> "$TASK_DIR/stderr.log"
    echo "$?" > "$TASK_DIR/exit-code"
  ) >/dev/null 2>&1 &
fi
WORKER_PID=$!
disown "$WORKER_PID" 2>/dev/null || true
# Git Bash: $! is an MSYS pid; record the Windows pid too, for the Python
# side's liveness check (fleet.py counts).
if [[ -r "/proc/$WORKER_PID/winpid" ]]; then
  cat "/proc/$WORKER_PID/winpid" > "$TASK_DIR/winpid" 2>/dev/null || true
fi
echo "$WORKER_PID" > "$TASK_DIR/pid"

# Wait briefly for a session id, or catch an immediate failure.
SESSION=""
for _ in $(seq 1 20); do
  [[ -f "$TASK_DIR/exit-code" ]] && break
  if [[ -s "$TASK_DIR/events.jsonl" ]]; then
    SESSION="$(${PY} "$SCRIPT_DIR/parse_events.py" "$TASK_DIR/events.jsonl" session --format "$ADAPTER_EVENT_FORMAT" 2>/dev/null || true)"
    [[ -n "$SESSION" ]] && break
  fi
  sleep 0.5
done

if [[ -f "$TASK_DIR/exit-code" ]]; then
  # Invoked via `bash` rather than directly: plugin installs, zip extraction,
  # and Windows checkouts routinely drop the executable bit, and a failed exec
  # here would swallow the terminal status of every fast-failing worker.
  exec bash "$SCRIPT_DIR/fleet-status.sh" "$TASK_ID"
fi

echo "DISPATCHED"
echo "TASK_ID $TASK_ID"
echo "PROVIDER $PROVIDER"
echo "MODEL ${MODEL:-(cli default)}"
echo "SESSION ${SESSION:-pending}"
echo "LOG $TASK_DIR/events.jsonl"
echo "CHECK bash $SCRIPT_DIR/fleet-status.sh $TASK_ID"
