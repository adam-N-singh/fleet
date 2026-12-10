---
description: Explicitly dispatch a coding task to a fleet worker (skips the should-I-delegate rubric; provider, model and effort optional)
argument-hint: <task description> [on <provider> [model <m>] [effort <e>]]
---

The user has explicitly chosen to delegate this task to the fleet, so skip the
delegation decision rubric — the user decided. Follow the `fleet-delegation`
skill at `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/SKILL.md` for
everything else (routing, brief writing, dispatch, supervision, verification,
ledger).

Task from the user: $ARGUMENTS

Parse the arguments. Everything before a trailing `on <provider>` clause is the
task. The clause is `on <provider>`, optionally followed by `model <m>` and/or
`effort <e>` in either order (for example `... on codex model gpt-5.5 effort
high`). Take `<provider>`, `<m>` and `<e>` literally; do not guess or
"correct" them.

Steps:

1. If the user named a provider, use it. Otherwise run the skill's routing
   rubric (registry list + ledger summary + cost cascade) and state your choice
   in one line. A `model` or `effort` without a provider is not valid: ask which
   provider they mean.
2. Turn the task plus current project context into a fully self-contained
   brief per `${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/references/brief-template.md`,
   saved under `.fleet-runs/briefs/`. If the task is too vague for concrete
   acceptance criteria, ask the minimum clarifying question first.
3. **Announce the resolved model and effort before you dispatch.** Print these
   two lines (the same format the dispatch output uses), using the first source
   that has a value:

   ```
   MODEL <model or (cli default)> (source: <source>)
   EFFORT <effort or (cli default)> (source: <source>)
   ```

   - model: the user's `model <m>` (source `user`), else the provider's
     `default_model` (source `registry:default_model`), else `(cli default)`
     with source `cli default`.
   - effort: the user's `effort <e>` (source `user`), else the provider's
     `effort_by_task_type` entry for this task's type (source
     `registry:effort_by_task_type`), else its `default_effort` (source
     `registry:default_effort`), else `(cli default)` with source `cli default`.

   Read the registry values with
   `python3 ${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/registry.py get <provider> default_model`
   (likewise `default_effort`, and `effort_by_task_type.<type>` for the
   per-type effort; an empty result means unset). Choose a `--task-type` word
   for the task (implement, tests, refactor, ...) so the per-type effort
   applies, and pass the same word to dispatch.
4. Dispatch with
   `bash ${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-dispatch.sh --provider <name> --brief <file> [--model <m>] [--effort <e>] [--task-type <type>]`,
   passing `--model` / `--effort` only when the user gave them.
5. Compare the `MODEL ...` and `EFFORT ...` lines in the DISPATCHED output with
   what you announced; if they differ, tell the user which one the worker
   actually got. If dispatch refuses the model or effort (an `ERROR:` line says
   what the harness offers), show the error and ask the user to pick again; do
   not retry with a value you chose.
6. Report the TASK_ID (and the worker NAME for a live worker), then continue
   with other work, supervising per the skill.

If dispatch reports PROVIDER_UNAVAILABLE or BUSY, cascade to the next capable
provider and tell the user; absorb the task yourself only if none remain.
