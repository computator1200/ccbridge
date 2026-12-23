# Configuration

## Where files live: `CCBRIDGE_HOME`

The daemon keeps `.env`, `config.json` and `data/` in one directory, resolved in this order:

1. `$CCBRIDGE_HOME`, if set (expanded and made absolute).
2. The source checkout, when running from one: the parent of the `ccbridge` package, if it contains `pyproject.toml`.
3. `~/.ccbridge` (used for a plain `pip install`).

The directory is created if missing, as is `data/sessions/`.

```
<CCBRIDGE_HOME>/
  .env                 secrets (never commit)
  config.json          tunables (optional; built-in defaults apply)
  data/sessions/<id>/  meta.json, events.jsonl, raw.jsonl per session
```

## `.env`

A plain `KEY=VALUE` file, one per line. Lines starting with `#` are ignored; surrounding whitespace and double quotes are stripped; values are not expanded. Both the daemon and `ccb` read it.

| Key | Required | Meaning |
|---|---|---|
| `CCBRIDGE_TOKEN` | yes | Shared bearer token for the REST API and the MCP endpoint. The server refuses to start without it. |
| provider key variables | only for providers | One variable per provider, named by that provider's `api_key_env`. Exported to the session as `ANTHROPIC_AUTH_TOKEN`. |

The `codex` backend uses the Codex CLI login (a ChatGPT plan or an API key stored by the Codex CLI itself), so it needs no entry here.

```bash
# .env
CCBRIDGE_TOKEN=

# Example: for a provider whose api_key_env is ACME_API_KEY
# ACME_API_KEY=
```

Generate a token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

`CCBRIDGE_TOKEN` is read once at startup. After changing it, restart the daemon and update every client. Provider keys are re-read whenever a session is spawned, so a change applies to the next session.

## Process environment variables

These are read from the real environment (not `.env`):

| Variable | Default | Used by | Meaning |
|---|---|---|---|
| `CCBRIDGE_HOME` | see above | both | Home directory for config, secrets and data. |
| `CCBRIDGE_HOST` | `0.0.0.0` | daemon | Bind address. Use `127.0.0.1` for local-only access. |
| `CCBRIDGE_PORT` | `9012` | daemon | Listen port. |
| `CCBRIDGE_URL` | `http://127.0.0.1:9012` | `ccb` | Daemon URL the CLI talks to. |
| `CCB_BACKEND` | `cli_default_backend` | `ccb` | Overrides the CLI's default backend for one shell. |
| `CCB_REQUESTER` | `an agent using the ccb CLI` | `ccb` | Name of the caller in the session's system prompt. MCP starts report `MCP client`. |

`CCBRIDGE_TOKEN` and the provider key variables named by `api_key_env` are also accepted from the environment, which is convenient for containers and CI.

## `config.json`

Optional. Missing keys fall back to the built-in defaults below; an unreadable or invalid file is ignored and the defaults are used. The only writer is the model-change path (`ccb model set` / `POST /api/model`); it preserves the other keys.

| Key | Default | Meaning |
|---|---|---|
| `claude_exe` | `""` | Path to the Claude Code executable. Empty means auto-detect: the `PATH` lookup for `claude`, then `~/.local/bin/claude` or `~/.local/bin/claude.exe`, then the bare name `claude`. Set it explicitly when several installs exist or the self-updater moved the binary. |
| `default_cwd` | `~/ccbridge-work` | Working directory for sessions started without `cwd`. Created if missing. |
| `idle_ttl_s` | `1200` | Close an idle session process after this many seconds without activity. The reaper checks every 30 seconds, so closure happens within about 30 seconds of the deadline. The conversation resumes on the next message. |
| `max_events_kept` | `4000` | Events kept in memory per session. Older events stay in `events.jsonl` but are no longer served by the API and MCP digest. |
| `max_concurrent` | `{"claude": 3, "codex": 3, "*": 3}` | Maximum simultaneously working sessions per backend. Counted by live process in `starting` or `working`. `"*"` is the default for any provider name. |
| `cli_default_backend` | `"claude"` | Default `-b` value for the `ccb` CLI. `CCB_BACKEND` overrides it. `codex` and provider names are accepted. |
| `providers` | `{}` | Named Anthropic-compatible endpoints. Empty means the `claude` backend only. A `claude` or `codex` entry is ignored. |
| `codex` | see [`codex`](#codex) | Settings for the `codex` backend. |

### `providers`

Each key under `providers` is a backend name. The value:

| Key | Default | Meaning |
|---|---|---|
| `base_url` | required | Endpoint base URL, exported to the session as `ANTHROPIC_BASE_URL`. |
| `api_key_env` | `""` | Name of the environment or `.env` variable whose value is exported as `ANTHROPIC_AUTH_TOKEN`. The key itself is never stored in `config.json`. |
| `default_model` | `""` | Model used when a session does not pass one. |
| `fallback_models` | `[]` | Passed as `--fallback-model`, in order, minus the session's own model. A `FALLBACK` event is logged when another model served the turn. |
| `models_path` | `/v1/models` | Path appended to `base_url` for listing models. Parses `{"data":[{"id"}]}` or `{"models":[{"name"}]}`. |
| `usage_url` | `""` | HTML page showing `Session usage N% used` and `Weekly usage N% used`. Empty disables the guard for this provider. |
| `usage_weekly_max_pct` | `80` | Refuse new sessions for this provider at or above this weekly usage. |
| `usage_session_max_pct` | `90` | Refuse new sessions for this provider at or above this session usage. |
| `bare` | `true` | Provider sessions start with `--bare` unless this is `false`. |

### `codex`

Settings for the `codex` backend, which drives the Codex CLI (`codex app-server`) over stdio JSON-RPC. The model comes from the session, or from `default_model` here, or from the user's Codex `config.toml`, in that order. `openai` is accepted as an alias for the `codex` backend name, and a `providers` entry named `codex` is ignored.

| Key | Default | Meaning |
|---|---|---|
| `exe` | `""` | Codex executable. Empty auto-detects `codex` on `PATH`. Set it when several installs exist or the binary lives somewhere unusual. |
| `command` | absent | Optional argv list that replaces `exe`, for wrappers and tests. |
| `home` | `""` | `CODEX_HOME` for codex sessions. Empty inherits `$CODEX_HOME`, else `~/.codex`. A service account (Windows `LocalSystem`, a systemd unit) has a different profile folder, so set this explicitly or Codex will not find its login. |
| `default_model` | `""` | Model for new codex sessions. Empty uses the model selected in the user's Codex `config.toml`. Change it with `ccb model set NAME --provider codex` or `POST /api/model`. |
| `sandbox` | `"danger-full-access"` | Sandbox passed to every thread: `read-only`, `workspace-write` or `danger-full-access`. |
| `approval_policy` | `"never"` | Approval policy passed to every thread. `never` keeps sessions unattended; approvals that still arrive are accepted automatically. |
| `usage_weekly_max_pct` | `90.0` | Refuse new or resumed codex sessions at or above this long-window usage. |
| `usage_session_max_pct` | `95.0` | Refuse new or resumed codex sessions at or above this short-window usage (5 h on ChatGPT plans). A plan that reports a limit reached is refused regardless of these caps. `force` on start overrides. |

Example:

```json
{
 "claude_exe": "",
 "default_cwd": "/srv/ccbridge-work",
 "idle_ttl_s": 1200,
 "max_events_kept": 4000,
 "max_concurrent": {"claude": 3, "codex": 3, "*": 3},
 "cli_default_backend": "claude",
 "codex": {
  "exe": "",
  "home": "",
  "default_model": "",
  "sandbox": "danger-full-access",
  "approval_policy": "never",
  "usage_weekly_max_pct": 90.0,
  "usage_session_max_pct": 95.0
 },
 "providers": {
  "acme": {
   "base_url": "https://api.example.com",
   "api_key_env": "ACME_API_KEY",
   "default_model": "acme-large-1",
   "fallback_models": ["acme-small-1"],
   "models_path": "/v1/models",
   "usage_url": "",
   "usage_weekly_max_pct": 80,
   "usage_session_max_pct": 90,
   "bare": true
  }
 }
}
```

Full detail on provider behaviour is in [Providers](Providers.md).

The `room` block is described in [Rooms](Rooms.md#limits).

## What reloads without a restart

- `config.json` is re-read on every `start`, whenever the usage guard runs (which includes a respawn of a provider or codex session), and by the model and usage endpoints. Model switches, fallback lists, provider entries, the `codex` block, usage caps, concurrency, the idle TTL and `default_cwd` therefore apply to new work without restarting.
- `.env` values are read at startup; a provider key named by `api_key_env` is read again at spawn. `CCBRIDGE_HOME`, `CCBRIDGE_HOST` and `CCBRIDGE_PORT` are read at startup only. Restart after changing them.

## Sessions and their environment

Sessions inherit the daemon's environment with the inherited Anthropic endpoint/auth/model variables, `CLAUDECODE` and `CLAUDE_CODE_ENTRYPOINT` removed. A provider session then sets its own values (see [Providers](Providers.md#what-the-session-gets)); a codex session gets `CODEX_HOME` from `codex.home`, the inherited variable, or `~/.codex`, in that order. This means the daemon must run under the account that is logged in to Claude Code (and to Codex, for the `codex` backend), with a usable `HOME`/`USERPROFILE` and a `PATH` that finds Python, git and the agent CLIs. Details in [Running as a service](Running-as-a-Service.md).

## See also

- [CLI](CLI.md) for `ccb model`, `ccb models` and `ccb usage`, the commands that read and change this configuration.
- [Providers](Providers.md) for the usage guard and model probing.
- [Running as a service](Running-as-a-Service.md) for service accounts and the `codex.home` setting.
