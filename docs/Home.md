# ccbridge

A small Python daemon that runs long-lived, steerable Claude Code and Codex sessions and lets an external agent or harness use them.

**Status:** early (version 0.3.0), working, tested locally. 159 pytest tests. Windows 11 is the tested platform; Linux and macOS should work but have seen less use.

## What it does

An MCP client, agent framework, orchestrator or script needs to hand work to a coding agent, watch it, correct it, and pick up the answer later. A single blocking call per task does not fit that: it times out, loses the connection, and cannot be redirected once started.

ccbridge gives the caller a session instead:

- start a task with `cc_start` and get an id plus a cursor back within `wait_seconds`;
- poll `cc_wait` with `next_since` for only the new events;
- steer a running turn with `cc_send`, or send a follow-up to an idle one;
- interrupt with `cc_interrupt`, stop the process with `cc_stop`, and resume later;
- read the result with `cc_result`.

A `claude` session is one long-running Claude Code process started as:

```
claude -p --input-format stream-json --output-format stream-json --verbose --replay-user-messages ...
```

A `codex` session is one `codex app-server` process, driven over stdio JSON-RPC.

The daemon keeps that process alive between tasks and gives other programs a way to talk to it:

- **MCP over streamable HTTP** at `/mcp/`, with the tools `cc_start`, `cc_wait`, `cc_send`, `cc_interrupt`, `cc_result`, `cc_list`, `cc_stop` and `cc_usage`. Any MCP client can drive Claude Code or Codex on the host.
- **A `ccb` CLI** and a small **REST API** under `/api/*` for work from a terminal or from another program that would rather speak JSON.

Sessions are asynchronous and steerable:

- A message sent while a turn is running is injected at the next tool step (steering), or sent as `turn/steer` on the `codex` backend.
- A message sent while the session is idle starts a follow-up turn in the same conversation.
- Idle processes are closed after `idle_ttl_s` and resumed transparently on the next message (`--resume` for Claude Code, `thread/resume` for Codex), so a session outlives its process.

## Backends

A session's backend is `claude`, which uses the host's normal Claude Code login, `codex`, which uses the host's Codex CLI login, or the name of a provider configured in `config.json`.

| Backend | What it runs | Default model | Notes |
|---|---|---|---|
| `claude` | Your normal Claude Code login | CLI default | Normal settings, hooks and MCP servers. |
| `codex` | `codex app-server`, using the normal Codex CLI login (ChatGPT plan or API key) | `codex.default_model`, else the Codex `config.toml` selection | GPT models; `approval_policy` `never` and sandbox `danger-full-access` by default. Alias: `openai`. |
| `<provider>` | The same harness pointed at a configured Anthropic-compatible endpoint | that provider's `default_model` | Runs with `--bare` by default. |

A provider entry named `claude` or `codex` is ignored; those names are the built-in backends.

Codex settings live in the `codex` block of `config.json` (executable, `CODEX_HOME`, default model, sandbox, approval policy and the two usage caps). The plan usage guard refuses new sessions at those caps, `ccb usage --provider codex` shows the numbers, and `ccb models --provider codex` / `ccb model set NAME --provider codex` list and change the model.

Providers are optional and generic; see [Providers](Providers.md) for the schema and the environment a provider session receives.

## Requirements

- Python 3.10 or newer.
- Claude Code installed and logged in on the same machine, under the account the daemon runs as.
- Codex CLI installed and logged in under that account if you use the `codex` backend.
- A key for a provider only if you configure one; the variable name comes from that provider's `api_key_env`.
- `CCBRIDGE_TOKEN` is required. The server refuses to start without it.

## Quick start

```bash
git clone https://github.com/computator1200/ccbridge
cd ccbridge
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e .
cp .env.example .env            # Windows: copy .env.example .env
                                # then set CCBRIDGE_TOKEN (required)
python -m ccbridge
```

In another terminal, with the virtualenv activated:

```bash
ccb run -b claude -C /path/to/repo "List the files in this repository and summarize what it does"
ccb run -b codex -C /path/to/repo "List the files in this repository and summarize what it does"
```

`ccb` reads `CCBRIDGE_TOKEN` from the environment or from `.env` in `CCBRIDGE_HOME`. The daemon listens on `0.0.0.0:9012` by default; `GET /health` is unauthenticated:

```bash
curl http://localhost:9012/health
```

## Security

Claude Code sessions run with `--permission-mode bypassPermissions`; codex sessions run with `approval_policy` `never` and the `danger-full-access` sandbox. The daemon is therefore effectively remote code execution for anyone holding `CCBRIDGE_TOKEN`. Bind it to localhost or a private network, keep the token secret, and treat the MCP endpoint like an SSH login. See [Running as a service](Running-as-a-Service.md) for binding and firewall examples.

## Documentation

| Page | Contents |
|---|---|
| [Architecture](Architecture.md) | Process model, stream-json duplex and Codex JSON-RPC, session states, steering, idle reaper, persistence |
| [MCP tools](MCP-Tools.md) | Every `cc_*` tool, parameters and defaults, digest format, polling |
| [CLI](CLI.md) | Every `ccb` subcommand, flag and exit code |
| [Rooms](Rooms.md) | Group chats between several models: protocol, usage, limits |
| [REST API](REST-API.md) | Every `/api/*` route, method, parameters, status codes |
| [Configuration](Configuration.md) | `CCBRIDGE_HOME`, `.env`, every `config.json` key and default |
| [Providers](Providers.md) | The `providers` schema, environment, `--bare`, models, fallbacks, usage guard |
| [Agent integration](Agent-Integration.md) | Connecting an MCP client, example configs, briefs and polling loops |
| [Running as a service](Running-as-a-Service.md) | systemd unit, NSSM on Windows, the known gotchas |
| [Troubleshooting](Troubleshooting.md) | Symptom, cause and fix table |
| [Changelog](CHANGELOG.md) | Release notes, currently 0.3.0 |

## License and version

MIT. Version 0.3.0. Source: <https://github.com/computator1200/ccbridge>.
