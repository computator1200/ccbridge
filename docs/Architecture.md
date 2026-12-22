# Architecture

## Components

<picture><source media="(prefers-color-scheme: dark)" srcset="diagrams/components-dark.svg"><img alt="MCP, CLI and REST clients enter the Starlette app, which routes to the Manager that owns claude, codex and provider sessions" src="diagrams/components-light.svg"></picture>

- One `Manager` per daemon process (`M = Manager()` in `server.py`). It owns every `Session`, a lock, the concurrency check and one background idle reaper.
- Each `Session` wraps exactly one agent subprocess: Claude Code (`claude`) or Codex (`codex app-server`). A `claude` session has two reader threads (stdout, stderr); a codex session adds a dispatcher thread, because JSON-RPC replies are routed to the waiting request without the session lock. Every session has a `threading.RLock` with a `Condition` used for waiting.
- REST handlers and MCP tools are `async`, but all blocking work (spawn, write, wait, HTTP to a provider endpoint, usage fetch) is dispatched with `anyio.to_thread.run_sync`, so the event loop is never blocked by a slow session.
- MCP is mounted at `/mcp` as a stateless streamable-HTTP app with JSON responses. Every request is independent; there is no per-connection server state.

## Process model

A process is spawned on `start` and, after an idle close, again on the next `send`. For a `claude` session the exact argv is:

```
<claude_exe> -p --input-format stream-json --output-format stream-json
             --verbose --replay-user-messages --permission-mode bypassPermissions
             --disallowedTools AskUserQuestion --append-system-prompt <ccbridge note>
             [--bare]
             [--model <model>]
             [--fallback-model <m1,m2>]        # provider sessions with fallback_models
             [--effort <level>]
             [--resume <claude_session_id>]
```

- `<claude_exe>` comes from `claude_exe` in `config.json`, then `PATH`, then `~/.local/bin/claude(.exe)`, then the bare name `claude`.
- `--model` is omitted when the backend is `claude` and the model is `default`, letting the CLI pick.
- `--bare` is set for a provider session when the provider's `bare` is true (the default) and the caller does not pass `bare: false` (`ccb run --full`).
- The append-system-prompt note tells the model it is headless, that `AskUserQuestion` is unavailable, to end the turn with a question if it needs a decision, to treat mid-task messages as steering, and to finish each turn with a concise report of what changed.
- The process runs with `cwd` = the session's working directory (created if missing) and a scrubbed environment: inherited `ANTHROPIC_*`, `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT` and model-alias variables are removed before backend-specific values are set. See [Providers](Providers.md).

A codex session runs:

```
<codex_exe> app-server
```

with `CODEX_HOME` set from `codex.home`, else the inherited `$CODEX_HOME`, else `~/.codex`. `<codex_exe>` comes from `codex.command` (an argv list, used for wrappers and tests), then `codex.exe` in `config.json`, then `codex` on `PATH`.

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

## The Codex JSON-RPC channel

A codex session starts `codex app-server` and performs a JSON-RPC handshake (`initialize`, then the `initialized` notification). Each session is one Codex thread:

| Request | When |
|---|---|
| `thread/start` | First spawn. Parameters: `cwd`, `approvalPolicy` (`codex.approval_policy`), `sandbox` (`codex.sandbox`), `developerInstructions` (the same headless note as for Claude Code), `serviceName`, and `model` when the session has one. |
| `thread/resume` | Spawn after an idle close, with the stored `threadId` and `excludeTurns: true`. A resumed process logs `process started (resumed)`. |
| `turn/start` | A new turn in the thread, with the input text and, when set, `effort`. |
| `turn/steer` | A message sent while a turn runs, with `expectedTurnId`. If the turn ended in between, the steer is rejected, a system event records it and the message starts a new turn instead. |
| `turn/interrupt` | See [Interrupt and stop](#interrupt-and-stop). |

Every stdout line is appended verbatim to `raw.jsonl` and parsed. Responses are handed straight to the thread waiting on them; notifications go through a dispatcher thread that takes the session lock:

| Notification | Handling |
|---|---|
| `item/started` | `commandExecution` becomes `shell: <command>`; `mcpToolCall`, `dynamicToolCall`, `webSearch` and `collabAgentToolCall` become `tool` events. Each one increments the turn's step count. |
| `item/completed` | `agentMessage` becomes a `text` event and is kept as the turn's latest text; `commandExecution`, `mcpToolCall` and `dynamicToolCall` become `tool_result` events (`ERR` when the command exited non-zero or the call failed); `fileChange` becomes `apply_patch: <kind path, ...>` and increments the step count; `imageGeneration` and `imageView` become `tool` events; `contextCompaction` logs `context compacted`. |
| `turn/started` | Stores the turn id when the session has none. |
| `turn/completed` | Ends the turn: a `result` event with the turn status (`completed`, `interrupted`, `failed`), the step count and the duration. `interrupted` appends `(interrupted)` to the reply, `failed` appends the error and marks the result as an error. |
| `thread/tokenUsage/updated` | Updates the session's `tokens` from the thread total. |
| `account/rateLimits/updated` | Refreshes the cached usage figures the guard reads. |
| `model/rerouted` | Logs `FALLBACK: <from> rerouted to <to> (<reason>)`. |
| `error`, `warning`, `deprecationNotice` | Logged as `system` events; `error` adds `(retrying)` when the app-server reports it will retry. |

Requests that the app-server sends to the client (approvals, questions for a user, MCP elicitations) are answered immediately: approvals are accepted, a user-input question gets an empty answer, and an MCP elicitation is declined. Every answer is logged as a system event. Any other method is answered with JSON-RPC error `-32601`.

codex stderr is filtered: ANSI escapes are stripped and only lines carrying `ERROR` are kept, minus MCP transport chatter and the background model-catalog refresh. They become `stderr` events.

## Session state machine

<picture><source media="(prefers-color-scheme: dark)" srcset="diagrams/session-states-dark.svg"><img alt="Session state machine: spawn leads to starting, then working, idle, stopped or failed, with a steer loop on working" src="diagrams/session-states-light.svg"></picture>

- `starting`: created and spawned, before the first result. Also set when a stopped session is respawned.
- `working`: at least one user message has been written whose turn has not finished (`pending > 0`).
- `idle`: the last result arrived with nothing pending. The conversation is intact; the process may still be alive.
- `stopped`: no live process: closed by the idle reaper, by `cc_stop`, or by a clean exit while idle. A `cc_send` respawns it (`--resume` for Claude Code, `thread/resume` for Codex).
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

A codex session uses a single turn id instead of those counters. `pending` is 1 while a turn the session started is unfinished, and the turn id is the target of `turn/steer` and `turn/interrupt`. A steer produces no second turn; if the steered turn is already over, the daemon starts a new one and logs why. A `cc_send` while idle starts a new turn in the same thread. Either way the user event is tagged `steer: true` when the session was working.

## Interrupt and stop

For a `claude` session, `interrupt` writes a control request to stdin:

```json
{"type": "control_request", "request_id": "<8 hex>", "request": {"subtype": "interrupt"}}
```

For a codex session it sends `turn/interrupt` with the thread id and the running turn id, and the finished turn arrives with status `interrupted`, so the result event and the reply carry `(interrupted)`.

The session stays open, so the next `cc_send` starts another turn. `stop` interrupts first if the session is working, waits 1.5 s, sets `stopped`, then closes the process (see below). The conversation is kept either way.

## Idle reaper and `--resume`

A single daemon thread wakes every 30 seconds. For each session with `state == "idle"`, a live process, and `now - last_activity > idle_ttl_s` (default 1200 s), it calls `_close_proc(reason="idle ttl")`. Close means: set `closing`, close stdin, wait up to 15 s, kill if needed. State is re-checked under the lock immediately before closing, so a turn that started while the reaper was deciding is not killed.

`last_activity` is refreshed by every event, so a session that is emitting tools is never reaped.

On the next `send`, a session without a live process is respawned. A `claude` session resumes with `--resume <claude_session_id>`, where the id was captured from the CLI's `init` and `result` messages. A codex session resumes with `thread/resume <thread_id>`, captured from `thread/start` and `thread/started`. To the caller this looks like the same conversation; the digest shows `process started (resumed)` and the previous `process closed (idle ttl); resumable` system event.

## Persistence

Everything lives under `<CCBRIDGE_HOME>/data/sessions/<id>/`, with `<id>` an 8-hex-character session id.

| File | Contents |
|---|---|
| `meta.json` | Rewritten after spawn and send, on `init`, on each `result`, and on exit: id, backend, model, cwd, title, requester, bare, effort, claude_session_id, thread_id, tokens, state, created, last_activity, turns, total_cost_usd, error, last_seq, pending, inflight, alive, plus `last_result` and `append_prompt`. |
| `events.jsonl` | Append-only log, one event per line: `{"seq": n, "t": unix_time, "kind": ..., "text": ..., ...extra}`. Never trimmed on disk. |
| `raw.jsonl` | Every stdout line exactly as received (stream-json for `claude`, JSON-RPC for `codex`), appended and flushed as it arrives. |

In memory each session keeps the most recent `max_events_kept` events (default 4000); older ones remain only in `events.jsonl`. On startup only the last 500 event lines are loaded back into memory, and the sequence counter is reconciled to the highest stored `seq`.

## See also

- [MCP tools](MCP-Tools.md) for the digest format and polling.
- [Configuration](Configuration.md#codex) for the `codex` block and its usage caps.
- [Providers](Providers.md) for the environment and fallback logic of provider sessions.
- [Configuration](Configuration.md) for the tunables named above.
