"""Per-harness capability snapshots: models with their reasoning efforts, tools,
skills, MCP servers, plugins, hooks, login and quota.

One normalized shape for every harness (SNAPSHOT_KEYS). The normalizers are
pure (recorded CLI output in, snapshot out); `inspect()` does the live calls,
caches the result per user (~/.fleet/harnesses/<harness>.json, 24 h) and never
raises: a source that fails leaves its fields empty and adds a line to `errors`.
Values are never guessed. Nothing email-like, no token or account id is ever
written into a snapshot (account info is reduced to login state and plan).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import paths
from .bus import _replace_retry, file_lock
from .jsonrpc import RpcError, kill_tree, spawn_peer

SNAPSHOT_KEYS = ("harness", "version", "checked_at", "auth", "quota", "default_model",
                 "default_effort", "models", "tools", "skills", "mcp_servers", "plugins",
                 "hooks", "agents", "sources", "errors")
CACHE_TTL = timedelta(hours=24)
BIG_THREE = ("codex", "grok", "claude")
CMD_TIMEOUT = 30.0      # one-shot CLI commands
RPC_TIMEOUT = 60.0      # one app-server / ACP request
CLIENT_VERSION = "0.8"

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


# -- shared helpers ------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(s: Any) -> datetime | None:
    try:
        return datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _empty(harness: str, version: str = "") -> dict:
    return {
        "harness": harness, "version": version, "checked_at": _stamp(_now()),
        "auth": {"logged_in": None, "method": "", "plan": ""}, "quota": {},
        "default_model": "", "default_effort": "", "models": [], "tools": [],
        "skills": [], "mcp_servers": [], "plugins": [], "hooks": [], "agents": [],
        "sources": [], "errors": [],
    }


def _result(x: Any) -> Any:
    """A recorded fixture wraps the payload as {method|argv_tail, params, result};
    live code passes the bare result. Accept both."""
    if isinstance(x, dict) and "result" in x and ("params" in x or "method" in x):
        return x["result"]
    return x


def _family(model_id: str) -> str:
    m = re.match(r"[a-z]+", model_id.lower())
    return m.group(0) if m else ""


def _model(mid: str, name: str = "", efforts: list[str] | None = None,
           default_effort: str = "", context_window: int | None = None, notes: str = "") -> dict:
    return {"id": mid, "name": name or mid, "family": _family(mid), "efforts": efforts or [],
            "default_effort": default_effort, "context_window": context_window, "notes": notes}


def _source(snap: dict, field: str, command: str, count: int | None = None, **extra: Any) -> None:
    entry: dict[str, Any] = {"field": field, "command": command}
    if count is not None:
        entry["count"] = count
    entry.update(extra)
    snap["sources"].append(entry)


def count_of(snap: dict, field: str) -> int:
    """Number of items for a field. Long lists may be truncated at the source
    (`<key>_total`), in which case the recorded total wins over len()."""
    for s in snap.get("sources", []):
        if s.get("field") == field and isinstance(s.get("count"), int):
            return s["count"]
    return len(snap.get(field) or [])


def _version_of(text: str) -> str:
    m = re.search(r"\d+\.\d+\.\d+[\w.+-]*", text or "")
    return m.group(0) if m else ((text or "").strip().splitlines() or [""])[0][:80]


def _run(argv: list[str], *, cwd: str | None = None, timeout: float = CMD_TIMEOUT) -> tuple[bool, str]:
    """Run a CLI to completion. (ok, stdout) or (False, error text). The process
    tree is always ended."""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **kwargs)
    except OSError as e:
        return False, f"could not start {argv[0]}: {e}"
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        proc.communicate()
        return False, f"{' '.join(argv[1:])}: timed out after {timeout:g}s"
    finally:
        kill_tree(proc)
    text = out.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        tail = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
        return False, f"{' '.join(argv[1:])}: {tail[0][:200]}"
    return True, text


def _cli(name: str) -> tuple[list[str] | None, str]:
    try:
        return paths.cli_argv(name), ""
    except (FileNotFoundError, ValueError) as e:
        return None, str(e)


# -- Codex ---------------------------------------------------------------------

def normalize_codex(responses: dict[str, Any], version: str) -> dict:
    """responses: app-server results keyed by fixture name (model_list,
    config_read, account_read, rate_limits, skills_list, mcp_status,
    plugin_list, hooks_list). A missing key means that source failed or was
    not asked: its fields stay empty."""
    snap = _empty("codex", version)
    r = {k: _result(v) for k, v in responses.items() if v is not None}

    config = (r.get("config_read") or {}).get("config") or {}
    cfg_model = config.get("model") or ""
    cfg_effort = config.get("model_reasoning_effort") or ""

    if "model_list" in r:
        default_id = ""
        for m in r["model_list"].get("data") or []:
            if m.get("hidden"):
                continue
            mid = m.get("id") or m.get("model") or ""
            if not mid:
                continue
            efforts = [e.get("reasoningEffort") for e in m.get("supportedReasoningEfforts") or []
                       if isinstance(e, dict) and e.get("reasoningEffort")]
            snap["models"].append(_model(mid, m.get("displayName") or "", efforts,
                                         m.get("defaultReasoningEffort") or "",
                                         notes=m.get("description") or ""))
            if m.get("isDefault") and not default_id:
                default_id = mid
        _source(snap, "models", "model/list", len(snap["models"]))
        snap["default_model"] = cfg_model or default_id
    elif cfg_model:
        snap["default_model"] = cfg_model
    if "config_read" in r:
        _source(snap, "default_model", "config/read")
    chosen = next((m for m in snap["models"] if m["id"] == snap["default_model"]), None)
    snap["default_effort"] = cfg_effort or (chosen["default_effort"] if chosen else "")

    if "account_read" in r:
        acct = r["account_read"] or {}
        a = acct.get("account")
        snap["auth"] = {"logged_in": bool(a), "method": (a or {}).get("type") or "",
                        "plan": (a or {}).get("planType") or ""}
        _source(snap, "auth", "account/read")

    if "rate_limits" in r:
        rl = (r["rate_limits"] or {}).get("rateLimits") or {}

        def window(w: Any) -> dict:
            w = w or {}
            return {"used_percent": w.get("usedPercent"), "window_minutes": w.get("windowDurationMins"),
                    "resets_at": w.get("resetsAt")}
        credits = rl.get("credits") or {}
        snap["quota"] = {
            "plan": rl.get("planType") or snap["auth"]["plan"],
            "primary": window(rl.get("primary")), "secondary": window(rl.get("secondary")),
            "has_credits": credits.get("hasCredits"), "unlimited_credits": credits.get("unlimited"),
            "limit_reached": rl.get("rateLimitReachedType"),
            "allowed": (r["rate_limits"] or {}).get("ordinaryUsageAllowed"),
        }
        if not snap["auth"]["plan"]:
            snap["auth"]["plan"] = snap["quota"]["plan"] or ""
        _source(snap, "quota", "account/rateLimits/read")

    if "skills_list" in r:
        total = 0
        for entry in r["skills_list"].get("data") or []:
            skills = entry.get("skills") or []
            total += entry.get("skills_total", len(skills))
            for s in skills:
                if s.get("enabled") is False or not s.get("name"):
                    continue
                snap["skills"].append({"name": s["name"], "source": s.get("pluginId") or s.get("scope") or ""})
        _source(snap, "skills", "skills/list", total)

    if "mcp_status" in r:
        cfg_servers = config.get("mcp_servers") or {}
        tools: set[str] = set()
        tool_total = 0
        for s in r["mcp_status"].get("data") or []:
            name = s.get("name")
            if not name:
                continue
            tl = s.get("tools") or {}
            tools.update(tl)
            tool_total += s.get("tools_total", len(tl))
            c = cfg_servers.get(name) if isinstance(cfg_servers.get(name), dict) else {}
            transport = "stdio" if c.get("command") else ("http" if c.get("url") else "")
            snap["mcp_servers"].append({
                "name": name, "transport": transport,
                "source": f"plugin: {s['pluginId']}" if s.get("pluginId") else "config",
                "status": s.get("runtimeStatus") or s.get("authStatus") or ""})
        snap["tools"] = sorted(tools)
        _source(snap, "mcp_servers", "mcpServerStatus/list", len(snap["mcp_servers"]))
        _source(snap, "tools", "mcpServerStatus/list", tool_total)

    if "plugin_list" in r:
        for mk in r["plugin_list"].get("marketplaces") or []:
            for p in mk.get("plugins") or []:
                if p.get("installed") and p.get("name"):
                    snap["plugins"].append({"name": p["name"], "enabled": p.get("enabled") is not False,
                                            "source": mk.get("name") or ""})
        _source(snap, "plugins", "plugin/list", len(snap["plugins"]))

    if "hooks_list" in r:
        for entry in r["hooks_list"].get("data") or []:
            for h in entry.get("hooks") or []:
                if h.get("enabled") is False:
                    continue
                snap["hooks"].append({"event": h.get("eventName") or "", "matcher": h.get("matcher") or "",
                                      "source": h.get("pluginId") or h.get("source") or ""})
        _source(snap, "hooks", "hooks/list", len(snap["hooks"]))
    return snap


def _codex_live(version: str, errors: list[str]) -> dict:
    """Ask a private `codex app-server` (stdio) the read-only questions."""
    argv, err = _cli("codex")
    if argv is None:
        errors.append(err)
        return {}
    cwd = os.getcwd()
    logdir = Path(tempfile.mkdtemp(prefix="fleet-inspect-"))
    responses: dict[str, Any] = {}
    proc = peer = None
    try:
        proc, peer = spawn_peer(argv + ["app-server"], cwd=cwd, stderr_path=logdir / "codex.err",
                                on_notification=lambda m, p: None, framing="lines")
        peer.start()
        peer.request("initialize", {"clientInfo": {"name": "fleet-inspect", "version": CLIENT_VERSION}},
                     timeout=RPC_TIMEOUT)
        peer.notify("initialized")

        def call(key: str, method: str, params: dict, paged: bool = False) -> None:
            try:
                res = peer.request(method, params, timeout=RPC_TIMEOUT)
                if paged and isinstance(res, dict):
                    data = list(res.get("data") or [])
                    for _ in range(50):
                        cur = res.get("nextCursor")
                        if not cur:
                            break
                        res = peer.request(method, {**params, "cursor": cur}, timeout=RPC_TIMEOUT)
                        data += res.get("data") or []
                    res = {**res, "data": data, "nextCursor": None}
                responses[key] = res
            except RpcError as e:
                errors.append(f"codex {method}: {e.message or e}")

        call("config_read", "config/read", {"cwd": cwd})
        call("model_list", "model/list", {}, paged=True)
        call("account_read", "account/read", {"refreshToken": False})
        call("rate_limits", "account/rateLimits/read", {})
        call("skills_list", "skills/list", {"cwds": [cwd]})
        call("mcp_status", "mcpServerStatus/list", {"detail": "toolsAndAuthOnly"}, paged=True)
        call("plugin_list", "plugin/list", {"cwds": [cwd], "marketplaceKinds": ["local"]})
        call("hooks_list", "hooks/list", {"cwds": [cwd]})
    except (RpcError, OSError, ConnectionError) as e:
        errors.append(f"codex app-server: {e}")
    finally:
        if peer is not None:
            peer.close()
        if proc is not None:
            kill_tree(proc)
        shutil.rmtree(logdir, ignore_errors=True)
    return responses


def _inspect_codex() -> dict:
    errors: list[str] = []
    argv, err = _cli("codex")
    version = ""
    if argv is None:
        errors.append(err)
        responses: dict[str, Any] = {}
    else:
        ok, text = _run(argv + ["--version"])
        if ok:
            version = _version_of(text)
        else:
            errors.append(f"codex {text}")
        responses = _codex_live(version, errors) if ok else {}
    snap = normalize_codex(responses, version)
    snap["errors"] += errors
    return snap


# -- Grok ----------------------------------------------------------------------

_SECTION = re.compile(r"^  (?P<name>[A-Z][\w ]*?) \((?P<n>\d+|None)\)\s*$")
_ENTRY = re.compile(r"^  └ (?P<body>.+?)\s*$")
_BRACKETS = re.compile(r"\s*\[[^\]]*\]")


def _split2(body: str) -> tuple[str, str]:
    parts = re.split(r"\s{2,}", body, maxsplit=1)
    return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")


def _clean_source(s: str) -> str:
    s = _BRACKETS.sub("", s).strip()
    return re.sub(r"^plugin:\s*", "plugin:", s)


def parse_grok_inspect(text: str) -> dict:
    """`grok inspect` text -> {skills, agents, plugins, mcp_servers, lsp_servers,
    hooks} lists plus `declared`, the counts printed in the section headers."""
    out: dict[str, Any] = {k: [] for k in ("skills", "agents", "plugins", "mcp_servers", "lsp_servers", "hooks")}
    declared: dict[str, int] = {}
    key_of = {"Skills": "skills", "Agents": "agents", "Plugins": "plugins", "MCP Servers": "mcp_servers",
              "LSP Servers": "lsp_servers", "Hooks": "hooks"}
    current: str | None = None
    for line in (text or "").splitlines():
        sec = _SECTION.match(line)
        if sec:
            current = key_of.get(sec["name"])
            if current and sec["n"] != "None":
                declared[current] = int(sec["n"])
            continue
        if current is None:
            continue
        if line.strip() and not line.startswith("  └ ") and not line.startswith("    "):
            current = None
            continue
        ent = _ENTRY.match(line)
        if not ent:
            continue
        name, rest = _split2(ent["body"])
        if current in ("skills", "agents"):
            out[current].append({"name": name, "source": _clean_source(rest)})
        elif current == "plugins":
            m = re.match(r"(\S+) \((?P<scope>[\w-]+), (?P<state>\w+)\)\s*(?P<detail>.*)", ent["body"])
            if m:
                out["plugins"].append({"name": m[1], "scope": m["scope"], "enabled": m["state"] == "enabled",
                                       "detail": m["detail"].strip()})
        elif current == "mcp_servers":
            m = re.match(r"(\S+) \((?P<transport>[^)]*)\)\s+(?P<source>.*)", ent["body"])
            if m:
                src = _clean_source(m["source"])
                out["mcp_servers"].append({"name": m[1], "transport": m["transport"], "source": src, "status": ""})
        elif current == "lsp_servers":
            m = re.match(r"(\S+) \((?P<cmd>.*?)\)\s{2,}(?P<source>.*)", ent["body"])
            if m:
                out["lsp_servers"].append({"name": m[1], "source": _clean_source(m["source"])})
        elif current == "hooks":
            m = re.match(r"(?P<type>\S+)(?: matcher=(?P<matcher>\S+))?\s{2,}(?P<source>.*)", ent["body"])
            if m:
                out["hooks"].append({"event": "", "type": m["type"], "matcher": m["matcher"] or "",
                                     "source": _clean_source(m["source"])})
    out["declared"] = declared
    return out


def _parse_grok_models_text(text: str) -> tuple[list[str], str, str]:
    """-> (model ids, default model, login method) from `grok models`."""
    ids: list[str] = []
    default = ""
    for line in (text or "").splitlines():
        m = re.match(r"\s*([-*]) (\S+)", line)
        if m:
            ids.append(m[2])
            if m[1] == "*":
                default = m[2]
    d = re.search(r"Default model:\s*(\S+)", text or "")
    method = re.search(r"logged in with\s+(\S+?)\.?\s*$", text or "", re.I | re.M)
    return ids, (d[1] if d else default), (method[1] if method else "")


def normalize_grok(init: dict | None, session_new: dict | None, inspect_text: str | None,
                   models_text: str | None, whoami_text: str | None, usage_text: str | None,
                   version: str) -> dict:
    """Any source may be None (it failed): its fields stay empty."""
    init, session_new = _result(init) if init else None, _result(session_new) if session_new else None
    if not version and init:
        version = ((init.get("_meta") or {}).get("agentVersion")) or ""
    snap = _empty("grok", version)
    login_method = ""
    ids_from_text: list[str] = []
    text_default = ""
    if models_text is not None:
        ids_from_text, text_default, login_method = _parse_grok_models_text(models_text)

    if session_new:
        ms = session_new.get("models") or {}
        for m in ms.get("availableModels") or []:
            mid = m.get("modelId")
            if not mid:
                continue
            meta = m.get("_meta") or {}
            efforts: list[str] = []
            default_effort = ""
            if meta.get("supportsReasoningEffort"):
                for e in meta.get("reasoningEfforts") or []:
                    v = e.get("value") or e.get("id")
                    if v:
                        efforts.append(v)
                        if e.get("default"):
                            default_effort = v
            snap["models"].append(_model(mid, m.get("name") or "", efforts, default_effort,
                                         meta.get("totalContextTokens"), m.get("description") or ""))
        snap["default_model"] = ms.get("currentModelId") or text_default
        _source(snap, "models", "acp session/new", len(snap["models"]))
    elif ids_from_text:
        for mid in ids_from_text:
            snap["models"].append(_model(mid, notes="from `grok models`; efforts unknown"))
        snap["default_model"] = text_default
        _source(snap, "models", "grok models", len(snap["models"]))
    elif text_default:
        snap["default_model"] = text_default
    cur = next((m for m in snap["models"] if m["id"] == snap["default_model"]), None)
    snap["default_effort"] = cur["default_effort"] if cur else ""

    if inspect_text is not None:
        p = parse_grok_inspect(inspect_text)
        snap["skills"], snap["agents"], snap["plugins"] = p["skills"], p["agents"], p["plugins"]
        snap["mcp_servers"], snap["hooks"] = p["mcp_servers"], p["hooks"]
        for f in ("skills", "agents", "plugins", "mcp_servers", "hooks"):
            _source(snap, f, "grok inspect", p["declared"].get(f, len(p[f])))

    if whoami_text is not None:
        logged = bool(re.search(r"logged in", whoami_text, re.I)) and not re.search(
            r"not logged in", whoami_text, re.I)
        snap["auth"] = {"logged_in": logged, "method": login_method, "plan": ""}
        _source(snap, "auth", "grok whoami")
    elif login_method:
        snap["auth"]["method"] = login_method

    if usage_text is not None:
        plan = re.search(r"^\s*Plan:\s*(.+?)\s*$", usage_text, re.M)
        weekly = re.search(r"Weekly limit:\s*(\d+(?:\.\d+)?)\s*%", usage_text)
        reset = re.search(r"Next reset:\s*(.+?)\s*$", usage_text, re.M)
        snap["quota"] = {"plan": plan[1] if plan else "",
                         "weekly_used_percent": float(weekly[1]) if weekly else None,
                         "next_reset": reset[1] if reset else ""}
        if plan:
            snap["auth"]["plan"] = plan[1]
        _source(snap, "quota", "grok usage")
    return snap


def _grok_session(argv: list[str], errors: list[str]) -> tuple[dict | None, dict | None]:
    """initialize + session/new in a throwaway directory with no MCP servers,
    closed right after, so the user's project keeps no extra Grok session."""
    tmp = Path(tempfile.mkdtemp(prefix="fleet-inspect-grok-"))
    proc = peer = None
    init = session = None
    try:
        proc, peer = spawn_peer(argv + ["agent", "--no-leader", "stdio"], cwd=tmp,
                                stderr_path=tmp.parent / (tmp.name + ".err"),
                                on_notification=lambda m, p: None, framing="lines")
        peer.start()
        init = peer.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "fleet-inspect", "version": CLIENT_VERSION}}, timeout=RPC_TIMEOUT)
        session = peer.request("session/new", {"cwd": str(tmp), "mcpServers": []}, timeout=RPC_TIMEOUT)
        sid = (session or {}).get("sessionId")
        if sid:
            try:
                peer.request("session/close", {"sessionId": sid}, timeout=10.0)
            except RpcError:
                pass
    except (RpcError, OSError, ConnectionError) as e:
        errors.append(f"grok acp: {e}")
    finally:
        if peer is not None:
            peer.close()
        if proc is not None:
            kill_tree(proc)
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            (tmp.parent / (tmp.name + ".err")).unlink()
        except OSError:
            pass
    return init, session


def _inspect_grok() -> dict:
    errors: list[str] = []
    argv, err = _cli("grok")
    if argv is None:
        snap = normalize_grok(None, None, None, None, None, None, "")
        snap["errors"].append(err)
        return snap
    cwd = os.getcwd()
    ok, vtext = _run(argv + ["--version"])
    if not ok:
        snap = normalize_grok(None, None, None, None, None, None, "")
        snap["errors"].append(f"grok {vtext}")
        return snap
    version = _version_of(vtext)
    acp_errors: list[str] = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = {name: pool.submit(_run, argv + [name], cwd=cwd) for name in ("inspect", "models", "whoami", "usage")}
        acp = pool.submit(_grok_session, argv, acp_errors)
        texts: dict[str, str | None] = {}
        for name, f in futs.items():
            good, text = f.result()
            texts[name] = text if good else None
            if not good:
                errors.append(f"grok {text}")
        init, session = acp.result()
    errors += acp_errors
    snap = normalize_grok(init, session, texts["inspect"], texts["models"], texts["whoami"],
                          texts["usage"], version)
    snap["errors"] += errors
    return snap


# -- Claude Code ---------------------------------------------------------------

def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def inspect_claude(home: Path, mcp_list_text: str, registry: dict | None) -> dict:
    """Claude Code exposes no model list; models come from the registry's
    `supervisor` block (model + subagent_models)."""
    snap = _empty("claude")
    claude_dir = Path(home) / ".claude"

    sup = (registry or {}).get("supervisor") or {}
    ids = [sup.get("model")] + list(sup.get("subagent_models") or [])
    seen: set[str] = set()
    for mid in ids:
        if isinstance(mid, str) and mid and mid not in seen:
            seen.add(mid)
            snap["models"].append(_model(mid, notes="from the registry supervisor block"))
    if snap["models"]:
        snap["default_model"] = snap["models"][0]["id"]
        _source(snap, "models", "registry supervisor", len(snap["models"]))

    settings = _read_json(claude_dir / "settings.json")
    if isinstance(settings, dict):
        for event, groups in (settings.get("hooks") or {}).items():
            for g in groups if isinstance(groups, list) else []:
                if not isinstance(g, dict):
                    continue
                for _ in g.get("hooks") or []:
                    snap["hooks"].append({"event": event, "matcher": g.get("matcher") or "", "source": "settings"})
        for pid, enabled in (settings.get("enabledPlugins") or {}).items():
            name, _, market = str(pid).partition("@")
            snap["plugins"].append({"name": name, "enabled": bool(enabled), "source": market})
        _source(snap, "hooks", "~/.claude/settings.json", len(snap["hooks"]))
        _source(snap, "plugins", "~/.claude/settings.json", len(snap["plugins"]))

    def skills_in(root: Path, source: str) -> None:
        try:
            for d in sorted(root.iterdir()):
                if (d / "SKILL.md").is_file():
                    snap["skills"].append({"name": d.name, "source": source})
        except OSError:
            pass
    skills_in(claude_dir / "skills", "user")
    installed = _read_json(claude_dir / "plugins" / "installed_plugins.json")
    if isinstance(installed, dict):
        for pid, entries in (installed.get("plugins") or {}).items():
            pname = str(pid).partition("@")[0]
            for e in entries if isinstance(entries, list) else []:
                if isinstance(e, dict) and e.get("installPath"):
                    skills_in(Path(e["installPath"]) / "skills", f"plugin:{pname}")
    _source(snap, "skills", "~/.claude/skills + installed plugins", len(snap["skills"]))

    for line in (mcp_list_text or "").splitlines():
        m = re.match(r"^(?P<name>.+?): (?P<target>.+?)(?: \((?P<tr>HTTP|SSE|http|sse|stdio)\))? - (?P<status>.+)$", line)
        if not m:
            continue
        name = m["name"].strip()
        status = re.sub(r"^[^\w]+", "", m["status"]).strip()
        parts = name.split(":")
        source = f"plugin:{parts[1]}" if name.startswith("plugin:") and len(parts) > 1 else "claude"
        snap["mcp_servers"].append({"name": name, "transport": (m["tr"] or "stdio").lower(),
                                    "source": source, "status": status})
    _source(snap, "mcp_servers", "claude mcp list", len(snap["mcp_servers"]))
    return snap


def _inspect_claude(registry: dict | None) -> dict:
    errors: list[str] = []
    argv, err = _cli("claude")
    version, mcp_text = "", ""
    if argv is None:
        errors.append(err)
    else:
        ok, text = _run(argv + ["--version"])
        if ok:
            version = _version_of(text)
        else:
            errors.append(f"claude {text}")
        ok, text = _run(argv + ["mcp", "list"], timeout=60.0)
        if ok:
            mcp_text = text
        else:
            errors.append(f"claude {text}")
    snap = inspect_claude(Path.home(), mcp_text, registry)
    snap["version"] = version
    snap["errors"] += errors
    return snap


# -- everything else: registry entry only ----------------------------------------

def shallow(provider: str, entry: dict, version_text: str) -> dict:
    snap = _empty(provider, _version_of(version_text) if version_text else "")
    model = (entry or {}).get("default_model") or ""
    if model:
        snap["models"].append(_model(model, notes="registry default_model"))
        snap["default_model"] = model
    effort = (entry or {}).get("default_effort") or ""
    if effort:
        snap["default_effort"] = effort
    _source(snap, "*", "registry entry + --version", shallow=True)
    return snap


def _inspect_shallow(name: str, registry: dict | None) -> dict:
    entry = ((registry or {}).get("providers") or {}).get(name)
    if not isinstance(entry, dict):
        snap = _empty(name)
        snap["errors"].append(f"unknown harness {name!r}: not codex, grok, claude or in the registry")
        return snap
    errors: list[str] = []
    text = ""
    argv, err = _cli(entry.get("adapter") or name)
    if argv is None:
        errors.append(err)
    else:
        ok, out = _run(argv + ["--version"], timeout=15.0)
        if ok:
            text = out
        else:
            errors.append(f"{name} {out}")
    snap = shallow(name, entry, text)
    snap["errors"] += errors
    return snap


# -- entry point + cache ---------------------------------------------------------

def _load_registry() -> dict | None:
    try:
        import registry as reg  # scripts/registry.py
        _, data = reg.load()
        return data if isinstance(data, dict) else None
    except (ImportError, SystemExit, OSError):
        return None


def _cache_path(harness: str) -> Path:
    return paths.harness_cache_dir() / f"{re.sub(r'[^A-Za-z0-9._-]', '_', harness)}.json"


def _read_cache(harness: str) -> dict | None:
    snap = _read_json(_cache_path(harness))
    if not isinstance(snap, dict) or snap.get("harness") != harness:
        return None
    at = _parse_stamp(snap.get("checked_at"))
    if at is None or _now() - at > CACHE_TTL or at > _now() + timedelta(minutes=5):
        return None
    return snap


def _write_cache(snap: dict) -> None:
    p = _cache_path(snap["harness"])
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(snap, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass  # a cache that cannot be written only costs a re-inspect


# -- models the user's plan excludes: learned live, kept beside the cache --------------
# <harness>.excluded.json = {"models": {<id>: {"date": "YYYY-MM-DD", "reason": <the CLI's sentence>}}}.
# A file of its own, not a key of the snapshot cache: the cache expires after
# 24 h, while an exclusion is only ever learned from a failed worker and must
# outlive it. A record holds for EXCLUDED_DAYS from the day it was found
# (Grok's usage is weekly, and the user may buy credits); an explicit refresh
# or `inspect --forget <model>` drops it sooner. inspect() adds the live ones
# to the snapshot as `excluded_models`, each with `until` (the key is absent
# when nothing is excluded).

EXCLUDED_DAYS = 7


def _excluded_path(harness: str) -> Path:
    return paths.harness_cache_dir() / f"{re.sub(r'[^A-Za-z0-9._-]', '_', harness)}.excluded.json"


def _excluded_until(date: str) -> str | None:
    """The first day a record found on `date` no longer holds, or None when
    `date` is not a YYYY-MM-DD date."""
    try:
        return (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=EXCLUDED_DAYS)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def excluded_models(harness: str) -> dict[str, dict]:
    """The exclusions that still hold, as stored. Never raises: a file that is
    not the shape above (a hand edit, a torn write) reads as empty, and a
    record that is not {date, reason} strings, or has expired, is skipped."""
    data = _read_json(_excluded_path(harness))
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict):
        return {}
    today = _now().strftime("%Y-%m-%d")
    out = {}
    for m, v in models.items():
        if not (isinstance(v, dict) and isinstance(v.get("date"), str) and isinstance(v.get("reason"), str)):
            continue
        until = _excluded_until(v["date"])
        if until is not None and today < until:
            out[m] = dict(v)
    return out


def _excluded_lock(p: Path):
    """Serialises read-modify-write of one exclusions file across pilots, the
    MCP server and the CLI (each may record or forget at the same moment)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    return file_lock(p.with_name(p.name + ".lock"), f"the {p.name} file")


def _write_excluded(p: Path, models: dict[str, dict]) -> None:
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({"models": models}, indent=2), encoding="utf-8")
    _replace_retry(tmp, p)   # rides out a reader holding the file on Windows


def record_excluded(harness: str, model: str, reason: str) -> None:
    """Remember that the user's plan does not include `model` on `harness`
    (the first reason and date are kept). Never raises."""
    if not model:
        return
    p = _excluded_path(harness)
    try:
        with _excluded_lock(p):
            have = excluded_models(harness)
            if model in have:
                return
            have[model] = {"date": _now().strftime("%Y-%m-%d"), "reason": _scrub({"r": reason})["r"]}
            _write_excluded(p, have)
    except OSError:
        pass  # only costs one more failed worker


def forget_excluded(harness: str, model: str | None = None) -> list[str]:
    """Drop the record of `model` on `harness`, or every record when `model`
    is None (a malformed file goes too). Returns the ids forgotten among those
    that still held. Never raises."""
    p = _excluded_path(harness)
    if not p.exists():
        return []
    try:
        with _excluded_lock(p):
            have = excluded_models(harness)
            gone = [m for m in have if model is None or m == model]
            if model is None:
                p.unlink(missing_ok=True)
            elif gone:
                _write_excluded(p, {m: r for m, r in have.items() if m != model})
    except OSError:
        return []
    return gone


def _scrub(snap: dict) -> dict:
    """Last line of defence: no email-like text in anything we keep."""
    def walk(x: Any) -> Any:
        if isinstance(x, str):
            return _EMAIL.sub("<redacted>", x)
        if isinstance(x, list):
            return [walk(i) for i in x]
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return x
    return walk(snap)


def inspect(harness: str, *, refresh: bool = False, registry: dict | None = None) -> dict:
    """Snapshot of one harness. Cached 24 h per user; never raises. Models the
    user's plan excludes (learned live, see record_excluded) are added as
    `excluded_models`, each with the day it stops holding (`until`). A
    refresh forgets them: the user asks for a fresh look (a new login, a
    plan with credits), and the next worker that fails learns them again."""
    if refresh:
        forget_excluded(harness)
    snap = _inspect(harness, refresh=refresh, registry=registry)
    ex = {m: {**r, "until": _excluded_until(r["date"])} for m, r in excluded_models(harness).items()}
    return {**snap, "excluded_models": ex} if ex else snap


def _inspect(harness: str, *, refresh: bool, registry: dict | None) -> dict:
    try:
        if not refresh:
            cached = _read_cache(harness)
            if cached is not None:
                return cached
        if harness == "codex":
            snap = _inspect_codex()
        elif harness == "grok":
            snap = _inspect_grok()
        elif harness == "claude":
            snap = _inspect_claude(registry if registry is not None else _load_registry())
        else:
            snap = _inspect_shallow(harness, registry if registry is not None else _load_registry())
        snap = _scrub(snap)
        if not snap["errors"]:
            _write_cache(snap)  # a failure must not stick for 24 h
        return snap
    except Exception as e:  # inspect() is a status probe: report, don't raise
        snap = _empty(harness)
        snap["errors"].append(f"inspect failed: {type(e).__name__}: {e}")
        return snap


def inspect_all(*, refresh: bool = False, registry: dict | None = None) -> list[dict]:
    """codex, grok, claude, then a shallow entry per other registry provider."""
    reg = registry if registry is not None else _load_registry()
    names = list(BIG_THREE)
    for name in ((reg or {}).get("providers") or {}):
        if name not in names:
            names.append(name)
    return [inspect(n, refresh=refresh, registry=reg) for n in names]


# -- human output ------------------------------------------------------------------

def _names(items: list, limit: int = 12) -> str:
    names = [i["name"] if isinstance(i, dict) else str(i) for i in items]
    if not names:
        return ""
    shown = ", ".join(names[:limit])
    return shown + (f", +{len(names) - limit} more" if len(names) > limit else "")


def format_snapshot(snap: dict) -> str:
    lines = [f"== {snap['harness']} {snap.get('version') or '(version unknown)'}  (checked {snap['checked_at']})"]
    auth = snap.get("auth") or {}
    if auth.get("logged_in") is not None or auth.get("plan"):
        state = {True: "logged in", False: "NOT logged in", None: "login unknown"}[auth.get("logged_in")]
        extra = ", ".join(x for x in (auth.get("method"), auth.get("plan")) if x)
        lines.append(f"login: {state}" + (f" ({extra})" if extra else ""))
    q = snap.get("quota") or {}
    if q:
        bits = []
        for key in ("primary", "secondary"):
            w = q.get(key) or {}
            if w.get("used_percent") is not None:
                bits.append(f"{key} {w['used_percent']}% of {w.get('window_minutes')} min")
        if q.get("weekly_used_percent") is not None:
            bits.append(f"weekly {q['weekly_used_percent']:g}% used")
        if q.get("next_reset"):
            bits.append(f"resets {q['next_reset']}")
        if q.get("limit_reached"):
            bits.append(f"LIMIT REACHED: {q['limit_reached']}")
        lines.append("quota: " + ("; ".join(bits) or "reported, no usage figures"))
    default = snap.get("default_model") or "(none named)"
    if snap.get("default_effort"):
        default += f" / {snap['default_effort']}"
    lines.append(f"default: {default}")
    excluded = snap.get("excluded_models") or {}
    if snap["models"]:
        lines.append(f"models ({len(snap['models'])}):")
        for m in snap["models"]:
            eff = ", ".join(m["efforts"]) if m["efforts"] else "no effort levels"
            dflt = f" [default {m['default_effort']}]" if m["default_effort"] else ""
            out = " (not in plan)" if m["id"] in excluded else ""
            lines.append(f"  {m['id']}: {eff}{dflt}{out}")
    else:
        lines.append("models: none")
    for mid, rec in excluded.items():
        lines.append(f"not in plan: {mid} (since {rec.get('date', '?')}, until {rec.get('until') or '?'}): "
                     f"{rec.get('reason', '')}")
    for field, label in (("tools", "tools"), ("skills", "skills"), ("mcp_servers", "MCP servers"),
                         ("plugins", "plugins"), ("hooks", "hooks"), ("agents", "agents")):
        n = count_of(snap, field)
        if field == "hooks":
            names = ", ".join(sorted({h["event"] or h.get("type", "") for h in snap["hooks"]} - {""}))
            lines.append(f"{label}: {n}" + (f" ({names})" if names else ""))
        elif n or snap[field]:
            lines.append(f"{label}: {n}" + (f" ({_names(snap[field])})" if snap[field] else ""))
        else:
            lines.append(f"{label}: 0")
    for e in snap["errors"]:
        lines.append(f"ERROR: {e}")
    return "\n".join(lines)
