#!/usr/bin/env python3
"""fleet: live fleet command line (more subcommands arrive in later tasks)."""
import argparse
import json
import sys

VERSION = "0.8.0-dev"


def cmd_inspect(args, parser):
    from fleetlib import inspectors  # lazy: `fleet version` stays instant
    if args.all == bool(args.harness):
        parser.error("inspect needs exactly one of <harness> or --all")
    if args.all:
        out = inspectors.inspect_all(refresh=args.refresh)
    else:
        out = inspectors.inspect(args.harness, refresh=args.refresh)
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print("\n\n".join(inspectors.format_snapshot(s) for s in (out if args.all else [out])))
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # CLI output may carry non-ASCII names
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="fleet")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the fleet version")
    ins = sub.add_parser("inspect", help="capability snapshot of a harness (models, efforts, tools, ...)")
    ins.add_argument("harness", nargs="?", help="codex, grok, claude, or a registry provider name")
    ins.add_argument("--all", action="store_true", help="codex, grok, claude and the other registry providers")
    ins.add_argument("--refresh", action="store_true", help="ignore the 24 h cache")
    ins.add_argument("--json", action="store_true", help="print the snapshot(s) as JSON")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(f"fleet {VERSION}")
        return 0
    if args.command == "inspect":
        return cmd_inspect(args, ins)
    return 0


if __name__ == "__main__":
    sys.exit(main())
