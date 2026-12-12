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
| `GET` | `/api/usage` | Ollama usage and guard decision. |
| `GET` | `/api/models` | Default, fallbacks and available Ollama models. |
| `POST` | `/api/probe` | Probe one model for tool-calling support. |
| `POST` | `/api/model` | Change the default model and/or fallbacks. |
| `POST` | `/api/interrupt` | Interrupt the current turn. |
| `POST` | `/api/stop` | Stop the session process. |
| `*` | `/mcp` | MCP streamable HTTP endpoint (see [MCP tools](MCP-Tools.md)). |

`/api/interrupt` and `/api/stop` are served by one handler; any other `/api/<op>` POST returns `404 {"error": "unknown op"}`.

## Status codes and errors

Errors are always `{"error": "<message>"}`.

| Code | Cause |
|---|---|
| `200` | Success. |
| `400` | Invalid parameter (bad `until`, non-numeric `since`/`timeout`, invalid backend, failed probe). |
| `401` | Missing or wrong bearer token. |
| `403` | Ollama usage guard blocked the session. The message starts with `BLOCKED:`. |
| `404` | Unknown session id, or unknown `/api/<op>`. |
| `429` | Concurrency cap reached for that backend. |
| `500` | No token configured on the daemon (guard, not the normal path). |

Session-addressing rules are the same as for MCP: full id, unique id prefix, or a case-insensitive title substring. An exact id always wins. An ambiguous match is an error, not a guess.

## Snapshots

`/api/wait` returns a snapshot. The other session routes return a subset of the same fields (the manager's `meta()`), without `events`, `next_since` or `last_result`. Shape, with one event shown:

```json
{
  "id": "030df929",
  "backend": "ollama",
  "model": "deepseek-v4.1-flash",
  "cwd": "/srv/work",
  "title": "Create primes.py",
  "requester": "MCP client",
  "bare": true,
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

`last_result` is an empty string while the session is working. `alive` reflects the process, not the state: an idle session can be alive, and a stopped session is not.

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

Only `prompt` is required. Defaults: `backend` = `claude`; `cwd` = `default_cwd`; `model` = `default` for claude, `ollama_default_model` for ollama; `title` = first prompt line; `requester` = `Claude Code (ccb CLI)`; `bare` = `null`, meaning true for ollama and false for claude; `force` = false; `append_prompt` = empty. `append_prompt` is extra text appended to the system prompt note.

Response: `{"id": "<session id>", "note": "<guard note or empty>", ...meta}`, HTTP 200. The session starts working immediately; this call does not wait.

Errors: `403` when the Ollama guard blocks and `force` is false; `429` at the concurrency cap; `400` for an invalid backend.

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

For an ollama session that needs a respawn, the usage guard runs again and can return `403`.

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

Forces a fresh usage read (bypassing the 120-second cache) and returns:

```json
{"allowed": true, "note": "ollama weekly 34.0% / session 12.5% (snapshot 0.4h old)",
 "ok": true, "weekly": 34.0, "session": 12.5, "snapshot": "2026-12-12T10:00:00Z", "age_h": 0.4}
```

When the page cannot be parsed, `ok` is false, `error` is set, and `allowed` stays true (fail-open). When no `usage_url` is configured, `allowed` is true and `note` says the guard is disabled.

## GET /api/models

```json
{"default": "deepseek-v4.1-flash",
 "fallbacks": ["deepseek-v4.1-flash"],
 "available": ["deepseek-v4.1", "deepseek-v4.1-flash", "..."]}
```

`available` comes from Ollama Cloud's `/api/tags`. If listing fails, the array holds one explanatory string instead of model names. This route re-reads `config.json` first.

## POST /api/probe

```json
{"model": "deepseek-v4.1-flash"}
```

Sends a small message with an `echo` tool to Ollama's Anthropic-compatible endpoint and checks that the model answers with a `tool_use` block. Returns:

```json
{"model": "deepseek-v4.1-flash", "tool_call": true, "ok": true, "latency_s": 1.8}
```

or `ok: false` with an `error` string on HTTP/network failure. HTTP 200 either way; the result is in the body.

## POST /api/model

```json
{"model": "<name>", "fallbacks": ["deepseek-v4.1-flash"], "probe": true}
```

All fields are optional; at least one of `model`/`fallbacks` should be present. With `probe` true (the default) every model named is probed first; if any probe fails the change is rejected with `400` and nothing is written. The values are saved to `config.json` (other keys preserved) and take effect for the next session; no restart.

Response: `{"default": "<model>", "fallbacks": [...]}`.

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
