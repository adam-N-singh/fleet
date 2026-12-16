"""Filesystem locations, project identity and CLI/bash discovery."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

# shutil and subprocess are imported where they are used: the hooks import
# this module after every tool call and need neither.


class NotInRepo(Exception):
    pass


def git_common_dir(cwd: str | Path) -> Path:
    """Absolute path of the repo's shared .git dir (same for every worktree)."""
    import subprocess
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
        )
    except (FileNotFoundError, NotADirectoryError) as e:
        raise NotInRepo(f"{cwd}: {e}") from e
    if r.returncode != 0 or not r.stdout.strip():
        raise NotInRepo(f"{cwd} is not inside a git repository")
    return Path(r.stdout.strip())


def project_key(cwd: str | Path) -> str:
    common = git_common_dir(cwd)
    # Normal repo: the main checkout is the parent of ".git". Bare repo: use
    # the repo directory itself.
    name = common.parent.name if common.name == ".git" else common.name
    if name.endswith(".git"):
        name = name[:-4]
    name = (name or "repo").replace(" ", "-")
    ident = str(common)
    if os.name == "nt":
        ident = ident.casefold()
    return f"{name}-{hashlib.sha1(ident.encode('utf-8')).hexdigest()[:8]}"


def fleet_home() -> Path:
    return Path.home() / ".fleet"


def session_file(pid: str) -> Path:
    """Where the hooks record the session id of the Claude Code process `pid`
    (the MCP server reads it when it has no CLAUDE_CODE_SESSION_ID)."""
    return fleet_home() / "sessions" / "by-pid" / pid


def bus_root(cwd: str | Path) -> Path:
    env = os.environ.get("FLEET_BUS")
    if env:
        return Path(env)
    return fleet_home() / "bus" / project_key(cwd)


def harness_cache_dir() -> Path:
    return fleet_home() / "harnesses"


def runs_dir(cwd: str | Path) -> Path:
    return Path(cwd) / (os.environ.get("FLEET_RUNS_DIR") or ".fleet-runs")


def _is_wsl_launcher(path: str) -> bool:
    p = os.path.normcase(os.path.abspath(path))
    bad = []
    sysroot = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT")
    if sysroot:
        bad.append(os.path.join(sysroot, "System32"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bad.append(os.path.join(local, "Microsoft", "WindowsApps"))
    return any(p.startswith(os.path.normcase(os.path.abspath(b)) + os.sep) for b in bad)


def find_bash() -> str | None:
    import shutil
    env = os.environ.get("FLEET_BASH")
    if env:
        return env
    if os.name != "nt":
        return shutil.which("bash")
    candidates = []
    pf = os.environ.get("ProgramFiles")
    if pf:
        candidates.append(os.path.join(pf, "Git", "bin", "bash.exe"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Programs", "Git", "bin", "bash.exe"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    # Walk PATH ourselves so a WSL launcher earlier on PATH does not hide a
    # real bash later on it.
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d:
            continue
        c = shutil.which("bash", path=d)
        if c and not _is_wsl_launcher(c):
            return c
    return None


def _windows() -> bool:
    return os.name == "nt"


# Adapter names whose CLI binary is called something else.
_ADAPTER_CLI = {"antigravity": "agy"}


def adapter_cli(adapter: str) -> str:
    """CLI binary for a registry adapter: Antigravity ships as `agy`."""
    return _ADAPTER_CLI.get(adapter, adapter)


def _agy_install_paths() -> list[str]:
    """Where Google's Windows installer puts agy. It also adds the folder to
    the user PATH, but processes started before the install (the Claude
    desktop app and the pilots it launched) never see that. A POSIX shell
    started after the install already has it, so POSIX gets no fallback."""
    local = os.environ.get("LOCALAPPDATA")
    if not _windows() or not local:
        return []
    return [os.path.join(local, "agy", "bin", "agy.exe")]


# CLI name -> function returning candidate paths to try after PATH misses.
CLI_FALLBACKS = {"agy": _agy_install_paths}


def cli_argv(name: str) -> list[str]:
    """argv prefix for launching a CLI. FLEET_CLI_<NAME> (a JSON array) wins,
    which lets tests and odd installs point at a Python stub; otherwise the
    PATHEXT-aware lookup finds npm .CMD shims on Windows, and last the
    CLI_FALLBACKS install folders."""
    var = "FLEET_CLI_" + name.upper().replace("-", "_")
    raw = os.environ.get(var)
    if raw:
        try:
            val = json.loads(raw)
        except ValueError as e:
            raise ValueError(f"{var} must be a JSON array of strings: {e}") from e
        if not isinstance(val, list) or not val or not all(isinstance(x, str) for x in val):
            raise ValueError(f"{var} must be a non-empty JSON array of strings")
        return val
    import shutil
    found = shutil.which(name)
    if found:
        return [found]
    fallback = CLI_FALLBACKS.get(name)
    for candidate in (fallback() if fallback else []):
        if os.path.isfile(candidate):
            return [candidate]
    raise FileNotFoundError(f"{name} not found on PATH")
