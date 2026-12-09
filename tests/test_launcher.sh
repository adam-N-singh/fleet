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

# ---------- existing scripts still resolve Python -----------------------------

for s in fleet-dispatch.sh fleet-status.sh; do
  bash "$SCRIPTS/$s" --help >/dev/null 2>&1; rc=$?
  expect_rc "$rc" "0" "$s --help exits 0 with broken python stubs first on PATH"
done

echo
echo "passed: $PASS  failed: $FAIL"
[ "$FAIL" -eq 0 ]
