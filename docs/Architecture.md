# Architecture

## Components

```
 MCP client (e.g. Hermes) ─┐
 ccb CLI ──────────────────┼── HTTP + Bearer token ──► Starlette app
 plain REST client ────────┘                            ├── /api/*   REST handlers
                                                        └── /mcp     FastMCP (streamable HTTP)
                                                                 │
                                                              Manager
                                                                 │
                 ┌───────────────────────────┬───────────────────┴───────────┐
            Session (claude)            Session (ollama)              Session (...)
            claude -p ... stream-json    claude -p ... stream-json
            stdin  ← user messages       stdin  ← user messages
            stdout → events, raw.jsonl   stdout → events, raw.jsonl
```

- One `Manager` per daemon process (`M = Manager()` in `server.py`). It owns every `Session`, a lock, the concurrency check and one background idle reaper.
- Each `Session` wraps exactly one `claude` subprocess plus two reader threads (stdout, stderr) and a `threading.RLock` with a `Condition` used for waiting.
- REST handlers and MCP tools are `async`, but all blocking work (spawn, write, wait, HTTP to Ollama, usage fetch) is dispatched with `anyio.to_thread.run_sync`, so the event loop is never blocked by a slow session.
- MCP is mounted at `/mcp` as a stateless streamable-HTTP app with JSON responses. Every request is independent; there is no per-connection server state.

## Process model

A process is spawned on `start` and, after an idle close, again on the next `send`. The exact argv is:

```
<claude_exe> -p --input-format stream-json --output-format stream-json
             --verbose --replay-user-messages --permission-mode bypassPermissions
             --disallowedTools AskUserQuestion --append-system-prompt <ccbridge note>
             [--bare]
             [--model <model>]
             [--fallback-model <m1,m2>]        # ollama backend only
             [--effort <level>]
             [--resume <claude_session_id>]
```

- `<claude_exe>` comes from `claude_exe` in `config.json`, then `PATH`, then `~/.local/bin/claude(.exe)`, then the bare name `claude`.
- `--model` is omitted when the backend is `claude` and the model is `default`, letting the CLI pick.
- `--bare` is set for the `ollama` backend unless the caller passes `bare: false` (`ccb run --full`).
- The append-system-prompt note tells the model it is headless, that `AskUserQuestion` is unavailable, to end the turn with a question if it needs a decision, to treat mid-task messages as steering, and to finish each turn with a concise report of what changed.
- The process runs with `cwd` = the session's working directory (created if missing) and a scrubbed environment: inherited `ANTHROPIC_*`, `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT` and model-alias variables are removed before backend-specific values are set. See [Ollama backend](Ollama-Backend.md).

Sessions are counted for the concurrency cap by live process, not by state: a session counts only while its backend matches, its state is `starting` or `working`, and `proc.poll()` is `None`. This keeps a session whose spawn failed from eating a slot. The cap raises a `RuntimeError`, which the REST API reports as HTTP 429.

## The stream-json duplex

Input is one JSON object per line on stdin:

```json
{"type": "user", "message": {"role": "user", "content": "..."},
 "parent_tool_use_id": null, "session_id": "<claude session id or empty>"}
```

Output is one JSON object per line on stdout. Every line is appended verbatim to `raw.jsonl` before parsing. The parser in `Manager._handle` handles:

| Output `type` | Handling |
|---|---|
| `system` / `init` | Stores `session_id` as `claude_session_id`, logs `init model=... claude_session=...`, saves `meta.json`. |
| `system` / `compact_boundary`, `api_error`, `error` | Logged as a `system` event (clipped). Other subtypes are ignored. |
| `assistant` | Each `text` block becomes a `text` event (whitespace-only dropped); each `tool_use` block becomes a `tool` event summarised as `Name: description\|command\|file_path\|pattern\|prompt`. `thinking` blocks are ignored. Events from a subagent (`parent_tool_use_id` set) are flagged `sub: true`. |
| `user` with `isReplay` (or a plain string, no parent) | The `--replay-user-messages` echo of a message we wrote. Decrements `inflight`; no event is logged. |
| `user` with tool results | Each `tool_result` block becomes a `tool_result` event with `error` = `is_error`; list content is joined by spaces. |
| `result` | Ends a turn: increments `turns`, stores `last_result` and `last_result_error`, adds `total_cost_usd`, refreshes `claude_session_id`, checks for a model fallback, recomputes `pending`, and saves `meta.json`. |

stderr lines are logged as `stderr` events (400 characters, `unrecognized_model` noise filtered). Unparseable stdout lines become `stdout` events. When the process ends, an `exit` event with `rc` and a final state is written, and `raw.jsonl`, `stdout` and `stderr` are closed.

## Session state machine

```
            spawn                 user message written
 (new) ──────────────► starting ─────────────────────► working
                           │                              │
                           │ spawn error                  ├── result, pending == 0 ──► idle
                           ▼                              ├── result, pending > 0  ──► working
                        failed                            └── process exits        ──► failed
 idle ── idle ttl / stop / clean process exit ──► stopped
 any  ── process exits while working ──► failed (error = "process exited mid-turn (rc=...)")
```

- `starting`: created and spawned, before the first result. Also set when a stopped session is respawned.
- `working`: at least one user message has been written whose turn has not finished (`pending > 0`).
- `idle`: the last result arrived with nothing pending. The conversation is intact; the process may still be alive.
- `stopped`: no live process: closed by the idle reaper, by `cc_stop`, or by a clean exit while idle. A `cc_send` respawns it with `--resume`.
- `failed`: a spawn error, or the process exited while `working`. `error` holds the reason. A later `cc_send` still respawns and resumes.

On daemon startup, sessions are reloaded from disk: a session whose saved state was `failed` stays `failed`, everything else becomes `stopped` so a stale `working` never survives a restart.

## Steering and turn accounting

Two counters keep "is the session busy?" honest:

- `pending`: user messages written whose turn has not produced a result yet.
- `inflight`: messages written to stdin that the CLI has not yet echoed back through `--replay-user-messages`.

The write and the counter updates happen under the session lock:

```python
with s.lock:
    write({"type": "user", ...})
    s.pending += 1
    s.inflight += 1
    s.state = "working"
```

That ordering matters: the reader thread cannot process a replay echo for a message that has not been counted yet. Each replay echo decrements `inflight`. On every `result`, `pending` is recomputed as the CLI's own `queued_turn_count` plus `inflight`.

A message that arrives while a turn is running is folded into that turn at the next tool boundary, so it produces no separate `result` event. Counting only `queued_turn_count` was not enough: a message written just after the last tool step could still be in flight, and the session would be reported idle too early. Summing with `inflight` keeps it `working` until the CLI has consumed the message. The user event is tagged `steer: true` when the session was `working` at send time, which the digest renders as `(steer)`.

## Interrupt and stop

`interrupt` writes a control request to stdin:

```json
{"type": "control_request", "request_id": "<8 hex>", "request": {"subtype": "interrupt"}}
```

The session stays open, so the next `cc_send` starts another turn. `stop` interrupts first if the session is working, waits 1.5 s, sets `stopped`, then closes the process (see below). The conversation is kept either way.

## Idle reaper and `--resume`

A single daemon thread wakes every 30 seconds. For each session with `state == "idle"`, a live process, and `now - last_activity > idle_ttl_s` (default 1200 s), it calls `_close_proc(reason="idle ttl")`. Close means: set `closing`, close stdin, wait up to 15 s, kill if needed. State is re-checked under the lock immediately before closing, so a turn that started while the reaper was deciding is not killed.

`last_activity` is refreshed by every event, so a session that is emitting tools is never reaped.

On the next `send`, a session without a live process is respawned with `--resume <claude_session_id>`, where the id was captured from the CLI's `init` and `result` messages. To the caller this looks like the same conversation; the digest shows `process started (resumed)` and the previous `process closed (idle ttl); resumable` system event.

## Persistence

Everything lives under `<CCBRIDGE_HOME>/data/sessions/<id>/`, with `<id>` an 8-hex-character session id.

| File | Contents |
|---|---|
| `meta.json` | Rewritten after spawn and send, on `init`, on each `result`, and on exit: id, backend, model, cwd, title, requester, bare, effort, claude_session_id, state, created, last_activity, turns, total_cost_usd, error, last_seq, pending, inflight, alive, plus `last_result` and `append_prompt`. |
| `events.jsonl` | Append-only log, one event per line: `{"seq": n, "t": unix_time, "kind": ..., "text": ..., ...extra}`. Never trimmed on disk. |
| `raw.jsonl` | Every stdout line exactly as received, appended and flushed as it arrives. |

In memory each session keeps the most recent `max_events_kept` events (default 4000); older ones remain only in `events.jsonl`. On startup only the last 500 event lines are loaded back into memory, and the sequence counter is reconciled to the highest stored `seq`.

## See also

- [MCP tools](MCP-Tools.md) for the digest format and polling.
- [Ollama backend](Ollama-Backend.md) for the environment and fallback logic.
- [Configuration](Configuration.md) for the tunables named above.
