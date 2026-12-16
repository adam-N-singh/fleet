from fleetlib.drivers import acp, grok
from fleetlib.drivers.base import WorkerSpec

PERM = {"sessionId": "s", "toolCall": {"toolCallId": "call_1", "title": "MCP Tool echo", "kind": "execute"},
        "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}


def _spec(resume=None):
    return WorkerSpec(name="w1", provider="p", adapter="grok", cwd="/work", model=None, effort=None, brief_text="b",
                      resume=resume, supervisor="sup", bus_root="/bus", sandbox="workspace-write",
                      python="py", fleet_py="/x/fleet.py")


def test_answer_permission_picks_allow_once():
    resp, text, data = acp.answer_permission(PERM)
    assert resp == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    assert text == "allowed once: MCP Tool echo"
    assert data == {"method": "session/request_permission", "tool_call_id": "call_1",
                    "outcome": "selected", "option_id": "allow"}


def test_answer_permission_without_allow_once_cancels():
    p = {**PERM, "options": [{"optionId": "always", "kind": "allow_always"}]}
    resp, text, data = acp.answer_permission(p)
    assert resp == {"outcome": {"outcome": "cancelled"}} and data["outcome"] == "cancelled"
    assert text == "cancelled a permission request with no allow-once option: MCP Tool echo"


def test_classify_text():
    assert acp.classify_text("Rate limit exceeded") == "rate"
    assert acp.classify_text("Authentication required") == "auth"
    assert acp.classify_text("usage limit of your subscription") == "rate"
    assert acp.classify_text(None) == "other"


def test_usage_maps_by_key_table_and_skips_non_ints():
    keys = {"input_tokens": "inputTokens", "reasoning_output_tokens": "thoughtTokens"}
    assert acp.usage({"inputTokens": 5, "thoughtTokens": "x"}, keys) == {"input_tokens": 5}
    assert acp.usage(None, keys) == {}


def test_status_maps_cancelled_to_interrupted():
    assert acp.status("cancelled") == "interrupted"
    assert acp.status("end_turn") == "completed" and acp.status(None) == "completed"


def test_note_config_reads_model_effort_and_names():
    res = {"configOptions": [
        {"id": "model", "currentValue": "gemini-4-neon",
         "options": [{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}]},
        {"id": "thought_level", "currentValue": "high", "options": []}]}
    assert acp.note_config(res, "thought_level") == ("gemini-4-neon", "high", {"gemini-4-neon": "Gemini 4 Neon"})
    assert acp.note_config({}, "thought_level") == (None, None, {})


def test_grok_names_still_resolve():
    assert grok.INITIALIZE is acp.INITIALIZE and grok.classify("Rate limit") == "rate"
    assert grok.RATE_RE is acp.RATE_RE and grok.AUTH_RE is acp.AUTH_RE
    assert grok._usage({"inputTokens": 3}) == {"input_tokens": 3} and grok._status("cancelled") == "interrupted"


def test_session_params_matches_grok_shape():
    spec = _spec(resume="sid-1")
    assert acp.session_params(spec) == {
        "sessionId": "sid-1", "cwd": spec.cwd,
        "mcpServers": [{"name": "fleet", "command": spec.python, "args": [spec.fleet_py, "mcp"],
                        "env": [{"name": "FLEET_ROLE", "value": "worker"},
                                {"name": "FLEET_AGENT", "value": spec.name},
                                {"name": "FLEET_SUPERVISOR", "value": spec.supervisor},
                                {"name": "FLEET_BUS", "value": spec.bus_root}]}]}
    assert "sessionId" not in acp.session_params(_spec())
