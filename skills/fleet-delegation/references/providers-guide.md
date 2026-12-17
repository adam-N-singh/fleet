# Provider Registry & Adapter Contract

## Registry (`providers.json`)

Resolution order: `$FLEET_PROVIDERS` → `./.fleet/providers.json` →
`~/.fleet/providers.json`. Project-level wins, so different projects can run
different fleets. Start from `config/providers.example.json` or run
`/fleet-init`.

Per-provider fields:

| Field | Meaning |
|---|---|
| `enabled` | Only enabled providers are dispatchable. |
| `adapter` | `codex`, `antigravity`, `gemini` (retired for non-enterprise accounts 2026-06-18), `opencode`, `claude`, `grok`, `cursor` (**deprecated**: Grok Build is now Cursor's CLI, use `grok`; kept for installs that still have `cursor-agent`), `copilot`, `qwen`, `droid`, or `amp` — which launch mechanism to use. |
| `access` | `subscription`, `api`, `local`, or `free`. Informs the cost cascade. |
| `default_model` | Model when `--model` isn't passed. **Required for opencode** (`provider/model` form, e.g. `deepseek/deepseek-chat`); empty elsewhere means the CLI's own default. |
| `max_workers` | Per-provider concurrency cap (default 2). |
| `cost` | `{"mode": "flat"|"per_token"|"free", ...}`. For `per_token`, include `input_per_mtok` / `output_per_mtok` so the supervisor can compute ledger costs from token usage. |
| `strengths` / `weaknesses` | Short, honest, and **yours** — these steer routing. Update them as the ledger teaches you. |
| `context_window` | Tokens. Used by the capability filter. |
| `trust` | `standard` or `restricted`. Restricted providers (e.g. small local models) only get small, low-blast-radius tasks. |
| `soft_weekly_cap` | Optional `{"tasks": N}` and/or `{"tokens": N}`. A self-imposed pacing proxy for invisible subscription limits: `ledger.py usage` reports delegated usage against it, and the supervisor deprioritizes (not blocks) providers approaching it, preserving flat-rate quota for late-week work. Counts *delegated* usage only — the supervisor's own session usage is not in the ledger. |
| `review_after` | Optional ISO date. Set when a provider's access terms are scheduled to change (plan changes, promo access ending, a model moving to usage credits). `registry.py list` flags REVIEW_DUE once passed. |
| `notes` | Anything the supervisor should know (auth quirks, silent model fallbacks, etc.). |
| `live` | Bool. `true` runs the provider as a live session (pilot + vendor session you can message, watch and join) instead of a one-shot command. Only the `codex`, `grok` and `antigravity` adapters have a live driver; anything else stays one-shot. For `antigravity`, `"live": false` keeps the one-shot `agy -p` adapter (plain-text output, no resume). Unset means one-shot, so `/fleet-init` and the example file write it explicitly. |
| `default_effort` | Reasoning effort when none is asked for. Empty means the CLI's own default. Checked against the chosen model's efforts before launch: an effort you typed that the model lacks is an error, but one that came from the registry (this field or `effort_by_task_type`) is dropped for that start with a warning and the model's own default applies, so one provider-wide default works across a model list. For `antigravity` the effort is the model's thought level, which differs per model (Orchestrator models take none); `fleet inspect antigravity` lists them. |
| `effort_by_task_type` | Map of task type to effort (`{"review": "high", "mechanical": "low"}`), consulted before `default_effort` for live workers. |
| `benchmarks` | List of `{model, note, source, date}` (all strings, `date` ISO `YYYY-MM-DD`). Dated evidence the fit check shows next to your ledger record; label anything that is not your own measurement. |

`routing.prefer_order` is the cheapest-first cascade consulted after capability
filtering. The one dimension the registry cannot capture is remaining
subscription quota — no provider exposes it — so subscription budgeting is
reactive by design: hit the limit, cool down, cascade.

### Supervisor rates (top-level `supervisor` block)

Optional but strongly recommended — it is what turns the ledger's
realized-savings figures from guesses into estimates:

```json
"supervisor": {
  "model": "<the model the supervisor session runs on>",
  "input_per_mtok": 0.0,
  "output_per_mtok": 0.0,
  "cache_read_per_mtok": 0.0,
  "cache_write_per_mtok": 0.0,
  "subagent_models": [],
  "notes": "pricing verified YYYY-MM"
}
```

`subagent_models` (optional) lists the cheaper models the supervisor delegates
its own subagents to, so the fit check can describe them as "self" pairs.

These are the per-token rates of the **supervisor's own model** — the
counterfactual price used for pre-dispatch spend ballparks and for
`--self-cost-usd` when ledgering outcomes. Like provider pricing, these must
be researched (web search), never written from memory, and date-stamped in
`notes`. If the supervisor runs on a flat-rate plan, record the API list price
for the same model anyway: it is the honest market value of the tokens
delegation avoids consuming from the plan's quota.

The cache rates are optional but matter for measured self-usage
(`self_usage.py`): session transcripts are dominated by cache reads, which
cost ~10x less than fresh input — pricing them at the input rate would wildly
overstate self-cost. When absent, `self_usage.py` assumes read = input/10 and
write = input*1.25 and says so in its output.

### One adapter, many providers

The `opencode` adapter is deliberately reusable: create one registry entry per
provider you want routable (deepseek, qwen, kimi, a local LM Studio model...),
each with its own `default_model`, cost, and trust level. They share the
launch mechanism but route independently. Provider credentials and local
endpoints are configured in OpenCode itself (`opencode auth login`,
`opencode.json`), not in this registry.

## Adapter contract (extending the fleet)

An adapter is a bash file at `scripts/adapters/<name>.sh` defining:

```bash
ADAPTER_BIN="..."              # binary checked at preflight
ADAPTER_EVENT_FORMAT="..."     # parse_events.py format key
ADAPTER_SUPPORTS_RESUME="yes|no"
ADAPTER_RATE_PATTERNS='...'    # case-insensitive extended-grep, rate/usage limits
ADAPTER_AUTH_PATTERNS='...'    # same, auth failures

# Must set global array CMD and CMD_STDIN=yes|no.
# If CMD_STDIN=yes, the dispatcher pipes the brief file on stdin;
# if no, embed the brief in CMD yourself (read "$5").
adapter_build_cmd() {  # MODEL EFFORT WORKDIR RESUME BRIEF_PATH
  ...
}
```

Requirements for a well-behaved adapter: the launched command must run fully
unattended (no interactive prompts), write parseable output to stdout, exit
non-zero on failure, and never commit. If the new CLI's output format isn't
shaped like an existing format (`codex`, `opencode`, `gemini`, `claude`,
`ndjson`, `grok`, `text`), add a format function to
`parse_events.py` implementing the six fields (`session`, `final`, `usage`,
`last_event`, `errors`, `completed`) — tolerant parsing, empty-on-missing.

Then add a registry entry with `"adapter": "<name>"`. The dispatcher, status
classification, cooldowns, concurrency, and ledger all work unchanged.

## Live adapter contract

A live adapter is a Python **driver** in `scripts/fleetlib/drivers/` (today:
`codex.py`, `grok.py`, `antigravity.py`) instead of a bash file, selected by the registry
entry's `adapter` plus `"live": true`. The pilot (`fleetlib/pilot.py`) owns
everything harness-neutral (state, the message bus, delivery rules, loop
guards, caps, idle timeout); a driver only speaks one vendor's protocol. The
contract is `drivers/base.py`'s `Driver` protocol:

| Method | Meaning |
|---|---|
| `open()` | Open (or resume) one vendor session; returns session id, `mode` (`shared` = visible in the vendor app, `private` = a fallback; Antigravity is always `private`) and a human `watch_hint`. Never sends the brief. |
| `start_turn(text, model?, effort?)` | Start a turn while none runs; returns its id. A model or effort given here also applies to later turns. |
| `steer(text)` | Add text to the running turn. Returns False when no turn runs or it ended underneath, and the pilot re-decides the message. |
| `interrupt()` | End the current turn; the session stays open. |
| `set_model(model, effort)` | Use these from the next turn on; False when the harness cannot change them. |
| `close()`, `running`, `alive` | Idempotent shutdown, and liveness. |

Failures of a call raise `DriverError(kind=rate|auth|other)`; failures during a
turn arrive as `error` events. Drivers never print to stdout.

**Events.** A driver reports what the harness says through the `emit` callable it
is built with, into `.fleet-runs/<task>/events.jsonl`: `session`, `turn_started`,
`agent_message`, `tool`, `usage`, `turn_completed`, `user_turn` (a turn the
driver did not start: someone typed into the session), `error` and `system`
(`drivers/base.py` lists the data fields of each). The normalized events are read by
`parse_events.py`'s `fleet` format, so the one-shot tooling (`fleet-status.sh`,
usage, final message) reads live tasks too.

**Worker identity.** The driver launches the vendor session with the worker's
environment (`worker_env`: `FLEET_ROLE=worker`, `FLEET_AGENT`, `FLEET_SUPERVISOR`,
`FLEET_BUS`; the supervisor's `CLAUDE*` variables except `CLAUDE_CONFIG_DIR`, and
`ORCA_*`, are dropped) and injects the fleet MCP server into that one session, so
the worker gets the four messaging tools and nothing that can start, stop or
steer workers.

**Findings.** What each vendor protocol actually does (daemon and proxy on
Windows, leader mode, queued mid-turn prompts, per-model efforts, environment
inheritance) is recorded, with fixtures, in
`docs/superpowers/specs/2026-12-09-live-fleet-spike-findings.md`; the design is in
`docs/superpowers/specs/2026-12-09-live-fleet-design.md`. Antigravity's (`agy acp`: thought
levels per model, steering by a second prompt, why a running worker can't be joined)
are in `docs/superpowers/specs/2026-12-16-antigravity-live-spike-findings.md`, and its
design in `docs/superpowers/specs/2026-12-16-antigravity-live-design.md`. Read the findings
before writing a driver for another harness.
