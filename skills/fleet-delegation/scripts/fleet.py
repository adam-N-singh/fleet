#!/usr/bin/env python3
"""fleet — live fleet command line (stub: more subcommands arrive in later tasks)."""
import argparse
import sys

VERSION = "0.8.0-dev"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleet")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the fleet version")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(f"fleet {VERSION}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
