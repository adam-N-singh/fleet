#!/usr/bin/env bash
# Fleet adapter: Google Antigravity CLI (agy, headless print mode).
# Successor to Gemini CLI, which Google retired for free/AI Pro/Ultra
# accounts on 2026-06-18. Requires agy >= 1.1.1: earlier versions read
# stdin even with -p (hangs in subprocesses) and could exit 0 with empty
# output on server-side failures; 1.0.0 also dropped stdout entirely under
# a non-TTY (github.com/google-antigravity/antigravity-cli issue #76).
# Notes (agy 1.5.x; the live-worker driver covers steering and resume):
# - Headless mode is agy -p "<prompt>": ONE plain-text response on stdout
#   at the end of the run. agy 1.5.x also has --output-format json|stream-json
#   (and --input-format stream-json), but this adapter keeps plain text:
#   JSON output would need its own parse_events format, so LAST_EVENT and
#   USAGE stay unavailable and parse_events.py treats the output as text.
# - agy >= 1.1.1 ignores stdin when -p is given, so the brief cannot be
#   piped: it is embedded in the prompt argument (CMD_STDIN=no).
# - -p runs do not surface their conversation id, and -c/--continue resumes
#   the most recent conversation GLOBALLY, which is unsafe with concurrent
#   workers. So this one-shot path has no resume
#   (ADAPTER_SUPPORTS_RESUME=no). agy 1.5.x does have --conversation <id>,
#   but for steering, messaging and resume use a live worker: set
#   "live": true on the provider and fleet drives agy acp, where the
#   conversation id is known (see README "Live workers").
# - --effort passes the thought level (none|low|medium|high|xhigh|max in
#   the CLI help; which values a model takes comes from `fleet inspect
#   antigravity`, and Orchestrator models take none).
# - --dangerously-skip-permissions auto-approves tool calls (the
#   --approval-mode yolo equivalent), which unattended runs require.
#   Optional: FLEET_ANTIGRAVITY_SANDBOX=1 adds --sandbox (terminal
#   restrictions; may block acceptance commands, see README).
# - --print-timeout defaults to 0 (wait for the turn) in agy 1.5.x but was
#   5m earlier; it is set explicitly here to 45m (override with
#   FLEET_ANTIGRAVITY_PRINT_TIMEOUT) so a long coding task is bounded.
# - Free tier is ~20 requests/day; one agentic task can burn several,
#   so keep max_workers low and expect daily-quota rate limits. Paid plans
#   have per-model-group quota (see `fleet inspect antigravity`).
# - agy self-updates; for fleet's own live and inspect processes
#   AGY_CLI_DISABLE_AUTO_UPDATE=true is set. This one-shot path does not set
#   it. On Windows, fleet's live path also finds agy in
#   %LOCALAPPDATA%\agy\bin when PATH doesn't have it yet.

ADAPTER_BIN="agy"
ADAPTER_EVENT_FORMAT="antigravity"
ADAPTER_SUPPORTS_RESUME="no"
ADAPTER_RATE_PATTERNS='(^|[^0-9])429([^0-9]|$)|resource_exhausted|rate limit|rate_limit|too many requests|quota|daily limit|requests per day'
ADAPTER_AUTH_PATTERNS='(^|[^0-9])401([^0-9]|$)|unauthenticated|unauthorized|permission_denied|invalid api key|not signed in|not logged in|credential'

# adapter_build_cmd MODEL EFFORT WORKDIR RESUME BRIEF_PATH
adapter_build_cmd() {
  local model="$1" effort="$2" workdir="$3" resume="$4" brief="$5"
  # effort: passed as --effort below (agy 1.5.x has the flag; an older agy rejects it).
  # workdir: agy operates in the process cwd; the dispatcher cd's there.
  local brief_text
  brief_text="$(cat "$brief")"
  CMD=(agy -p "You are an autonomous coding worker. Complete the task brief below exactly as specified. Follow its constraints and acceptance criteria. Do not commit.

--- TASK BRIEF ---
$brief_text"
       --dangerously-skip-permissions
       --print-timeout "${FLEET_ANTIGRAVITY_PRINT_TIMEOUT:-45m}")
  [[ -n "$model" ]] && CMD+=(--model "$model")
  [[ -n "$effort" ]] && CMD+=(--effort "$effort")
  [[ "${FLEET_ANTIGRAVITY_SANDBOX:-}" == "1" ]] && CMD+=(--sandbox)
  CMD_STDIN="no"
}
