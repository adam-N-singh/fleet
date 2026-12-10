#!/usr/bin/env bash
# Tests for the opt-in Codex MCP install: install.sh --codex-mcp and
# install.ps1 -CodexMcp. Everything runs under a temp HOME (and USERPROFILE on
# Windows), never the real one. The installers' only other work is the plain
# skill copy for the `codex` target, which is light enough to run for real
# (nothing here touches the claude CLI or the network).
#
# Run: bash tests/test_install_codex_mcp.sh      (from the repo root or anywhere)
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPTS="$ROOT/skills/fleet-delegation/scripts"

PASS=0; FAIL=0
pass() { PASS=$((PASS + 1)); echo "  ok  - $1"; }
fail() { FAIL=$((FAIL + 1)); echo "FAIL  - $1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/        | /'; }
expect_eq() {  # ACTUAL EXPECTED NAME
  if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (got '$1', wanted '$2')"; fi
}

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK" 2>/dev/null || true' EXIT

native() { if [ "${OS:-}" = "Windows_NT" ]; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

# A Python for the checks themselves, resolved under a throwaway home so the
# interpreter cache never lands in the real one.
PYHOME="$WORK/pyhome"; mkdir -p "$PYHOME"
PY="$(HOME="$PYHOME" USERPROFILE="$(native "$PYHOME")" bash -c \
  'source "$1/lib/python.sh"; fleet_resolve_python && echo "$PY"' _ "$SCRIPTS")"
[ -n "$PY" ] || { echo "no working Python >= 3.10"; exit 1; }

OTHER='[mcp_servers.context7]
command = "npx"
args = ["-y", "@upstash/context7-mcp"]

[mcp_servers.other]
command = "other-mcp"
'

new_home() {  # NAME -> a fresh home with a config.toml holding other servers
  local h="$WORK/$1"
  mkdir -p "$h/.codex"
  printf '%s' "$OTHER" > "$h/.codex/config.toml"
  printf '%s' "$h"
}

run_sh() {  # HOME ARGS... — install.sh with that home
  local h="$1"; shift
  HOME="$h" USERPROFILE="$(native "$h")" bash "$ROOT/install.sh" "$@" 2>&1
}

count_headers() { grep -c '^\[mcp_servers\.fleet\]' "$1"; }
count_baks() { ls "$1/.codex" | grep -c 'bak-'; }

# Prints "<command is a file> <args[0] is a file> <arg count> <args[1]> <command is absolute> <args[0] basename>".
CHECK_PY="$WORK/check_table.py"
cat > "$CHECK_PY" <<'PYEOF'
import os, re, sys
text = open(sys.argv[1], encoding="utf-8", newline="").read()
m = re.search(r'^\[mcp_servers\.fleet\]\r?\n(.*?)(?=^\[|\Z)', text, re.M | re.S)
body = m.group(1)
def unescape(s):
    return re.sub(r'\\(.)', r'\1', s)
cmd = unescape(re.search(r'^command = "((?:[^"\\]|\\.)*)"', body, re.M).group(1))
args = re.search(r'^args = \[(.*)\]', body, re.M).group(1)
items = [unescape(a) for a in re.findall(r'"((?:[^"\\]|\\.)*)"', args)]
print(int(os.path.isfile(cmd)), int(os.path.isfile(items[0])), len(items), items[1],
      int(os.path.isabs(cmd)), os.path.basename(items[0]), int(os.path.isabs(items[0])))
PYEOF
check_table() { $PY "$(native "$CHECK_PY")" "$(native "$1")" | tr -d '\r'; }

# ---------- install.sh --------------------------------------------------------

H="$(new_home sh1)"; CFG="$H/.codex/config.toml"
run_sh "$H" codex --codex-mcp >"$WORK/out1" 2>&1; rc1=$?
run_sh "$H" codex --codex-mcp >"$WORK/out2" 2>&1; rc2=$?
expect_eq "$rc1$rc2" "00" "install.sh codex --codex-mcp succeeds twice"
[ "$rc1$rc2" = "00" ] || cat "$WORK/out1" "$WORK/out2"
expect_eq "$(count_headers "$CFG")" "1" "two runs leave exactly one [mcp_servers.fleet]"
expect_eq "$(ls "$H/.codex" | grep -c '^config\.toml\.bak-[0-9]\{8\}-[0-9]\{6\}$')" "1" \
  "exactly one timestamped backup exists (the first run's)"
BAK="$H/.codex/$(ls "$H/.codex" | grep '^config\.toml\.bak-' | head -1)"
if [ "$(cat "$BAK")" = "$(printf '%s' "$OTHER")" ]; then pass "backup holds the original config"; else fail "backup holds the original config"; fi
if grep -qF '[mcp_servers.context7]' "$CFG" && grep -qF 'command = "other-mcp"' "$CFG" \
   && grep -qF '@upstash/context7-mcp' "$CFG"; then
  pass "other servers' tables are intact"
else
  fail "other servers' tables are intact" "$(cat "$CFG")"
fi
case "$(cat "$CFG")" in "$OTHER"*) pass "original bytes are a prefix of the new file" ;; *) fail "original bytes are a prefix of the new file" ;; esac
if grep -q '^env\|\.env\]' "$CFG"; then fail "no env table is written"; else pass "no env table is written"; fi
expect_eq "$(check_table "$CFG")" "1 1 2 mcp 1 fleet.py 1" \
  "command names an existing absolute interpreter; args[0] an existing fleet.py; args[1] is mcp"
# args[0] is the installed copy (under the codex skills dir), not the checkout.
case "$(grep '^args = \["[^"]*fleet' "$CFG" | head -1)" in
  *fleet-delegation*scripts*fleet.py*) pass "args[0] is the installed scripts dir's fleet.py" ;;
  *) fail "args[0] is the installed scripts dir's fleet.py" "$(cat "$CFG")" ;;
esac

# Without the flag: byte-identical.
H="$(new_home sh2)"; CFG="$H/.codex/config.toml"; cp "$CFG" "$WORK/sh2.before"
run_sh "$H" codex >/dev/null 2>&1; rc=$?
expect_eq "$rc" "0" "install.sh codex (no flag) succeeds"
if cmp -s "$CFG" "$WORK/sh2.before"; then pass "no flag: config.toml byte-identical"; else fail "no flag: config.toml byte-identical"; fi
expect_eq "$(count_baks "$H")" "0" "no flag: no backup written"

# A header with odd spacing counts as present: nothing appended, no backup.
H="$WORK/sh3"; mkdir -p "$H/.codex"
printf '  [ mcp_servers.fleet ]  # mine\ncommand = "x"\n' > "$H/.codex/config.toml"; cp "$H/.codex/config.toml" "$WORK/sh3.before"
run_sh "$H" codex --codex-mcp >/dev/null 2>&1
if cmp -s "$H/.codex/config.toml" "$WORK/sh3.before"; then pass "existing fleet header (extra whitespace): left alone"; else fail "existing fleet header (extra whitespace): left alone"; fi
expect_eq "$(count_baks "$H")" "0" "existing fleet header: no backup"

# CRLF file: original bytes kept, appended lines use CRLF.
H="$WORK/sh4"; mkdir -p "$H/.codex"
printf '[mcp_servers.a]\r\ncommand = "a"\r\n' > "$H/.codex/config.toml"; cp "$H/.codex/config.toml" "$WORK/sh4.before"
run_sh "$H" codex --codex-mcp >/dev/null 2>&1
if head -c "$(wc -c < "$WORK/sh4.before" | tr -d ' ')" "$H/.codex/config.toml" | cmp -s - "$WORK/sh4.before"; then
  pass "CRLF file: original bytes preserved"
else
  fail "CRLF file: original bytes preserved"
fi
expect_eq "$(grep -c $'\r$' "$H/.codex/config.toml")" "$(wc -l < "$H/.codex/config.toml" | tr -d ' ')" "CRLF file: every line ends CRLF"

# No config.toml at all: created with just the snippet, no backup.
H="$WORK/sh5"; mkdir -p "$H"
run_sh "$H" codex --codex-mcp >/dev/null 2>&1
expect_eq "$(count_headers "$H/.codex/config.toml")" "1" "missing config.toml: created with the fleet table"
expect_eq "$(grep -c '^\[' "$H/.codex/config.toml")" "1" "missing config.toml: only the snippet"
expect_eq "$(count_baks "$H")" "0" "missing config.toml: no backup"
expect_eq "$(check_table "$H/.codex/config.toml")" "1 1 2 mcp 1 fleet.py 1" "missing config.toml: paths are valid"

# --project and a relative --dir install to a cwd-relative dir; the global
# config must still get an absolute fleet.py path.
run_sh_in() {  # HOME CWD ARGS...
  local h="$1" d="$2"; shift 2
  ( cd "$d" && HOME="$h" USERPROFILE="$(native "$h")" bash "$ROOT/install.sh" "$@" 2>&1 )
}
H="$(new_home sh6)"; CW="$WORK/cwd6"; mkdir -p "$CW"
run_sh_in "$H" "$CW" codex --project --codex-mcp >"$WORK/out6" 2>&1; rc=$?
expect_eq "$rc" "0" "install.sh codex --project --codex-mcp succeeds"
expect_eq "$(check_table "$H/.codex/config.toml")" "1 1 2 mcp 1 fleet.py 1" "--project: args[0] is absolute and exists"
H="$(new_home sh7)"; CW="$WORK/cwd7"; mkdir -p "$CW"
run_sh_in "$H" "$CW" --dir rel/skills --codex-mcp >"$WORK/out7" 2>&1; rc=$?
expect_eq "$rc" "0" "install.sh --dir <relative> --codex-mcp succeeds"
expect_eq "$(check_table "$H/.codex/config.toml")" "1 1 2 mcp 1 fleet.py 1" "relative --dir: args[0] is absolute and exists"

# ---------- install.ps1 -------------------------------------------------------

PWSH=""
for c in pwsh powershell.exe; do
  if command -v "$c" >/dev/null 2>&1; then PWSH="$c"; break; fi
done
if [ -z "$PWSH" ]; then
  echo "  skip - no pwsh or powershell.exe: install.ps1 -CodexMcp not tested"
else
  run_ps() {  # HOME ARGS...
    local h="$1"; shift
    HOME="$h" USERPROFILE="$(native "$h")" "$PWSH" -NoProfile -ExecutionPolicy Bypass \
      -File "$(native "$ROOT/install.ps1")" "$@" 2>&1
  }
  H="$(new_home ps1)"; CFG="$H/.codex/config.toml"
  run_ps "$H" codex -CodexMcp >"$WORK/pout1" 2>&1; rc1=$?
  run_ps "$H" codex -CodexMcp >"$WORK/pout2" 2>&1; rc2=$?
  expect_eq "$rc1$rc2" "00" "install.ps1 codex -CodexMcp succeeds twice"
  [ "$rc1$rc2" = "00" ] || cat "$WORK/pout1" "$WORK/pout2"
  expect_eq "$(count_headers "$CFG")" "1" "ps1: two runs leave exactly one [mcp_servers.fleet]"
  expect_eq "$(ls "$H/.codex" | grep -c '^config\.toml\.bak-[0-9]\{8\}-[0-9]\{6\}$')" "1" "ps1: exactly one timestamped backup"
  if grep -qF '[mcp_servers.context7]' "$CFG" && grep -qF 'command = "other-mcp"' "$CFG"; then
    pass "ps1: other servers' tables are intact"
  else
    fail "ps1: other servers' tables are intact"
  fi
  expect_eq "$(check_table "$CFG")" "1 1 2 mcp 1 fleet.py 1" "ps1: command and args[0] name existing files"

  run_ps_in() {  # HOME CWD ARGS...
    local h="$1" d="$2"; shift 2
    ( cd "$d" && HOME="$h" USERPROFILE="$(native "$h")" "$PWSH" -NoProfile -ExecutionPolicy Bypass \
        -File "$(native "$ROOT/install.ps1")" "$@" 2>&1 )
  }
  H="$(new_home ps3)"; CW="$WORK/cwd8"; mkdir -p "$CW"
  run_ps_in "$H" "$CW" codex -Project -CodexMcp >"$WORK/pout3" 2>&1; rc=$?
  expect_eq "$rc" "0" "install.ps1 codex -Project -CodexMcp succeeds"
  [ "$rc" = "0" ] || cat "$WORK/pout3"
  expect_eq "$(check_table "$H/.codex/config.toml")" "1 1 2 mcp 1 fleet.py 1" "ps1 -Project: args[0] is absolute and exists"
  H="$(new_home ps4)"; CW="$WORK/cwd9"; mkdir -p "$CW"
  run_ps_in "$H" "$CW" -Dir rel/skills -CodexMcp >"$WORK/pout4" 2>&1; rc=$?
  expect_eq "$rc" "0" "install.ps1 -Dir <relative> -CodexMcp succeeds"
  expect_eq "$(check_table "$H/.codex/config.toml")" "1 1 2 mcp 1 fleet.py 1" "ps1 relative -Dir: args[0] is absolute and exists"

  H="$(new_home ps2)"; CFG="$H/.codex/config.toml"; cp "$CFG" "$WORK/ps2.before"
  run_ps "$H" codex >/dev/null 2>&1
  if cmp -s "$CFG" "$WORK/ps2.before"; then pass "ps1: no flag: config.toml byte-identical"; else fail "ps1: no flag: config.toml byte-identical"; fi
fi

echo ""
echo "passed: $PASS  failed: $FAIL"
[ "$FAIL" -eq 0 ]
