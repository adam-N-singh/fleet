import json
import os
import subprocess
import sys

import pytest

from fleetlib import paths
from fleetlib.identity import Identity, IdentityError, current_identity, identify


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _make_repo(tmp_path):
    repo = tmp_path / "my repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git("-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "--allow-empty", "-q", "-m", "init", cwd=repo)
    return repo


def test_project_key_same_for_worktree(tmp_path):
    repo = _make_repo(tmp_path)
    _git("worktree", "add", "-q", "../wt", cwd=repo)
    wt = tmp_path / "wt"
    assert wt.is_dir()
    k1, k2 = paths.project_key(repo), paths.project_key(wt)
    assert k1 == k2
    assert k1.startswith("my-repo-")
    assert len(k1.split("-")[-1]) == 8


def test_not_in_repo_raises(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(paths.NotInRepo):
        paths.git_common_dir(plain)


def test_bus_root_honors_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_BUS", str(tmp_path / "somebus"))
    assert paths.bus_root(tmp_path) == tmp_path / "somebus"


def test_bus_root_default_uses_project_key(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_BUS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "h"))
    repo = _make_repo(tmp_path)
    root = paths.bus_root(repo)
    assert root == paths.fleet_home() / "bus" / paths.project_key(repo)
    assert paths.harness_cache_dir() == paths.fleet_home() / "harnesses"


def test_runs_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_RUNS_DIR", raising=False)
    assert paths.runs_dir(tmp_path) == tmp_path / ".fleet-runs"
    monkeypatch.setenv("FLEET_RUNS_DIR", "elsewhere")
    assert paths.runs_dir(tmp_path) == tmp_path / "elsewhere"
    abs_dir = tmp_path / "abs"
    monkeypatch.setenv("FLEET_RUNS_DIR", str(abs_dir))
    assert paths.runs_dir(tmp_path) == abs_dir


@pytest.mark.skipif(os.name != "nt", reason="Windows WSL launchers")
def test_find_bash_skips_wsl_launchers(tmp_path, monkeypatch):
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    system32 = os.path.join(sysroot, "System32")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "bash.exe").write_bytes(b"")
    monkeypatch.delenv("FLEET_BASH", raising=False)
    # Hide the real Git for Windows install locations.
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "nopf"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nolocal"))
    monkeypatch.setenv("PATH", os.pathsep.join([system32, str(fake)]))
    found = paths.find_bash()
    assert found is not None
    assert os.path.normcase(found) == os.path.normcase(str(fake / "bash.exe"))


def test_find_bash_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_BASH", str(tmp_path / "mybash"))
    assert paths.find_bash() == str(tmp_path / "mybash")


def test_cli_argv_env_override(monkeypatch):
    monkeypatch.setenv("FLEET_CLI_CODEX", json.dumps(["C:/py.exe", "C:/repo/tests/stubs/fake_codex_app.py"]))
    assert paths.cli_argv("codex") == ["C:/py.exe", "C:/repo/tests/stubs/fake_codex_app.py"]


def test_cli_argv_env_name_normalizes_dashes(monkeypatch):
    monkeypatch.setenv("FLEET_CLI_GROK_BUILD", '["x"]')
    assert paths.cli_argv("grok-build") == ["x"]


@pytest.mark.parametrize("bad", ["not json", '{"a": 1}', '"str"', "[1, 2]"])
def test_cli_argv_bad_env_raises(monkeypatch, bad):
    monkeypatch.setenv("FLEET_CLI_CODEX", bad)
    with pytest.raises(ValueError, match="FLEET_CLI_CODEX"):
        paths.cli_argv("codex")


def test_cli_argv_missing_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_CLI_NOPE", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(FileNotFoundError, match="nope not found on PATH"):
        paths.cli_argv("nope")


def test_cli_argv_which(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_CLI_TOOLX", raising=False)
    name = "toolx.cmd" if os.name == "nt" else "toolx"
    exe = tmp_path / name
    exe.write_text("")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    argv = paths.cli_argv("toolx")
    assert len(argv) == 1
    assert os.path.normcase(argv[0]) == os.path.normcase(str(exe))


def test_adapter_cli_maps_antigravity_to_agy():
    assert paths.adapter_cli("antigravity") == "agy"
    assert paths.adapter_cli("grok") == "grok"


def _agy_install(tmp_path, monkeypatch):
    """A fake %LOCALAPPDATA%\\agy\\bin\\agy.exe with nothing on PATH."""
    monkeypatch.delenv("FLEET_CLI_AGY", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "_windows", lambda: True)
    exe = tmp_path / "agy" / "bin" / "agy.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    return exe


def test_cli_argv_falls_back_to_the_agy_install_folder(tmp_path, monkeypatch):
    exe = _agy_install(tmp_path, monkeypatch)
    assert paths.cli_argv("agy") == [str(exe)]


def test_cli_argv_path_hit_beats_the_agy_fallback(tmp_path, monkeypatch):
    _agy_install(tmp_path, monkeypatch)
    name = "agy.cmd" if os.name == "nt" else "agy"
    on_path = tmp_path / "bin2" / name
    on_path.parent.mkdir()
    on_path.write_text("")
    on_path.chmod(0o755)
    monkeypatch.setenv("PATH", str(on_path.parent))
    argv = paths.cli_argv("agy")
    assert os.path.normcase(argv[0]) == os.path.normcase(str(on_path))


def test_cli_argv_agy_fallback_is_windows_only(tmp_path, monkeypatch):
    _agy_install(tmp_path, monkeypatch)
    monkeypatch.setattr(paths, "_windows", lambda: False)
    with pytest.raises(FileNotFoundError, match="agy not found on PATH"):
        paths.cli_argv("agy")


def test_cli_argv_env_override_beats_the_fallback(tmp_path, monkeypatch):
    _agy_install(tmp_path, monkeypatch)
    monkeypatch.setenv("FLEET_CLI_AGY", '["x"]')
    assert paths.cli_argv("agy") == ["x"]


def test_cli_argv_agy_missing_everywhere_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_CLI_AGY", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "_windows", lambda: True)
    with pytest.raises(FileNotFoundError, match="agy not found on PATH"):
        paths.cli_argv("agy")


# --- identity -------------------------------------------------------------

SID = "707ad462-aaaa-bbbb-cccc-111122223333"


def test_identity_worker_wins_over_claude_session():
    env = {"FLEET_ROLE": "worker", "FLEET_AGENT": "codex-1",
           "FLEET_SUPERVISOR": "claude-707a", "CLAUDE_CODE_SESSION_ID": SID}
    assert current_identity(env) == Identity("codex-1", "worker", "claude-707a")


def test_identity_worker_without_agent_raises():
    with pytest.raises(IdentityError):
        current_identity({"FLEET_ROLE": "worker"})


def test_identity_fleet_agent_is_supervisor():
    assert current_identity({"FLEET_AGENT": "boss"}) == Identity("boss", "supervisor", None)


def test_identity_claude_session():
    assert current_identity({"CLAUDE_CODE_SESSION_ID": SID}) == Identity("claude-707a", "supervisor", None)


def test_identity_session_id_arg():
    assert current_identity({}, session_id="abcd1234-x").name == "claude-abcd"


def test_identity_bare_env_is_none():
    """No positive signal is nobody (ruling I2.2), as for the MCP server and the
    hooks: a shell outside Claude Code is not a supervisor."""
    assert current_identity({}) == Identity("", "none", None)
    assert current_identity({"CLAUDECODE": "1"}) == Identity("supervisor", "supervisor", None)


def test_identity_invalid_agent_raises():
    with pytest.raises(IdentityError, match="invalid FLEET_AGENT"):
        current_identity({"FLEET_AGENT": "../x"})


def test_identity_cli_reads_the_session_file_for_claude_pid(tmp_path, monkeypatch):
    """Same fallback as the MCP server: the session id the hooks recorded for CLAUDE_PID."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    f = tmp_path / ".fleet" / "sessions" / "by-pid" / "4242"
    f.parent.mkdir(parents=True)
    f.write_text("beef1234-x\n", encoding="utf-8")
    assert current_identity({"CLAUDE_PID": "4242"}).name == "claude-beef"
    assert current_identity({"CLAUDE_PID": "../4242"}) == Identity("", "none", None)


@pytest.mark.parametrize("marker", ["GROK_SESSION_ID", "GROK_HOOK_EVENT"])
def test_grok_marker_without_worker_role_is_none(marker):
    # Grok runs Claude plugins' hooks in its own sessions, with Claude-style
    # payloads whose session_id is the Grok session: no fleet identity there.
    none = Identity("", "none", None)
    assert current_identity({marker: "x"}) == none
    assert current_identity({marker: "x", "CLAUDE_CODE_SESSION_ID": SID, "CLAUDECODE": "1"}) == none
    assert current_identity({marker: "x", "FLEET_AGENT": "boss"}) == none
    assert current_identity({marker: "x"}, session_id=SID) == none
    assert current_identity({marker: "", "CLAUDECODE": "1"}) == Identity("supervisor", "supervisor", None)


def test_worker_role_wins_over_grok_markers():
    env = {"FLEET_ROLE": "worker", "FLEET_AGENT": "grok-2", "FLEET_SUPERVISOR": "claude-707a",
           "GROK_SESSION_ID": "g", "GROK_HOOK_EVENT": "post_tool_use", "CLAUDE_CODE_SESSION_ID": SID}
    assert current_identity(env) == Identity("grok-2", "worker", "claude-707a")


@pytest.mark.parametrize("env,fallback,want", [
    ({"FLEET_ROLE": "worker", "FLEET_AGENT": "codex-1", "FLEET_SUPERVISOR": "claude-707a",
      "GROK_SESSION_ID": "g", "CLAUDE_CODE_SESSION_ID": SID},
     "beef", (Identity("codex-1", "worker", "claude-707a"), "FLEET_ROLE")),
    ({"FLEET_ROLE": "worker"}, "beef",
     (Identity("", "none", None), "invalid: FLEET_ROLE=worker but FLEET_AGENT is not set")),
    ({"FLEET_ROLE": "worker", "FLEET_AGENT": "../x"}, "beef", (Identity("", "none", None), "invalid FLEET_AGENT")),
    ({"GROK_HOOK_EVENT": "x", "FLEET_AGENT": "boss", "CLAUDE_CODE_SESSION_ID": SID, "CLAUDECODE": "1"},
     "beef", (Identity("", "none", None), "GROK")),
    ({"FLEET_AGENT": "boss", "CLAUDE_CODE_SESSION_ID": SID}, "beef",
     (Identity("boss", "supervisor", None), "FLEET_AGENT")),
    ({"FLEET_AGENT": "a b"}, "beef", (Identity("", "none", None), "invalid FLEET_AGENT")),
    # The environment's session id wins over the caller's (the payload's changes on /clear).
    ({"CLAUDE_CODE_SESSION_ID": SID, "CLAUDECODE": "1"}, "beef1234",
     (Identity("claude-707a", "supervisor", None), "CLAUDE_CODE_SESSION_ID")),
    ({"CLAUDE_CODE_SESSION_ID": "../bad", "CLAUDECODE": "1"}, "beef1234",
     (Identity("claude-beef", "supervisor", None), "src")),
    ({"CLAUDECODE": "1"}, "../bad", (Identity("supervisor", "supervisor", None), "CLAUDECODE")),
    ({"CLAUDECODE": "1"}, None, (Identity("supervisor", "supervisor", None), "CLAUDECODE")),
    ({}, None, (Identity("", "none", None), "")),
])
def test_identify_order(env, fallback, want):
    """identity.identify, shared by the MCP server and the hooks."""
    assert identify(env, lambda: fallback, "src") == want


def test_identify_asks_for_the_fallback_only_when_needed():
    def boom():
        raise AssertionError("fallback read although the environment decided")
    assert identify({"CLAUDE_CODE_SESSION_ID": SID}, boom)[1] == "CLAUDE_CODE_SESSION_ID"
    assert identify({"FLEET_AGENT": "boss"}, boom)[1] == "FLEET_AGENT"
