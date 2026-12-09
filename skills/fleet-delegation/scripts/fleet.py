#!/usr/bin/env python3
"""fleet: live fleet command line (more subcommands arrive in later tasks).

  start    start a live worker (prints the DISPATCHED block)
  pilot    run one worker's pilot (launched detached by start; not for humans)
  status   report one live task (fleet-status.sh calls this for live tasks)
  whoami   print this process's fleet identity
  counts   print running worker counts (fleet-dispatch.sh's concurrency check)
  inspect  capability snapshot of a harness
"""
import argparse
import json
import os
import sys
from pathlib import Path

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


def cmd_start(args):
    from fleetlib.identity import IdentityError, current_identity
    from fleetlib.pilot import TERMINAL, StartRefused, format_dispatched, format_status, start_live
    try:
        ident = current_identity()
    except IdentityError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if ident.role == "worker":  # before reading anything: a worker gets no further
        print("ERROR: workers can't start workers", file=sys.stderr)
        return 2
    if args.brief is not None:
        try:
            brief = Path(args.brief).read_text(encoding="utf-8")
        except OSError as e:
            print(f"ERROR: --brief {args.brief}: {e.strerror or e}", file=sys.stderr)
            return 2
        if not brief.strip():
            print("ERROR: --brief <file> is required and must be a non-empty file", file=sys.stderr)
            return 2
    else:
        brief = args.brief_text
    try:
        res = start_live(ident, provider=args.provider, brief_text=brief, model=args.model or None,
                         effort=args.effort or None, task_type=args.task_type or None,
                         cwd=args.cwd or None, resume=args.resume or None)
    except StartRefused as e:
        print("\n".join(e.lines), file=sys.stderr if e.stream == "stderr" else sys.stdout)
        return e.code
    for w in res["warnings"]:
        print(f"WARN {w}")
    if res["status"] in TERMINAL and res["session"] == "pending":
        # it failed before it had a session: show why (the cascade signal),
        # as fleet-dispatch.sh does. Once a session exists the worker was
        # dispatched, and a failure after that is for fleet-status to report.
        print(format_status(res["task_dir"]))
    else:
        print(format_dispatched(res))
    return 0


def cmd_pilot(args):
    from fleetlib.pilot import run_pilot
    return run_pilot(Path(args.task_dir))


def cmd_status(args):
    from fleetlib.pilot import format_status
    try:
        print(format_status(args.task_dir))
    except (OSError, ValueError, TypeError) as e:
        print(f"TASK {Path(args.task_dir).name}")
        print(f"STATUS UNKNOWN (unreadable state.json: {e})")
    return 0


def cmd_whoami(args):
    from fleetlib.identity import IdentityError, current_identity
    if args.bus:
        from fleetlib.paths import NotInRepo, bus_root
        try:
            print(bus_root(args.cwd or os.getcwd()))
        except NotInRepo as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        return 0
    try:
        print(current_identity().name)
    except IdentityError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_counts(args):
    from fleetlib.paths import runs_dir
    from fleetlib.state import running_counts
    runs = Path(args.runs_dir) if args.runs_dir else runs_dir(os.getcwd())
    total, per = running_counts(runs)
    print(f"TOTAL {total} PROVIDER {per.get(args.provider, 0)}")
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
    st = sub.add_parser("start", help="start a live worker")
    st.add_argument("--provider", required=True)
    brief = st.add_mutually_exclusive_group(required=True)
    brief.add_argument("--brief", help="file holding the brief")
    brief.add_argument("--brief-text", help="the brief itself")
    st.add_argument("--model")
    st.add_argument("--effort")
    st.add_argument("--task-type")
    st.add_argument("--cwd")
    st.add_argument("--resume", help="session/thread id to reattach to")
    pi = sub.add_parser("pilot", help="run one live worker's pilot (started by `start`)")
    pi.add_argument("--task-dir", required=True)
    sa = sub.add_parser("status", help="report one live task")
    sa.add_argument("--task-dir", required=True)
    wh = sub.add_parser("whoami", help="print this process's fleet identity")
    wh.add_argument("--bus", action="store_true", help="print the bus directory instead")
    wh.add_argument("--cwd", help="with --bus: the repo to find the bus for (default: here)")
    co = sub.add_parser("counts", help="print TOTAL <n> PROVIDER <m> running workers")
    co.add_argument("--provider")
    co.add_argument("--runs-dir", help="default: $FLEET_RUNS_DIR or ./.fleet-runs")
    args = parser.parse_args(argv)
    handlers = {"start": cmd_start, "pilot": cmd_pilot, "status": cmd_status, "whoami": cmd_whoami,
                "counts": cmd_counts}
    if args.command in handlers:
        return handlers[args.command](args)
    if args.command == "version":
        print(f"fleet {VERSION}")
        return 0
    if args.command == "inspect":
        return cmd_inspect(args, ins)
    return 0


if __name__ == "__main__":
    sys.exit(main())
