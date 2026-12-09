#!/usr/bin/env bash
# lib/python.sh — resolve a working Python >= 3.10 (sourced, not executed).
#
#   source "$SCRIPT_DIR/lib/python.sh"; fleet_resolve_python
#
# Sets PY, which may be two words (e.g. "py -3"); always expand it unquoted.
# Candidates are tried in order: $FLEET_PYTHON, python3, python, py -3. A
# candidate is accepted only if it actually executes a version check, because
# Windows ships Microsoft Store stubs named python/python3 that exist on PATH
# but fail when run.

_fleet_py_ok() {  # _fleet_py_ok <command> — word-split on purpose
  $1 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >/dev/null 2>&1
}

fleet_resolve_python() {
  PY=""
  if [ -n "${FLEET_PYTHON:-}" ]; then
    if _fleet_py_ok "$FLEET_PYTHON"; then PY="$FLEET_PYTHON"; return 0; fi
    echo "fleet: FLEET_PYTHON='$FLEET_PYTHON' is not a working Python >= 3.10; ignoring it" >&2
  fi
  for _fleet_cand in python3 python "py -3"; do
    if _fleet_py_ok "$_fleet_cand"; then PY="$_fleet_cand"; unset _fleet_cand; return 0; fi
  done
  unset _fleet_cand
  echo "fleet: no working Python >= 3.10 found (tried python3, python, py -3); set FLEET_PYTHON" >&2
  return 1
}
