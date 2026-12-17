#!/usr/bin/env python3
"""fleet: live fleet command line (more subcommands arrive in later tasks).

  start    start a live worker (prints the DISPATCHED block)
  pilot    run one worker's pilot (launched detached by start; not for humans)
  status   report one live task (--task-dir, as fleet-status.sh calls it) or [NAME] via the bus
  send inbox ask who watch            messaging
  set interrupt stop handoff release pause resume adopt    control of live workers
  whoami   print this process's fleet identity
  counts   print running worker counts (fleet-dispatch.sh's concurrency check)
  inspect  capability snapshot of a harness
  recommend  fit-check evidence per harness x model pair (the supervisor decides)
  mcp      the fleet MCP server on stdio (started by an MCP client: plugin.json mcpServers, or a worker's driver)
  hook     a Claude Code plugin hook (hooks/hooks.json): hook JSON on stdin, hook JSON or nothing out
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from fleetlib import VERSION
from fleetlib.identity import NO_IDENTITY_CLI


def cmd_inspect(args, parser):
    from fleetlib import inspectors  # lazy: `fleet version` stays instant
    if args.all == bool(args.harness):
        parser.error("inspect needs exactly one of <harness> or --all")
    if args.forget:
        if args.all:
            parser.error("--forget needs one <harness>, not --all")
        for model in args.forget:
            if inspectors.forget_excluded(args.harness, model):
                print(f"forgot {model}: {args.harness} may use it again (a worker that fails on it "
                      "records it again)")
            else:
                print(f"{model} is not recorded as outside your {args.harness} plan: nothing to forget")
        return 0
    if args.all:
        out = inspectors.inspect_all(refresh=args.refresh)
    else:
        out = inspectors.inspect(args.harness, refresh=args.refresh)
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print("\n\n".join(inspectors.format_snapshot(s) for s in (out if args.all else [out])))
    return 0


def cmd_recommend(args):
    from fleetlib import recommend
    try:
        needs = recommend.parse_needs(args.needs or "")
        registry = recommend.load_registry()
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if registry is None:
        print("ERROR: no providers.json found (searched $FLEET_PROVIDERS, ./.fleet/, ~/.fleet/). "
              "Run /fleet-init or copy config/providers.example.json.", file=sys.stderr)
        return 1
    import ledger  # scripts/ledger.py: the same rows and ledger path `ledger.py summary` reads
    _, rows = ledger.load_rows()
    ranked = recommend.recommend(args.task_type, needs, args.text, registry, rows, os.getcwd())
    if args.json:
        print(json.dumps(recommend.to_json(ranked, task_type=args.task_type, needs=needs, text=args.text),
                         indent=2, ensure_ascii=False))
    else:
        print(recommend.format_table(ranked, task_type=args.task_type, needs=needs, text=args.text))
    return 0


def cmd_start(args):
    from fleetlib.identity import IdentityError, current_identity
    from fleetlib.pilot import TERMINAL, StartRefused, format_dispatched, format_status, start_live
    try:
        ident = current_identity()
    except IdentityError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if ident.role != "supervisor":  # before reading anything: a worker (or nobody) gets no further
        print("ERROR: " + ("workers can't start workers" if ident.role == "worker" else NO_IDENTITY_CLI),
              file=sys.stderr)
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
    # `start` launches the pilot with pilot_env, which carries no worker identity;
    # a worker's own shell must not reopen a task dir (that starts a turn).
    if os.environ.get("FLEET_ROLE") == "worker":
        print("ERROR: workers can't start workers", file=sys.stderr)
        return 2
    from fleetlib.pilot import run_pilot
    return run_pilot(Path(args.task_dir))


def cmd_status(args):
    if not args.task_dir:
        return _run_command(args, lambda c, ident: c.status(ident, args.name), _print_status, read_only=True)
    from fleetlib.pilot import format_status
    try:
        print(format_status(args.task_dir))
    except (OSError, ValueError, TypeError) as e:
        print(f"TASK {Path(args.task_dir).name}")
        print(f"STATUS UNKNOWN (unreadable state.json: {e})")
    return 0


def _print_status(res):
    if "text" in res:
        return res["text"]
    return "\n".join(f"{w['name']}  {w['status']}  {w['harness']}  {w['model'] or '(cli default)'}"
                     + ("  ORPHANED" if w["orphaned"] else "") for w in res["workers"]) or "(no workers)"


def _print_who(res):
    lines = []
    for a in res["agents"]:
        if a["role"] == "supervisor":
            seen = a.get("last_seen")
            ago = f"{int(time.time() - seen)}s ago" if seen else "never"
            lines.append(f"{a['name']}  supervisor  last seen {ago}" + ("  (process alive)" if a.get("alive") else ""))
        else:
            lines.append(f"{a['name']}  {a['status']}  {a['harness']}  {a['model'] or '(cli default)'}"
                         f"  effort={a['effort'] or '(cli default)'}  supervisor={a['supervisor']}"
                         + ("  ORPHANED (try: fleet.py adopt " + a["name"] + ")" if a["orphaned"] else ""))
    return "\n".join(lines)


def _text(value):
    return value if isinstance(value, str) else json.dumps(value)


def _print_inbox(res):
    """One unquoted header line per message, every body line quoted (bus.quote)."""
    from fleetlib.bus import one_line, quote
    return "\n".join(one_line(f"[{m['id']}] from {m['from']} ({m['kind']}"
                              + (f", in reply to {m['in_reply_to']}" if m.get("in_reply_to") else "")
                              + (", for the user" if m.get("for_user") else "") + "):")
                     + "\n" + quote(_text(m["body"]))
                     for m in res["messages"]) or "(no messages)"


def _print_generic(res):
    if res.get("answer") is not None:
        from fleetlib.bus import one_line, quote
        return one_line(f"answer from {res['from']}:") + "\n" + quote(_text(res["answer"]))
    parts = []
    if "sent" in res:
        parts.append("sent " + ", ".join(res["sent"]))
    elif "pending" in res:
        parts.append(f"pending {res['pending']}: {res['note']}")
    elif "adopted" in res:
        parts.append(f"adopted {res['adopted']} from {res['from']}; moved {res['moved']} queued message(s)")
    elif res.get("queued"):
        parts.append(f"{res['op']} sent to {res['name']}")
    elif "released" in res:
        parts.append(f"released {res['released']} held message(s) for {res['name']}")
    elif "status" in res:
        parts.append(f"{res['name']}: {res['op']} done ({res['status']})")
    for key in ("note", "warning"):
        if res.get(key):
            parts.append(f"{key.upper()} {res[key]}")
    for w in res.get("warnings") or []:
        parts.append(f"WARN {w}")
    if res.get("ledger"):
        parts.append("When you have reviewed it, record the outcome:\n  " + res["ledger"])
    return "\n".join(parts)


def _run_command(args, fn, render=None, read_only=False):
    """Run one fleetlib.commands function as this process's identity; print
    its dict (JSON with --json). Exit 1 when the result is an error/refusal.
    A process with no fleet identity (role "none": a plain terminal, or a
    worker's shell that lost its FLEET_ROLE) runs only read_only commands."""
    from fleetlib import commands
    from fleetlib.identity import IdentityError, current_identity
    from fleetlib.paths import NotInRepo
    try:
        ident = current_identity()
        if ident.role == "none" and not read_only:
            raise IdentityError(NO_IDENTITY_CLI)
        res = fn(commands, ident)
    except (IdentityError, NotInRepo) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except PermissionError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    bad = res.get("error") or res.get("refused")
    if bad:
        print(f"ERROR: {bad}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2, ensure_ascii=False) if getattr(args, "json", False)
          else (render or _print_generic)(res))
    return 0


def _body(text):
    return sys.stdin.read() if text == "-" else text


def cmd_send(args):
    return _run_command(args, lambda c, i: c.send(i, args.to, _body(args.body), kind=args.kind,
                                                  in_reply_to=args.reply_to, for_user=args.for_user))


def cmd_inbox(args):
    return _run_command(args, lambda c, i: c.inbox(i, unread_only=not args.all), _print_inbox)


def cmd_ask(args):
    return _run_command(args, lambda c, i: c.ask(i, args.to, _body(args.question), wait_seconds=args.wait))


def cmd_who(args):
    return _run_command(args, lambda c, i: c.who(i), _print_who, read_only=True)


def cmd_set(args):
    if not (args.model or args.effort):
        print("ERROR: set needs --model and/or --effort", file=sys.stderr)
        return 2
    return _run_command(args, lambda c, i: c.set_model(i, args.name, model=args.model, effort=args.effort))


def cmd_watch(args):
    from fleetlib import commands
    from fleetlib.identity import IdentityError, current_identity
    from fleetlib.paths import NotInRepo
    try:
        ident = current_identity()
        # Nobody may tail a worker's events or the messages meant for the user
        # (the WATCH hint is for the user's own terminal); there is no own inbox.
        if ident.role == "none" and not (args.name or args.agent == "you"):
            raise IdentityError(NO_IDENTITY_CLI)
        commands.watch(ident, args.agent, from_start=args.from_start, name=args.name)
    except KeyboardInterrupt:
        return 0
    except (IdentityError, NotInRepo, PermissionError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    return 0


def _control_handler(op):
    def run(args):
        return _run_command(args, lambda c, i: getattr(c, op)(i, args.name))
    return run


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
        ident = current_identity()
        if ident.role == "none":   # nobody: no name to print (fleet-dispatch.sh falls back on the failure)
            raise IdentityError(NO_IDENTITY_CLI)
        print(ident.name)
    except IdentityError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_mcp(args):
    from fleetlib.mcp_server import run_stdio
    return run_stdio()


def cmd_hook(argv):
    """`hook <event>`, run by Claude Code after every tool call and prompt.
    stdout carries the hook JSON or nothing; it never raises and always
    exits 0, so a fleet problem can't fail the session. Problems are one line
    on stderr."""
    try:
        if len(argv) != 1:
            raise ValueError("usage: fleet.py hook <post-tool-use|user-prompt-submit|pre-agent>")
        from fleetlib import hooks   # lazy, and light: see fleetlib/hooks.py
        out = hooks.run(argv[0], sys.stdin.buffer.read())
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    except BaseException as e:   # a hook must never fail, whatever went wrong
        lines = str(e).splitlines()
        try:
            sys.stderr.write(f"fleet hook: {type(e).__name__}: {lines[0][:300] if lines else ''}\n")
        except (OSError, ValueError):
            pass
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
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["hook"]:   # before argparse, which exits 2 on bad arguments: a hook exits 0
        return cmd_hook(argv[1:])
    parser = argparse.ArgumentParser(prog="fleet")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version", help="print the fleet version")
    ins = sub.add_parser("inspect", help="capability snapshot of a harness (models, efforts, tools, ...)")
    ins.add_argument("harness", nargs="?", help="codex, grok, claude, antigravity, or a registry provider name")
    ins.add_argument("--all", action="store_true", help="codex, grok, claude, antigravity (only when a registry provider uses the antigravity adapter) and the other registry providers")
    ins.add_argument("--refresh", action="store_true",
                     help="ignore the 24 h cache and forget the models found outside your plan")
    ins.add_argument("--forget", action="append", metavar="MODEL",
                     help="forget that MODEL was found outside your plan (repeatable); prints no snapshot")
    ins.add_argument("--json", action="store_true", help="print the snapshot(s) as JSON")
    rc = sub.add_parser("recommend", help="fit-check evidence per harness x model pair; you decide")
    rc.add_argument("--task-type", required=True, help="implement, tests, refactor, ...")
    rc.add_argument("--needs", help="comma list: mcp:<name>, tool:<name>, skill:<name>, model:<id>, context:<tokens>")
    rc.add_argument("--text", help="the task, echoed in the output (never parsed for needs)")
    rc.add_argument("--json", action="store_true")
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
    sa = sub.add_parser("status", help="report one live worker (by NAME), all workers, or one task dir")
    sa.add_argument("name", nargs="?", help="worker name (default: every worker)")
    sa.add_argument("--task-dir", help="report this task dir directly (what fleet-status.sh uses)")
    sa.add_argument("--json", action="store_true")
    se = sub.add_parser("send", help="send a message ('-' as BODY reads stdin)")
    se.add_argument("to", help="agent name, 'supervisor', 'you', or 'all'")
    se.add_argument("body")
    se.add_argument("--kind", default="message", choices=["message", "question", "answer", "status", "user", "system"])
    se.add_argument("--reply-to", help="id of the message this answers")
    se.add_argument("--for-user", action="store_true", help="address the human behind the supervisor")
    se.add_argument("--json", action="store_true")
    ib = sub.add_parser("inbox", help="read (and ack) your unread messages")
    ib.add_argument("--all", action="store_true", help="include messages already read")
    ib.add_argument("--json", action="store_true")
    ak = sub.add_parser("ask", help="send a question and wait for the answer (up to 50 s)")
    ak.add_argument("to")
    ak.add_argument("question")
    ak.add_argument("--wait", type=float, default=30, help="seconds to wait (default 30, max 50)")
    ak.add_argument("--json", action="store_true")
    wo = sub.add_parser("who", help="list agents: harness, model, effort, status, supervisor, orphans")
    wo.add_argument("--json", action="store_true")
    sm = sub.add_parser("set", help="switch a live worker's model and/or effort")
    sm.add_argument("name")
    sm.add_argument("--model")
    sm.add_argument("--effort")
    sm.add_argument("--json", action="store_true")
    controls = {}
    for op, text in (("interrupt", "stop the worker's current turn"), ("stop", "end the worker (DONE)"),
                     ("handoff", "hand the worker's session to the user"),
                     ("release", "deliver the messages held for the worker"),
                     ("pause", "hold supervisor messages until resume"), ("resume", "undo pause"),
                     ("adopt", "become the supervisor of a worker (e.g. an orphan)")):
        p = sub.add_parser(op, help=text)
        p.add_argument("name")
        p.add_argument("--json", action="store_true")
        controls[op] = _control_handler(op)
    wa = sub.add_parser("watch", help="print messages as they arrive, or one worker's live activity (Ctrl-C to stop)")
    wg = wa.add_mutually_exclusive_group()
    wg.add_argument("name", metavar="NAME", nargs="?",
                    help="tail this worker's live events (what it is doing; not an inbox); ends when it finishes")
    wg.add_argument("--agent", help="another agent's inbox (not consumed), or 'you' for messages meant for the user")
    wa.add_argument("--from-start", action="store_true",
                    help="include earlier events (with NAME) or earlier messages (with --agent you)")
    wh = sub.add_parser("whoami", help="print this process's fleet identity")
    wh.add_argument("--bus", action="store_true", help="print the bus directory instead")
    wh.add_argument("--cwd", help="with --bus: the repo to find the bus for (default: here)")
    co = sub.add_parser("counts", help="print TOTAL <n> PROVIDER <m> running workers")
    co.add_argument("--provider")
    co.add_argument("--runs-dir", help="default: $FLEET_RUNS_DIR or ./.fleet-runs")
    sub.add_parser("mcp", help="serve the fleet MCP tools on stdio (started by an MCP client)")
    hk = sub.add_parser("hook", help="a Claude Code plugin hook (run by hooks/hooks.json; always exits 0)")
    hk.add_argument("event", help="post-tool-use, user-prompt-submit or pre-agent")
    args = parser.parse_args(argv)
    handlers = {"start": cmd_start, "pilot": cmd_pilot, "status": cmd_status, "whoami": cmd_whoami,
                "counts": cmd_counts, "send": cmd_send, "inbox": cmd_inbox, "ask": cmd_ask, "who": cmd_who,
                "set": cmd_set, "watch": cmd_watch, "recommend": cmd_recommend, "mcp": cmd_mcp, **controls}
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
