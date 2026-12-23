# MCP tools

ccbridge serves MCP over streamable HTTP at `/mcp/` (note the trailing slash). The transport is stateless, responses are JSON, and every request must carry `Authorization: Bearer <CCBRIDGE_TOKEN>`.

```
URL:    http://<host>:9012/mcp/
Header: Authorization: Bearer <CCBRIDGE_TOKEN>
```

There are eight session tools, plus five `cc_room_*` tools described in [Rooms](Rooms.md). All of them return plain text: the main tools return a *digest* of the session (format below).

| Tool | Purpose | Main parameters (defaults) |
|---|---|---|
| `cc_start` | Start a session with a task and wait up to `wait_seconds` | `prompt`, `backend="claude"`, `cwd=""`, `model=""`, `title=""`, `wait_seconds=90`, `effort=""`, `force=False` |
| `cc_wait` | Wait for the current turn to finish, or for the next event | `session`, `since=0`, `wait_seconds=120`, `until="idle"` |
| `cc_send` | Steer a working session or start a follow-up turn | `session`, `message`, `wait_seconds=60`, `since=-1` |
| `cc_interrupt` | Interrupt the current turn, keep the session open | `session` |
| `cc_result` | Full final reply of the last finished turn | `session` |
| `cc_list` | List recent sessions, newest first | `limit=15` |
| `cc_stop` | Stop the process, keep the conversation | `session` |
| `cc_usage` | Provider and Codex usage as the guard sees it | `provider=""` |

Every `wait_seconds` is clamped to 0-240 seconds. A timeout only ends the wait; the turn keeps running in the daemon, so call again.

## Session addressing

Wherever a tool takes `session`, it accepts:

- the full 8-character id, e.g. `030df929`;
- a unique id prefix, e.g. `030d`;
- a case-insensitive substring of the session title.

An exact id wins. If the prefix or title matches more than one session, the call fails with an error instead of guessing. Restarting the daemon does not change ids.

## cc_start

```
cc_start(prompt, backend="claude", cwd="", model="", title="", wait_seconds=90, effort="", force=False)
```

- `prompt` (required): the task. Write it self-contained; the session has none of your conversation context.
- `backend`: `claude` (the host's Claude Code login, the default), `codex` (the host's Codex CLI login, GPT models; `openai` is accepted as an alias) or the name of a provider configured in `config.json`.
- `cwd`: working directory on the host. Empty uses `default_cwd` from `config.json`.
- `model`: model override for this session. Empty uses `default` for the `claude` backend, the provider's `default_model` for a provider, and `codex.default_model` (else the Codex default) for codex.
- `title`: label used by `cc_list` and by title matching. Empty uses the first line of the prompt, clipped to 80 characters.
- `wait_seconds`: how long to wait for the first turn to finish (default 90).
- `effort`: reasoning effort. On `claude` it is passed to the CLI as `--effort`; on codex it is sent with the turn (Codex accepts, for example, `low`, `medium`, `high`, `xhigh`).
- `force`: bypass the provider or Codex usage guard for this session.

Returns one digest. If the usage guard produced a note (allowed or blocked-with-force), the digest is prefixed by `[<note>]` on its own line. If the guard blocks the session and `force` is false, the call fails with the guard message.

The session is still `working` if the first turn did not finish within `wait_seconds`; poll with `cc_wait`.

## cc_wait

```
cc_wait(session, since=0, wait_seconds=120, until="idle")
```

- `until="idle"`: return when the session is no longer `starting` or `working`, or when `wait_seconds` expires.
- `until="event"`: return as soon as any event with `seq > since` exists, even if the session is still working.
- `since`: only events with a sequence number strictly greater than this are included. Pass the `next_since` from the previous digest to get only new events.

`next_since` in the returned digest is the highest sequence number the session has produced so far. Use it as-is; do not add one. If the session is already idle, `until="idle"` returns immediately.

## cc_send

```
cc_send(session, message, wait_seconds=60, since=-1)
```

Behaviour depends on the session state at the moment of the call:

- `working`: the message is a **steer**. On `claude` the CLI injects it at the next tool boundary; on codex the daemon sends `turn/steer`. Either way it is folded into the running turn and produces no separate result event. If the turn happens to finish first, the message starts a new turn instead. The digest marks the message `(steer)` because the session was working when it was written.
- `idle`: the message starts a follow-up turn in the same conversation (same Codex thread on `codex`).
- `stopped` or `failed` with no live process: the session is respawned (`--resume` for Claude Code, `thread/resume` for Codex) and the message starts a new turn.
- If the session is a provider or codex session that needs a respawn, the usage guard runs again. A blocking guard makes the send fail; `cc_send` has no `force` parameter, so wait for the cap or use another backend.

`since=-1` (the default) shows the events from the message you just sent onward. Pass an earlier `next_since` to include the events between that point and now, for example to see what the model did before the steer was picked up. The tool waits up to `wait_seconds` for the current turn to finish.

## cc_interrupt

```
cc_interrupt(session)
```

Sends the interrupt control request (the same effect as pressing Esc) and waits up to 20 seconds for the session to go idle. Returns the digest without the final-reply section. The process and conversation stay alive; use `cc_send` to redirect the work or start something else. On a codex session the interrupt is `turn/interrupt`, and the finished turn carries status `interrupted` (the final reply gains a trailing `(interrupted)`).

## cc_result

```
cc_result(session)
```

Returns

```
session <id> state=<state> turns=<n>

<full final reply of the last finished turn>
```

or `(no finished turn yet)` when no turn has completed. This is the untruncated reply, unlike the digest, which may elide long output.

## cc_list

```
cc_list(limit=15)
```

One line per session, most recently active first:

```
<id>  <state>   <backend>:<model>          turns=<n>   live    <title>
```

The word `live` appears only while a process is alive. `(none)` when there are no sessions.

## cc_stop

```
cc_stop(session)
```

Interrupts a working turn, then closes the process. The conversation is kept and a later `cc_send` resumes it. Returns `session <id> state=<state>`.

## cc_usage

```
cc_usage(provider="")
```

Forces a fresh read of the usage pages. With no argument, Codex and every provider that has a `usage_url` are reported, together with each default model. With `provider="acme"`, only that provider is reported; `provider="codex"` reports only the Codex plan usage. Example, one provider per block:

```
ALLOWED: acme weekly 34.0% / session 12.5% (snapshot 0.4h old)
acme default model: acme-large-1 (fallbacks ['acme-small-1'])
raw={'ok': True, 'weekly': 34.0, 'session': 12.5, ...}
```

`BLOCKED:` replaces `ALLOWED:` when a cap is reached. When a provider has no `usage_url` the first line says the guard is disabled for it. Details in [Providers](Providers.md#usage-guard).

For codex the numbers come from the plan's own rate limits, read over app-server. `session` is the short window (5 h on ChatGPT plans) and `weekly` the long one:

```
ALLOWED: codex weekly 41.0% / 5h 3.0% (pro plan)
  raw={'provider': 'codex', 'ok': True, 'session': 3.0, 'weekly': 41.0, 'plan': 'pro', ...}
  codex default model: (Codex config default)
```

New or resumed codex sessions are refused at `usage_weekly_max_pct` (default 90), at `usage_session_max_pct` (default 95), or when the plan reports a limit reached; `force` on `cc_start` overrides. When the rate limits cannot be read the guard allows the session and says so.

## Digest format

The header line is always:

```
session <id> [<backend>:<model>] state=<state> turns=<n> next_since=<seq>
```

with ` error=<message>` appended when the session has an error. Then one line per event, oldest first:

| Marker | Event | Rendered as |
|---|---|---|
| `👤` | user message | `[12] 👤 <text>`; steering messages render as `[12] 👤 (steer) <text>` |
| `💬` | assistant text | `[13] 💬 <text>` |
| `🔧` | tool call | `[14] 🔧 Bash: <summary>` |
| `  →` | tool result | `[15]   → <output>`, with `ERR ` before the output when the tool reported an error |
| `✔` | turn finished | `[16] ✔ turn done (10 steps, 12.5s)`, with ` ERROR` appended when the turn ended in an error |
| `·` | everything else | `[17] · system: init model=...`, `· stderr: ...`, `· exit: rc=0` |

Events produced by a subagent are prefixed with `  ↳` right after the sequence number: `[18]  ↳ 🔧 ...`.

Clipping and elision:

- assistant text is clipped to 600 characters, user messages to 300, tool results to 200, other events to 200; the tool summary itself was stored clipped to 240.
- a trailing `…` marks clipped text.
- if the rendered event body exceeds 8000 characters, the whole body is replaced by `…(earlier events elided)…` plus the tail.

Once the session is not working and a turn has finished, the digest ends with:

```
=== FINAL REPLY (last turn) ===
<last result>
```

A real digest, one full turn with a steer sent while a tool was running:

```
session 5372f1cc [claude:default] state=idle turns=1 next_since=12
[1] 👤 Using Bash as separate tool calls: first create notes.txt containing the line alpha, then run 'sleep 6; cat notes.txt', then append the line beta and print the file. Then summarize in two lines.
[2] · system: process started
[3] · system: init model=claude-opus-5-5 claude_session=fef0744a-94cc-49a3-bdac-9b6e7711a4ee
[4] 🔧 Bash: Create notes.txt with alpha
[5]   → (Bash completed with no output)
[6] 🔧 Bash: Wait 6 seconds then print notes.txt
[7] 👤 (steer) Steer: also append the line gamma before printing.
[8]   → alpha
[9] 🔧 Bash: Append beta and gamma, print file
[10]   → alpha
beta
gamma
[11] 💬 I created `notes.txt` with "alpha", waited 6 seconds and printed it, then appended "beta" and "gamma" (as you asked mid-task) and printed it again.
The file now reads alpha, beta, gamma, one per line, and the output confirms it.
[12] ✔ turn done (4 steps, 11.7s)

=== FINAL REPLY (last turn) ===
I created `notes.txt` with "alpha", waited 6 seconds and printed it, then appended "beta" and "gamma" (as you asked mid-task) and printed it again.
The file now reads alpha, beta, gamma, one per line, and the output confirms it.
```

## Polling pattern

MCP tools return text, so pull `session` and `next_since` out of the header and pass `next_since` back as `since`:

```python
import re

digest = cc_start(prompt="Fix the failing test in tests/test_parse.py and report the files you changed.",
                  backend="claude", cwd="/srv/repo")
sid = re.search(r"session (\w+)", digest).group(1)

while "state=working" in digest or "state=starting" in digest:
    since = int(re.search(r"next_since=(\d+)", digest).group(1))
    digest = cc_wait(session=sid, since=since, wait_seconds=120)
```

Notes on the loop:

- `cc_start` already waits up to `wait_seconds`, so many short tasks finish in the first call.
- Each `cc_wait` returns after at most 240 seconds even if the turn is still running; call it again. Long waits are safe because the daemon, not the HTTP request, owns the work.
- Send a steer with `cc_send` while the session is working if it drifts; do not start a second session for a correction.
- `cc_list` before starting if the concurrency cap may be reached; `cc_stop` frees a slot.
- Errors from the tools (unknown session, usage guard, concurrency cap) arrive as MCP errors with the message text.

See [Agent integration](Agent-Integration.md) for wiring an MCP client to this endpoint.
