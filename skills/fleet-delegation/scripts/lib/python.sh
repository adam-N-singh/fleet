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
#
# Probing starts Python more than once, and the hooks run this after every
# tool call, so the interpreter a probe verified is cached: its real
# executable (sys.executable, so no `py` hop later) goes to
# <home>/.fleet/python-path, <home> being %USERPROFILE% on Windows and $HOME
# elsewhere (as Python's Path.home(), so fleet-run.cmd's batch part shares it).
# Without FLEET_PYTHON, a cache naming an existing executable is used with no
# probe; a stale one is probed past and rewritten. FLEET_PYTHON is never cached.

# The version check. With a cache path as its argument it also records
# sys.executable there, through a per-process temp file renamed into place,
# so a concurrent reader never sees half a path. Only ASCII paths are recorded
# (cmd.exe and sh would read other bytes differently), and a failed write never
# changes the exit status. The probe writes the file itself, rather than the
# shell capturing what it prints, because cmd.exe has no process id for a unique
# temp name. fleet-run.cmd's batch part carries the same text.
_FLEET_PROBE="import os,sys; ok=sys.version_info >= (3,10); a=sys.argv[1:]; x=sys.executable or ''; t=a[0]+'.'+str(os.getpid())+'.tmp' if a and a[0] else ''; m='w'; exec('try:\n if ok and t and x.isascii():\n  os.makedirs(os.path.dirname(t),exist_ok=True); f=open(t,m); f.write(x); f.close(); os.replace(t,a[0])\nexcept Exception:\n try: os.remove(t)\n except Exception: pass'); sys.exit(0 if ok else 1)"

_fleet_py_ok() {  # _fleet_py_ok <command> [cache file] — word-split on purpose
  $1 -c "$_FLEET_PROBE" "${2:-}" >/dev/null 2>&1
}

fleet_resolve_python() {
  PY=""
  _fleet_cache=""
  if [ -n "${FLEET_PYTHON:-}" ]; then
    if _fleet_py_ok "$FLEET_PYTHON"; then PY="$FLEET_PYTHON"; return 0; fi
    echo "fleet: FLEET_PYTHON='$FLEET_PYTHON' is not a working Python >= 3.10; ignoring it" >&2
  else
    if [ "${OS:-}" = "Windows_NT" ] && [ -n "${USERPROFILE:-}" ]; then
      _fleet_cache="$USERPROFILE/.fleet/python-path"
    elif [ -n "${HOME:-}" ]; then
      _fleet_cache="$HOME/.fleet/python-path"
    fi
    _fleet_cached=""
    if [ -n "$_fleet_cache" ] && [ -f "$_fleet_cache" ]; then
      IFS= read -r _fleet_cached < "$_fleet_cache" || :
    fi
    case "$_fleet_cached" in
      ""|*" "*|*"	"*) ;;   # PY is expanded unquoted, so a path with blanks is probed instead
      *) if [ -f "$_fleet_cached" ] && [ -x "$_fleet_cached" ]; then
           PY="$_fleet_cached"; unset _fleet_cache _fleet_cached; return 0
         fi ;;
    esac
    unset _fleet_cached
  fi
  for _fleet_cand in python3 python "py -3"; do
    if _fleet_py_ok "$_fleet_cand" "$_fleet_cache"; then
      PY="$_fleet_cand"; unset _fleet_cand _fleet_cache; return 0
    fi
  done
  unset _fleet_cand _fleet_cache
  echo "fleet: no working Python >= 3.10 found (tried python3, python, py -3); set FLEET_PYTHON" >&2
  return 1
}
