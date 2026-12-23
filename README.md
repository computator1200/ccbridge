<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg"><img alt="ccbridge: steerable Claude Code and Codex sessions over MCP" src="docs/assets/banner-light.svg" width="100%"></picture></p>

<p align="center">
  <a href="https://github.com/computator1200/ccbridge/actions/workflows/ci.yml"><img src="https://github.com/computator1200/ccbridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/computator1200/ccbridge" alt="License"></a>
  <a href="https://github.com/computator1200/ccbridge/releases"><img src="https://img.shields.io/github/v/release/computator1200/ccbridge" alt="Release"></a>
</p>

[How it works](#how-it-works) · [Features](#features) · [Quickstart](#quickstart) · [Codex backend](#codex-backend) · [Providers](#providers-optional) · [Configuration](#configuration) · [Security](#security) · [Running as a service](#running-as-a-service)

ccbridge lets an external agent or harness use Claude Code or Codex: any MCP client, agent framework, orchestrator or script can start a task, steer it mid-turn, send follow-ups, interrupt it, resume it later and collect the result, without holding one long blocking request open.

A small daemon keeps each session alive between turns and exposes it over MCP and HTTP. Callers get a session id and a cursor over a numbered event log, so waiting is bounded and repeatable instead of one request that has to outlive a long task.

## How it works

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/overview-dark.svg"><img alt="An MCP client and the ccb CLI reach the ccbridge daemon, which runs Claude Code sessions against the Anthropic API or a compatible endpoint, and Codex sessions against the OpenAI API" src="docs/diagrams/overview-light.svg"></picture>

A `claude` session is one `claude -p --input-format stream-json --output-format stream-json` process. The daemon writes user messages to its stdin and parses the JSON lines on stdout; assistant text, tool calls, tool results and turn results become events on the session.

A `codex` session is one `codex app-server` process, driven over stdio JSON-RPC with `thread/start` (or `thread/resume`), `turn/start`, `turn/steer` and `turn/interrupt`. app-server notifications are mapped to the same events.

- **Async by design.** Waiting MCP calls (`cc_start`, `cc_wait`, `cc_send`) return after at most `wait_seconds` (capped at 240 s) with a digest and a `next_since` cursor; poll `cc_wait` for only the new events. Nothing depends on one long-held HTTP request.
- **Steering.** On `claude`, a message sent while a turn is running is written to stdin and injected at the next tool step. On `codex`, it is sent as `turn/steer` and folded into the running turn. A message sent while idle starts a follow-up turn in the same conversation on either backend.
- **Sessions outlive processes.** Idle processes are closed after `idle_ttl_s` (default 1200 s) and resumed on the next message: `--resume <session id>` for Claude Code, `thread/resume` for Codex.

**MCP tools:** `cc_start` · `cc_wait` · `cc_send` · `cc_interrupt` · `cc_result` · `cc_list` · `cc_stop` · `cc_usage`

**REST:** `POST /api/start`, `/api/send`, `/api/interrupt`, `/api/stop`, `/api/probe`, `/api/model`; `GET /api/wait`, `/api/list`, `/api/usage`, `/api/models`; `GET /health` (no token).

## Features

| Feature | What it does |
|---|---|
| Long-lived sessions | One agent process per session (Claude Code or Codex), kept alive across turns; idle-close and resume make this invisible to callers. |
| Steering | `cc_send` / `ccb send` mid-turn reaches the model at the next tool step (`claude`) or via `turn/steer` (`codex`) instead of starting a second turn. |
| Follow-ups | The same call on an idle or stopped session starts a new turn in the same conversation, respawning it if needed. |
| Interrupt and stop | `cc_interrupt` is like pressing Esc; `cc_stop` closes the process but keeps the conversation for a later message. |
| Bounded waits | Every wait returns within `wait_seconds`; the turn keeps running in the daemon. |
| Event cursor | Numbered events and a `next_since` cursor, so a poller only receives new events. |
| Concurrency caps | Per-backend limit on simultaneously working sessions (`max_concurrent`). |
| Providers (optional) | Point the Claude Code harness at any Anthropic-compatible endpoint; see [Providers](#providers-optional). |
| Codex backend | `-b codex` / `backend="codex"` drives the Codex CLI (`codex app-server`) with the host's Codex login and GPT models; see [Codex backend](#codex-backend). |
| Rooms | `ccb room run` puts several models in a group chat on one task: independent openings, then discussion, then one answer. The agent that opens the room can take a seat in it and bring in the others as support; see [Rooms](docs/Rooms.md). |
| Model switching | `ccb model set` probes the model, saves to `config.json`, applies to the next session without a restart. |
| Fallback models | `fallback_models` is passed as `--fallback-model`; a `FALLBACK` event is logged if another model served the turn. Codex has no fallback list and reroutes models itself. |
| Usage guard | Refuse new sessions above weekly/session caps: per provider from a page you configure, and for Codex from the plan's own rate limits. |
| Persistence | `data/sessions/<id>/` keeps `meta.json`, `events.jsonl` and the raw `raw.jsonl` stream. |
| Auth | Bearer token required on `/mcp/` and `/api/*`; the daemon refuses to start without one. |

## Quickstart

Requirements: Python 3.10+ and the Claude Code CLI installed and logged in on the same machine, under the account the daemon runs as. For the `codex` backend, the Codex CLI must be installed and logged in there as well.

```bash
pip install git+https://github.com/computator1200/ccbridge
```

This installs `ccbridge` (the daemon) and `ccb` (the client). The daemon reads `.env` and `config.json` from `$CCBRIDGE_HOME`, else the source checkout it runs from, else `~/.ccbridge`, which is the location for a plain pip install.

```bash
cp .env.example .env        # in a checkout
# pip install without a checkout: put the same keys in ~/.ccbridge/.env

# Required: shared bearer token. Generate one with:
python -c "import secrets;print(secrets.token_urlsafe(32))"
# then set CCBRIDGE_TOKEN=<that value> in .env
```

The daemon refuses to start if `CCBRIDGE_TOKEN` is empty.

```bash
ccbridge                                  # binds 0.0.0.0:9012 by default

# or, recommended, loopback only (on Windows set it in the environment):
export CCBRIDGE_HOST=127.0.0.1
ccbridge

curl -s http://127.0.0.1:9012/health      # {"ok":true,"sessions":0}
```

Start a session from the CLI:

```bash
ccb run 'summarize the files in this directory'          # claude backend (the default)
ccb run -b claude 'find the failing test and fix it'    # same thing, explicit
ccb run -b codex 'find the failing test and fix it'     # Codex CLI login, GPT models
```

`ccb run` blocks until the turn finishes and prints the final reply; if it times out it prints the session id so you can `ccb wait <id>`. Other subcommands: `ccb start`, `wait`, `send`, `tail`, `result`, `interrupt`, `stop`, `list`, `usage`, `models`, `model`.

To drive it from an agent instead, connect an MCP client to `http://127.0.0.1:9012/mcp/` with the token as a bearer header:

```json
{
  "mcpServers": {
    "ccbridge": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:9012/mcp/",
      "headers": { "Authorization": "Bearer YOUR_CCBRIDGE_TOKEN" }
    }
  }
}
```

The key names above follow the common `mcpServers` convention; adjust them to your client's format. A typical loop is `cc_start` → `cc_wait(since=next_since)` while state is `working` → `cc_result` at the end, with `cc_send` at any point to steer. See [Agent integration](docs/Agent-Integration.md).

## Codex backend

`backend="codex"` (or `-b codex`) runs the OpenAI Codex CLI instead of Claude Code, using the Codex login of the account the daemon runs as: a ChatGPT plan or an OpenAI API key. Requirements: the Codex CLI installed and logged in on the same machine, under that account. `openai` is accepted as an alias for `codex`.

- The session process is `codex app-server`, spoken to over stdio JSON-RPC. Each session is one Codex thread: `thread/start` for a new session, `thread/resume` after the idle reaper closed the process. A `cc_send` while a turn runs becomes `turn/steer` and is folded into that turn; if the turn already ended, the message starts a new turn. `cc_interrupt` sends `turn/interrupt`, and the result line carries status `interrupted`.
- Sessions run unattended: `approval_policy` is `never` and the sandbox is `danger-full-access` by default, both configurable in the `codex` block. Approval requests that still arrive are auto-approved, questions for a user get an empty answer, and MCP elicitations are declined.
- The model comes from `codex.default_model` in `config.json`; empty means the model selected in the user's own Codex `config.toml`. `ccb models --provider codex` lists what the login offers, and `ccb model set NAME --provider codex` sets the default (checked against that list unless `--no-probe`). Codex has no fallback list; if Codex reroutes a model, the session logs a `FALLBACK` event.
- `--effort` is passed per turn as the Codex reasoning effort (`low`, `medium`, `high`, `xhigh`).
- The usage guard reads the plan's rate limits from app-server. `session` is the short window (5 h on ChatGPT plans) and `weekly` the long one. New or resumed sessions are refused at `usage_weekly_max_pct` (default 90), at `usage_session_max_pct` (default 95), or when the plan reports a limit reached; `force` overrides. `cc_usage` and `ccb usage --provider codex` show the numbers, and live sessions refresh the cached figures as the plan reports them.
- `codex.home` sets `CODEX_HOME` for sessions. A service account (Windows `LocalSystem`, a systemd unit) has a different profile folder, so set it explicitly or Codex will not find its login. Empty inherits `$CODEX_HOME`, else `~/.codex`.

All `codex` keys are listed under [Configuration](#configuration).

## Providers (optional)

By default a session uses the local Claude Code login. A session can instead be pointed at any Anthropic-compatible endpoint by defining a provider in `config.json` under `providers`. Claude Code is then started with `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` set from that entry, so the same steering, interrupts, idle reaping and `--resume` apply unchanged.

```json
{
  "providers": {
    "acme": {
      "base_url": "https://api.example.com",
      "api_key_env": "ACME_API_KEY",
      "default_model": "acme-large-1",
      "fallback_models": ["acme-small-1"],
      "models_path": "/v1/models",
      "bare": true
    }
  },
  "max_concurrent": { "claude": 3, "acme": 3 }
}
```

The provider name becomes a backend name: `ccb run -b acme ...`, `cc_start(backend="acme", ...)`, or `"backend": "acme"` on `/api/start`. `ACME_API_KEY` is read from the environment or `.env`; put it there, not in `config.json`. Provider sessions default to `--bare` (no hooks, plugins, user MCP servers or `CLAUDE.md`); pass `--full` or `"bare": false` to load the full environment. A provider entry named `claude` or `codex` is ignored, because those names are the built-in backends.

The endpoint must serve the Anthropic Messages API. `ccb model probe --provider acme MODEL` checks that a model answers and emits a tool call before you rely on it. If the endpoint offers a model list, set `models_path`; `ccb models --provider acme` reads it and accepts either `{"data":[{"id"}]}` or `{"models":[{"name"}]}`. See [Providers](docs/Providers.md).

## Configuration

`config.json` is optional; the built-in defaults are shown below.

| Key | Default | Meaning |
|---|---|---|
| `claude_exe` | `""` | Claude Code executable. Empty = auto-detect: config value → `PATH` → `~/.local/bin/claude(.exe)` → `claude`. |
| `default_cwd` | `<home>/ccbridge-work` | Working directory for new sessions when the caller does not pass one. |
| `idle_ttl_s` | `1200` | Close an idle session process after this many seconds; it resumes on the next message. |
| `max_events_kept` | `4000` | Recent events kept in memory per session (all events are still appended to `events.jsonl`). |
| `max_concurrent` | `{"claude": 3, "codex": 3, "*": 3}` | Maximum simultaneously working sessions per backend; `"*"` is the default for any provider. |
| `cli_default_backend` | `"claude"` | Default `-b` for the `ccb` CLI. `CCB_BACKEND` overrides it. |
| `providers` | `{}` | Named Anthropic-compatible endpoints; empty means the `claude` backend only. A `claude` or `codex` entry is ignored. |
| `codex` | see below | Settings for the `codex` backend. |

Keys in the `codex` block:

| Key | Default | Meaning |
|---|---|---|
| `exe` | `""` | Codex executable. Empty = `codex` on `PATH`. |
| `command` | absent | Optional argv list that replaces `exe`, for wrappers and tests. |
| `home` | `""` | `CODEX_HOME` for sessions. Empty inherits `$CODEX_HOME`, else `~/.codex`. Set it when the daemon runs as a service account with a different profile folder. |
| `default_model` | `""` | Model for new codex sessions. Empty uses the model selected in the user's Codex `config.toml`. |
| `sandbox` | `"danger-full-access"` | Sandbox passed to the thread: `read-only`, `workspace-write` or `danger-full-access`. |
| `approval_policy` | `"never"` | Approval policy passed to the thread. `never` keeps sessions unattended. |
| `usage_weekly_max_pct` | `90.0` | Refuse new or resumed sessions at or above this weekly usage. |
| `usage_session_max_pct` | `95.0` | Refuse new or resumed sessions at or above this short-window usage. |

Each `providers.<name>` entry:

| Key | Default | Meaning |
|---|---|---|
| `base_url` | required | Endpoint base URL, exported as `ANTHROPIC_BASE_URL`. |
| `api_key_env` | `""` | Name of the environment or `.env` variable whose value is exported as `ANTHROPIC_AUTH_TOKEN`. |
| `default_model` | `""` | Model used when a session does not pass one. |
| `fallback_models` | `[]` | Passed as `--fallback-model` (minus the session's own model); a `FALLBACK` event is logged when used. |
| `models_path` | `/v1/models` | Path used for listing models. |
| `usage_url` | `""` | Optional HTML page showing `Session usage N% used` and `Weekly usage N% used`. Empty disables the guard. |
| `usage_weekly_max_pct` | `80` | Refuse new sessions for this provider at or above this weekly usage. |
| `usage_session_max_pct` | `90` | Refuse new sessions for this provider at or above this session usage. |
| `bare` | `true` | Provider sessions default to `--bare`. |

Environment:

| Variable | Default | Meaning |
|---|---|---|
| `CCBRIDGE_TOKEN` | *(required)* | Bearer token for `/api/*` and `/mcp/`. The daemon will not start without it. |
| `CCBRIDGE_HOST` | `0.0.0.0` | Bind address. |
| `CCBRIDGE_PORT` | `9012` | Bind port. |
| `CCBRIDGE_HOME` | auto | Directory holding `.env`, `config.json` and `data/`. |
| `CCBRIDGE_URL` | `http://127.0.0.1:9012` | Daemon URL used by the `ccb` CLI. |
| `CCB_BACKEND` | `cli_default_backend` | Overrides the CLI's default backend. |
| `CCB_REQUESTER` | `an agent using the ccb CLI` | Name of the caller in the session's system prompt (read by `ccb`). |

`CCBRIDGE_TOKEN` and provider keys named by `api_key_env` can be set in the environment or in `.env`; the other variables are read from the process environment.

## Security

Claude Code sessions run with `--permission-mode bypassPermissions` (and `AskUserQuestion` disabled); codex sessions run with `approval_policy` `never` and the `danger-full-access` sandbox. Either way, **anyone with `CCBRIDGE_TOKEN` can run arbitrary commands, read and write files, and reach the network as the user running the daemon.** Treat the token like shell access to that account.

- Bind to `127.0.0.1` or a private network (WireGuard, Tailscale, a LAN you control). The default is `0.0.0.0:9012`; restrict it with `CCBRIDGE_HOST` and a firewall. Do not expose it to the internet.
- Only `/health` is unauthenticated. Everything else requires `Authorization: Bearer <token>`; the daemon refuses to start without a token, and the comparison is constant-time.
- Run the daemon as a dedicated, unprivileged user; it has no sandbox beyond Claude Code's permission mode or the Codex sandbox setting.
- Generate a long random token, keep `.env` out of git (it is gitignored), and rotate the token if it leaks. A provider API key named by `api_key_env` is also visible to the child processes it spawns.
- DNS-rebinding protection is disabled on the MCP transport; the bearer token is the access boundary. Terminate TLS or use a VPN if traffic crosses an untrusted network.

## Running as a service

Linux, systemd user unit:

```ini
# ~/.config/systemd/user/ccbridge.service
[Unit]
Description=ccbridge daemon
After=network-online.target

[Service]
ExecStart=%h/.local/bin/ccbridge
Environment=CCBRIDGE_HOST=127.0.0.1
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now ccbridge
loginctl enable-linger "$USER"    # start at boot without a login session
```

Adjust `ExecStart` if pip installed `ccbridge` somewhere else; the token and `config.json` are read from `~/.ccbridge` (or `CCBRIDGE_HOME`).

Windows, NSSM:

```bat
nssm install CCBridge "C:\path\to\python.exe" -m ccbridge
nssm set CCBridge AppDirectory "C:\ccbridge"
nssm set CCBridge AppEnvironmentExtra CCBRIDGE_HOME=C:\ccbridge
nssm set CCBridge AppRotateOnline 0
nssm start CCBridge
```

Put `CCBRIDGE_TOKEN` in `C:\ccbridge\.env`. The bind address still defaults to `0.0.0.0`; add `CCBRIDGE_HOST=127.0.0.1` to `AppEnvironmentExtra` (for example with `nssm edit CCBridge`) to keep it on loopback. `AppRotateOnline 0` avoids an NSSM stop hang when online log rotation is enabled.

## Status

Early (0.3.0), working, tested locally: 159 pytest tests pass. Windows 11 is the tested platform; Linux and macOS should work but have not been exercised. Expect config and API changes before 1.0.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 computator1200.
