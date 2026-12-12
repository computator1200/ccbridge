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
| `OLLAMA_API_KEY` | only for the `ollama` backend | Ollama Cloud API key. Also used by `ccb models`, `ccb model probe` and their REST equivalents. |

```bash
# .env
OLLAMA_API_KEY=
CCBRIDGE_TOKEN=
```

Generate a token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

`CCBRIDGE_TOKEN` is read once at startup. After changing it, restart the daemon and update every client.

## Process environment variables

These are read from the real environment (not `.env`):

| Variable | Default | Used by | Meaning |
|---|---|---|---|
| `CCBRIDGE_HOME` | see above | both | Home directory for config, secrets and data. |
| `CCBRIDGE_HOST` | `0.0.0.0` | daemon | Bind address. Use `127.0.0.1` for local-only access. |
| `CCBRIDGE_PORT` | `9012` | daemon | Listen port. |
| `CCBRIDGE_URL` | `http://127.0.0.1:9012` | `ccb` | Daemon URL the CLI talks to. |

`CCBRIDGE_TOKEN` and `OLLAMA_API_KEY` are also accepted from the environment, which is convenient for containers and CI.

## `config.json`

Optional. Missing keys fall back to the built-in defaults below; an unreadable or invalid file is ignored and the defaults are used. The only writer is the model-change path (`ccb model set` / `POST /api/model`); it preserves the other keys. `config.example.json` in the repository is a copy-ready template with an extra `_comment` object that is ignored by the code.

| Key | Default | Meaning |
|---|---|---|
| `claude_exe` | `""` | Path to the Claude Code executable. Empty means auto-detect: the `PATH` lookup for `claude`, then `~/.local/bin/claude` or `~/.local/bin/claude.exe`, then the bare name `claude`. Set it explicitly when several installs exist or the self-updater moved the binary. |
| `default_cwd` | `~/ccbridge-work` | Working directory for sessions started without `cwd`. Created if missing. |
| `ollama_base_url` | `https://ollama.com` | Anthropic-compatible endpoint for the `ollama` backend. |
| `ollama_default_model` | `deepseek-v4.1-flash` | Default model for the `ollama` backend, and the model shown by `ccb model`. |
| `ollama_fallback_models` | `["deepseek-v4.1-flash"]` | Models passed as `--fallback-model`, in order, when the default model is unavailable. The current model is skipped. |
| `usage_url` | `""` | HTML page showing `Session usage N% used` and `Weekly usage N% used`. Empty disables the usage guard. |
| `ollama_weekly_max_pct` | `80.0` | Refuse new `ollama` sessions at or above this weekly usage. |
| `ollama_session_max_pct` | `90.0` | Refuse new `ollama` sessions at or above this 5-hour session usage. |
| `max_concurrent` | `{"claude": 3, "ollama": 6}` | Maximum simultaneously working sessions per backend. Counted by live process in `starting` or `working`. |
| `idle_ttl_s` | `1200` | Close an idle session process after this many seconds without activity. The reaper checks every 30 seconds, so closure happens within about 30 seconds of the deadline. The conversation resumes on the next message. |
| `max_events_kept` | `4000` | Events kept in memory per session. Older events stay in `events.jsonl` but are no longer served by the API and MCP digest. |

Example:

```json
{
 "claude_exe": "",
 "default_cwd": "/srv/ccbridge-work",
 "ollama_base_url": "https://ollama.com",
 "ollama_default_model": "deepseek-v4.1-flash",
 "ollama_fallback_models": ["deepseek-v4.1-flash"],
 "usage_url": "",
 "ollama_weekly_max_pct": 80.0,
 "ollama_session_max_pct": 90.0,
 "max_concurrent": {"claude": 3, "ollama": 6},
 "idle_ttl_s": 1200,
 "max_events_kept": 4000
}
```

## What reloads without a restart

- `config.json` is re-read on every `start`, whenever the usage guard runs (which includes a respawn of an `ollama` session), and by `GET /api/models`. Model switches, fallback lists, usage caps, concurrency, the idle TTL and `default_cwd` therefore apply to new work without restarting.
- `.env` (and with it `CCBRIDGE_TOKEN` and `OLLAMA_API_KEY`), `CCBRIDGE_HOME`, `CCBRIDGE_HOST` and `CCBRIDGE_PORT` are read at startup only. Restart after changing them.

## Sessions and their environment

Sessions inherit the daemon's environment with the inherited Anthropic endpoint/auth/model variables, `CLAUDECODE` and `CLAUDE_CODE_ENTRYPOINT` removed. The `ollama` backend then sets its own values. This means the daemon must run under the account that is logged in to Claude Code, with a usable `HOME`/`USERPROFILE` and a `PATH` that finds Python and git. Details in [Running as a service](Running-as-a-Service.md) and [Ollama backend](Ollama-Backend.md).

## See also

- [CLI](CLI.md) for `ccb model`, the commands that change the model configuration.
- [Ollama backend](Ollama-Backend.md) for the usage guard and model probing.
