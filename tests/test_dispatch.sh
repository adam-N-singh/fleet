#!/usr/bin/env bash
# Integration tests for the provider-agnostic core: registry resolution,
# dispatch preflight, background execution, status classification,
# per-provider cooldown isolation, concurrency caps, and cascade signaling —
# exercised against stub CLIs (tests/stubs/) that mimic each real CLI's
# documented output. No network, no real providers, hermetic HOME.
#
# Run: bash tests/test_dispatch.sh          (from the repo root or anywhere)
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPTS="$ROOT/skills/fleet-delegation/scripts"
STUBS="$ROOT/tests/stubs"

# ---------- tiny assertion harness ------------------------------------------

PASS=0; FAIL=0
pass() { PASS=$((PASS + 1)); echo "  ok  - $1"; }
fail() { FAIL=$((FAIL + 1)); echo "FAIL  - $1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/        | /'; }

expect_contains() {  # OUTPUT NEEDLE NAME
  if printf '%s' "$1" | grep -qF -- "$2"; then pass "$3"; else fail "$3 (missing: $2)" "$1"; fi
}
expect_not_contains() {
  if printf '%s' "$1" | grep -qF -- "$2"; then fail "$3 (unexpected: $2)" "$1"; else pass "$3"; fi
}
expect_rc() {  # ACTUAL EXPECTED NAME
  if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (exit $1, wanted $2)"; fi
}

# ---------- hermetic environment --------------------------------------------

# A python that actually works (Windows ships broken store aliases for
# python/python3, so probe by executing, not by command -v).
if [ -z "${FLEET_PYTHON:-}" ]; then
  for cand in python3 python py; do
    if "$cand" -c "pass" >/dev/null 2>&1; then export FLEET_PYTHON="$cand"; break; fi
  done
fi
[ -n "${FLEET_PYTHON:-}" ] || { echo "no working python found"; exit 1; }

WORK="$(mktemp -d)"
cleanup() { rm -rf "$WORK" 2>/dev/null || true; }
trap cleanup EXIT

export HOME="$WORK/home"
export USERPROFILE="$HOME"
mkdir -p "$HOME"
export PATH="$STUBS:$PATH"
chmod +x "$STUBS"/* 2>/dev/null || true

REPO="$WORK/repo"
mkdir -p "$REPO"
git -C "$REPO" init -q
echo hello > "$REPO/README.md"
git -C "$REPO" -c user.email=t@t -c user.name=t add -A
git -C "$REPO" -c user.email=t@t -c user.name=t commit -qm init

REG="$WORK/providers.json"
cat > "$REG" <<'EOF'
{
  "providers": {
    "codex":   {"enabled": true,  "adapter": "codex",   "access": "subscription",
                "default_model": "", "max_workers": 1},
    "copilot": {"enabled": true,  "adapter": "copilot", "access": "subscription",
                "default_model": ""},
    "parked":  {"enabled": false, "adapter": "codex",   "access": "subscription"},
    "ghost":   {"enabled": true,  "adapter": "amp",     "access": "api",
                "default_model": ""}
  },
  "routing": {"prefer_order": ["codex", "copilot"]}
}
EOF
export FLEET_PROVIDERS="$REG"

BRIEF="$WORK/brief.md"
echo "# Task: do the stub thing" > "$BRIEF"

dispatch() { bash "$SCRIPTS/fleet-dispatch.sh" "$@" 2>&1; }
status()   { bash "$SCRIPTS/fleet-status.sh" "$@" 2>&1; }
task_id_of() { printf '%s\n' "$1" | sed -n 's/^TASK_ID //p'; }

wait_exit_code() {  # TASK_ID [SECONDS]
  local i deadline="${2:-20}"
  for i in $(seq 1 $((deadline * 2))); do
    [ -f "$REPO/.fleet-runs/$1/exit-code" ] && return 0
    sleep 0.5
  done
  return 1
}

cd "$REPO"

# ---------- preflight failures ----------------------------------------------

OUT="$(FLEET_PROVIDERS="$WORK/nowhere.json" dispatch --provider codex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 1 "no registry anywhere -> exit 1"

OUT="$(dispatch --provider codex --brief "$WORK/does-not-exist.md")"; RC=$?
expect_rc "$RC" 2 "missing brief -> exit 2"

# Workers never start workers: a worker's shell (FLEET_ROLE=worker) is refused
# before anything is parsed or exported, and nothing is dispatched.
runs_count() { ls -1 "$REPO/.fleet-runs" 2>/dev/null | wc -l | tr -d ' '; }
BEFORE="$(runs_count)"
OUT="$(FLEET_ROLE=worker FLEET_AGENT=codex-9 dispatch --provider codex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 2 "FLEET_ROLE=worker -> exit 2"
expect_contains "$OUT" "ERROR: fleet-dispatch.sh refuses to run inside a fleet worker (FLEET_ROLE=worker)" \
  "FLEET_ROLE=worker refusal says why"
expect_not_contains "$OUT" "DISPATCHED" "FLEET_ROLE=worker dispatches nothing"
OUT="$(FLEET_ROLE=worker dispatch --bogus-flag)"; RC=$?
expect_rc "$RC" 2 "FLEET_ROLE=worker is refused before the arguments are parsed"
expect_contains "$OUT" "refuses to run inside a fleet worker" "refusal comes before argument errors"
[ "$(runs_count)" = "$BEFORE" ] && pass "FLEET_ROLE=worker leaves no task dir" \
  || fail "FLEET_ROLE=worker leaves no task dir"

NONGIT="$WORK/plain"; mkdir -p "$NONGIT"
OUT="$(dispatch --provider codex --brief "$BRIEF" --cwd "$NONGIT")"; RC=$?
expect_rc "$RC" 2 "non-git workdir refused"
expect_contains "$OUT" "not inside a git repository" "non-git error names the reason"

OUT="$(dispatch --provider parked --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 3 "disabled provider -> exit 3"
expect_contains "$OUT" "PROVIDER_UNAVAILABLE" "disabled provider signals cascade"

OUT="$(dispatch --provider ghost --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 3 "missing CLI binary -> exit 3"
expect_contains "$OUT" "not installed" "missing binary names the reason"

OUT="$(dispatch --provider copilot --brief "$BRIEF" --resume some-session)"; RC=$?
expect_rc "$RC" 2 "resume on non-resumable adapter refused"
expect_contains "$OUT" "does not support resume" "resume refusal explains itself"

# ---------- happy path: dispatch, background execution, DONE ----------------

# (ORCA_* set in the supervisor's env must not reach the worker; the stub
# records its env var names)
OUT="$(env ORCA_PANE_KEY=pane-1 ORCA_AGENT_HOOK_TOKEN=tok STUB_ENV_LOG="$WORK/oneshot-env.log"        bash "$SCRIPTS/fleet-dispatch.sh" --provider codex --brief "$BRIEF" 2>&1)"
expect_contains "$OUT" "DISPATCHED" "codex dispatch launches"
expect_contains "$OUT" "SESSION th_stub1" "session id extracted while running"
TID="$(task_id_of "$OUT")"

for f in brief.md meta.json pid command pre-state; do
  [ -f "$REPO/.fleet-runs/$TID/$f" ] && pass "task dir has $f" || fail "task dir has $f"
done

OUT="$(status "$TID")"
expect_contains "$OUT" "STATUS RUNNING" "worker classified RUNNING while alive"

wait_exit_code "$TID" || fail "worker never finished"
OUT="$(status "$TID")"
expect_contains "$OUT" "STATUS DONE" "clean exit + completed -> DONE"
expect_contains "$OUT" "stub codex finished the task" "final message surfaced"
expect_contains "$OUT" "input_tokens" "usage surfaced for the ledger"
expect_contains "$OUT" "ledger.py append" "DONE prompts an outcome record"
ENVLOG="$(cat "$WORK/oneshot-env.log" 2>/dev/null | tr -d '\r')"
expect_contains "$ENVLOG" "PATH" "one-shot worker env was recorded"
expect_not_contains "$ENVLOG" "ORCA_" "one-shot worker env has no ORCA_* variables"
expect_contains "$ENVLOG" "FLEET_ROLE=worker" "one-shot worker is tagged FLEET_ROLE=worker"
expect_contains "$ENVLOG" "FLEET_AGENT=codex-$TID" "one-shot worker is tagged with its FLEET_AGENT"

# text-format provider end to end (also proves argv-brief CMD_STDIN=no path)
OUT="$(dispatch --provider copilot --brief "$BRIEF")"
expect_contains "$OUT" "STATUS DONE" "copilot (text format) completes"
expect_contains "$OUT" "stub copilot did the thing" "text final message surfaced"

# ---------- failure classification ------------------------------------------

OUT="$(STUB_MODE=fail dispatch --provider codex --brief "$BRIEF")"
expect_contains "$OUT" "STATUS FAILED" "generic failure -> FAILED"
expect_contains "$OUT" "boom" "stderr surfaced on failure"

OUT="$(STUB_MODE=auth dispatch --provider codex --brief "$BRIEF")"
expect_contains "$OUT" "STATUS AUTH_ERROR" "auth pattern -> AUTH_ERROR"
[ ! -f "$REPO/.fleet-runs/cooldown-codex" ] \
  && pass "auth error sets no cooldown" || fail "auth error sets no cooldown"

# ---------- concurrency caps -------------------------------------------------

# If the running workers can't be counted, dispatch still goes ahead (fail
# open), but says so on stderr rather than silently counting zero.
BADPY="$WORK/badcounts-py"
cat > "$BADPY" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do [ "\$a" = counts ] && { echo "counts exploded" >&2; exit 1; }; done
exec $FLEET_PYTHON "\$@"
EOF
chmod +x "$BADPY"
OUT="$(FLEET_PYTHON="$BADPY" dispatch --provider copilot --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 0 "dispatch goes ahead when counts fails"
expect_contains "$OUT" "WARN: could not count running workers; cap not enforced" \
  "a failed count is reported on stderr"
copilot_tid() { printf '%s\n' "$1" | grep -o '[0-9]\{8\}-[0-9]\{6\}-copilot-[0-9]*' | head -1; }
[ -n "$(copilot_tid "$OUT")" ] && pass "the worker still runs" || fail "the worker still runs" "$OUT"
wait_exit_code "$(copilot_tid "$OUT")" || true
OUT="$(dispatch --provider copilot --brief "$BRIEF")"
expect_not_contains "$OUT" "WARN: could not count" "no warning when counts works"
wait_exit_code "$(copilot_tid "$OUT")" || true

OUT="$(STUB_MODE=hang dispatch --provider codex --brief "$BRIEF")"
HANG_TID="$(task_id_of "$OUT")"
expect_contains "$OUT" "DISPATCHED" "hang worker launches"

OUT="$(dispatch --provider codex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 5 "per-provider cap -> BUSY exit 5"
expect_contains "$OUT" "BUSY codex" "BUSY names the provider"

OUT="$(FLEET_MAX_WORKERS_TOTAL=1 dispatch --provider copilot --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 5 "global cap -> BUSY exit 5"
expect_contains "$OUT" "BUSY fleet" "global BUSY names the fleet"

# INCOMPLETE: worker process killed without writing an exit code
HANG_PID="$(cat "$REPO/.fleet-runs/$HANG_TID/pid")"
kill "$HANG_PID" 2>/dev/null; sleep 1
OUT="$(status "$HANG_TID")"
expect_contains "$OUT" "STATUS INCOMPLETE" "dead worker without exit code -> INCOMPLETE"

# ---------- rate limits, cooldown, cascade isolation ------------------------

OUT="$(STUB_MODE=rate dispatch --provider codex --brief "$BRIEF")"
expect_contains "$OUT" "STATUS RATE_LIMITED" "rate pattern -> RATE_LIMITED"
expect_contains "$OUT" "COOLDOWN_UNTIL" "cooldown announced"
[ -f "$REPO/.fleet-runs/cooldown-codex" ] \
  && pass "cooldown file written" || fail "cooldown file written"

OUT="$(dispatch --provider codex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 4 "cooldown blocks re-dispatch (exit 4)"
expect_contains "$OUT" "rate_limited" "cooldown block signals cascade"

OUT="$(dispatch --provider copilot --brief "$BRIEF")"
expect_contains "$OUT" "STATUS DONE" "cooldown is per-provider: copilot unaffected"

OUT="$(status --all)"
expect_contains "$OUT" "COOLDOWN_ACTIVE codex" "--all reports active cooldowns"

# ---------- live workers (codex app-server fake) ----------------------------
# lcodex is a live codex provider; the same name in ONESHOT_REG is a one-shot
# provider, so a one-shot dispatch can be checked against a live worker's
# RUNNING/IDLE state under one per-provider cap.

LIVE_REG="$WORK/providers-live.json"
cat > "$LIVE_REG" <<'EOF'
{"providers": {"lcodex": {"enabled": true, "adapter": "codex", "access": "subscription",
                          "default_model": "", "max_workers": 1, "live": true},
               "lagy": {"enabled": true, "adapter": "antigravity", "access": "subscription",
                        "max_workers": 1, "live": true}}}
EOF
ONESHOT_REG="$WORK/providers-oneshot.json"
cat > "$ONESHOT_REG" <<'EOF'
{"providers": {"lcodex": {"enabled": true, "adapter": "codex", "access": "subscription",
                          "default_model": "", "max_workers": 1}}}
EOF
FLEET_CLI_CODEX="$("$FLEET_PYTHON" -c 'import json,sys; print(json.dumps([sys.executable, sys.argv[1]]))' "$STUBS/fake_codex_app.py")"
export FLEET_CLI_CODEX
# The fake stands in for agy everywhere: without it cli_argv would find the real
# one in its install folder. Never start a worker or an inspect without it.
FLEET_CLI_AGY="$("$FLEET_PYTHON" -c 'import json,sys; print(json.dumps([sys.executable, sys.argv[1]]))' "$STUBS/fake_agy.py")"
export FLEET_CLI_AGY
export FLEET_BUS="$WORK/bus"
export FAKE_CODEX_SCRIPT="$WORK/fake-codex-script.json"
echo '{"turns": [{"fixture": "turn_interrupt.jsonl"}]}' > "$FAKE_CODEX_SCRIPT"

live_ctl() {  # TASK_DIR OP : write a control file the pilot consumes
  "$FLEET_PYTHON" -c 'import sys; sys.path.insert(0, sys.argv[1]); from fleetlib.pilot import write_control; write_control(sys.argv[2], sys.argv[3], "you")' \
    "$SCRIPTS" "$1" "$2"
}
live_pid() {  # TASK_DIR
  "$FLEET_PYTHON" -c 'import json,sys; print(json.load(open(sys.argv[1]))["pilot_pid"])' "$1/state.json" 2>/dev/null
}
live_kill() {  # TASK_DIR : stop the pilot, or kill it if it won't go
  local pid i
  pid="$(live_pid "$1")"; [ -n "$pid" ] || return 0
  live_ctl "$1" stop 2>/dev/null
  for i in $(seq 1 20); do
    "$FLEET_PYTHON" -c 'import sys; sys.path.insert(0, sys.argv[1]); from fleetlib.state import pid_alive; sys.exit(0 if pid_alive(int(sys.argv[2])) else 1)' \
      "$SCRIPTS" "$pid" || return 0
    sleep 0.5
  done
  "$FLEET_PYTHON" -c 'import os,signal,sys; os.kill(int(sys.argv[1]), signal.SIGTERM)' "$pid" 2>/dev/null || true
}
wait_live_status() {  # TASK_ID STATUS [SECONDS]
  local i
  for i in $(seq 1 $(( ${3:-20} * 2 ))); do
    status "$1" | grep -qx "STATUS $2" && return 0
    sleep 0.5
  done
  return 1
}
LIVE_TDS=()
cleanup() {
  local td
  for td in ${LIVE_TDS[@]+"${LIVE_TDS[@]}"}; do live_kill "$td"; done
  rm -rf "$WORK" 2>/dev/null || true
}

OUT="$(FLEET_ROLE=worker FLEET_AGENT=codex-9 FLEET_PROVIDERS="$LIVE_REG" dispatch --provider lcodex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 2 "FLEET_ROLE=worker refuses the live path too"
expect_not_contains "$OUT" "DISPATCHED" "FLEET_ROLE=worker starts no live worker"

# A live start needs a fleet identity (ruling I2.2): outside Claude Code that is
# FLEET_AGENT, as a user in a plain terminal would set it.
OUT="$(unset CLAUDECODE CLAUDE_CODE_SESSION_ID CLAUDE_PID FLEET_AGENT
       FLEET_PROVIDERS="$LIVE_REG" dispatch --provider lcodex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 2 "live dispatch with no fleet identity -> exit 2"
expect_contains "$OUT" "no fleet identity: run this from Claude Code, or set FLEET_AGENT=<supervisor name>" \
  "live dispatch with no fleet identity says how to get one"

# A live provider whose CLI is missing is PROVIDER_UNAVAILABLE (exit 3), as on the
# one-shot path: fleet.py start makes that check now, so the shell's PATH-only
# check doesn't refuse a CLI that only fleet can find (agy's install folder).
NOCODEX_PATH=""
IFS=: read -ra PATH_PARTS <<< "$PATH"
for p in "${PATH_PARTS[@]}"; do
  for c in codex codex.cmd codex.exe codex.bat codex.ps1; do [ -e "$p/$c" ] && continue 2; done
  NOCODEX_PATH="${NOCODEX_PATH:+$NOCODEX_PATH:}$p"
done
OUT="$(unset FLEET_CLI_CODEX
       PATH="$NOCODEX_PATH" FLEET_AGENT=claude-test FLEET_PROVIDERS="$LIVE_REG" dispatch --provider lcodex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 3 "live dispatch with the CLI missing -> exit 3"
expect_contains "$OUT" "PROVIDER_UNAVAILABLE lcodex: 'codex' CLI is not installed or not on PATH" \
  "live dispatch with the CLI missing says PROVIDER_UNAVAILABLE"
expect_not_contains "$OUT" "DISPATCHED" "live dispatch with the CLI missing starts no worker"

OUT="$(FLEET_AGENT=claude-test FLEET_PROVIDERS="$LIVE_REG" dispatch --provider lcodex --brief "$BRIEF" --task-type review)"; RC=$?
LTID="$(task_id_of "$OUT")"
[ -n "$LTID" ] && LIVE_TDS+=("$REPO/.fleet-runs/$LTID")
expect_rc "$RC" 0 "live codex dispatch exits 0"
expect_contains "$OUT" "DISPATCHED" "live codex dispatch via fleet-dispatch.sh launches"
expect_contains "$OUT" "NAME lcodex-1" "live dispatch prints NAME"
expect_contains "$OUT" "MODE shared" "live dispatch prints MODE"
expect_contains "$OUT" "EFFORT (cli default) (source: cli default)" "live dispatch prints EFFORT and its source"
[ -f "$REPO/.fleet-runs/$LTID/state.json" ] && pass "live task dir has state.json" || fail "live task dir has state.json"
[ -f "$REPO/.fleet-runs/$LTID/pre-state" ] && pass "live task dir has pre-state" || fail "live task dir has pre-state"

wait_live_status "$LTID" RUNNING || fail "live worker never RUNNING"
OUT="$(status "$LTID")"
expect_contains "$OUT" "STATUS RUNNING" "live worker RUNNING via fleet-status.sh"
expect_contains "$OUT" "NAME lcodex-1" "fleet-status.sh reports the live worker's NAME"

OUT="$(FLEET_PROVIDERS="$ONESHOT_REG" dispatch --provider lcodex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 5 "one-shot dispatch is BUSY while a live worker is RUNNING (max_workers 1)"
expect_contains "$OUT" "BUSY lcodex: 1 workers running" "BUSY counts the live worker"

OUT="$(FLEET_POLL_INTERVAL=1 status --wait "$LTID" --timeout 2)"
expect_contains "$OUT" "WAIT_TIMEOUT" "--wait keeps waiting while the live worker is RUNNING"

live_ctl "$REPO/.fleet-runs/$LTID" interrupt
wait_live_status "$LTID" IDLE || fail "live worker never IDLE after interrupt"
OUT="$(status "$LTID")"
expect_contains "$OUT" "STATUS IDLE" "interrupted live worker is IDLE"
OUT="$(FLEET_POLL_INTERVAL=1 status --wait "$LTID" --timeout 20)"
expect_contains "$OUT" "STATUS IDLE" "--wait returns for an IDLE live worker"
expect_not_contains "$OUT" "WAIT_TIMEOUT" "--wait does not time out on an IDLE live worker"

OUT="$(FLEET_PROVIDERS="$ONESHOT_REG" dispatch --provider lcodex --brief "$BRIEF")"; RC=$?
expect_rc "$RC" 0 "one-shot dispatch is not BUSY when the live worker is IDLE"
expect_contains "$OUT" "DISPATCHED" "one-shot dispatch launches beside an IDLE live worker"
OTID="$(task_id_of "$OUT")"
[ -n "$OTID" ] && { wait_exit_code "$OTID" || fail "one-shot beside the live worker never finished"; }

OUT="$(status --all)"
expect_contains "$OUT" "TASK $LTID" "--all lists live tasks"

live_kill "$REPO/.fleet-runs/$LTID"
wait_live_status "$LTID" DONE 10 && pass "stop control ends the live worker as DONE" \
  || fail "stop control ends the live worker as DONE" "$(status "$LTID")"

# Antigravity is a live adapter too. agy is not on this PATH (fleet.py start finds
# the CLI itself, and FLEET_CLI_AGY is the fake), and agy.sh says "no resume" for
# one-shot runs: neither may stop a live dispatch in the shell.
OUT="$(FLEET_AGENT=claude-test FLEET_PROVIDERS="$LIVE_REG" dispatch --provider lagy --brief "$BRIEF")"; RC=$?
ATID="$(task_id_of "$OUT")"
[ -n "$ATID" ] && LIVE_TDS+=("$REPO/.fleet-runs/$ATID")
expect_rc "$RC" 0 "live antigravity dispatch exits 0"
expect_contains "$OUT" "DISPATCHED" "live antigravity dispatch via fleet-dispatch.sh launches"
expect_contains "$OUT" "NAME lagy-1" "live antigravity dispatch prints NAME"
expect_contains "$OUT" "MODE private" "live antigravity dispatch prints MODE private"
live_kill "$REPO/.fleet-runs/$ATID"
wait_live_status "$ATID" DONE 10 && pass "stop control ends the live antigravity worker as DONE" \
  || fail "stop control ends the live antigravity worker as DONE" "$(status "$ATID")"

# ---------- summary ----------------------------------------------------------

echo ""
echo "$PASS passed, $FAIL failed"
[ "$FAIL" = "0" ]
