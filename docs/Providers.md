# Providers

A provider is a named Anthropic-compatible endpoint that a session can use instead of the host's Claude Code login. Claude Code already accepts an alternate base URL and auth token, so ccbridge starts the same `claude -p --input-format stream-json --output-format stream-json` process with those values set. Steering, interrupts, idle reaping and `--resume` work exactly as they do for the `claude` backend.

Providers are optional. With no `providers` in `config.json`, every session uses `claude`.

## Configuration

Add an entry under `providers` in `config.json`. The key is the name you pass as a backend.

```json
{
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
  },
  "max_concurrent": { "claude": 3, "acme": 3 }
}
```

| Key | Default | Meaning |
|---|---|---|
| `base_url` | required | Endpoint base URL, exported to the child as `ANTHROPIC_BASE_URL`. |
| `api_key_env` | `""` | Name of the environment or `.env` variable whose value is exported as `ANTHROPIC_AUTH_TOKEN`. When empty, no token is set. |
| `default_model` | `""` | Model used when a session does not pass one. |
| `fallback_models` | `[]` | Models offered to the CLI as `--fallback-model`, in order, minus the session's own model. |
| `models_path` | `/v1/models` | Path appended to `base_url` when listing models. |
| `usage_url` | `""` | Optional HTML page showing `Session usage N% used` and `Weekly usage N% used`. Empty disables the guard. |
| `usage_weekly_max_pct` | `80` | Refuse new sessions for this provider at or above this weekly usage. |
| `usage_session_max_pct` | `90` | Refuse new sessions for this provider at or above this session usage. |
| `bare` | `true` | Provider sessions start with `--bare`. |

`api_key_env` names a variable; it never holds the key itself, so `config.json` stays safe to copy and commit. Put the value in the environment or in `.env`:

```
ACME_API_KEY=<key>
```

## Selecting a provider

The backend name is the provider key:

```bash
ccb run -b acme -C /srv/repo "Add type hints to utils.py and run the tests"
ccb start -b acme "Rewrite the README examples"
```

The same value works on `cc_start(backend="acme", ...)` and `POST /api/start {"backend": "acme"}`. `cli_default_backend` sets the CLI default; `CCB_BACKEND` overrides it for one shell. With a single provider configured, `ccb usage`, `ccb models` and `ccb model` default to it; otherwise pass `--provider NAME`.

## What the session gets

A provider session inherits the daemon's environment with the inherited Anthropic routing variables removed, then receives:

| Variable | Value |
|---|---|
| `ANTHROPIC_BASE_URL` | `base_url` |
| `ANTHROPIC_AUTH_TOKEN` | the value of the variable named by `api_key_env` |
| `ANTHROPIC_API_KEY` | empty string |
| `ANTHROPIC_DEFAULT_OPUS_MODEL`, `..._SONNET_MODEL`, `..._HAIKU_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL` | the session model |
| `DISABLE_TELEMETRY`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | `1` |

The model aliases all point at the session model so that anything asking for opus, sonnet, haiku, the small/fast model or a subagent model stays on the provider instead of requesting a Claude model name the endpoint may not serve.

## `--bare` by default

Provider sessions run with `--bare` unless the caller asks otherwise:

- MCP `cc_start(..., backend="acme")` uses `--bare`.
- `ccb run -b acme` uses `--bare`.
- `ccb run --full` sends `bare: false`, so the session loads user settings, hooks, plugins, MCP servers and `CLAUDE.md` like a normal interactive session.
- `POST /api/start` with `"bare": false` does the same; `"bare": true` forces the lean mode for a `claude` session.

Set `"bare": false` in the provider entry to make the full environment the default for that provider.

## Models, probing and fallbacks

Model choice, in order:

1. `model` on the session (`ccb run -m` / MCP `model` / REST `model`);
2. `default_model` for a provider session, or `default` for the `claude` backend, which means "let the CLI choose" and is not passed as `--model`.

```bash
ccb model --provider acme                          # show default and fallbacks
ccb model probe --provider acme acme-large-1       # answers, and emits a tool call?
ccb model set --provider acme acme-large-2 --fallbacks acme-small-1
ccb model set --provider acme acme-large-2 --no-probe
ccb models --provider acme                         # list what the endpoint serves
```

A probe sends a small request to `/v1/messages` with one `echo` tool and the instruction to call it. The model passes only if a `tool_use` block comes back; a model that chats but never calls tools cannot edit files or run commands. Unless `--no-probe` (or `"probe": false`) is passed, `ccb model set` probes every model it is about to save and aborts the change if a probe fails. Values are written to `config.json` with the other keys preserved and apply to the next session; no restart.

At spawn, the daemon removes the session's own model from `fallback_models` and passes the rest as a single `--fallback-model a,b`. When the CLI reports which models served the turn, ccbridge compares that with the requested model and logs a system event when they differ:

```
FALLBACK: acme-large-1 unavailable/busy this turn, served by ['acme-small-1']. If this persists, the default model may be deprecated: ccb model probe/set.
```

A single fallback can simply mean the default was busy. A fallback on every turn usually means the configured name is wrong or retired.

## Usage guard

The guard is optional and per provider. It is enabled by a non-empty `usage_url` for that provider, pointing at an HTML page that reports usage as text:

```
Session usage 12.5% used
Weekly usage 34.0% used
```

Parsing strips tags, collapses whitespace and matches those two phrases. An element with `id="snap" data-time="..."` is optional and only supplies the snapshot age. Results are cached for 120 seconds; `ccb usage`, `cc_usage` and `GET /api/usage` force a fresh read.

| Condition | Result |
|---|---|
| no `usage_url` | allowed, guard disabled for that provider |
| page unreachable or unparsable | allowed, `usage unknown (...); allowed` (fail-open) |
| weekly at or above `usage_weekly_max_pct` | blocked, message starts `BLOCKED:` |
| session at or above `usage_session_max_pct` | blocked, message starts `BLOCKED:` |
| otherwise | allowed, with percentages and snapshot age |

A blocked start fails (MCP error, REST 403) with a hint to use the `claude` backend or pass `force`. `force=true` / `ccb --force` bypasses the check for that start only; the next start or respawn is checked again. The guard never applies to `claude` sessions.

## Limitations

- **No WebSearch or WebFetch with `--bare`.** Use the `claude` backend, or `--full` if the endpoint and model handle those tools.
- **No user context with `--bare`.** User hooks, plugins, MCP servers and `CLAUDE.md` are not loaded; put what the task needs in the prompt and the working directory.
- **Tool calling is required.** Probe before relying on a model.
- **Model names move.** A retired default shows up as `FALLBACK:` events or `api_error` entries; probe and switch.
- **Harness compatibility.** Claude Code is running against an endpoint it was not written for. Prompt caching, thinking and similar features are whatever the endpoint supports.
- **Same permissions.** Provider sessions also run with `--permission-mode bypassPermissions`; see [Home](Home.md#security).

## See also

- [Configuration](Configuration.md) for every key and default.
- [CLI](CLI.md) and [REST API](REST-API.md) for the provider flags and parameters.
- [MCP tools](MCP-Tools.md) for `cc_start(backend=...)` and `cc_usage(provider=...)`.
