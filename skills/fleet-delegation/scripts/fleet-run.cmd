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
set "FCACHE="
set "FC="
set "FA=x"
REM The version check, the same text as _FLEET_PROBE in lib/python.sh. Given a
REM cache file as its argument, it also records the interpreter's real
REM executable there (sys.executable, so no py hop later) through a temp file
REM renamed into place; a failed write never changes its exit status.
set "PROBE=import os,sys; ok=sys.version_info >= (3,10); a=sys.argv[1:]; x=sys.executable or ''; t=a[0]+'.'+str(os.getpid())+'.tmp' if a and a[0] else ''; m='w'; exec('try:\n if ok and t and x.isascii():\n  os.makedirs(os.path.dirname(t),exist_ok=True); f=open(t,m); f.write(x); f.close(); os.replace(t,a[0])\nexcept Exception:\n try: os.remove(t)\n except Exception: pass'); sys.exit(0 if ok else 1)"

REM 1. explicit override (never cached)
if defined FLEET_PYTHON "%FLEET_PYTHON%" -c "%PROBE%" >nul 2>nul && set "FPY=%FLEET_PYTHON%"

REM 2. the interpreter a probe verified on an earlier run, as lib/python.sh
REM keeps it: the probes start Python more than once, and the hooks run this
REM after every tool call. Used with no probe while the file it names exists;
REM otherwise the probes below run and rewrite it. FA is "x" and the named
REM file's attributes ("x" alone if it is missing, "xd..." for a directory):
REM `if exist "path\"` cannot tell, as it holds for some files. FA is never
REM empty because a substring of an undefined variable breaks the line.
if not defined FLEET_PYTHON if defined USERPROFILE set "FCACHE=%USERPROFILE%\.fleet\python-path"
if defined FCACHE if exist "%FCACHE%" set /p FC=<"%FCACHE%"
if defined FC for %%F in ("%FC%") do set "FA=x%%~aF"
if not defined FPY if not "%FA%"=="x" if /i not "%FA:~0,2%"=="xd" set "FPY=%FC%"

REM 3. py launcher found on PATH (where.exe called by full path with $PATH: so
REM nothing resolves from the current directory). Skip extensionless matches
REM and the Store aliases in WindowsApps, which fail when run.
if not defined FPY if defined SystemRoot for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:py 2^>nul') do if not defined FPY if not "%%~xB"=="" if /i not "%%~dpB"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" "%%B" -3 -c "%PROBE%" "%FCACHE%" >nul 2>nul && set "FPY=%%B" && set "FPYARG=-3"

REM 4. the Python install manager's per-user location
if not defined FPY if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\Python\bin\python3.exe" "%LOCALAPPDATA%\Python\bin\python3.exe" -c "%PROBE%" "%FCACHE%" >nul 2>nul && set "FPY=%LOCALAPPDATA%\Python\bin\python3.exe"

REM 5. python3 / python on PATH, same filters as above
if not defined FPY if defined SystemRoot for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:python3 2^>nul') do if not defined FPY if not "%%~xB"=="" if /i not "%%~dpB"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" "%%B" -c "%PROBE%" "%FCACHE%" >nul 2>nul && set "FPY=%%B"
if not defined FPY if defined SystemRoot for /f "delims=" %%B in ('"%SystemRoot%\System32\where.exe" $PATH:python 2^>nul') do if not defined FPY if not "%%~xB"=="" if /i not "%%~dpB"=="%LOCALAPPDATA%\Microsoft\WindowsApps\" "%%B" -c "%PROBE%" "%FCACHE%" >nul 2>nul && set "FPY=%%B"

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
