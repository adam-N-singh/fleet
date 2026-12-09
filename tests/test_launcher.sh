#!/usr/bin/env bash
# Tests for Python resolution (lib/python.sh) and the polyglot launcher
# (fleet-run.cmd). On Windows, broken Microsoft Store stubs named python and
# python3 are put first on PATH to prove they are skipped.
#
# Run: bash tests/test_launcher.sh          (from the repo root or anywhere)
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPTS="$ROOT/skills/fleet-delegation/scripts"

# ---------- tiny assertion harness ------------------------------------------

PASS=0; FAIL=0
pass() { PASS=$((PASS + 1)); echo "  ok  - $1"; }
fail() { FAIL=$((FAIL + 1)); echo "FAIL  - $1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/        | /'; }

expect_contains() {  # OUTPUT NEEDLE NAME
  if printf '%s' "$1" | grep -qF -- "$2"; then pass "$3"; else fail "$3 (missing: $2)" "$1"; fi
}
expect_rc() {  # ACTUAL EXPECTED NAME
  if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (exit $1, wanted $2)"; fi
}

WORK="$(mktemp -d)"
cleanup() { rm -rf "$WORK" 2>/dev/null || true; }
trap cleanup EXIT

# A path as the OS's own programs (cmd.exe, Python) spell it.
native() { if [ "${OS:-}" = "Windows_NT" ]; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

# Hermetic home: the launchers cache the interpreter they verified in
# <home>/.fleet/python-path, and these tests must never write the real one.
export HOME="$WORK/home"
mkdir -p "$HOME"
USERPROFILE="$(native "$HOME")"; export USERPROFILE

# ---------- broken python stubs ahead of everything on PATH ------------------

# Only on Windows: elsewhere python3 is the real interpreter and there is no
# `py` fallback, so shadowing it would make resolution impossible.
if [ "${OS:-}" = "Windows_NT" ]; then
  mkdir -p "$WORK/badbin"
  for n in python3 python; do
    printf '#!/bin/sh\necho "Python was not found" >&2\nexit 9009\n' > "$WORK/badbin/$n"
    chmod +x "$WORK/badbin/$n"
  done
  export PATH="$WORK/badbin:$PATH"
fi
unset FLEET_PYTHON

# ---------- lib/python.sh -----------------------------------------------------

out="$(. "$SCRIPTS/lib/python.sh"; fleet_resolve_python \
  && ${PY} -c "import sys; print(sys.version_info >= (3,10))" 2>&1)"
expect_contains "$out" "True" "fleet_resolve_python finds a working Python >= 3.10"

err_file="$WORK/err"
out="$(FLEET_PYTHON=/nonexistent; export FLEET_PYTHON; . "$SCRIPTS/lib/python.sh"; fleet_resolve_python 2>"$err_file" \
  && ${PY} -c "import sys; print(sys.version_info >= (3,10))" 2>&1)"
expect_contains "$out" "True" "bad FLEET_PYTHON is ignored and resolution still succeeds"
expect_contains "$(cat "$err_file")" "FLEET_PYTHON" "bad FLEET_PYTHON prints a warning to stderr"
lines="$(wc -l < "$err_file" | tr -d ' ')"
expect_rc "$lines" "1" "the warning is a single line"

# ---------- fleet-run.cmd -----------------------------------------------------

out="$(bash "$SCRIPTS/fleet-run.cmd" version 2>/dev/null)"; rc=$?
expect_contains "$out" "fleet 0.8.0-dev" "bash fleet-run.cmd version prints the version"
expect_rc "$rc" "0" "bash fleet-run.cmd version exits 0"

out="$("$SCRIPTS/fleet-run.cmd" version 2>/dev/null)"
expect_rc "$out" "fleet 0.8.0-dev" "executing fleet-run.cmd directly (no bash prefix) works"

if [ "${OS:-}" = "Windows_NT" ]; then
  out="$(cmd //c "$(cygpath -w "$SCRIPTS/fleet-run.cmd") version" 2>"$WORK/cmd_err" | tr -d '')"; rc=$?
  expect_contains "$out" "fleet 0.8.0-dev" "cmd.exe fleet-run.cmd version prints the version"
  expect_rc "$out" "fleet 0.8.0-dev" "cmd.exe stdout is exactly the version (nothing else on stdout)"
  expect_rc "$(wc -c < "$WORK/cmd_err" | tr -d ' ')" "0" "cmd.exe stderr is empty"
  expect_rc "$rc" "0" "cmd.exe fleet-run.cmd version exits 0"
  out="$(cmd //c "$(cygpath -w "$SCRIPTS/fleet-run.cmd") bogus" 2>/dev/null)"; rc=$?
  if [ "$rc" != "0" ]; then pass "cmd.exe fleet-run.cmd passes through a non-zero exit code"; else fail "cmd.exe exit code passthrough (got 0)"; fi
fi

# ---------- interpreter cache: <home>/.fleet/python-path -----------------------

# Each part of fleet-run.cmd: the sh part (what bash runs, as the hooks do) and,
# on Windows, the batch part (what cmd.exe runs).
run_sh() {   # HOME_DIR ARGS... — the sh part with this home
  local h="$1"; shift
  HOME="$h" USERPROFILE="$(native "$h")" bash "$SCRIPTS/fleet-run.cmd" "$@"
}
run_cmd() {  # HOME_DIR ARGS... — the batch part with this home
  local h="$1"; shift
  HOME="$h" USERPROFILE="$(native "$h")" cmd //c "$(cygpath -w "$SCRIPTS/fleet-run.cmd") $*" | tr -d '\r'
}
cache_of() { local c=""; IFS= read -r c 2>/dev/null < "$1/.fleet/python-path"; printf '%s' "$c"; }
plant() {    # HOME_DIR PATH — a cache that names PATH
  mkdir -p "$1/.fleet"; printf '%s' "$2" > "$1/.fleet/python-path"
}

# Fake interpreters that only print a marker: if the marker shows, no probe ran
# (a probe would have rejected them: they print no version check result).
mkdir -p "$WORK/fake"
printf '#!/bin/sh\necho "FAKE-PYTHON $*"\nexit 0\n' > "$WORK/fake/fakepy"
chmod +x "$WORK/fake/fakepy"
printf '@echo FAKE-PYTHON %%*\n' > "$WORK/fake/fakepy.cmd"
mkdir -p "$WORK/fake dir"
cp -p "$WORK/fake/fakepy" "$WORK/fake/fakepy.cmd" "$WORK/fake dir/"

# Both parts must record the same way, so they carry the same probe.
probe_cmd="$(sed -n 's/^set "PROBE=\(.*\)"$/\1/p' "$SCRIPTS/fleet-run.cmd")"
probe_sh="$(sed -n 's/^_FLEET_PROBE="\(.*\)"$/\1/p' "$SCRIPTS/lib/python.sh")"
if [ -n "$probe_cmd" ] && [ "$probe_cmd" = "$probe_sh" ]; then pass "fleet-run.cmd and lib/python.sh carry the same probe"
else fail "fleet-run.cmd and lib/python.sh carry the same probe" "cmd: $probe_cmd
sh:  $probe_sh"; fi

REAL_PY="$(. "$SCRIPTS/lib/python.sh"; fleet_resolve_python \
  && ${PY} -c "import sys; print(sys.executable, end='')")"

# Run a part with nothing on PATH (and, for cmd, no %LOCALAPPDATA%\Python):
# no probe can find a Python, so only the cache can make the run work.
mkdir -p "$WORK/emptydir"
EMPTY_NATIVE="$(native "$WORK/emptydir")"
BASH_EXE="$(command -v bash)"
CMD_EXE="$(command -v cmd 2>/dev/null || true)"
FLEET_RUN_NATIVE="$(native "$SCRIPTS/fleet-run.cmd")"
run_bare() {  # PART HOME_DIR ARGS...
  local part="$1" h="$2" hn; shift 2; hn="$(native "$h")"
  if [ "$part" = "cmd" ]; then
    HOME="$h" USERPROFILE="$hn" PATH="$WORK/emptydir" LOCALAPPDATA="$EMPTY_NATIVE" \
      "$CMD_EXE" //c "$FLEET_RUN_NATIVE $*"
  else
    HOME="$h" USERPROFILE="$hn" PATH="$WORK/emptydir" "$BASH_EXE" "$SCRIPTS/fleet-run.cmd" "$@"
  fi
}

parts="sh"
[ "${OS:-}" = "Windows_NT" ] && parts="sh cmd"
for part in $parts; do
  fake="$(native "$WORK/fake/fakepy")"; spaced="$(native "$WORK/fake dir/fakepy")"
  if [ "$part" = "cmd" ]; then
    fake="$(native "$WORK/fake/fakepy.cmd")"; spaced="$(native "$WORK/fake dir/fakepy.cmd")"
  fi

  h="$WORK/c-$part-written"; mkdir -p "$h"
  out="$("run_$part" "$h" version 2>"$WORK/err-$part")"; rc=$?
  expect_rc "$out" "fleet 0.8.0-dev" "$part: first run prints exactly the version"
  expect_rc "$rc" "0" "$part: first run exits 0"
  expect_rc "$(wc -c < "$WORK/err-$part" | tr -d ' ')" "0" "$part: first run writes nothing to stderr"
  cached="$(cache_of "$h")"
  if [ -n "$cached" ] && [ -f "$cached" ]; then pass "$part: python-path written and names an existing file"
  else fail "$part: python-path written and names an existing file" "cache: [$cached]"; fi
  out="$("$cached" -c "import sys; print(sys.version_info >= (3,10))" 2>&1)"
  expect_contains "$out" "True" "$part: the cached interpreter is a working Python >= 3.10"
  expect_rc "$(ls -A "$h/.fleet" | tr '\n' ' ')" "python-path " "$part: no temp file left beside python-path"
  out="$("run_$part" "$h" version 2>"$WORK/err-$part")"
  expect_rc "$out" "fleet 0.8.0-dev" "$part: a run from the cache prints exactly the version"
  expect_rc "$(wc -c < "$WORK/err-$part" | tr -d ' ')" "0" "$part: a run from the cache writes nothing to stderr"

  # The real interpreter, not a stand-in: cmd's `if exist "x\"` holds for some
  # real files, which once made the batch part miss its own cache.
  h="$WORK/c-$part-real"; plant "$h" "$REAL_PY"
  out="$(run_bare "$part" "$h" version 2>&1)"; rc=$?
  out="${out%$'\r'}"
  expect_rc "$out" "fleet 0.8.0-dev" "$part: the cached real interpreter runs with nothing to probe on PATH"
  expect_rc "$rc" "0" "$part: ... and exits 0"

  h="$WORK/c-$part-used"; plant "$h" "$fake"
  out="$("run_$part" "$h" version 2>&1)"
  expect_contains "$out" "FAKE-PYTHON" "$part: a cached interpreter is used without a probe"
  expect_contains "$out" "version" "$part: ... and gets fleet.py's arguments"

  # The batch part quotes the interpreter; the sh part expands PY unquoted, so
  # it probes past a cached path with a blank in it (and still works).
  h="$WORK/c-$part-space"; plant "$h" "$spaced"
  out="$("run_$part" "$h" version 2>&1)"
  if [ "$part" = "cmd" ]; then expect_contains "$out" "FAKE-PYTHON" "cmd: a cached path with a space is used"
  else expect_rc "$out" "fleet 0.8.0-dev" "sh: a cached path with a space is probed past"; fi

  h="$WORK/c-$part-unwritable"; mkdir -p "$h"; printf x > "$h/.fleet"
  out="$("run_$part" "$h" version 2>"$WORK/err-$part")"; rc=$?
  expect_rc "$out" "fleet 0.8.0-dev" "$part: a cache that cannot be written does not stop the run"
  expect_rc "$rc" "0" "$part: ... exits 0"
  expect_rc "$(wc -c < "$WORK/err-$part" | tr -d ' ')" "0" "$part: ... and writes nothing to stderr"

  h="$WORK/c-$part-stale"; stale="$(native "$WORK/gone/python.exe")"; plant "$h" "$stale"
  out="$("run_$part" "$h" version 2>&1)"
  expect_rc "$out" "fleet 0.8.0-dev" "$part: a cache naming a missing file falls back to probing"
  cached="$(cache_of "$h")"
  if [ "$cached" != "$stale" ] && [ -f "$cached" ]; then pass "$part: ... and the stale python-path is rewritten"
  else fail "$part: ... and the stale python-path is rewritten" "cache: [$cached]"; fi

  h="$WORK/c-$part-dir"; plant "$h" "$EMPTY_NATIVE"
  out="$("run_$part" "$h" version 2>&1)"
  expect_rc "$out" "fleet 0.8.0-dev" "$part: a cache naming a directory falls back to probing"

  h="$WORK/c-$part-override"; plant "$h" "$fake"
  out="$(FLEET_PYTHON="$REAL_PY" "run_$part" "$h" version 2>&1)"
  expect_rc "$out" "fleet 0.8.0-dev" "$part: FLEET_PYTHON wins over the cache"
  expect_rc "$(cache_of "$h")" "$fake" "$part: ... and the cache is left alone"

  h="$WORK/c-$part-nocache"; mkdir -p "$h"
  out="$(FLEET_PYTHON="$REAL_PY" "run_$part" "$h" version 2>&1)"
  expect_rc "$out" "fleet 0.8.0-dev" "$part: FLEET_PYTHON runs fleet.py"
  if [ ! -e "$h/.fleet/python-path" ]; then pass "$part: FLEET_PYTHON is never cached"
  else fail "$part: FLEET_PYTHON is never cached" "cache: [$(cache_of "$h")]"; fi
done

# ---------- existing scripts still resolve Python -----------------------------

for s in fleet-dispatch.sh fleet-status.sh; do
  bash "$SCRIPTS/$s" --help >/dev/null 2>&1; rc=$?
  expect_rc "$rc" "0" "$s --help exits 0 with broken python stubs first on PATH"
done

echo
echo "passed: $PASS  failed: $FAIL"
[ "$FAIL" -eq 0 ]
