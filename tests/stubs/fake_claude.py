"""Fake Claude Code CLI for inspect tests: `--version` and `mcp list`."""
import sys

LIST = """Checking MCP server health...

plugin:context7:context7: https://mcp.example.test/mcp (HTTP) - ✓ Connected
blender: uvx blender-mcp - ✓ Connected
plugin:github:github: https://api.example.test/mcp/ (HTTP) - ! Needs authentication
"""


def main(argv):
    if "--version" in argv:
        print("2.1.0 (Claude Code)")
    elif argv[:2] == ["mcp", "list"]:
        sys.stdout.buffer.write(LIST.encode("utf-8"))
    else:
        print("fake claude: unsupported arguments", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
