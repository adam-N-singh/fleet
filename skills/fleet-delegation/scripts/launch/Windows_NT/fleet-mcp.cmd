@echo off
REM The fleet MCP server for Claude Code on Windows. The plugin manifest runs
REM launch/${OS:-posix}/fleet-mcp.cmd, and Windows sets OS=Windows_NT.
REM stdout is the MCP protocol stream: nothing here may print to it.
call "%~dp0..\..\fleet-run.cmd" mcp %*
exit /b %ERRORLEVEL%
