#!/bin/sh
# The fleet MCP server for Claude Code on macOS and Linux. The plugin manifest
# runs launch/${OS:-posix}/fleet-mcp.cmd (OS is unset there) and exec's it
# directly, so this needs the shebang that fleet-run.cmd cannot have.
exec sh "$(dirname "$0")/../../fleet-run.cmd" mcp "$@"
