# Changelog

All notable changes to ccbridge are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html); while the
project is 0.x, minor releases may change behaviour.

## [0.1.0] - 2026-12-12

First public release: a daemon that lets an external agent or harness use Claude Code.
Each session is one long-lived Claude Code process, exposed as MCP tools and a REST API,
and a caller can start a task, steer it mid-turn, send follow-ups, interrupt it, resume it
and collect the result without holding one long blocking request open.

### Added

**Sessions**

- A `Session` wraps one `claude -p --input-format stream-json --output-format stream-json`
  process; one process per session, spoken to over stdin/stdout.
- Steering: a message written while a turn is running is injected by Claude Code at the
  next tool boundary. The same message written while the session is idle starts a
  follow-up turn in the same conversation.
- Idle sessions are closed after `idle_ttl_s` (default 1200 s) by a background reaper and
  resumed transparently with `--resume <claude_session_id>` on the next message.
- Interrupt sends `{"type":"control_request","request":{"subtype":"interrupt"}}`, the
  session stays open for further messages.
- `stop` interrupts a working turn, then closes the process; the conversation is kept and
  resumable.
- Per-session event log (`system`, `text`, `tool`, `tool_result`, `user` with a steer flag,
  `result`, `stderr`, `stdout`, `exit`) kept in memory up to `max_events_kept` (default
  4000) and appended to `data/sessions/<id>/events.jsonl`, with raw CLI output in
  `raw.jsonl` and a `meta.json` snapshot.
- Monotonic sequence numbers with a `next_since` cursor, so pollers only receive new
  events; a snapshot renders as a compact digest (tool calls, results, final reply).
- Session lookup by full id, unique id prefix, or a substring of the title.
- Sessions are reloaded from disk when the daemon starts, in state `stopped` (resumable).
- Reported per-turn cost is accumulated into `total_cost_usd` per session.

**MCP server** (streamable HTTP at `/mcp/`, stateless, JSON responses)

- Tools `cc_start`, `cc_wait`, `cc_send`, `cc_interrupt`, `cc_result`, `cc_list`,
  `cc_stop`, `cc_usage`.
- `cc_start`/`cc_wait` return after at most `wait_seconds`, clipped to 240 s so calls stay
  under common client tool timeouts; work continues in the daemon.
- A short system prompt is appended telling the session it is driven by another agent,
  that `AskUserQuestion` is unavailable, that mid-task messages are steering, and to end
  each turn with what changed and what is unverified. `AskUserQuestion` is also passed to
  `--disallowedTools`.

**REST API and `ccb` CLI**

- REST: `POST /api/start`, `POST /api/send`, `GET /api/wait`, `GET /api/list`,
  `GET /api/usage`, `GET /api/models`, `POST /api/probe`, `POST /api/model`,
  `POST /api/{interrupt,stop}`, and an unauthenticated `GET /health`.
- `ccb` commands: `run`, `start`, `wait`, `send`, `tail`, `result`, `interrupt`, `stop`,
  `list`, `usage`, `model [show|set|probe]`, `models`.
- `ccb run` blocks until the turn ends and prints the final reply; on timeout it prints
  the session id so the turn can be picked up with `ccb wait`. `--progress` streams the
  digest to stderr.
- `ccb` defaults to `http://127.0.0.1:9012` (override with `CCBRIDGE_URL`) and to the
  backend named by `cli_default_backend` (`claude`). `CCB_BACKEND` overrides the default.
- `ccb model`, `ccb model set NAME [--fallbacks a,b]`, `ccb model probe NAME` and
  `ccb models` read and write `config.json`; changes take effect without a restart.
  `set` probes the model for tool-calling first.

**Providers**

- A session's backend is `claude` (the host's Claude Code login, its usual settings, hooks
  and MCP servers, default model is Claude Code's own) or the name of a provider under
  `providers` in `config.json`.
- A provider entry sets `base_url` (exported as `ANTHROPIC_BASE_URL`), `api_key_env` (the
  variable whose value becomes `ANTHROPIC_AUTH_TOKEN`), `default_model`,
  `fallback_models`, `models_path`, `usage_url`, `usage_weekly_max_pct`,
  `usage_session_max_pct` and `bare`.
- Every Claude model alias (`ANTHROPIC_DEFAULT_*`, small/fast, subagent model) is pinned to
  the session model, and `ANTHROPIC_API_KEY` is cleared along with inherited
  `ANTHROPIC_*`/`CLAUDECODE*` variables before spawning.
- Provider sessions default to `--bare` (no hooks, plugins, user MCP servers or
  `CLAUDE.md`); `ccb run --full` or `"bare": false` in the API loads the full environment.
- `fallback_models` (minus the model already in use) are passed as `--fallback-model`, and
  when a turn is served by a different model a `FALLBACK` event is logged.
- `ccb model set --provider NAME MODEL`, `ccb models --provider NAME` and
  `ccb usage [--provider NAME]` probe, list and inspect a provider, as do the
  matching REST parameters.

**Usage guard** (optional, enabled per provider by setting `usage_url`)

- Parses `Session usage N% used` and `Weekly usage N% used` from the configured HTML page,
  cached for 120 s, with the snapshot age read from `id="snap" data-time="..."`.
- Refuses new sessions for that provider at or above `usage_weekly_max_pct` (default 80)
  or `usage_session_max_pct` (default 90). `force=true` on start (`ccb run/start --force`)
  bypasses the check for that session; a `send` that respawns a stopped provider session
  is still checked and has no force option.
- If the page is unreachable or unparseable the guard reports "usage unknown" and allows
  sessions, rather than blocking on a parse failure.
- The guard never applies to `claude` sessions.

**Operations**

- Bearer-token auth (`CCBRIDGE_TOKEN`) on the MCP endpoint and every `/api/*` route,
  compared with `secrets.compare_digest`; the daemon refuses to start when the token is
  empty. `/health` is open.
- Per-backend concurrency caps from `max_concurrent` (default `{"claude": 3, "*": 3}`),
  counted on live processes.
- Claude Code executable auto-detection: `claude_exe` in config, then `PATH`, then
  `~/.local/bin/claude(.exe)`, then the bare name.
- Home directory resolution: `$CCBRIDGE_HOME`, else the source checkout, else
  `~/.ccbridge`; `.env` is read from there.
- `config.json` is re-read on each start (and by the usage guard and model endpoints), so
  model, caps and TTLs can change without a restart.
- `python -m ccbridge` and an installed `ccbridge` console script both start the server;
  the bind address comes from `CCBRIDGE_HOST` (default `0.0.0.0`) and `CCBRIDGE_PORT`
  (default 9012).

**Tests and docs**

- 79 pytest tests covering config defaults, executable detection, the usage guard and its
  cache, digest rendering, event handling and turn bookkeeping (including steering and
  fallback), spawn failures, and `/api/wait` input validation. They use no network, no
  secrets and no real `claude` process.

[0.1.0]: https://github.com/computator1200/ccbridge/releases/tag/v0.1.0
