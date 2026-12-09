: << 'CMDBLOCK'
@echo off
REM Polyglot launcher: runs fleet.py with a working Python >= 3.10.
REM On Windows cmd.exe runs this batch part (the first line is a label to cmd,
REM so nothing is printed; no shebang because cmd would echo it to stdout while
REM echo is still on). On POSIX the shell skips it as a heredoc and runs the sh part.
REM
REM No labels or goto on purpose: this file must stay LF-only so the sh part
REM works, and cmd mis-resolves labels in LF-only batch files.
REM
REM Usage: fleet-run.cmd <fleet.py args...>

setlocal
set "FPY="
set "FPYARG="
set "PROBE=import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)"

REM 1. explicit override
if defined FLEET_PYTHON "%FLEET_PYTHON%" -c "%PROBE%" >nul 2>nul && set "FPY=%FLEET_PYTHON%"

REM 2. py launcher found on PATH (where.exe called by full path with $PATH: so
REM nothing resolves from the current directory). Skip extensionless matches
REM and the Store aliases in WindowsApps, which fail when run.
if not defined FPY if defined SystemRoot for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:py 2^>nul') do if not defined FPY if not "%%~xB"=="" if /i not "%%~dpB"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" "%%B" -3 -c "%PROBE%" >nul 2>nul && set "FPY=%%B" && set "FPYARG=-3"

REM 3. the Python install manager's per-user location
if not defined FPY if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\Python\bin\python3.exe" "%LOCALAPPDATA%\Python\bin\python3.exe" -c "%PROBE%" >nul 2>nul && set "FPY=%LOCALAPPDATA%\Python\bin\python3.exe"

REM 4. python3 / python on PATH, same filters as above
if not defined FPY if defined SystemRoot for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:python3 2^>nul') do if not defined FPY if not "%%~xB"=="" if /i not "%%~dpB"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" "%%B" -c "%PROBE%" >nul 2>nul && set "FPY=%%B"
if not defined FPY if defined SystemRoot for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:python 2^>nul') do if not defined FPY if not "%%~xB"=="" if /i not "%%~dpB"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" "%%B" -c "%PROBE%" >nul 2>nul && set "FPY=%%B"

if not defined FPY (
    echo fleet: no working Python 3.10+ found; install Python or set FLEET_PYTHON >&2
    exit /b 127
)

REM Run outside any parenthesized block so %ERRORLEVEL% is read at run time.
"%FPY%" %FPYARG% "%~dp0fleet.py" %*
exit /b %ERRORLEVEL%
CMDBLOCK

# POSIX: resolve Python the same way as lib/python.sh, then exec fleet.py.
case "$0" in
  */*) FLEET_RUN_DIR="${0%/*}" ;;
  *) FLEET_RUN_DIR="." ;;
esac
. "$FLEET_RUN_DIR/lib/python.sh"
fleet_resolve_python || exit 1
# shellcheck disable=SC2086  # PY may be two words (py -3)
exec ${PY} "$FLEET_RUN_DIR/fleet.py" "$@"
