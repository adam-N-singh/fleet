"""Model/effort selection for live workers.

Precedence (an empty string anywhere means "unset"):
  model:  user > registry default_model > the CLI's own default
  effort: user > registry effort_by_task_type[task_type] > registry default_effort
          > the CLI's own default

`validate` checks a Choice against an inspect snapshot (the caller supplies it;
this module never runs inspect). It returns ERRORS only; warnings are appended
to `choice.warnings`. Callers refuse when the returned list is non-empty and
show `choice.warnings` either way. An effort that came from the registry (not the user)
and that the target model lacks (or a model with `no_effort`) is dropped with a warning
instead of failing: the model's own default applies.
"""
from __future__ import annotations

from dataclasses import dataclass, field

CLI_DEFAULT = "cli default"


@dataclass
class Choice:
    model: str
    effort: str
    model_source: str
    effort_source: str
    warnings: list[str] = field(default_factory=list)


def resolve(entry: dict, *, task_type: str | None, model: str | None,
            effort: str | None) -> Choice:
    if model:
        m, m_src = model, "user"
    elif entry.get("default_model"):
        m, m_src = entry["default_model"], "registry:default_model"
    else:
        m, m_src = "", CLI_DEFAULT

    by_type = entry.get("effort_by_task_type")
    per_type = by_type.get(task_type) if task_type and isinstance(by_type, dict) else None
    if effort:
        e, e_src = effort, "user"
    elif per_type:
        e, e_src = per_type, "registry:effort_by_task_type"
    elif entry.get("default_effort"):
        e, e_src = entry["default_effort"], "registry:default_effort"
    else:
        e, e_src = "", CLI_DEFAULT
    return Choice(m, e, m_src, e_src, [])


def validate(choice: Choice, snapshot: dict | None, *, harness: str) -> list[str]:
    models = (snapshot or {}).get("models") or []
    gone = ((snapshot or {}).get("excluded_models") or {}).get(choice.model or "")
    if gone:   # learned from a worker that failed on it (inspectors.record_excluded)
        until = f"on {gone['until']}" if gone.get("until") else "7 days after it was found"
        return [f"model '{choice.model}' is not in your {harness} plan (found {gone.get('date', '?')}: "
                f"{gone.get('reason', 'not included in your usage')}). Use a model your plan includes "
                f"(for example a grok-* model), or buy credits. Once your plan includes it, forget this "
                f"record with `fleet-run.cmd inspect {harness} --forget {choice.model}` (or fleet_inspect "
                f"with refresh=true, which forgets every such record); it is forgotten by itself {until}."]
    if not models:
        choice.warnings.append(f"no inspect data for {harness}; model/effort not validated")
        return []

    errors: list[str] = []
    target = None  # the snapshot model entry the effort is checked against
    if choice.model:
        target = next((m for m in models if m.get("id") == choice.model), None)
        if target is None:
            if harness == "grok":
                choice.warnings.append(
                    f"model '{choice.model}' is not in grok's list; grok accepts unlisted "
                    f"ids, so a typo only fails at session start")
            else:
                ids = ", ".join(str(m.get("id")) for m in models)
                errors.append(f"model '{choice.model}' is not offered by {harness}. Valid: {ids}")
    else:
        default_id = (snapshot or {}).get("default_model")
        if default_id:
            target = next((m for m in models if m.get("id") == default_id), None)

    if choice.effort and target is not None:
        supported = target.get("efforts") or []
        no_effort = bool(target.get("no_effort"))
        lacks = no_effort or (supported and choice.effort not in supported)
        if lacks and choice.effort_source.startswith("registry:"):
            # a registry effort is a standing default for many models: drop it, don't fail the run
            choice.warnings.append(
                f"effort '{choice.effort}' ({choice.effort_source}) dropped: {target['id']} "
                + (f"takes {', '.join(supported)}" if supported and not no_effort else "takes no effort")
                + "; the model's own default applies")
            choice.effort, choice.effort_source = "", CLI_DEFAULT
        elif no_effort:
            takers = ", ".join(str(m.get("id")) for m in models if m.get("efforts") and not m.get("no_effort"))
            errors.append(f"model '{target['id']}' takes no effort. Models that take one: {takers}")
        elif lacks:
            errors.append(f"effort '{choice.effort}' is not supported by {target['id']}. "
                          f"Supported: {', '.join(supported)}")
    return errors
