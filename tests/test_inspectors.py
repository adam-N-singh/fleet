"""fleetlib.inspectors: normalizers fed recorded CLI output, cache, failures, CLI."""
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import run_tool
from fleetlib import inspectors, paths

FIX = Path(__file__).resolve().parent / "fixtures"
STUBS = Path(__file__).resolve().parent / "stubs"
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def fixture(rel):
    return json.loads((FIX / rel).read_text(encoding="utf-8"))


def stub_env(**extra):
    env = {
        "FLEET_CLI_CODEX": json.dumps([sys.executable, str(STUBS / "fake_codex_app.py")]),
        "FLEET_CLI_GROK": json.dumps([sys.executable, str(STUBS / "fake_acp_agent.py")]),
        "FLEET_CLI_CLAUDE": json.dumps([sys.executable, str(STUBS / "fake_claude.py")]),
    }
    env.update(extra)
    return env


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.setenv("FLEET_PROVIDERS", "")
    monkeypatch.chdir(tmp_path)
    return h


@pytest.fixture
def stubs(monkeypatch):
    for k, v in stub_env().items():
        monkeypatch.setenv(k, v)


def codex_responses():
    names = ["model_list", "config_read", "account_read", "rate_limits", "skills_list",
             "mcp_status", "plugin_list", "hooks_list"]
    return {n: fixture(f"codex_app/{n}.json") for n in names}


# ---- normalizers -------------------------------------------------------------

def test_normalize_codex_from_fixtures():
    snap = inspectors.normalize_codex(codex_responses(), "0.165.0")
    assert tuple(snap) == inspectors.SNAPSHOT_KEYS
    listed = fixture("codex_app/model_list.json")["result"]["data"]
    assert snap["models"]
    assert [m["id"] for m in snap["models"]] == [m["id"] for m in listed if not m["hidden"]]
    for m, src in zip(snap["models"], listed):
        assert m["efforts"] == [e["reasoningEffort"] for e in src["supportedReasoningEfforts"]]
        assert m["default_effort"] == src["defaultReasoningEffort"]
        assert set(m) == {"id", "name", "family", "efforts", "default_effort", "context_window", "notes"}
    # config/read names a model, so it (not the isDefault one) is the default
    assert snap["default_model"] == "gpt-6.2-sol"
    assert snap["default_effort"] == "high"
    servers = {s["name"] for s in fixture("codex_app/mcp_status.json")["result"]["data"]}
    assert {s["name"] for s in snap["mcp_servers"]} == servers
    assert snap["quota"]["primary"]["used_percent"] == 4
    assert snap["quota"]["secondary"]["window_minutes"] == 10080
    assert snap["auth"] == {"logged_in": True, "method": "chatgpt", "plan": "plus"}
    assert inspectors.count_of(snap, "skills") == 215          # skills_total, not the 5 kept
    assert inspectors.count_of(snap, "tools") == 970 + 103 + 207 + 3 + 3 + 3 + 4 + 1
    assert {h["event"] for h in snap["hooks"]} == {"postToolUse", "stop"}
    assert snap["errors"] == []
    blob = json.dumps(snap)
    assert not EMAIL.search(blob) and "scrubbed" not in blob


def test_normalize_codex_default_model_falls_back_to_isdefault_and_hides_hidden():
    resp = codex_responses()
    resp.pop("config_read")
    res = json.loads(json.dumps(resp["model_list"]))
    res["result"]["data"][1]["hidden"] = True
    resp["model_list"] = res
    snap = inspectors.normalize_codex(resp, "x")
    assert snap["default_model"] == "gpt-6.1-terra"
    assert snap["default_effort"] == "low"
    assert "gpt-6.1-sol" not in [m["id"] for m in snap["models"]]


def test_normalize_codex_missing_source_leaves_fields_empty():
    snap = inspectors.normalize_codex({"model_list": fixture("codex_app/model_list.json")}, "x")
    assert snap["models"] and snap["quota"] == {} and snap["skills"] == [] and snap["mcp_servers"] == []
    assert snap["auth"]["logged_in"] is None


def test_parse_grok_inspect_counts():
    text = (FIX / "grok/inspect.txt").read_text(encoding="utf-8")
    p = inspectors.parse_grok_inspect(text)
    headers = {"skills": "Skills", "agents": "Agents", "plugins": "Plugins", "mcp_servers": "MCP Servers",
               "lsp_servers": "LSP Servers", "hooks": "Hooks"}
    for key, header in headers.items():
        n = int(re.search(rf"^  {header} \((\d+)\)", text, re.M)[1])
        assert len(p[key]) == n, key
        assert p["declared"][key] == n
    assert {"name": "impeccable", "source": "user"} in p["skills"]
    assert {"name": "codex:codex-rescue", "source": "plugin:codex"} in p["agents"]
    assert any(s["name"] == "context7" and s["transport"] == "http" and s["source"] == "plugin:context7"
               for s in p["mcp_servers"])
    assert any(pl["name"] == "convex" and pl["enabled"] is False for pl in p["plugins"])
    assert any(h["matcher"] == "Edit|Write" for h in p["hooks"])


def test_normalize_grok_models():
    sn = fixture("grok/session_new.json")
    snap = inspectors.normalize_grok(
        fixture("grok/initialize.json"), sn,
        (FIX / "grok/inspect.txt").read_text(encoding="utf-8"),
        (FIX / "grok/models.txt").read_text(encoding="utf-8"),
        (FIX / "grok/whoami.txt").read_text(encoding="utf-8"),
        (FIX / "grok/usage.txt").read_text(encoding="utf-8"), "2.0.15")
    available = sn["result"]["models"]["availableModels"]
    assert [m["id"] for m in snap["models"]] == [m["modelId"] for m in available]
    by_id = {m["id"]: m for m in snap["models"]}
    assert by_id["grok-4.7"]["efforts"] == ["low", "medium", "high", "xhigh"]
    assert by_id["grok-4.7"]["default_effort"] == "high"
    assert by_id["grok-4.7"]["context_window"] == 256000
    no_effort = next(m for m in available if not m["_meta"].get("supportsReasoningEffort"))
    assert by_id[no_effort["modelId"]]["efforts"] == []
    assert snap["default_model"] == "grok-4.7" and snap["default_effort"] == "high"
    assert snap["auth"] == {"logged_in": True, "method": "cursor.com", "plan": "Premium"}
    assert snap["quota"] == {"plan": "Premium", "weekly_used_percent": 25.0, "next_reset": "December 10, 16:42"}
    assert inspectors.count_of(snap, "skills") == 266
    assert not EMAIL.search(json.dumps(snap))


def test_normalize_grok_without_session_uses_models_text_and_empty_rest():
    snap = inspectors.normalize_grok(None, None, None, (FIX / "grok/models.txt").read_text(encoding="utf-8"),
                                     None, None, "2.0.15")
    assert "grok-4.7" in [m["id"] for m in snap["models"]]
    assert all(m["efforts"] == [] for m in snap["models"])
    assert snap["skills"] == [] and snap["quota"] == {} and snap["auth"]["logged_in"] is None


def test_inspect_claude_models_from_registry_and_mcp_list(tmp_path):
    home = tmp_path / "h"
    (home / ".claude" / "skills" / "mine").mkdir(parents=True)
    (home / ".claude" / "skills" / "mine" / "SKILL.md").write_text("x", encoding="utf-8")
    (home / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "x"}]}]},
        "enabledPlugins": {"fleet@some-market": True, "off@some-market": False}}), encoding="utf-8")
    text = "Checking...\n\nplugin:context7:context7: https://x.test/mcp (HTTP) - ✓ Connected\nblender: uvx blender-mcp - ✓ Connected\n"
    reg = {"supervisor": {"model": "claude-fable-5", "subagent_models": ["claude-haiku-5-5", "claude-fable-5"]}}
    snap = inspectors.inspect_claude(home, text, reg)
    assert [m["id"] for m in snap["models"]] == ["claude-fable-5", "claude-haiku-5-5"]
    assert snap["default_model"] == "claude-fable-5"
    assert [(s["name"], s["transport"], s["source"], s["status"]) for s in snap["mcp_servers"]] == [
        ("plugin:context7:context7", "http", "plugin:context7", "Connected"),
        ("blender", "stdio", "claude", "Connected")]
    assert snap["skills"] == [{"name": "mine", "source": "user"}]
    assert snap["hooks"] == [{"event": "PreToolUse", "matcher": "Bash", "source": "settings"}]
    assert [(p["name"], p["enabled"]) for p in snap["plugins"]] == [("fleet", True), ("off", False)]
    assert "https://x.test" not in json.dumps(snap)
    assert inspectors.inspect_claude(home, "", None)["models"] == []


def test_shallow_marks_entry_and_keeps_registry_default():
    snap = inspectors.shallow("opencode", {"default_model": "deepseek/deepseek-chat"}, "opencode 1.4.2\n")
    assert snap["harness"] == "opencode" and snap["version"] == "1.4.2"
    assert snap["default_model"] == "deepseek/deepseek-chat"
    assert [m["id"] for m in snap["models"]] == ["deepseek/deepseek-chat"]
    assert snap["sources"][0]["shallow"] is True


# ---- live inspect against the fakes ---------------------------------------------

def test_inspect_codex_live_against_fake(home, stubs):
    snap = inspectors.inspect("codex", refresh=True)
    assert snap["errors"] == []
    assert snap["version"] == "0.165.0"
    assert len(snap["models"]) == 6 and snap["quota"]["primary"]["used_percent"] == 4
    assert len(snap["mcp_servers"]) == 9


def test_inspect_codex_partial_failure_lists_error_and_empties_field(home, stubs, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_FAIL", "account/rateLimits/read")
    snap = inspectors.inspect("codex", refresh=True)
    assert snap["quota"] == {} and snap["models"]
    assert any("rateLimits" in e for e in snap["errors"])
    assert not (paths.harness_cache_dir() / "codex.json").exists()   # failures are not cached


def test_inspect_grok_live_uses_throwaway_session_and_closes_it(home, stubs, monkeypatch, tmp_path):
    log = tmp_path / "acp.log"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    snap = inspectors.inspect("grok", refresh=True)
    assert snap["errors"] == []
    assert snap["version"] == "2.0.15" and len(snap["models"]) == 56
    reqs = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r["method"] for r in reqs] == ["initialize", "session/new", "session/close"]
    new = reqs[1]["params"]
    assert new["mcpServers"] == []
    assert Path(new["cwd"]).resolve() != tmp_path.resolve()
    assert not Path(new["cwd"]).exists()  # temp dir removed afterwards


# ---- Antigravity ---------------------------------------------------------------

AGY = FIX / "antigravity"


def agy_text(name):
    return (AGY / name).read_text(encoding="utf-8")


def agy_snap(**over):
    args = {"init": fixture("antigravity/initialize.json"), "session_new": fixture("antigravity/session_new.json"),
            "configs": fixture("antigravity/configs.json"), "usage_json": agy_text("usage.json"),
            "mcp_text": agy_text("mcp_list.txt"), "version": "1.5.32"}
    args.update(over)
    return inspectors.normalize_antigravity(**args)


def agy_env(monkeypatch, tmp_path, **extra):
    monkeypatch.setenv("FLEET_CLI_AGY", json.dumps([sys.executable, str(STUBS / "fake_agy.py")]))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


def agy_usage_groups():
    return {g["name"]: g for g in json.loads(agy_text("usage.json"))["command"]["data"]["groups"]}


def pct(bucket):
    return round(bucket["remaining_fraction"] * 100, 1)


def test_antigravity_is_a_deep_harness():
    assert inspectors.BIG_THREE == ("codex", "grok", "claude", "antigravity")


def test_normalize_antigravity_models_efforts_and_defaults():
    snap = agy_snap()
    assert tuple(snap) == inspectors.SNAPSHOT_KEYS
    by_id = {m["id"]: m for m in snap["models"]}
    assert [m["id"] for m in snap["models"]] == [
        "gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon", "claude-opus-5-5", "claude-sonnet-5-5"]
    neon = by_id["gemini-4-neon"]
    assert neon["name"] == "Gemini 4 Neon"
    assert neon["efforts"] == ["low", "medium", "high", "xhigh"] and neon["default_effort"] == "high"
    assert "no_effort" not in neon
    opus = by_id["claude-opus-5-5"]
    # agy keeps the current level across a model switch (live check, agy 1.5.32), so the
    # level a model shows in inspect's sweep depends on the model before it: only the
    # session's starting model has a default of its own.
    assert opus["efforts"] == ["low", "medium", "high"] and opus["default_effort"] == ""
    assert [m["id"] for m in snap["models"] if m["default_effort"]] == ["gemini-4-neon"]
    orch = by_id["gemini-pro-orchestrator"]
    assert orch["no_effort"] is True and orch["efforts"] == [] and orch["default_effort"] == ""
    assert snap["default_model"] == "gemini-4-neon" and snap["default_effort"] == "high"
    assert snap["auth"] == {"logged_in": True, "method": "", "plan": "Google AI Pro"}
    assert snap["version"] == "1.5.32"
    assert {s["field"] for s in snap["sources"]} == {"models", "default_model", "auth", "quota", "mcp_servers"}


def test_normalize_antigravity_starting_default_comes_from_session_new():
    # however the sweep was ordered, the starting model's own level is the one session/new reports
    cfgs = json.loads(json.dumps(fixture("antigravity/configs.json")))
    inspectors._agy_option(inspectors._result(cfgs["gemini-4-neon"]), "thought_level")["currentValue"] = "low"
    snap = agy_snap(configs=cfgs)
    neon = next(m for m in snap["models"] if m["id"] == "gemini-4-neon")
    assert neon["default_effort"] == "high" and snap["default_effort"] == "high"


def test_normalize_antigravity_quota_groups():
    snap = agy_snap()
    groups = {g["name"]: g for g in snap["quota"]["groups"]}
    assert list(groups) == ["Gemini Models", "Claude and GPT models"]
    gem, claude = groups["Gemini Models"], groups["Claude and GPT models"]
    assert set(gem["models"]) == {"gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen",
                                  "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator",
                                  "gemini-pro-orchestrator-argon"}
    assert claude["models"] == ["claude-opus-5-5", "claude-sonnet-5-5"]
    raw = {g["name"]: {b["window"]: b for b in g["buckets"]} for g in
           json.loads(agy_text("usage.json"))["command"]["data"]["groups"]}
    assert gem["weekly_remaining_percent"] == pct(raw["Gemini Models"]["weekly"])
    assert gem["five_hour_remaining_percent"] == pct(raw["Gemini Models"]["5h"])
    assert gem["weekly_reset"] == raw["Gemini Models"]["weekly"]["reset_time"]
    assert gem["five_hour_reset"] == raw["Gemini Models"]["5h"]["reset_time"]
    assert claude["weekly_remaining_percent"] == 100.0 and claude["five_hour_remaining_percent"] == 100.0
    assert "weekly_reset" not in claude and "five_hour_reset" not in claude


def test_normalize_antigravity_without_sources_leaves_fields_empty():
    snap = agy_snap(init=None, session_new=None, configs=None, usage_json=None, mcp_text=None, version="")
    assert snap["models"] == [] and snap["quota"] == {} and snap["mcp_servers"] == []
    assert snap["auth"] == {"logged_in": None, "method": "", "plan": ""}
    assert snap["default_model"] == "" and snap["sources"] == []
    # a model whose thought level could not be read is unknown, not "no effort"
    partial = agy_snap(configs={"gemini-4-neon": fixture("antigravity/configs.json")["gemini-4-neon"]})
    carbon = next(m for m in partial["models"] if m["id"] == "gemini-4-carbon")
    assert carbon["efforts"] == [] and "no_effort" not in carbon


def test_parse_agy_mcp_list():
    want = [{"name": "example-server", "transport": "stdio", "source": "agy mcp list", "status": "enabled"}]
    assert inspectors.parse_agy_mcp_list(agy_text("mcp_list.txt")) == want
    crlf = agy_text("mcp_list.txt").replace("\r\n", "\n").replace("\n", "\r\n")
    assert inspectors.parse_agy_mcp_list(crlf) == want
    assert inspectors.parse_agy_mcp_list("No MCP servers configured.\n") == []
    assert inspectors.parse_agy_mcp_list("") == []


def test_inspect_antigravity_live_uses_scratch_folder_and_closes_it(home, monkeypatch, tmp_path):
    log, env_log = tmp_path / "agy.log", tmp_path / "agy-env.log"
    agy_env(monkeypatch, tmp_path, FAKE_AGY_LOG=str(log), FAKE_AGY_ENV_LOG=str(env_log))
    monkeypatch.delenv("AGY_CLI_DISABLE_AUTO_UPDATE", raising=False)
    snap = inspectors.inspect("antigravity", refresh=True)
    assert snap["errors"] == []
    assert snap["version"] == "1.5.32" and len(snap["models"]) == 8
    assert snap["auth"]["plan"] == "Google AI Pro" and len(snap["quota"]["groups"]) == 2
    assert [s["name"] for s in snap["mcp_servers"]] == ["example-server"]
    reqs = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    reqs = [r for r in reqs if "method" in r]
    methods = [r["method"] for r in reqs]
    assert methods[:2] == ["initialize", "session/new"] and methods[-1] == "session/close"
    assert methods.count("session/set_config_option") == 8 and "session/prompt" not in methods
    new = next(r for r in reqs if r["method"] == "session/new")["params"]
    scratch = home / ".fleet" / "inspect" / "antigravity"
    assert new["cwd"] == str(scratch) and new["mcpServers"] == []
    assert scratch.is_dir()                                    # kept for the next inspect
    sets = [r["params"] for r in reqs if r["method"] == "session/set_config_option"]
    assert [p["configId"] for p in sets] == ["model"] * 8
    assert [p["value"] for p in sets] == [m["id"] for m in snap["models"]]
    env = [json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines()]
    assert [e["auto_update"] for e in env] == ["true"]
    assert (paths.harness_cache_dir() / "antigravity.json").exists()       # a clean snapshot is cached


def agy_probe_sid():
    return fixture("antigravity/session_new.json")["sessionId"]


def test_inspect_antigravity_deletes_its_own_conversation(home, monkeypatch, tmp_path):
    # agy saves even an unprompted session to its global history: inspect
    # deletes the one it made, by id, and nothing else.
    clean_log = tmp_path / "agy-clean.log"
    agy_env(monkeypatch, tmp_path, FAKE_AGY_CLEAN_LOG=str(clean_log))
    snap = inspectors.inspect("antigravity", refresh=True)
    assert snap["errors"] == [] and len(snap["models"]) == 8
    calls = [json.loads(line) for line in clean_log.read_text(encoding="utf-8").splitlines()]
    assert [c["argv"] for c in calls] == [["conversations", "clean", "-y", agy_probe_sid()]]
    assert calls[0]["auto_update"] == "true"


def test_inspect_antigravity_reports_a_conversation_it_could_not_delete(home, monkeypatch, tmp_path):
    agy_env(monkeypatch, tmp_path, FAKE_AGY_CLEAN_FAIL="1")
    snap = inspectors.inspect("antigravity", refresh=True)
    assert len(snap["models"]) == 8
    (err,) = snap["errors"]
    assert err.startswith(f"agy could not delete inspect's conversation {agy_probe_sid()}: ")
    assert err.endswith(f'Error: conversation "{agy_probe_sid()}" not found')


def test_inspect_antigravity_without_a_session_deletes_nothing(home, monkeypatch, tmp_path):
    clean_log = tmp_path / "agy-clean.log"
    agy_env(monkeypatch, tmp_path, FAKE_AGY_FAIL="session/new", FAKE_AGY_CLEAN_LOG=str(clean_log))
    inspectors.inspect("antigravity", refresh=True)
    assert not clean_log.exists()


def test_inspect_antigravity_not_signed_in(home, monkeypatch, tmp_path):
    agy_env(monkeypatch, tmp_path, FAKE_AGY_FAIL="session/new",
            FAKE_AGY_ERROR=json.dumps({"code": -32000, "message": "Authentication required"}))
    snap = inspectors.inspect("antigravity", refresh=True)
    assert snap["auth"]["logged_in"] is False
    assert snap["models"] == []
    assert any("Authentication required" in e for e in snap["errors"])
    assert not (paths.harness_cache_dir() / "antigravity.json").exists()


def acp_starts(env_log):
    return len(env_log.read_text(encoding="utf-8").splitlines()) if env_log.exists() else 0


def test_inspect_antigravity_partial_failure_is_cached_with_its_errors(home, monkeypatch, tmp_path):
    usage, env_log = tmp_path / "usage.txt", tmp_path / "agy-env.log"
    usage.write_text("Error: usage is not available\n", encoding="utf-8")
    agy_env(monkeypatch, tmp_path, FAKE_AGY_USAGE=str(usage), FAKE_AGY_ENV_LOG=str(env_log))
    snap = inspectors.inspect("antigravity", refresh=True)
    assert len(snap["models"]) == 8 and snap["quota"] == {}
    assert snap["errors"] == ["agy usage --json: output is not JSON"]
    assert (paths.harness_cache_dir() / "antigravity.json").exists()   # the models are worth a day
    again = inspectors.inspect("antigravity")
    assert again["errors"] == snap["errors"] and len(again["models"]) == 8
    assert acp_starts(env_log) == 1                                      # no second agy acp session


def test_inspect_antigravity_usage_without_groups_is_an_error(home, monkeypatch, tmp_path):
    usage = tmp_path / "usage.json"
    usage.write_text(json.dumps({"command": {"data": {}}}), encoding="utf-8")
    agy_env(monkeypatch, tmp_path, FAKE_AGY_USAGE=str(usage))
    snap = inspectors.inspect("antigravity", refresh=True)
    assert snap["quota"] == {} and len(snap["models"]) == 8
    assert snap["errors"] == ["agy usage --json: no quota groups in its output"]
    assert (paths.harness_cache_dir() / "antigravity.json").exists()


def test_inspect_antigravity_older_than_1_5_skips_the_acp_probe(home, monkeypatch, tmp_path):
    env_log = tmp_path / "agy-env.log"
    agy_env(monkeypatch, tmp_path, FAKE_AGY_VERSION="1.1.1\n", FAKE_AGY_ENV_LOG=str(env_log))
    snap = inspectors.inspect("antigravity", refresh=True)
    assert acp_starts(env_log) == 0
    assert snap["errors"] == ["agy 1.1.1 is older than 1.5; live workers and model inspection need agy 1.5+ "
                              "(tested on 1.5.32)"]
    assert snap["version"] == "1.1.1" and snap["models"] == []
    assert len(snap["quota"]["groups"]) == 2                            # usage and mcp list still ran
    assert not (paths.harness_cache_dir() / "antigravity.json").exists()


@pytest.mark.parametrize("mode,what", [("exit", "exited before it answered initialize"),
                                       ("hang", "did not answer initialize")])
def test_inspect_antigravity_without_agy_acp_says_what_it_needs(home, monkeypatch, tmp_path, mode, what):
    agy_env(monkeypatch, tmp_path, FAKE_AGY_NO_ACP=mode)
    monkeypatch.setattr(inspectors, "RPC_TIMEOUT", 1.0)
    snap = inspectors.inspect("antigravity", refresh=True)
    assert snap["models"] == []
    assert [e for e in snap["errors"] if "acp" in e] == [
        f"antigravity acp: `agy acp` {what}; live workers and model inspection "
        "need agy 1.5+ (tested on 1.5.32)"]
    assert not (paths.harness_cache_dir() / "antigravity.json").exists()


def test_inspect_antigravity_without_the_cli_reports_an_error(home, tmp_path, monkeypatch):
    empty = tmp_path / "emptybin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("FLEET_CLI_AGY", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    snap = inspectors.inspect("antigravity", refresh=True)
    assert snap["errors"] and snap["models"] == [] and snap["auth"]["logged_in"] is None


def test_format_antigravity_quota_groups_and_efforts():
    text = inspectors.format_snapshot(agy_snap())
    groups = agy_usage_groups()
    gem = {b["window"]: b for b in groups["Gemini Models"]["buckets"]}
    claude = {b["window"]: b for b in groups["Claude and GPT models"]["buckets"]}
    assert (f"Gemini Models: weekly {pct(gem['weekly']):g}% left (resets {gem['weekly']['reset_time']}), "
            f"5h {pct(gem['5h']):g}% left (resets {gem['5h']['reset_time']})") in text
    assert (f"Claude and GPT models: weekly {pct(claude['weekly']):g}% left, "
            f"5h {pct(claude['5h']):g}% left") in text
    assert "quota: Gemini Models" in text and "; Claude and GPT models" in text
    orch = next(x for x in text.splitlines() if x.startswith("  gemini-pro-orchestrator:"))
    assert "no effort" in orch and "no effort levels" not in orch
    assert "  gemini-4-neon: low, medium, high, xhigh [default high]" in text


def test_inspect_all_lists_antigravity_only_when_the_registry_has_it(home, stubs, monkeypatch, tmp_path):
    agy_env(monkeypatch, tmp_path)
    reg = {"providers": {"agy": {"adapter": "antigravity", "default_model": "claude-opus-5-5"}}}
    snaps = inspectors.inspect_all(refresh=True, registry=reg)
    assert [s["harness"] for s in snaps] == ["codex", "grok", "claude", "antigravity"]
    assert snaps[3]["models"] and snaps[3]["errors"] == []


# ---- cache ------------------------------------------------------------------------

def _cached(harness, age_hours, **over):
    snap = inspectors._empty(harness, "cached")
    snap["checked_at"] = inspectors._stamp(datetime.now(timezone.utc) - timedelta(hours=age_hours))
    snap.update(over)
    p = paths.harness_cache_dir() / f"{harness}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(snap), encoding="utf-8")
    return snap


def test_inspect_cache_ttl(home, monkeypatch, stubs):
    _cached("codex", 1)
    # nothing may run for a fresh cache: break the CLI to prove it
    monkeypatch.setenv("FLEET_CLI_CODEX", json.dumps([sys.executable, "-c", "raise SystemExit(9)"]))
    assert inspectors.inspect("codex")["version"] == "cached"

    _cached("codex", 25)
    monkeypatch.setenv("FLEET_CLI_CODEX", stub_env()["FLEET_CLI_CODEX"])
    snap = inspectors.inspect("codex")
    assert snap["version"] == "0.165.0"
    on_disk = json.loads((paths.harness_cache_dir() / "codex.json").read_text(encoding="utf-8"))
    assert on_disk["version"] == "0.165.0"          # cache rewritten

    _cached("codex", 1)
    assert inspectors.inspect("codex", refresh=True)["version"] == "0.165.0"


def test_inspect_failure_reports_error_not_raise(home, tmp_path, monkeypatch):
    empty = tmp_path / "emptybin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("FLEET_CLI_CODEX", raising=False)
    snap = inspectors.inspect("codex", refresh=True)
    assert snap["errors"] and snap["models"] == [] and snap["version"] == ""
    assert tuple(snap) == inspectors.SNAPSHOT_KEYS


def test_inspect_unknown_harness_reports_error(home):
    snap = inspectors.inspect("nosuch", refresh=True, registry={"providers": {}})
    assert snap["errors"]


def test_inspect_all_adds_shallow_for_other_registry_providers(home, stubs, monkeypatch):
    monkeypatch.setenv("FLEET_CLI_OPENCODE", json.dumps([sys.executable, "-c", "print('opencode 1.4.2')"]))
    reg = {"providers": {"codex": {"adapter": "codex"},
                         "parked": {"adapter": "opencode", "default_model": "a/b"}}}
    snaps = inspectors.inspect_all(refresh=True, registry=reg)
    assert [s["harness"] for s in snaps] == ["codex", "grok", "claude", "parked"]
    assert snaps[3]["default_model"] == "a/b" and snaps[3]["version"] == "1.4.2"
    assert snaps[3]["sources"][0]["shallow"] is True and snaps[3]["errors"] == []


# ---- CLI --------------------------------------------------------------------------

def test_cli_inspect_all_json(tmp_path, isolated_env):
    r = run_tool("fleet.py", "inspect", "--all", "--json", env={**isolated_env, **stub_env()}, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    snaps = json.loads(r.stdout)
    assert [s["harness"] for s in snaps] == ["codex", "grok", "claude"]
    assert all(tuple(s) == inspectors.SNAPSHOT_KEYS for s in snaps)
    assert snaps[0]["models"] and snaps[1]["models"] and snaps[2]["mcp_servers"]
    assert not EMAIL.search(r.stdout)


def test_cli_inspect_human_output_lists_models_and_efforts(tmp_path, isolated_env):
    r = run_tool("fleet.py", "inspect", "codex", env={**isolated_env, **stub_env()}, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "== codex 0.165.0" in r.stdout
    assert "gpt-6.1-terra: low, medium, high, xhigh, max, ultra [default low]" in r.stdout
    assert "skills: 215" in r.stdout and "MCP servers: 9" in r.stdout and "login: logged in (chatgpt, plus)" in r.stdout


def test_cli_inspect_requires_a_target(tmp_path, isolated_env):
    r = run_tool("fleet.py", "inspect", env={**isolated_env, **stub_env()}, cwd=tmp_path)
    assert r.returncode != 0


# ---- models the user's plan excludes (learned live, T18 fix 3) --------------------------

def test_excluded_model_record_survives_cache_expiry_but_not_a_refresh(home, stubs):
    inspectors.record_excluded("grok", "claude-haiku-5-5", "Claude Haiku 5.5 is not included in your "
                               "weekly usage: Buy credits.")
    snap = inspectors.inspect("grok")         # no cache yet: a fresh inspect
    assert snap["excluded_models"]["claude-haiku-5-5"]["reason"].startswith("Claude Haiku 5.5 is not included")
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", snap["excluded_models"]["claude-haiku-5-5"]["date"])
    assert len(snap["models"]) == 56
    # an expired cache is re-inspected: the record stays
    _cached("grok", 48, models=[])
    assert "claude-haiku-5-5" in inspectors.inspect("grok")["excluded_models"]
    # a cached read carries it too, and other harnesses don't
    assert "claude-haiku-5-5" in inspectors.inspect("grok")["excluded_models"]
    assert "excluded_models" not in inspectors.inspect("codex", refresh=True)
    assert "claude-haiku-5-5" in inspectors.inspect("grok")["excluded_models"]   # codex's refresh: not grok's
    # an explicit refresh forgets it (the plan may have changed): a failed worker learns it again
    assert "excluded_models" not in inspectors.inspect("grok", refresh=True)
    assert inspectors.excluded_models("grok") == {}


def test_inspect_all_refresh_forgets_every_harness_exclusion(home, stubs):
    inspectors.record_excluded("grok", "gpt-5.5", "GPT 5.5 is not included in your weekly usage")
    inspectors.inspect_all(refresh=True)
    assert inspectors.excluded_models("grok") == {}


def test_forget_excluded_drops_one_model(home):
    inspectors.record_excluded("grok", "gpt-5.5", "GPT 5.5 is not included in your weekly usage")
    inspectors.record_excluded("grok", "claude-haiku-5-5", "Claude Haiku 5.5 is not included in your weekly usage")
    assert inspectors.forget_excluded("grok", "gpt-5.5") == ["gpt-5.5"]
    assert list(inspectors.excluded_models("grok")) == ["claude-haiku-5-5"]
    assert inspectors.forget_excluded("grok", "gpt-5.5") == []          # nothing left to forget
    assert inspectors.forget_excluded("grok") == ["claude-haiku-5-5"]   # no model: all of them
    assert inspectors.excluded_models("grok") == {}


def test_forget_excluded_clears_a_malformed_file(home):
    p = paths.harness_cache_dir() / "grok.excluded.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"models": ["x"]}', encoding="utf-8")
    assert inspectors.forget_excluded("grok") == []
    assert not p.exists()


def test_cli_inspect_forget(tmp_path, isolated_env):
    env = {**isolated_env, **stub_env()}
    home = Path(isolated_env["HOME"])
    p = home / ".fleet" / "harnesses" / "grok.excluded.json"
    p.parent.mkdir(parents=True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    p.write_text(json.dumps({"models": {"gpt-5.5": {"date": today, "reason": "r"},
                                        "claude-haiku-5-5": {"date": today, "reason": "r"}}}), encoding="utf-8")
    r = run_tool("fleet.py", "inspect", "grok", "--forget", "gpt-5.5", env=env, cwd=tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "forgot gpt-5.5" in r.stdout
    assert list(json.loads(p.read_text(encoding="utf-8"))["models"]) == ["claude-haiku-5-5"]
    r = run_tool("fleet.py", "inspect", "grok", "--forget", "gpt-5.5", env=env, cwd=tmp_path)
    assert r.returncode == 0 and "gpt-5.5 is not recorded" in r.stdout
    r = run_tool("fleet.py", "inspect", "--all", "--forget", "gpt-5.5", env=env, cwd=tmp_path)
    assert r.returncode != 0                  # --forget names one harness


def test_excluded_model_shown_as_not_in_plan(home, stubs):
    inspectors.record_excluded("grok", "gpt-5.5", "GPT 5.5 is not included in your weekly usage")
    text = inspectors.format_snapshot(inspectors.inspect("grok"))
    line = next(x for x in text.splitlines() if x.startswith("  gpt-5.5:"))
    assert line.endswith("(not in plan)")
    assert not next(x for x in text.splitlines() if x.startswith("  grok-4.7:")).endswith("(not in plan)")


def _at(monkeypatch, *ymd_h):
    monkeypatch.setattr(inspectors, "_now", lambda: datetime(*ymd_h, tzinfo=timezone.utc))


def test_an_exclusion_expires_seven_days_after_the_day_it_was_found(home, monkeypatch):
    _at(monkeypatch, 2026, 12, 15, 23)
    inspectors.record_excluded("grok", "m1", "M1 is not included in your weekly usage")
    assert inspectors.excluded_models("grok")["m1"]["date"] == "2026-12-15"
    _at(monkeypatch, 2026, 12, 21, 23)
    assert "m1" in inspectors.excluded_models("grok")
    _at(monkeypatch, 2026, 12, 22, 0)                      # Grok's usage is weekly
    assert inspectors.excluded_models("grok") == {}
    # learned again later: a fresh record, from that day
    inspectors.record_excluded("grok", "m1", "again")
    assert inspectors.excluded_models("grok")["m1"] == {"date": "2026-12-22", "reason": "again"}


def test_the_snapshot_says_until_when_an_exclusion_holds(home, stubs, monkeypatch):
    _at(monkeypatch, 2026, 12, 15, 9)
    inspectors.record_excluded("grok", "gpt-5.5", "GPT 5.5 is not included in your weekly usage")
    snap = inspectors.inspect("grok", refresh=False)
    assert snap["excluded_models"]["gpt-5.5"]["until"] == "2026-12-22"
    assert "until" not in inspectors.excluded_models("grok")["gpt-5.5"]   # derived, never stored
    text = inspectors.format_snapshot(snap)
    assert "not in plan: gpt-5.5 (since 2026-12-15, until 2026-12-22): GPT 5.5 is not included" in text


def test_an_undated_exclusion_is_skipped(home):
    p = paths.harness_cache_dir() / "grok.excluded.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"models": {"m1": {"date": "last week", "reason": "r"},
                                        "m2": {"date": inspectors._now().strftime("%Y-%m-%d"), "reason": "r"}}}),
                 encoding="utf-8")
    assert list(inspectors.excluded_models("grok")) == ["m2"]


@pytest.mark.parametrize("text", [
    '{"models": ["claude-haiku-5-5"]}',          # a hand edit: a list, not a map
    '{"models": "claude-haiku-5-5"}',
    '["claude-haiku-5-5"]',
    '{"models": {"m1": "not a record"}}',
    '{"models": {"m1": {"date": 20261214, "reason": ["x"]}}}',
    "not json at all",
    "",
])
def test_a_malformed_exclusion_file_reads_as_empty(home, stubs, text):
    p = paths.harness_cache_dir() / "grok.excluded.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    assert inspectors.excluded_models("grok") == {}
    snap = inspectors.inspect("grok", refresh=True)        # inspect() never raises
    assert "excluded_models" not in snap and not snap["errors"]
    # a new record replaces the bad file
    inspectors.record_excluded("grok", "gpt-5.5", "GPT 5.5 is not included in your weekly usage")
    assert list(inspectors.excluded_models("grok")) == ["gpt-5.5"]


def _slow_exclusion_reads(monkeypatch):
    """Widen the window between reading the exclusions file and writing it
    back, which a lost update needs. Returns the real reader."""
    read = inspectors.excluded_models

    def slow(harness):
        got = read(harness)
        time.sleep(0.05)
        return got

    monkeypatch.setattr(inspectors, "excluded_models", slow)
    return read


def _together(*calls):
    ts = [threading.Thread(target=f, args=a) for f, *a in calls]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)


def test_exclusions_recorded_at_once_are_all_kept(home, monkeypatch):
    # Pilots learning exclusions at the same moment must not lose each other's.
    read = _slow_exclusion_reads(monkeypatch)
    models = [f"m{i}" for i in range(6)]
    _together(*[(inspectors.record_excluded, "grok", m, f"{m} is not included") for m in models])
    assert sorted(read("grok")) == models


def test_forgetting_and_recording_at_once_keeps_both(home, monkeypatch):
    inspectors.record_excluded("grok", "m1", "M1 is not included")
    read = _slow_exclusion_reads(monkeypatch)
    _together((inspectors.forget_excluded, "grok", "m1"), (inspectors.record_excluded, "grok", "m2", "M2 too"))
    assert sorted(read("grok")) == ["m2"]


def test_an_exclusion_is_kept_when_the_file_is_briefly_held(home, monkeypatch):
    # On Windows, replacing the file fails while another process is reading it:
    # wait that out instead of dropping the record.
    real, refused = os.replace, []

    def replace(src, dst):
        if not refused:
            refused.append(dst)
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    inspectors.record_excluded("grok", "m1", "M1 is not included")
    assert refused and "m1" in inspectors.excluded_models("grok")


def test_record_excluded_keeps_the_first_reason_and_ignores_empty(home):
    inspectors.record_excluded("grok", "m1", "first")
    inspectors.record_excluded("grok", "m1", "second")
    inspectors.record_excluded("grok", "", "nothing")
    assert inspectors.excluded_models("grok") == {"m1": {"date": inspectors._now().strftime("%Y-%m-%d"),
                                                         "reason": "first"}}
