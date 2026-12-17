"""Fit check: evidence per harness x model pair (Claude itself included as `self`).

`fleet.py recommend` gathers what is known about each pair for one task type:
capability gaps against the stated needs, the ledger record, registry notes and
dated benchmarks, cost mode and availability. It ranks the pairs and flags thin
evidence. It never decides: the supervisor reads the table and states the
recommendation, and the user can overrule it.

`gather` is pure (registry, snapshots and ledger rows in, candidates out) apart
from the optional `runs` directory, which supplies cooldown/busy/live-quota
state. The CLI wrapper at the bottom does the I/O.
"""
from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

NEED_KINDS = ("mcp", "tool", "skill", "model", "context")
NATIVE_HARNESSES = ("codex", "grok", "claude", "antigravity")
WEEK = 7 * 86400  # the window `ledger.py usage` pacing uses
MIN_N = 3         # below this a record is thin and counts as a neutral 0.5
AVAILABILITY_ORDER = {"available": 0, "soft-capped": 1, "busy": 2, "cooldown": 3}
COST_ORDER = {"free": 0, "local": 0, "flat": 1, "per_token": 2}
ACCESS_COST = {"subscription": "flat", "api": "per_token", "local": "local", "free": "free"}
NOTE = "NOTE: evidence only — the supervisor decides and states the recommendation in 1–3 lines."


@dataclass
class Candidate:
    provider: str
    harness: str
    model: str
    gaps: list[str]
    record: dict
    notes: list[str]
    cost_mode: str
    availability: str
    evidence: Literal["thin", "ok"]


def parse_needs(spec: str) -> list[tuple[str, str]]:
    """`mcp:supabase,tool:web_search,context:200000` -> [(kind, value), ...]."""
    needs: list[tuple[str, str]] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        kind, sep, value = part.partition(":")
        kind, value = kind.strip(), value.strip()
        if not sep or kind not in NEED_KINDS:
            raise ValueError(f"unknown need {part!r}: use {', '.join(k + ':<value>' for k in NEED_KINDS)}")
        if not value:
            raise ValueError(f"need {part!r} has no value")
        if kind == "context":
            try:
                if int(value) <= 0:
                    raise ValueError
            except ValueError:
                raise ValueError(f"need {part!r}: context takes a token count, e.g. context:200000") from None
        needs.append((kind, value))
    return needs


# -- evidence per pair -----------------------------------------------------------

def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _names(items: Any) -> list[str]:
    out: list[str] = []
    for i in items if isinstance(items, list) else []:
        n = i.get("name") if isinstance(i, dict) else i
        if isinstance(n, str) and n:
            out.append(n)
    return out


def _has(names: list[str], want: str) -> bool:
    """Exact (case-insensitive) or the last `:`-segment, so `supabase` finds
    Claude's `plugin:supabase:supabase`."""
    w = want.lower()
    return any(n.lower() == w or n.lower().rsplit(":", 1)[-1] == w for n in names)


def _model_context(snap: dict | None, model: str, entry: dict) -> int | None:
    for m in (snap or {}).get("models") or []:
        if isinstance(m, dict) and m.get("id") == model and _num(m.get("context_window")):
            return int(m["context_window"])
    cw = entry.get("context_window")
    return int(cw) if _num(cw) else None


def _inspected(snap: dict | None) -> bool:
    """A real inspection: no errors and at least one non-shallow source. An
    empty, failed or registry-only snapshot cannot confirm any capability."""
    if not snap or snap.get("errors"):
        return False
    return any(isinstance(s, dict) and not s.get("shallow") for s in snap.get("sources") or [])


def snapshot_key(provider: str, adapter: str) -> str:
    """Native harnesses (codex, grok, claude, antigravity) are inspected once
    per adapter; every other adapter only has a registry entry, which inspect
    finds by the provider's own name."""
    return adapter if adapter in NATIVE_HARNESSES else provider


def _gaps_and_notes(needs: list[tuple[str, str]], snap: dict | None, model: str,
                    entry: dict) -> tuple[list[str], list[str]]:
    gaps: list[str] = []
    notes: list[str] = []
    inspected = _inspected(snap)
    flagged = False
    for kind, value in needs:
        need = f"{kind}:{value}"
        if kind in ("mcp", "tool", "skill"):
            field = {"mcp": "mcp_servers", "tool": "tools", "skill": "skills"}[kind]
            if not inspected:
                gaps.append(need)  # cannot be confirmed: treat as a gap, and say why
                if not flagged:
                    notes.append("capabilities not inspected "
                                 + ("(no snapshot)" if not snap else "(registry-only or failed inspection)")
                                 + "; mcp/tool/skill needs are unconfirmed")
                    flagged = True
            elif not _has(_names((snap or {}).get(field)), value):
                gaps.append(need)
        elif kind == "model":
            if model != value:
                gaps.append(need)
        else:  # context
            have = _model_context(snap, model, entry)
            if have is None:
                notes.append(f"context window unknown for {model or '(default)'}; cannot check {need}")
            elif have < int(value):
                gaps.append(need)
    return gaps, notes


def _record(rows: list[dict], provider: str, model: str, task_type: str) -> dict:
    mine = [r for r in rows if r.get("provider") == provider and (r.get("model") or "") == model
            and r.get("task_type") == task_type]
    # handed-off rows are not attempts the worker finished (the session went to
    # the user), so they stay out of n and of the success rate.
    done = [r for r in mine if r.get("outcome") != "handed-off"]
    c = {o: sum(1 for r in done if r.get("outcome") == o)
         for o in ("accepted", "remediated", "absorbed", "failed")}
    ok = c["accepted"] + c["remediated"]
    n = len(done)
    return {"n": n, "ok": ok, "rate": (ok / n) if n else None, **c,
            "handed_off": len(mine) - n}


def _cost_mode(entry: dict) -> str:
    mode = (entry.get("cost") or {}).get("mode") if isinstance(entry.get("cost"), dict) else None
    if isinstance(mode, str) and mode:
        return mode
    return ACCESS_COST.get(str(entry.get("access") or ""), "per_token")


def _int(v: Any, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _live_quota(runs: Path | None, provider: str) -> dict:
    """`quota` from the newest live worker state for this provider, if any."""
    if runs is None or not Path(runs).is_dir():
        return {}
    from .state import STATE_FILE, read_state
    best: tuple[float, dict] = (-1.0, {})
    for d in Path(runs).iterdir():
        if not (d / STATE_FILE).is_file():
            continue
        try:
            st = read_state(d)
        except (OSError, ValueError, TypeError):
            continue
        if st.provider == provider and st.quota and st.updated >= best[0]:
            best = (st.updated, st.quota)
    return best[1]


def _availability(provider: str, entry: dict, rows: list[dict], runs: Path | None,
                  now: float, counts: tuple[int, dict[str, int]] | None) -> str:
    """cooldown > busy > soft-capped > available (same cooldown file, caps and
    7-day pacing window the dispatch scripts and `ledger.py usage` use)."""
    if runs is not None:
        from .pilot import _cooldown_left  # reads <runs>/cooldown-<provider> as fleet-dispatch.sh does
        if _cooldown_left(Path(runs), provider) > 0:
            return "cooldown"
        total, per = counts or (0, {})
        if (per.get(provider, 0) >= _int(entry.get("max_workers"), 2)
                or total >= _int(os.environ.get("FLEET_MAX_WORKERS_TOTAL"), 4)):
            return "busy"
    cap = entry.get("soft_weekly_cap") if isinstance(entry.get("soft_weekly_cap"), dict) else {}
    recent = [r for r in rows if r.get("provider") == provider and _num(r.get("ts"))
              and r["ts"] >= now - WEEK]
    tokens = sum(r["tokens"] for r in recent if _num(r.get("tokens")))
    if (_num(cap.get("tasks")) and cap["tasks"] > 0 and len(recent) >= cap["tasks"]) or \
       (_num(cap.get("tokens")) and cap["tokens"] > 0 and tokens >= cap["tokens"]):
        return "soft-capped"  # >= 100% of the cap: ledger.py usage says OVER SOFT CAP
    return "available"


def _quota_group_note(snap: dict | None, model: str) -> str | None:
    """Antigravity limits are shared per model group: the remaining weekly and
    5-hour quota of the group that lists `model` (the default model when empty)."""
    model = model or (snap or {}).get("default_model") or ""
    for g in ((snap or {}).get("quota") or {}).get("groups") or []:
        if model and model in (g.get("models") or []):
            left = [f"{label} {g[key]:g}% left" for label, key in (("weekly", "weekly_remaining_percent"),
                                                                     ("5h", "five_hour_remaining_percent"))
                    if isinstance(g.get(key), (int, float))]
            return f"quota ({g.get('name')}): " + ", ".join(left) if left else None
    return None


def _benchmark_notes(entry: dict, model: str) -> list[str]:
    out = []
    for b in entry.get("benchmarks") or []:
        if isinstance(b, dict) and b.get("model") == model and b.get("note"):
            out.append(f"{b['note']} ({b.get('source') or 'no source'}, {b.get('date') or 'undated'})")
    return out


def gather(registry: dict, snapshots: dict[str, dict], rows: list[dict], *, task_type: str,
           needs: list[tuple[str, str]], runs: str | Path | None = None,
           now: float | None = None) -> list[Candidate]:
    """One candidate per enabled provider x (its default model plus every model in
    its snapshot that has ledger rows for this task type), plus `self` pairs from
    the registry's supervisor block. Order is not ranked: see `rank`."""
    now = time.time() if now is None else now
    runs_path = Path(runs) if runs is not None else None
    counts = None
    if runs_path is not None:
        from .state import running_counts
        counts = running_counts(runs_path)
    out: list[Candidate] = []

    def candidate(provider: str, harness: str, model: str, entry: dict, snap: dict | None,
                  cost_mode: str, availability: str, extra_notes: list[str]) -> Candidate:
        gaps, gap_notes = _gaps_and_notes(needs, snap, model, entry)
        rec = _record(rows, provider, model, task_type)
        return Candidate(provider, harness, model, gaps, rec, extra_notes + gap_notes,
                         cost_mode, availability, "ok" if rec["n"] >= MIN_N else "thin")

    for name, entry in ((registry or {}).get("providers") or {}).items():
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            continue
        harness = str(entry.get("adapter") or name)
        snap = snapshots.get(snapshot_key(name, harness))
        models: list[str] = []
        default = str(entry.get("default_model") or (snap or {}).get("default_model") or "")
        models.append(default)
        for m in (snap or {}).get("models") or []:
            mid = m.get("id") if isinstance(m, dict) else None
            if isinstance(mid, str) and mid and mid not in models and any(
                    r.get("provider") == name and r.get("model") == mid and r.get("task_type") == task_type
                    for r in rows):
                models.append(mid)
        availability = _availability(name, entry, rows, runs_path, now, counts)
        quota = _live_quota(runs_path, name)
        for model in models:
            notes: list[str] = []
            if entry.get("strengths"):
                notes.append("strengths: " + "; ".join(map(str, entry["strengths"])))
            if entry.get("weaknesses"):
                notes.append("weaknesses: " + "; ".join(map(str, entry["weaknesses"])))
            notes += _benchmark_notes(entry, model)
            if quota:
                notes.append("live quota: " + ", ".join(f"{k}={v}" for k, v in sorted(quota.items())))
            if harness == "antigravity":
                group_note = _quota_group_note(snap, model)
                if group_note:
                    notes.append(group_note)
            out.append(candidate(name, harness, model, entry, snap, _cost_mode(entry), availability, notes))

    sup = (registry or {}).get("supervisor") or {}
    seen: set[str] = set()
    for model in [sup.get("model")] + list(sup.get("subagent_models") or []):
        if isinstance(model, str) and model and model not in seen:
            seen.add(model)
            out.append(candidate("self", "claude", model, {}, snapshots.get("claude"), "flat", "available",
                                 ["Claude itself (supervisor or one of its subagent models)"]))
    return out


def rank(cands: list[Candidate]) -> list[Candidate]:
    """No gaps first; then success rate (neutral 0.5 until n >= 3); then
    availability; then cost. Stable, so remaining ties keep gather order."""
    def key(c: Candidate) -> tuple:
        rate = c.record["rate"] if c.record["n"] >= MIN_N and c.record.get("rate") is not None else 0.5
        return (bool(c.gaps), -rate, AVAILABILITY_ORDER.get(c.availability, 9),
                COST_ORDER.get(c.cost_mode, COST_ORDER["per_token"]))
    return sorted(cands, key=key)


# -- CLI ---------------------------------------------------------------------------

def _label(c: Candidate) -> str:
    return f"{c.provider}/{c.model or '(default)'}"


def _record_text(c: Candidate) -> str:
    r = c.record
    return f"n={r['n']}, {100 * r['ok'] / r['n']:.0f}%" if r["n"] else "n=0, -"


def format_table(ranked: list[Candidate], *, task_type: str, needs: list[tuple[str, str]],
                 text: str | None) -> str:
    lines = [f"FIT CHECK task-type={task_type} needs=" + (",".join(f"{k}:{v}" for k, v in needs) or "(none)")]
    if text:
        lines.append(f"TASK {text}")
    head = ("rank", "provider/model", "gaps", "record (n, ok%)", "availability", "cost", "evidence")
    body = [(str(i), _label(c), ", ".join(c.gaps) or "-", _record_text(c), c.availability,
             c.cost_mode, c.evidence) for i, c in enumerate(ranked, 1)]
    widths = [max(len(r[i]) for r in [head] + body) for i in range(len(head))]
    for r in [head] + body:
        lines.append("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    notes = [(i, c) for i, c in enumerate(ranked, 1) if c.notes]
    if notes:
        lines.append("")
        for i, c in notes:
            lines.append(f"{i}. {_label(c)} ({c.harness})")
            lines += [f"   - {n}" for n in c.notes]
    lines += ["", NOTE]
    return "\n".join(lines)


def to_json(ranked: list[Candidate], *, task_type: str, needs: list[tuple[str, str]],
            text: str | None) -> dict:
    return {"task_type": task_type, "needs": [f"{k}:{v}" for k, v in needs], "text": text,
            "candidates": [{"rank": i, **asdict(c)} for i, c in enumerate(ranked, 1)], "note": NOTE}


def load_registry() -> dict | None:
    """The registry as dispatch sees it (pilot's loader); None when there is none."""
    from .pilot import StartRefused, _load_registry
    try:
        _, reg = _load_registry()
    except StartRefused as e:
        raise ValueError("; ".join(e.lines)) from e
    return reg


def recommend(task_type: str, needs: list[tuple[str, str]], text: str | None, registry: dict,
              rows: list[dict], cwd: str | Path) -> list[Candidate]:
    """Inspect each enabled provider's harness (cached) and rank the pairs."""
    from . import inspectors
    from .paths import runs_dir
    snaps: dict[str, dict] = {}
    for name, entry in (registry.get("providers") or {}).items():
        if isinstance(entry, dict) and entry.get("enabled") is True:
            key = snapshot_key(name, str(entry.get("adapter") or name))
            if key not in snaps:  # two providers on one native adapter share one inspection
                snaps[key] = inspectors.inspect(key, registry=registry)
    snaps["claude"] = snaps.get("claude") or inspectors.inspect("claude", registry=registry)
    return rank(gather(registry, snaps, rows, task_type=task_type, needs=needs,
                       runs=runs_dir(cwd)))
