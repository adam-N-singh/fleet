"""fleetlib.recommend: fit-check evidence per harness x model pair (self included)."""
import json
import os
import time

import pytest

from fleetlib import recommend
from fleetlib.recommend import Candidate, gather, parse_needs, rank

NOW = int(time.time())


def reg(**providers):
    return {"supervisor": {"model": "opus-x", "subagent_models": ["haiku-x"]},
            "providers": providers}


def prov(adapter="codex", model="m1", access="subscription", **kw):
    return {"enabled": True, "adapter": adapter, "access": access, "default_model": model, **kw}


def snap(harness, models=(), mcp=(), tools=(), skills=(), **kw):
    return {"harness": harness, "models": [m if isinstance(m, dict) else {"id": m} for m in models],
            "mcp_servers": [{"name": n} for n in mcp], "tools": list(tools),
            "skills": [{"name": n} for n in skills],
            "sources": [{"field": "tools", "command": "stub"}], "errors": [], **kw}


def row(provider, model, outcome, task_type="implement", **kw):
    return {"ts": NOW, "provider": provider, "model": model, "task_type": task_type,
            "outcome": outcome, **kw}


def rows_of(provider, model, outcomes, **kw):
    return [row(provider, model, o, **kw) for o in outcomes]


def find(cands, provider, model=None):
    hits = [c for c in cands if c.provider == provider and (model is None or c.model == model)]
    assert len(hits) == 1, [(c.provider, c.model) for c in cands]
    return hits[0]


SNAPS = {"codex": snap("codex", ["m1"]), "grok": snap("grok", ["grok-4.5", "gemini-x"]),
         "claude": snap("claude", ["opus-x", "haiku-x"])}


# ---- parse_needs ---------------------------------------------------------------

def test_parse_needs():
    assert parse_needs("mcp:supabase, tool:web_search,skill:x,model:m1,context:200000") == [
        ("mcp", "supabase"), ("tool", "web_search"), ("skill", "x"), ("model", "m1"),
        ("context", "200000")]
    assert parse_needs("") == []


def test_parse_needs_rejects_unknown_prefix():
    with pytest.raises(ValueError):
        parse_needs("plugin:foo")
    with pytest.raises(ValueError):
        parse_needs("supabase")
    with pytest.raises(ValueError):
        parse_needs("mcp:")
    with pytest.raises(ValueError):
        parse_needs("context:lots")


# ---- gaps ----------------------------------------------------------------------

def test_gap_ranks_last():
    r = reg(codex=prov("codex", "m1"), grok=prov("grok", "grok-4.5"))
    snaps = {**SNAPS, "codex": snap("codex", ["m1"], mcp=["supabase"]),
             "grok": snap("grok", ["grok-4.5"], mcp=["other"])}
    ranked = rank(gather(r, snaps, [], task_type="implement", needs=parse_needs("mcp:supabase")))
    codex = find(ranked, "codex")
    grok = find(ranked, "grok")
    assert codex.gaps == [] and grok.gaps == ["mcp:supabase"]
    assert ranked.index(codex) < ranked.index(grok)


def test_gap_beats_a_great_record():
    r = reg(codex=prov("codex", "m1"), grok=prov("grok", "grok-4.5"))
    snaps = {**SNAPS, "codex": snap("codex", ["m1"], mcp=["supabase"]),
             "grok": snap("grok", ["grok-4.5"])}
    rows = rows_of("grok", "grok-4.5", ["accepted"] * 5)
    ranked = rank(gather(r, snaps, rows, task_type="implement", needs=parse_needs("mcp:supabase")))
    assert [c.provider for c in ranked if c.provider in ("codex", "grok")] == ["codex", "grok"]


def test_needs_tool_skill_model_context():
    r = reg(codex=prov("codex", "m1", context_window=100000))
    snaps = {**SNAPS, "codex": snap("codex", [{"id": "m1", "context_window": 50000}],
                                    tools=["web_search"], skills=["tdd"])}
    needs = parse_needs("tool:web_search,tool:browser,skill:tdd,skill:nope,model:m2,context:60000")
    c = find(gather(r, snaps, [], task_type="implement", needs=needs), "codex")
    assert c.gaps == ["tool:browser", "skill:nope", "model:m2", "context:60000"]
    # model matches -> no model gap; snapshot context (50000) wins over registry (100000)
    c2 = find(gather(r, snaps, [], task_type="implement", needs=parse_needs("model:m1")), "codex")
    assert c2.gaps == []


def test_context_falls_back_to_registry_then_unknown_is_a_note():
    r = reg(codex=prov("codex", "m1", context_window=400000),
            grok=prov("grok", "grok-4.5"))
    snaps = {**SNAPS}
    cs = gather(r, snaps, [], task_type="implement", needs=parse_needs("context:300000"))
    assert find(cs, "codex").gaps == []
    g = find(cs, "grok")
    assert g.gaps == []
    assert any("context" in n and "unknown" in n for n in g.notes)


def test_no_snapshot_means_unverified_gap():
    r = reg(codex=prov("codex", "m1"))
    c = find(gather(r, {}, [], task_type="implement", needs=parse_needs("mcp:supabase")), "codex")
    assert c.gaps == ["mcp:supabase"]
    assert any("not inspected" in n for n in c.notes)


# ---- record, ranking, evidence -------------------------------------------------

def test_track_record_beats_cost_when_n_ge_3():
    r = reg(codex=prov("codex", "m1", access="api"),                  # per_token, but proven
            grok=prov("grok", "grok-4.5", access="subscription"))     # flat, bad record
    rows = (rows_of("codex", "m1", ["accepted", "accepted", "remediated"]) +
            rows_of("grok", "grok-4.5", ["accepted", "failed", "failed"]))
    ranked = rank(gather(r, SNAPS, rows, task_type="implement", needs=[]))
    codex, grok = find(ranked, "codex"), find(ranked, "grok")
    assert codex.cost_mode == "per_token" and grok.cost_mode == "flat"
    assert codex.record["n"] == 3 and codex.record["ok"] == 3
    assert ranked.index(codex) < ranked.index(grok)


def test_thin_record_is_neutral_and_cost_breaks_the_tie():
    r = reg(codex=prov("codex", "m1", access="api"), grok=prov("grok", "grok-4.5"))
    rows = rows_of("codex", "m1", ["accepted", "accepted"])   # n=2 -> 0.5, not 100%
    ranked = rank(gather(r, SNAPS, rows, task_type="implement", needs=[]))
    assert ranked.index(find(ranked, "grok")) < ranked.index(find(ranked, "codex"))


def test_thin_evidence_flag():
    r = reg(codex=prov("codex", "m1"), grok=prov("grok", "grok-4.5"))
    rows = rows_of("codex", "m1", ["accepted"] * 3) + rows_of("grok", "grok-4.5", ["accepted"] * 2)
    cs = gather(r, SNAPS, rows, task_type="implement", needs=[])
    assert find(cs, "codex").evidence == "ok"
    assert find(cs, "grok").evidence == "thin"
    assert find(cs, "self", "opus-x").evidence == "thin"     # no record at all


def test_benchmarks_only_is_still_thin_and_noted():
    r = reg(codex=prov("codex", "m1", benchmarks=[
        {"model": "m1", "note": "fast on refactors", "source": "internal", "date": "2026-06-01"},
        {"model": "other", "note": "not this model", "source": "x", "date": "2026-01-01"}],
        strengths=["long runs"], weaknesses=["opaque quota"]))
    c = find(gather(r, SNAPS, [], task_type="implement", needs=[]), "codex")
    assert c.evidence == "thin"
    assert "fast on refactors (internal, 2026-06-01)" in c.notes
    assert not any("not this model" in n for n in c.notes)
    assert any("long runs" in n for n in c.notes) and any("opaque quota" in n for n in c.notes)


def test_record_filters_task_type_and_excludes_handed_off():
    r = reg(codex=prov("codex", "m1"))
    rows = (rows_of("codex", "m1", ["accepted", "failed"]) +
            rows_of("codex", "m1", ["failed"] * 5, task_type="docs") +
            rows_of("codex", "m1", ["handed-off"] * 4))
    c = find(gather(r, SNAPS, rows, task_type="implement", needs=[]), "codex")
    assert (c.record["n"], c.record["ok"]) == (2, 1)
    assert c.record["handed_off"] == 4
    assert c.evidence == "thin"


def test_self_included_from_supervisor_block():
    r = reg(codex=prov("codex", "m1"))
    rows = rows_of("self", "opus-x", ["accepted", "accepted", "accepted"])
    cs = gather(r, SNAPS, rows, task_type="implement", needs=[])
    opus, haiku = find(cs, "self", "opus-x"), find(cs, "self", "haiku-x")
    assert opus.harness == "claude" and opus.cost_mode == "flat" and opus.availability == "available"
    assert opus.record["n"] == 3 and opus.evidence == "ok"
    assert haiku.record["n"] == 0
    # empty supervisor block -> no self pairs
    cs2 = gather({"providers": {}}, SNAPS, [], task_type="implement", needs=[])
    assert not [c for c in cs2 if c.provider == "self"]


def test_self_gaps_come_from_claude_snapshot():
    r = reg()
    snaps = {"claude": snap("claude", ["opus-x"], mcp=["plugin:supabase:supabase"])}
    cs = gather(r, snaps, [], task_type="implement", needs=parse_needs("mcp:supabase,mcp:nope"))
    assert find(cs, "self", "opus-x").gaps == ["mcp:nope"]


def test_grok_hosted_models_are_separate_pairs():
    r = reg(grok=prov("grok", "grok-4.5"))
    rows = (rows_of("grok", "gemini-x", ["accepted", "accepted", "failed"]) +
            rows_of("grok", "grok-4.5", ["accepted"]))
    cs = [c for c in gather(r, SNAPS, rows, task_type="implement", needs=[]) if c.provider == "grok"]
    assert sorted(c.model for c in cs) == ["gemini-x", "grok-4.5"]
    assert find(cs, "grok", "gemini-x").record["n"] == 3
    assert find(cs, "grok", "grok-4.5").record["n"] == 1


def test_snapshot_models_without_rows_are_not_candidates():
    r = reg(grok=prov("grok", "grok-4.5"))
    cs = [c for c in gather(r, SNAPS, [], task_type="implement", needs=[]) if c.provider == "grok"]
    assert [c.model for c in cs] == ["grok-4.5"]


def test_disabled_providers_are_skipped():
    r = reg(codex={**prov("codex", "m1"), "enabled": False})
    assert not [c for c in gather(r, SNAPS, [], task_type="implement", needs=[]) if c.provider == "codex"]


# ---- cost mode -----------------------------------------------------------------

def test_cost_mode_from_registry_then_access():
    r = reg(a=prov("codex", "m1", access="api"),
            b=prov("codex", "m1", access="subscription"),
            c=prov("codex", "m1", access="local"),
            d=prov("codex", "m1", access="free"),
            e=prov("codex", "m1", access="api", cost={"mode": "flat"}),
            f=prov("codex", "m1", cost={"mode": "mystery"}))
    cs = {c.provider: c for c in gather(r, SNAPS, [], task_type="implement", needs=[])}
    assert [cs[k].cost_mode for k in "abcde"] == ["per_token", "flat", "local", "free", "flat"]
    ranked = rank(list(cs.values()))
    assert ranked[-1].provider in ("a", "f")        # unknown ranks as per_token, last
    assert ranked.index(cs["d"]) < ranked.index(cs["b"]) < ranked.index(cs["a"])


# ---- availability --------------------------------------------------------------

def test_availability_cooldown_busy_softcap(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "cooldown-cool").write_text(str(int(time.time()) + 600))
    (runs / "cooldown-expired").write_text(str(int(time.time()) - 5))
    for i in range(2):                      # 'busy' is at max_workers=2
        d = runs / f"w{i}"
        d.mkdir()
        (d / "state.json").write_text(json.dumps(_state(f"w{i}", "busy", "RUNNING")))
    r = reg(cool=prov("codex", "m1"), expired=prov("codex", "m1"), busy=prov("codex", "m1", max_workers=2),
            capped=prov("codex", "m1", soft_weekly_cap={"tasks": 3}),
            tok=prov("codex", "m1", soft_weekly_cap={"tokens": 100}),
            under=prov("codex", "m1", soft_weekly_cap={"tasks": 10}),
            both=prov("codex", "m1", soft_weekly_cap={"tasks": 1}))
    (runs / "cooldown-both").write_text(str(int(time.time()) + 600))
    rows = (rows_of("capped", "m1", ["accepted"] * 3) + rows_of("tok", "m1", ["accepted"], tokens=100) +
            rows_of("under", "m1", ["accepted"] * 2) + rows_of("both", "m1", ["accepted"]) +
            [{**row("capped", "m1", "accepted"), "ts": NOW - 30 * 86400}])  # outside the 7-day window
    cs = {c.provider: c for c in gather(r, SNAPS, rows, task_type="implement", needs=[], runs=runs)}
    assert cs["cool"].availability == "cooldown"
    assert cs["expired"].availability == "available"
    assert cs["busy"].availability == "busy"
    assert cs["capped"].availability == "soft-capped"
    assert cs["tok"].availability == "soft-capped"
    assert cs["under"].availability == "available"
    assert cs["both"].availability == "cooldown"            # cooldown > soft-capped
    assert "self" in cs and cs["self"].availability == "available"   # reg() always names a supervisor model


def _state(name, provider, status, **kw):
    from dataclasses import asdict
    from fleetlib.state import WorkerState
    st = WorkerState(name=name, task_id=name, provider=provider, adapter="codex", model="m1",
                     effort="", model_source="", effort_source="", supervisor="s", status=status,
                     started=time.time(), updated=time.time(), last_activity=time.time(),
                     pilot_pid=os.getpid(), **kw)
    return asdict(st)


def test_global_cap_makes_everyone_busy(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setenv("FLEET_MAX_WORKERS_TOTAL", "1")
    d = runs / "w0"
    d.mkdir()
    (d / "state.json").write_text(json.dumps(_state("w0", "other", "RUNNING")))
    r = reg(codex=prov("codex", "m1", max_workers=5))
    cs = {c.provider: c for c in gather(r, SNAPS, [], task_type="implement", needs=[], runs=runs)}
    assert cs["codex"].availability == "busy"
    assert cs["self"].availability == "available"


def test_live_quota_is_a_note_only(tmp_path):
    runs = tmp_path / "runs"
    d = runs / "w0"
    d.mkdir(parents=True)
    st = _state("w0", "codex", "DONE", quota={"plan": "plus", "primary_used_percent": 91})
    (d / "state.json").write_text(json.dumps(st))
    r = reg(codex=prov("codex", "m1"))
    c = find(gather(r, SNAPS, [], task_type="implement", needs=[], runs=runs), "codex")
    assert c.availability == "available"
    assert any(n.startswith("live quota") and "91" in n for n in c.notes)


# ---- rank ----------------------------------------------------------------------

def test_availability_orders_ties():
    mk = lambda av: Candidate("p-" + av, "codex", "m", [], {"n": 0, "ok": 0}, [], "flat", av, "thin")
    ranked = rank([mk("cooldown"), mk("busy"), mk("soft-capped"), mk("available")])
    assert [c.availability for c in ranked] == ["available", "soft-capped", "busy", "cooldown"]


# ---- CLI -----------------------------------------------------------------------

def _cli_env(tmp_path, isolated_env, registry, rows=()):
    from datetime import datetime, timezone
    reg_path = tmp_path / "providers.json"
    reg_path.write_text(json.dumps(registry), encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
    home = isolated_env["HOME"]
    cache = os.path.join(home, ".fleet", "harnesses")
    os.makedirs(cache, exist_ok=True)
    for h, s in {"codex": SNAPS["codex"], "claude": SNAPS["claude"]}.items():
        full = {**s, "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        with open(os.path.join(cache, f"{h}.json"), "w", encoding="utf-8") as f:
            json.dump(full, f)
    return dict(isolated_env, FLEET_PROVIDERS=str(reg_path), FLEET_LEDGER=str(ledger),
                FLEET_RUNS_DIR=str(tmp_path / "runs"))


def test_cli_table_and_note(tmp_path, isolated_env):
    from conftest import run_tool
    env = _cli_env(tmp_path, isolated_env, reg(codex=prov("codex", "m1")),
                   rows_of("codex", "m1", ["accepted"] * 3))
    from fleetlib.recommend import NOTE
    # fleet.py writes UTF-8 whatever the console's code page: decode it as such.
    r = run_tool("fleet.py", "recommend", "--task-type", "implement", "--needs", "mcp:supabase",
                 "--text", "add a thing", env=env, cwd=tmp_path, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert "rank" in r.stdout and "provider/model" in r.stdout and "evidence" in r.stdout
    assert "codex/m1" in r.stdout and "self/opus-x" in r.stdout
    assert "add a thing" in r.stdout
    assert NOTE == "NOTE: evidence only — the supervisor decides and states the recommendation in 1–3 lines."
    assert r.stdout.replace("\r", "").rstrip("\n").splitlines()[-1] == NOTE   # the last line, verbatim


def test_cli_json_and_bad_needs(tmp_path, isolated_env):
    from conftest import run_tool
    env = _cli_env(tmp_path, isolated_env, reg(codex=prov("codex", "m1")))
    r = run_tool("fleet.py", "recommend", "--task-type", "implement", "--text", "do x", "--json",
                 env=env, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["text"] == "do x" and out["task_type"] == "implement"
    assert {c["provider"] for c in out["candidates"]} == {"codex", "self"}
    assert out["candidates"][0]["rank"] == 1
    bad = run_tool("fleet.py", "recommend", "--task-type", "implement", "--needs", "bogus:x",
                   env=env, cwd=tmp_path)
    assert bad.returncode == 2 and "bogus" in bad.stderr


def test_text_is_never_parsed_for_needs(tmp_path, isolated_env):
    from conftest import run_tool
    env = _cli_env(tmp_path, isolated_env, reg(codex=prov("codex", "m1")))
    r = run_tool("fleet.py", "recommend", "--task-type", "implement",
                 "--text", "needs mcp:supabase and context:9999999", "--json", env=env, cwd=tmp_path)
    out = json.loads(r.stdout)
    assert all(c["gaps"] == [] for c in out["candidates"])


# ---- non-native adapters: snapshot per provider name -------------------------------

def test_failed_or_empty_snapshot_is_not_inspected():
    r = reg(codex=prov("codex", "m1"), grok=prov("grok", "grok-4.5"))
    snaps = {**SNAPS, "codex": snap("codex", ["m1"], mcp=["supabase"], errors=["boom"]),
             "grok": {**snap("grok", ["grok-4.5"], mcp=["supabase"]), "sources": []}}
    cs = gather(r, snaps, [], task_type="implement", needs=parse_needs("mcp:supabase"))
    for p in ("codex", "grok"):
        c = find(cs, p)
        assert c.gaps == ["mcp:supabase"] and any("not inspected" in n for n in c.notes)


def test_two_opencode_providers_get_their_own_registry_snapshot(tmp_path, isolated_env, monkeypatch):
    from fleetlib import inspectors
    monkeypatch.setattr(inspectors, "_cli", lambda name: (None, f"{name} not installed"))
    registry = reg(ocgpt=prov("opencode", "openai/gpt-x"), ocglm=prov("opencode", "zai/glm-x"))
    seen = []
    real = inspectors.inspect

    def spy(h, **kw):
        seen.append(h)
        return real(h, **kw)
    monkeypatch.setattr(inspectors, "inspect", spy)
    home = isolated_env["HOME"]
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    ranked = recommend.recommend("implement", parse_needs("mcp:supabase"), None, registry, [], tmp_path)
    assert "opencode" not in seen and {"ocgpt", "ocglm"} <= set(seen)
    for name, model in (("ocgpt", "openai/gpt-x"), ("ocglm", "zai/glm-x")):
        c = find(ranked, name)
        assert c.model == model                              # from its own registry entry
        assert c.gaps == ["mcp:supabase"]
        assert any("not inspected" in n for n in c.notes)


def test_providers_on_one_native_adapter_inspect_once(tmp_path, monkeypatch):
    from fleetlib import inspectors
    seen = []
    monkeypatch.setattr(inspectors, "inspect", lambda h, **kw: seen.append(h) or SNAPS.get(h, snap(h)))
    registry = reg(a=prov("codex", "m1"), b=prov("codex", "m1"))
    recommend.recommend("implement", [], None, registry, [], tmp_path)
    assert sorted(seen) == ["claude", "codex"]


# ---- Antigravity quota groups --------------------------------------------------

def _agy_snapshot():
    from pathlib import Path
    from fleetlib import inspectors
    fx = Path(__file__).resolve().parent / "fixtures" / "antigravity"
    load = lambda n: json.loads((fx / n).read_text(encoding="utf-8"))   # noqa: E731
    return inspectors.normalize_antigravity(
        load("initialize.json"), load("session_new.json"), load("configs.json"),
        (fx / "usage.json").read_text(encoding="utf-8"), (fx / "mcp_list.txt").read_text(encoding="utf-8"),
        "1.5.32")


def test_antigravity_candidate_notes_its_quota_group():
    registry = {"providers": {"agy": {"enabled": True, "adapter": "antigravity", "access": "subscription",
                                      "default_model": "claude-opus-5-5"}}}
    cands = gather(registry, {"antigravity": _agy_snapshot()}, [], task_type="implement", needs=[])
    assert "quota (Claude and GPT models): weekly 100% left, 5h 100% left" in find(cands, "agy").notes


def test_quota_group_note_uses_the_default_model_and_skips_unlisted_models():
    s = _agy_snapshot()
    gem = s["quota"]["groups"][0]
    assert recommend._quota_group_note(s, "") == (
        f"quota (Gemini Models): weekly {gem['weekly_remaining_percent']:g}% left, "
        f"5h {gem['five_hour_remaining_percent']:g}% left")
    assert recommend._quota_group_note(s, "no-such-model") is None
    assert recommend._quota_group_note(None, "claude-opus-5-5") is None
    assert recommend._quota_group_note({"quota": {}}, "claude-opus-5-5") is None


def test_only_antigravity_candidates_get_a_quota_group_note():
    snaps = {**SNAPS, "antigravity": _agy_snapshot()}
    registry = {"providers": {"codex": prov("codex", "m1"),
                              "agy": prov("antigravity", "claude-opus-5-5")}}
    cands = gather(registry, snaps, [], task_type="implement", needs=[])
    assert not any(n.startswith("quota (") for n in find(cands, "codex").notes)
    assert any(n.startswith("quota (") for n in find(cands, "agy").notes)
