# ccbridge

A small Python daemon that runs long-lived, steerable Claude Code sessions and exposes them to other agents.

**Status:** early (version 0.1.0), working, tested locally. 48 pytest tests. Windows 11 is the tested platform; Linux and macOS should work but have seen less use.

## What it does

Each session is one long-running Claude Code process started as:

```
claude -p --input-format stream-json --output-format stream-json --verbose --replay-user-messages ...
```

The daemon keeps that process alive between tasks and gives other programs a way to talk to it:

- **MCP over streamable HTTP** at `/mcp/`, with the tools `cc_start`, `cc_wait`, `cc_send`, `cc_interrupt`, `cc_result`, `cc_list`, `cc_stop` and `cc_usage`. Any MCP client, for example a Hermes Agent, can drive Claude Code on the host.
- **A `ccb` CLI** and a small **REST API** under `/api/*` for work from a terminal or from Claude Code itself.

Sessions are asynchronous and steerable:

- A message sent while a turn is running is injected at the next tool step (steering).
- A message sent while the session is idle starts a follow-up turn in the same conversation.
- Idle processes are closed after `idle_ttl_s` and resumed transparently with `--resume` on the next message, so a session outlives its process.

## Two backends

| Backend | What it runs | Default model | Notes |
|---|---|---|---|
| `claude` | Your normal Claude Code login | CLI default | Normal settings, hooks and MCP servers. |
| `ollama` | The same harness pointed at Ollama Cloud's Anthropic-compatible endpoint (`ANTHROPIC_BASE_URL=https://ollama.com`) | `ollama_default_model` (`deepseek-v4.1-flash`) | Runs with `--bare` by default. Billed to the Ollama plan, not Claude. |

The `ollama` backend exists so a Claude Code session can hand scoped work to cheap or flat-rate models without spending Claude plan usage. The MCP interface exists so other agents have an asynchronous, steerable way to run Claude Code; it replaces a blocking request/response call that timed out on long jobs.

A real session transcript, including a steer sent mid-task, is in [docs/assets/demo-transcript.txt](assets/demo-transcript.txt): one turn on `ollama:deepseek-v4.1-flash`, 28 events, with the steer arriving as event 15 while tools were still running.

## Requirements

- Python 3.10 or newer.
- Claude Code installed and logged in on the same machine, under the account the daemon runs as.
- For the `ollama` backend: an Ollama Cloud API key in `OLLAMA_API_KEY`.
- `CCBRIDGE_TOKEN` is required. The server refuses to start without it.

## Quick start

```bash
git clone https://github.com/computator1200/ccbridge
cd ccbridge
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e .
cp .env.example .env            # Windows: copy .env.example .env
                                # then set CCBRIDGE_TOKEN (required) and optionally OLLAMA_API_KEY
python -m ccbridge
```

In another terminal, with the virtualenv activated:

```bash
ccb run -b claude -C /path/to/repo "List the files in this repository and summarize what it does"
```

`ccb` reads `CCBRIDGE_TOKEN` from the environment or from `.env` in `CCBRIDGE_HOME`. The daemon listens on `0.0.0.0:9012` by default; `GET /health` is unauthenticated:

```bash
curl http://localhost:9012/health
```

## Security

Sessions run with `--permission-mode bypassPermissions`. The daemon is therefore effectively remote code execution for anyone holding `CCBRIDGE_TOKEN`. Bind it to localhost or a private network, keep the token secret, and treat the MCP endpoint like an SSH login. See [Running as a service](Running-as-a-Service.md) for binding and firewall examples.

## Documentation

| Page | Contents |
|---|---|
| [Architecture](Architecture.md) | Process model, stream-json duplex, session states, steering, idle reaper, persistence |
| [MCP tools](MCP-Tools.md) | Every `cc_*` tool, parameters and defaults, digest format, polling |
| [CLI](CLI.md) | Every `ccb` subcommand, flag and exit code |
| [REST API](REST-API.md) | Every `/api/*` route, method, parameters, status codes |
| [Configuration](Configuration.md) | `CCBRIDGE_HOME`, `.env`, every `config.json` key and default |
| [Ollama backend](Ollama-Backend.md) | Environment variables, `--bare`, model switching, fallbacks, usage guard, limits |
| [Agent integration](Agent-Integration.md) | Connecting an MCP client, example configs, briefs and polling loops |
| [Running as a service](Running-as-a-Service.md) | systemd unit, NSSM on Windows, the known gotchas |
| [Troubleshooting](Troubleshooting.md) | Symptom, cause and fix table |

## License and version

MIT. Version 0.1.0. Source: <https://github.com/computator1200/ccbridge>.
