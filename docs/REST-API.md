# REST API

The REST API is what the `ccb` CLI uses. It exposes the same manager as the [MCP tools](MCP-Tools.md) and returns JSON instead of the text digest.

```
Base URL:  http://localhost:9012      (CCBRIDGE_HOST / CCBRIDGE_PORT on the server)
Auth:      Authorization: Bearer <CCBRIDGE_TOKEN>
```

## Authentication

Every route except `/health` requires the bearer token. A missing or wrong token returns `401 {"error": "unauthorized"}`. The token is read from `CCBRIDGE_TOKEN` (environment or `.env`) when the daemon starts, so change it and restart. `/health` is deliberately open so a service manager or load balancer can probe it.

If the daemon somehow runs without a token configured, every authenticated route returns `500 {"error": "CCBRIDGE_TOKEN not configured"}`. The normal `ccbridge` entry point refuses to start in that case.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness. Open, no auth. |
| `POST` | `/api/start` | Start a session. |
| `POST` | `/api/send` | Steer or follow up. |
| `GET` | `/api/wait` | Wait for idle or for an event, return a snapshot. |
| `GET` | `/api/list` | Recent sessions. |
| `GET` | `/api/usage` | Provider usage and guard decision. |
| `GET` | `/api/models` | Default, fallbacks and available models for a provider. |
| `POST` | `/api/probe` | Probe one model for tool-calling support. |
| `POST` | `/api/model` | Change a provider's default model and/or fallbacks. |
| `POST` | `/api/interrupt` | Interrupt the current turn. |
| `POST` | `/api/stop` | Stop the session process. |
| `*` | `/mcp` | MCP streamable HTTP endpoint (see [MCP tools](MCP-Tools.md)). |

`/api/interrupt` and `/api/stop` are served by one handler; any other `/api/<op>` POST returns `404 {"error": "unknown op"}`.

## Status codes and errors

Errors are always `{"error": "<message>"}`.

| Code | Cause |
|---|---|
| `200` | Success. |
| `400` | Invalid parameter (bad `until`, non-numeric `since`/`timeout`, invalid backend or provider, failed probe). |
| `401` | Missing or wrong bearer token. |
| `403` | The provider usage guard blocked the session. The message starts with `BLOCKED:`. |
| `404` | Unknown session id, or unknown `/api/<op>`. |
| `429` | Concurrency cap reached for that backend. |
| `500` | No token configured on the daemon (guard, not the normal path). |

Session-addressing rules are the same as for MCP: full id, unique id prefix, or a case-insensitive title substring. An exact id always wins. An ambiguous match returns an error.

## Snapshots

`/api/wait` returns a snapshot. The other session routes return a subset of the same fields (the manager's `meta()`), without `events`, `next_since` or `last_result`. Shape, with one event shown:

```json
{
  "id": "030df929",
  "backend": "claude",
  "model": "default",
  "cwd": "/srv/work",
  "title": "Create primes.py",
  "requester": "MCP client",
  "bare": false,
  "effort": null,
  "claude_session_id": "6ed237d5-d3b3-424f-b17e-40f8494ddbdc",
  "state": "idle",
  "created": 1765532000.0,
  "last_activity": 1765532012.5,
  "turns": 1,
  "total_cost_usd": 0.0,
  "error": "",
  "last_seq": 28,
  "pending": 0,
  "inflight": 0,
  "alive": true,
  "events": [
    {"seq": 28, "t": 1765532012.5, "kind": "result", "text": "## Summary ...",
     "error": false, "num_turns": 10, "duration_s": 12.5}
  ],
  "next_since": 28,
  "last_result": "## Summary ...",
  "last_result_error": false
}
```

`backend` is `claude` or the provider name. `last_result` is an empty string while the session is working. `alive` reflects the process, not the state: an idle session can be alive, and a stopped session is not.

## GET /health

```json
{"ok": true, "sessions": 4}
```

`sessions` counts every known session, live or not.

## POST /api/start

```json
{
  "prompt": "Run the test suite and report failures",
  "backend": "claude",
  "cwd": "/srv/repo",
  "model": "",
  "title": "",
  "requester": "my agent",
  "bare": null,
  "effort": "",
  "append_prompt": "",
  "force": false
}
```

Only `prompt` is required. Defaults: `backend` = `claude`; `cwd` = `default_cwd`; `model` = `default` for the `claude` backend, the provider's `default_model` for a provider; `title` = first prompt line; `requester` = `Claude Code (ccb CLI)`; `bare` = `null`, meaning the backend's default (false for `claude`, the provider's `bare` value otherwise); `force` = false; `append_prompt` = empty. `append_prompt` is extra text appended to the system prompt note.

`backend` accepts `claude` or the name of a provider in `config.json`; an unknown name is a `400`.

Response: `{"id": "<session id>", "note": "<guard note or empty>", ...meta}`, HTTP 200. The session starts working immediately; this call does not wait.

Errors: `403` when the provider guard blocks and `force` is false; `429` at the concurrency cap; `400` for an invalid backend.

```bash
curl -s -X POST http://localhost:9012/api/start \
  -H "Authorization: Bearer $CCBRIDGE_TOKEN" -H "Content-Type: application/json" \
  -d '{"prompt": "List the TODO comments in src/ and group them by file", "cwd": "/srv/repo"}'
```

## POST /api/send

```json
{"id": "030df929", "message": "Also fix the two in parser.py"}
```

Writes the message: steering if the session is working, a follow-up turn if idle, a resumed turn if stopped. Returns the session meta (including `last_seq`), HTTP 200. This call does not wait.

For a provider session that needs a respawn, the usage guard runs again and can return `403`.

## GET /api/wait

| Query | Default | Meaning |
|---|---|---|
| `id` | required | Session id (or unique prefix/title). |
| `since` | `0` | Only include events with `seq` greater than this. |
| `timeout` | `60` | Seconds to wait, clamped to 0-240. `timeout=0` returns immediately. |
| `until` | `idle` | `idle`: return when the session is no longer starting/working. `event`: return as soon as any event newer than `since` exists. |

Returns a snapshot (above). A timeout is not an error and does not affect the session; it just returns the current state.

```bash
curl -s "http://localhost:9012/api/wait?id=030df929&since=12&timeout=60" \
  -H "Authorization: Bearer $CCBRIDGE_TOKEN"
```

## GET /api/list

`?limit=<n>`, default 30. Returns an array of session meta objects, most recently active first.

## GET /api/usage

`?provider=NAME` selects one provider. Without it, every provider that has a `usage_url` is reported, keyed by name.

For one provider, the route forces a fresh usage read (bypassing the 120-second cache) and returns:

```json
{"provider": "acme", "allowed": true,
 "note": "acme weekly 34.0% / session 12.5% (snapshot 0.4h old)",
 "ok": true, "weekly": 34.0, "session": 12.5,
 "snapshot": "2026-12-12T10:00:00Z", "age_h": 0.4,
 "default_model": "acme-large-1"}
```

When the page cannot be parsed, `ok` is false, `error` is set, and `allowed` stays true (fail-open). When a provider has no `usage_url`, `allowed` is true and `note` says the guard is disabled for it. `claude` has no guard and is not reported.

## GET /api/models

`?provider=NAME`, required in effect when more than one provider is configured.

```json
{"provider": "acme",
 "default": "acme-large-1",
 "fallbacks": ["acme-small-1"],
 "available": ["acme-large-1", "acme-small-1", "..."]}
```

`available` comes from the provider's `models_path` (default `/v1/models`), accepting either `{"data":[{"id"}]}` or `{"models":[{"name"}]}`. If listing fails, the array holds one explanatory string instead of model names. This route re-reads `config.json` first.

## POST /api/probe

```json
{"provider": "acme", "model": "acme-large-1"}
```

Sends a small message with an `echo` tool to the provider's `/v1/messages` and checks that the model answers with a `tool_use` block. Returns:

```json
{"provider": "acme", "model": "acme-large-1", "tool_call": true, "ok": true, "latency_s": 1.8}
```

or `ok: false` with an `error` string on HTTP/network failure. HTTP 200 either way; the result is in the body.

## POST /api/model

```json
{"provider": "acme", "model": "acme-large-2", "fallbacks": ["acme-small-1"], "probe": true}
```

`model` and `fallbacks` are optional; at least one should be present. With `probe` true (the default) every model named is probed first; if any probe fails the change is rejected with `400` and nothing is written. The values are saved to `config.json` under `providers.<name>` (other keys preserved) and take effect for the next session; no restart.

Response: `{"provider": "acme", "default": "acme-large-2", "fallbacks": ["acme-small-1"]}`.

## POST /api/interrupt

```json
{"id": "030df929"}
```

Sends the interrupt control request. The process and conversation stay open. Returns the session meta.

## POST /api/stop

```json
{"id": "030df929"}
```

Interrupts first if the session is working, then closes the process. The conversation is kept; a later `send` resumes it. Returns the session meta.

## See also

- [CLI](CLI.md): the commands built on these routes.
- [Architecture](Architecture.md): states, counters and persistence behind the fields.
- [Providers](Providers.md): the provider schema behind the `provider` parameters.
