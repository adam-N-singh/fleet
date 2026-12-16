#!/usr/bin/env python3
"""Append the fleet MCP server to Codex's config.toml (opt-in; run by the
installers' --codex-mcp / -CodexMcp flag, never otherwise).

    install_codex_mcp.py --python <interpreter> --fleet-py <path to fleet.py>
                         [--config <config.toml>]

Appends, only when no [mcp_servers.fleet] table header is present:

    [mcp_servers.fleet]
    command = "<interpreter>"
    args = ["<fleet.py>", "mcp"]

and writes config.toml.bak-<YYYYmmdd-HHMMSS> first. The rest of the file is left
byte-identical (line endings included). A missing config.toml (and ~/.codex/)
is created with just the snippet and no backup. No env table is written: under
the identity rule a plain Codex session lists no tools from this server; the
driver's per-thread override supplies the worker env for fleet-launched threads.
"""
import argparse
import re
import shutil
import sys
import time
from pathlib import Path

HEADER = re.compile(rb"^[ \t]*\[[ \t]*mcp_servers[ \t]*\.[ \t]*(?:fleet|\"fleet\"|'fleet')[ \t]*\][ \t]*(?:#.*)?\r?$",
                    re.M)


def toml_basic(s: str) -> str:
    """A TOML basic string: backslash and double quote escaped."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def snippet(python: str, fleet_py: str, eol: str) -> str:
    return eol.join(["[mcp_servers.fleet]",
                     f"command = {toml_basic(python)}",
                     f"args = [{toml_basic(fleet_py)}, \"mcp\"]",
                     ""])


def install(config: Path, python: str, fleet_py: str) -> str:
    """Returns 'created', 'appended' or 'present'."""
    if not config.exists():
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(snippet(python, fleet_py, "\n").encode("utf-8"))
        return "created"
    raw = config.read_bytes()
    if HEADER.search(raw):
        return "present"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(config, config.with_name(f"{config.name}.bak-{stamp}"))
    eol = "\r\n" if b"\r\n" in raw else "\n"
    add = b""
    if raw and not raw.endswith(b"\n"):
        add += eol.encode()
    if raw.strip():
        add += eol.encode()  # a blank line before the table
    add += snippet(python, fleet_py, eol).encode("utf-8")
    with open(config, "ab") as f:
        f.write(add)
    return "appended"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--python", required=True, help="absolute path of the interpreter")
    ap.add_argument("--fleet-py", required=True, help="absolute path of the installed fleet.py")
    ap.add_argument("--config", help="default: ~/.codex/config.toml")
    args = ap.parse_args(argv)
    config = Path(args.config) if args.config else Path.home() / ".codex" / "config.toml"
    try:
        what = install(config, args.python, args.fleet_py)
    except OSError as e:
        print(f"ERROR: {config}: {e}", file=sys.stderr)
        return 1
    msg = {"created": f"CODEX MCP created {config} with [mcp_servers.fleet]",
           "appended": f"CODEX MCP added [mcp_servers.fleet] to {config} (backup written alongside)",
           "present": f"CODEX MCP [mcp_servers.fleet] already in {config}; left unchanged"}[what]
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
