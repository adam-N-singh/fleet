---
description: Check on fleet workers across all providers (live workers with NAME/MODE/WATCH/HELD, and one-shot workers)
argument-hint: [task-id | worker-name]
---

Run the status script from the `fleet-delegation` skill:

- With a task id in `$ARGUMENTS`:
  `bash ${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-status.sh $ARGUMENTS`
- Otherwise:
  `bash ${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/scripts/fleet-status.sh --all`

Show the user a table of **live workers** first, one row per worker, with these
columns taken from the script's `NAME`, `MODE`, `WATCH` and `HELD` lines:

| NAME | MODE | WATCH | HELD | STATUS | PROVIDER / MODEL |
|---|---|---|---|---|---|

- NAME is the worker's name (what `send`/`who` use); MODE is how it was started
  and is steered; WATCH is what the supervisor is told about it (blank when the
  worker has no watch); HELD is the number of messages queued for it.
- Add `ORPHANED` beside any worker whose supervisor is gone, and `QUOTA` when
  the script reports it.
- If there are no live workers, say so in one line and skip the table.

Then summarize the one-shot (background) workers in plain language, including
provider, model, and any active provider cooldowns. Then act per the skill at
`${CLAUDE_PLUGIN_ROOT}/skills/fleet-delegation/SKILL.md`:

- DONE workers, and live workers that are IDLE (the turn finished; the session
  is kept) or CLOSED (an IDLE worker closed after its idle timeout; messages to
  it are not read): run the acceptance protocol (git diff review, acceptance commands,
  verification-gate if available) before declaring anything complete, then
  record the outcome with ledger.py.
- RATE_LIMITED / AUTH_ERROR / FAILED / INCOMPLETE: follow the skill's failure
  handling — cascade to the next provider where appropriate, and ledger the
  outcome.
- HANDED_OFF: the user took the session over; nothing to accept, just note it.
