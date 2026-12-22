# Agent integration

ccbridge is built for an external agent or harness that needs to use Claude Code or Codex: an MCP client, an agent framework, an orchestrator or a plain script. This page covers connecting a client, writing briefs, and the polling loop.

## Why it is asynchronous

A coding task can run for minutes and may need course corrections. A single blocking call per job is fragile: the client's tool timeout expires, the transport drops, and the work is lost or duplicated. ccbridge solves this by keeping the work in the daemon:

- `cc_start` returns after `wait_seconds` (default 90, hard cap 240) whether or not the task is done.
- If it is not done, `cc_wait` polls for progress; each call is bounded and safe to repeat.
- `cc_send` injects a steer into the running turn or starts a follow-up in the same conversation.
- The session survives client disconnects, HTTP timeouts and daemon-side idle closes (the process resumes with `--resume`, or `thread/resume` on codex).

This replaces a blocking request/response design, such as an A2A adapter with one call per job, that timed out on long work.

## Connect an MCP client

ccbridge serves streamable HTTP at `/mcp/`. Any MCP client that supports streamable HTTP works; only the URL and an auth header are needed.

```
URL:     http://<bridge-host>:9012/mcp/
Header:  Authorization: Bearer <CCBRIDGE_TOKEN>
```

If the client cannot send custom headers, put the daemon behind a reverse proxy that adds the header, or use a client that can. There is no token in the URL.

A generic `mcpServers`-style configuration looks like this (client key names vary):

```json
{
  "mcpServers": {
    "ccbridge": {
      "type": "streamable-http",
      "url": "http://localhost:9012/mcp/",
      "headers": { "Authorization": "Bearer <CCBRIDGE_TOKEN>" }
    }
  }
}
```

Clients that take a YAML config usually look like this. Hermes Agent is one example; any client with URL plus header options is configured the same way:

```yaml
# ~/.hermes/config.yaml, on the host where Hermes runs
mcp_servers:
  ccbridge:
    url: http://<bridge-host>:9012/mcp/
    headers:
      Authorization: Bearer <CCBRIDGE_TOKEN>
    timeout: 300
```

Replace `<bridge-host>` with the machine running ccbridge (`localhost` when the client runs on the same host). `timeout` is the client-side tool timeout in seconds. Keep it above the largest `wait_seconds` you pass (240 is the server cap), so a long poll is not cut off by the client. Keep the trailing slash on `/mcp/`.

A script that does not speak MCP can use the [REST API](REST-API.md) with the same token. `ccb` is a working example of that: it is a thin HTTP client and its subcommands map one to one onto the routes.

After adding the server, the eight `cc_*` tools appear in the agent's tool list. They are described in [MCP tools](MCP-Tools.md).

## Writing a brief

The session has none of the calling agent's conversation context, and `AskUserQuestion` is disabled. Write each prompt as a complete brief:

- **Task**: what to do, in concrete terms. Name files and paths when you know them.
- **Where**: pass `cwd` explicitly. Do not assume the daemon's default directory is the right repository.
- **Definition of done**: what the final report must contain, for example "list every file you changed and the test command you ran".
- **Constraints**: what not to touch, coding style, commands that must pass.
- **Questions**: tell it to end the turn with a clear question if a decision is required. It cannot ask interactively; on codex, a question addressed to the user is answered with an empty reply.
- **Scope**: one task or one coherent change per session. Long multi-topic sessions get slower and harder to steer.

A useful brief:

```
In /srv/repo, fix the failing test in tests/test_parse.py without changing the
public API. Run the test file and report: the root cause, every file you changed,
the command you ran, and anything you could not verify. If a product decision is
needed, stop and ask at the end.
```

## Polling loop

1. `cc_start(prompt, backend="claude", cwd="/srv/repo")`. This already waits up to `wait_seconds`.
2. If the digest header says `state=working` or `state=starting`, read `next_since` and call `cc_wait(session, since=next_since, wait_seconds=120)`.
3. Repeat until the header says `state=idle`, `state=failed` or `state=stopped`.
4. Read the `=== FINAL REPLY (last turn) ===` section, or call `cc_result` if the digest elided it.

```python
import re

def sid_and_since(digest):
    sid = re.search(r"^session (\S+)", digest, re.M).group(1)
    since = int(re.search(r"next_since=(\d+)", digest).group(1))
    return sid, since

digest = cc_start(prompt=brief, backend="claude", cwd="/srv/repo")
sid, since = sid_and_since(digest)

while re.search(r"state=(working|starting)", digest):
    digest = cc_wait(session=sid, since=since, wait_seconds=120)
    _, since = sid_and_since(digest)
```

The same loop works through the REST API with `POST /api/start`, `GET /api/wait?since=...` and JSON snapshots, which avoids parsing text.

## Steering

If the work is drifting, send a correction to the same session instead of starting another one:

```
cc_send(session=sid, message="Leave the public API alone; only change tests/test_parse.py.")
```

While the session is `working`, the message reaches the model at the next tool step. If the session went idle between your check and the send, the same call becomes a follow-up turn in the same conversation, so the result is still coherent. The digest marks injected messages `(steer)`.

Use `cc_interrupt` when the current turn is clearly wrong and you want to redirect without waiting for it to finish; the session stays alive.

## Choosing a backend

| Situation | Backend |
|---|---|
| Real changes on the host, debugging, anything where quality matters | `claude` |
| The same work with GPT models on a ChatGPT plan or OpenAI API key | `codex` |
| Work you want routed to a configured compatible endpoint | a provider name from `config.json` |
| Provider or Codex usage guard returns `BLOCKED:` | another backend, or the same one with `force` if the overspend is acceptable |

Concurrency is capped per backend (`max_concurrent`, default 3 for `claude`, 3 for `codex` and 3 for any provider). When the cap is reached, start returns an error (`429` over REST); wait for a session to finish or `cc_stop` one you no longer need.

A `codex` session uses the Codex CLI login on the host, so the account the daemon runs as must be logged in to Codex. The model comes from `codex.default_model`, else the Codex `config.toml` selection; `effort` is passed per turn (`low`, `medium`, `high`, `xhigh`). Steering and follow-ups work the same way as on `claude`: a message that arrives while the session is working becomes `turn/steer`. See [Configuration](Configuration.md#codex).

## Handling failures

- `state=failed` in the digest or snapshot: read `error`, then `cc_result` and the recent events for the last stderr or `api_error` entry. A follow-up `cc_send` respawns the session and resumes the conversation.
- Unknown session or ambiguous prefix/title: the tool returns an error. Use the full id from `cc_list`.
- `401`: wrong or missing token. `403`: provider or Codex usage guard. `429`: concurrency cap. `500` from `/api/*`: the daemon has no token configured.
- A codex turn that ends `failed` appends `(turn failed: <error>)` to the reply and marks the result as an error; the reason also arrives as an `error` system event.

## Security

The daemon runs Claude Code sessions with `--permission-mode bypassPermissions` and codex sessions with `approval_policy` `never` and the `danger-full-access` sandbox. Everyone who can reach `/mcp/` or `/api/*` with the token can run commands as the daemon's user. Bind to localhost or a private network, restrict the port at the firewall, and give the token only to the agents that need it. See [Running as a service](Running-as-a-Service.md).
