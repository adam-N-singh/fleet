"""fleetlib.selection: model/effort precedence and validation against an inspect snapshot."""
from fleetlib.selection import Choice, resolve, validate


def snap(*models, default_model=""):
    return {"default_model": default_model, "models": list(models)}


def model(mid, efforts=(), default_effort=""):
    return {"id": mid, "name": mid, "family": "", "efforts": list(efforts),
            "default_effort": default_effort, "context_window": None, "notes": ""}


ENTRY = {
    "default_model": "gpt-5.5",
    "default_effort": "medium",
    "effort_by_task_type": {"review": "high", "mechanical": "low"},
}


def test_precedence_user_over_task_type_over_default():
    c = resolve(ENTRY, task_type="review", model="gpt-x", effort="xhigh")
    assert (c.model, c.model_source) == ("gpt-x", "user")
    assert (c.effort, c.effort_source) == ("xhigh", "user")
    c = resolve(ENTRY, task_type="review", model=None, effort=None)
    assert (c.model, c.model_source) == ("gpt-5.5", "registry:default_model")
    assert (c.effort, c.effort_source) == ("high", "registry:effort_by_task_type")
    c = resolve(ENTRY, task_type="unlisted", model=None, effort=None)
    assert (c.effort, c.effort_source) == ("medium", "registry:default_effort")
    c = resolve(ENTRY, task_type=None, model="", effort="")  # empty string means unset
    assert (c.model_source, c.effort_source) == ("registry:default_model",
                                                 "registry:default_effort")
    assert c.warnings == []


def test_cli_default_when_nothing_set():
    c = resolve({"default_model": "", "default_effort": ""},
                task_type="review", model=None, effort=None)
    assert (c.model, c.model_source) == ("", "cli default")
    assert (c.effort, c.effort_source) == ("", "cli default")
    c = resolve({}, task_type=None, model=None, effort=None)
    assert (c.model, c.effort) == ("", "")


def test_validate_ok_returns_no_errors_or_warnings():
    s = snap(model("gpt-5.5", ["low", "high"]))
    c = Choice("gpt-5.5", "high", "user", "user", [])
    assert validate(c, s, harness="codex") == []
    assert c.warnings == []


def test_validate_unknown_model_lists_valid():
    s = snap(model("gpt-5.5"), model("gpt-5.4"))
    c = Choice("gpt-9", "", "user", "cli default", [])
    errs = validate(c, s, harness="codex")
    assert errs == ["model 'gpt-9' is not offered by codex. Valid: gpt-5.5, gpt-5.4"]


def test_validate_grok_unknown_model_is_warning():
    s = snap(model("grok-4.5", ["low", "high"]))
    c = Choice("grok-typo", "high", "user", "user", [])
    assert validate(c, s, harness="grok") == []
    assert c.warnings == ["model 'grok-typo' is not in grok's list; grok accepts unlisted "
                          "ids, so a typo only fails at session start"]


def test_validate_bad_effort_lists_supported():
    s = snap(model("gpt-5.5", ["low", "medium", "high"]))
    c = Choice("gpt-5.5", "ultra", "user", "user", [])
    errs = validate(c, s, harness="codex")
    assert errs == ["effort 'ultra' is not supported by gpt-5.5. Supported: low, medium, high"]


def test_validate_model_without_efforts_accepts_any_effort():
    s = snap(model("plain", []))
    assert validate(Choice("plain", "whatever", "user", "user", []), s, harness="codex") == []


def test_validate_empty_model_checks_effort_against_snapshot_default():
    s = snap(model("gpt-5.5", ["low", "high"]), model("other", ["max"]), default_model="gpt-5.5")
    assert validate(Choice("", "max", "cli default", "user", []), s, harness="codex") == [
        "effort 'max' is not supported by gpt-5.5. Supported: low, high"]
    assert validate(Choice("", "high", "cli default", "user", []), s, harness="codex") == []
    # no snapshot default -> nothing to check against
    s2 = snap(model("gpt-5.5", ["low"]), default_model="")
    assert validate(Choice("", "max", "cli default", "user", []), s2, harness="codex") == []


def test_validate_empty_effort_checks_nothing_for_effort():
    s = snap(model("gpt-5.5", ["low"]))
    assert validate(Choice("gpt-5.5", "", "user", "cli default", []), s, harness="codex") == []


def test_validate_without_snapshot_warns():
    c = Choice("gpt-5.5", "high", "user", "user", [])
    assert validate(c, None, harness="codex") == []
    assert c.warnings == ["no inspect data for codex; model/effort not validated"]
    # an empty model list is equally "no data"
    c2 = Choice("gpt-5.5", "high", "user", "user", [])
    assert validate(c2, snap(), harness="codex") == []
    assert c2.warnings == ["no inspect data for codex; model/effort not validated"]


def test_validate_refuses_a_model_the_plan_excludes():
    s = snap(model("claude-haiku-5-5"), model("grok-4.7"))
    s["excluded_models"] = {"claude-haiku-5-5": {"date": "2026-12-14", "until": "2026-12-21",
                                                 "reason": "Claude Haiku 5.5 is not "
                                                 "included in your weekly usage: Buy credits or switch."}}
    errors = validate(Choice("claude-haiku-5-5", "", "user", "user"), s, harness="grok")
    assert len(errors) == 1
    assert "claude-haiku-5-5" in errors[0] and "2026-12-14" in errors[0]
    assert "not included in your weekly usage" in errors[0]        # the reason, quoted
    assert "grok-*" in errors[0] and "buy credits" in errors[0]    # the fix
    # the way out once the plan includes it: forget it now, or wait until it expires
    assert "fleet-run.cmd inspect grok --forget claude-haiku-5-5" in errors[0]
    assert "refresh" in errors[0] and "2026-12-21" in errors[0]
    assert ".excluded.json" not in errors[0]                       # no hand edits
    assert validate(Choice("grok-4.7", "", "user", "user"), s, harness="grok") == []
    s2 = {"models": [], "excluded_models": s["excluded_models"]}   # even with no model list
    assert validate(Choice("claude-haiku-5-5", "", "user", "user"), s2, harness="grok")


def test_validate_effort_for_a_model_that_takes_none_is_an_error():
    s = snap(dict(model("gemini-pro-orchestrator"), no_effort=True), model("gemini-4-neon", ["low", "high"]))
    errs = validate(Choice("gemini-pro-orchestrator", "low", "user", "user", []), s, harness="antigravity")
    assert errs == ["model 'gemini-pro-orchestrator' takes no effort. Models that take one: gemini-4-neon"]


def test_validate_registry_effort_the_model_lacks_is_dropped_with_a_warning():
    s = snap(model("claude-opus-5-5", ["low", "medium", "high"], "medium"))
    c = Choice("claude-opus-5-5", "xhigh", "user", "registry:default_effort", [])
    assert validate(c, s, harness="antigravity") == []
    assert (c.effort, c.effort_source) == ("", "cli default")
    assert c.warnings == ["effort 'xhigh' (registry:default_effort) dropped: claude-opus-5-5 takes low, "
                          "medium, high; the model's own default applies"]


def test_validate_registry_effort_for_a_no_effort_model_is_dropped():
    s = snap(dict(model("gemini-pro-orchestrator"), no_effort=True))
    c = Choice("gemini-pro-orchestrator", "high", "user", "registry:effort_by_task_type", [])
    assert validate(c, s, harness="antigravity") == [] and c.effort == ""
    assert c.effort_source == "cli default"
    assert c.warnings[0].endswith("dropped: gemini-pro-orchestrator takes no effort; the model's own default applies")
