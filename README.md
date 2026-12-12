<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&amp;color=gradient&amp;height=200&amp;section=header&amp;text=ccbridge&amp;fontSize=70&amp;fontColor=ffffff&amp;desc=Steerable%20Claude%20Code%20sessions%20for%20agents%20and%20cheap%20subagents&amp;descAlignY=62&amp;descSize=16" alt="ccbridge — Steerable Claude Code sessions for agents and cheap subagents">
</p>

<p align="center">
  <a href="https://github.com/computator1200/ccbridge/actions/workflows/ci.yml"><img src="https://github.com/computator1200/ccbridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3da639" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776ab" alt="Python >= 3.10">
  <img src="https://img.shields.io/badge/MCP-streamable%20HTTP-8b5cf6" alt="MCP: streamable HTTP">
  <img src="https://img.shields.io/badge/release-v0.1.0-blue" alt="Release v0.1.0">
</p>

<p align="center">
  <a href="#how-it-works"><img src="https://img.shields.io/badge/How_it_works-1e293b?style=for-the-badge" alt="How it works"></a>
  <a href="#in-action"><img src="https://img.shields.io/badge/In_action-1e293b?style=for-the-badge" alt="In action"></a>
  <a href="#quickstart"><img src="https://img.shields.io/badge/Quickstart-0ea5e9?style=for-the-badge" alt="Quickstart"></a>
  <a href="#ollama-backend"><img src="https://img.shields.io/badge/Ollama_backend-1e293b?style=for-the-badge" alt="Ollama backend"></a>
  <a href="#configuration"><img src="https://img.shields.io/badge/Configuration-1e293b?style=for-the-badge" alt="Configuration"></a>
  <a href="#security"><img src="https://img.shields.io/badge/Security-1e293b?style=for-the-badge" alt="Security"></a>
</p>

ccbridge keeps Claude Code sessions alive behind a small daemon and exposes them over MCP and HTTP, so another agent can start a task, steer it mid-turn and collect the result without holding one long request open — and the same harness can run on cheap Ollama Cloud models instead of spending Claude plan usage.

## How it works

```text
  MCP client (Hermes Agent, any MCP agent)      ccb CLI (shell, Claude Code, scripts)
        │                                              │
        │  streamable HTTP  /mcp/                      │  REST  /api/*
        └───────────────────┬──────────────────────────┘
                            │  Authorization: Bearer <CCBRIDGE_TOKEN>
                            ▼
                ┌───────────────────────┐
                │    ccbridge daemon    │  :9012
                │ sessions, steering,   │
                │ caps, usage guard     │
                └───────────┬───────────┘
                            │ stdin/stdout stream-json
             ┌──────────────┴──────────────┐
             ▼                             ▼
       claude -p …                   claude -p …
       backend=claude                backend=ollama
             │                             │
             ▼                             ▼
       Anthropic API                 Ollama Cloud
       (your Claude login)           (Anthropic-compatible)
```

Each session is one `claude -p --input-format stream-json --output-format stream-json` process. The daemon writes user messages to its stdin and parses the JSON lines on stdout; assistant text, tool calls, tool results and turn results become events on the session.

- **Async by design.** Waiting MCP calls (`cc_start`, `cc_wait`, `cc_send`) return after at most `wait_seconds` (capped at 240 s) with a digest and a `next_since` cursor; poll `cc_wait` for only the new events. Nothing depends on one long-held HTTP request.
- **Steering.** A message sent while a turn is running is written to stdin and injected by Claude Code at the next tool step. A message sent while idle starts a follow-up turn in the same conversation.
- **Sessions outlive processes.** Idle processes are closed after `idle_ttl_s` (default 1200 s) and respawned with `--resume <session id>` on the next message.

**MCP tools:** `cc_start` · `cc_wait` · `cc_send` · `cc_interrupt` · `cc_result` · `cc_list` · `cc_stop` · `cc_usage`

**REST:** `POST /api/start`, `/api/send`, `/api/interrupt`, `/api/stop`, `/api/probe`, `/api/model`; `GET /api/wait`, `/api/list`, `/api/usage`, `/api/models`; `GET /health` (no token).

## In action

<img src="docs/assets/demo.svg" alt="Terminal excerpt of a ccbridge session: a task runs, a steer arrives mid-turn, the session adapts and the turn completes" width="960">

A real session, trimmed for width (ollama backend, `deepseek-v4.1-flash`). The steer at `[15]` arrives after the Bash call logged at `[14]` and before its result at `[16]`, so it lands while that call is still running: it is logged as `(steer)` and Claude Code injects it at the next tool step, in the same turn. The session then edits the docstring, re-runs the command, keeps going and reports `turn done (10 steps, 12.5s)`.

<details>
<summary>Full transcript (text)</summary>

```text
session 030df929 [ollama:deepseek-v4.1-flash] state=idle turns=1 next_since=28
[1] 👤 Create primes.py with a function primes(n) returning the primes below n, then run it using separate Bash calls: first 'python primes.py' (print primes below 50), then 'python -c "from primes import primes; print(len(primes(10000)))"'. Then summarize.
[2] · system: process started
[3] · system: init model=deepseek-v4.1-flash claude_session=6ed237d5-d3b3-424f-b17e-40f8494ddbdc
[4] 💬 I'll create the file, then run the two commands in separate calls.
[5] 🔧 Bash: Create primes.py with sieve-based primes function
[6] 🔧 Bash: Run primes.py to print primes below 50
[7]   → --- file written ---
def primes(n):
    """Return a list of all primes below n."""
    if n < 3:
        return []
    sieve = bytearray([1]) * n
    sieve[0] = sieve[1] = 0
    for i in range(2, int…
[8]   → ERR Exit code 127
/usr/bin/bash: line 1: python: command not found
[9] 💬 `python` isn't on PATH here. Let me check what's available.
[10] 🔧 Bash: Locate an available Python interpreter
[11]   → ERR Exit code 127
~/.local/bin/python3.12
/c/Windows/py
[12] 🔧 Bash: Run primes.py with python3
[13]   → /usr/bin/bash: line 1: python3: command not found
exit=127
[14] 🔧 Bash: Test python3.12 full path and py launcher
[15] 👤 (steer) STEER: also add a docstring to primes() and re-run the first command once more
[16]   → --- version ---
Python 3.12.13
exit=0
--- py ---
No installed Python found!
exit=112
--- py -3 ---
No installed Python found!
exit=112
[17] 💬 Note: `python` isn't on PATH, so I'm invoking `~/.local/bin/python3.12` directly. `primes()` already had a docstring — I'll expand it per your steer, then re-run the first command.
[18] 🔧 Edit: C:\ccbdemo-20261212\primes.py
[19]   → The file C:\ccbdemo-20261212\primes.py has been updated successfully.
[20] 🔧 Bash: Re-run primes.py to print primes below 50
[21]   → [2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47]
[22] 💬 First command now works. Running the second command.
[23] 🔧 Bash: Count primes below 10000 via module import
[24]   → 1229
[25] 🔧 Bash: Check edge cases and cross-check known prime counts
[26]   → primes(2)  -> []
primes(10) -> [2, 3, 5, 7]
primes(0)  -> []
len(primes(100)) -> 25 (expected 25)
sum(primes(50)) -> 328
[27] 💬 ## Summary

**File created:** `C:\ccbdemo-20261212\primes.py`

`primes(n)` returns all primes strictly below `n`, implemented as a Sieve of Eratosthenes using a `bytearray` and slice-assignment to cross out multiples (O(n log log n) time, O(n) memory). The `__main__` block prints `primes(50)`.

**Results:**

| Command | Output |
|---|---|
| `python primes.py` (step 1, re-run after docstring edit) | `[2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47]` |
| `python -c "from primes import primes; print(len(primes(10000)))"` (step 2) | `1229` |

`1229` matches the known value of π(10000), an…
[28] ✔ turn done (10 steps, 12.5s)

=== FINAL REPLY (last turn) ===
## Summary

**File created:** `C:\ccbdemo-20261212\primes.py`

`primes(n)` returns all primes strictly below `n`, implemented as a Sieve of Eratosthenes using a `bytearray` and slice-assignment to cross out multiples (O(n log log n) time, O(n) memory). The `__main__` block prints `primes(50)`.

**Results:**

| Command | Output |
|---|---|
| `python primes.py` (step 1, re-run after docstring edit) | `[2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47]` |
| `python -c "from primes import primes; print(len(primes(10000)))"` (step 2) | `1229` |

`1229` matches the known value of π(10000), and a follow-up check confirmed `len(primes(100)) == 25`. Edge cases behave: `primes(0)` and `primes(2)` return `[]`.

**On your mid-turn steer:** `primes()` already had a one-line docstring, so I expanded it into a full Args/Returns docstring covering runtime/memory and the exclusive-bound semantics, then re-ran step 1 once more — output unchanged, as expected since only a docstring changed.

**One thing that differs from your instructions:** `python` is not on PATH in this environment (`Exit code 127: python: command not found`), and neither is `python3` — despite `which python3` reporting a path, executing it fails. The `py` launcher reports "No installed Python found!" (exit 112). I therefore ran all commands with the working interpreter `~/.local/bin/python3.12` (Python 3.12.13), with the exact same arguments you specified. If you want `python primes.py` to literally work, that interpreter's directory needs to be added to PATH — I did not modify your PATH or any environment config.
```

</details>

## Features

| Feature | What it does |
|---|---|
| **Long-lived sessions** | One Claude Code process per session, kept alive across turns; idle-close and `--resume` make this invisible to callers. |
| **Steering** | `cc_send` / `ccb send` mid-turn reaches the model at the next tool step instead of starting a second turn. |
| **Two backends** | `claude` uses your Claude Code login; `ollama` points the same harness at Ollama Cloud's Anthropic-compatible API. |
| **Interrupt and stop** | `cc_interrupt` is like pressing Esc; `cc_stop` closes the process but keeps the conversation for a later message. |
| **Concurrency caps** | Per-backend limit on simultaneously working sessions (`max_concurrent`). |
| **Usage guard** | Optional: refuse new `ollama` sessions above weekly/session usage caps parsed from a page you configure. |
| **Model switching** | `ccb model set` probes for tool-calling, saves to `config.json`, applies to the next session — no restart. |
| **Fallback models** | `ollama_fallback_models` is passed as `--fallback-model`; a `FALLBACK` event is logged if another model served the turn. |
| **Persistence** | `data/sessions/<id>/` keeps `meta.json`, `events.jsonl` and the raw `raw.jsonl` stream. |
| **Auth** | Bearer token required on `/mcp/` and `/api/*`; the daemon refuses to start without one. |

## Quickstart

Requirements: Python 3.10+ and the Claude Code CLI installed and logged in (for the `claude` backend). An Ollama Cloud API key is only needed for the `ollama` backend.

```bash
pip install git+https://github.com/computator1200/ccbridge
```

This installs `ccbridge` (the daemon) and `ccb` (the client). The daemon reads `.env` and `config.json` from `$CCBRIDGE_HOME`, else the source checkout it runs from, else `~/.ccbridge` — which is the location for a plain pip install.

```bash
cp .env.example .env        # in a checkout
# pip install without a checkout: put the same keys in ~/.ccbridge/.env

# Required: shared bearer token. Generate one with:
python -c "import secrets;print(secrets.token_urlsafe(32))"
# then set CCBRIDGE_TOKEN=<that value> in .env

# Only for the ollama backend:
# OLLAMA_API_KEY=...
```

The daemon refuses to start if `CCBRIDGE_TOKEN` is empty.

```bash
ccbridge                                  # binds 0.0.0.0:9012 by default

# or, recommended, loopback only (on Windows set it in the environment):
export CCBRIDGE_HOST=127.0.0.1
ccbridge

curl -s http://127.0.0.1:9012/health      # {"ok":true,"sessions":0}
```

Start a session from the CLI:

```bash
ccb run 'summarize the files in this directory'          # ollama backend (default for ccb; needs OLLAMA_API_KEY)
ccb run -b claude 'find the failing test and fix it'     # your Claude subscription
```

`ccb run` blocks until the turn finishes and prints the final reply; if it times out it prints the session id so you can `ccb wait <id>`. Other subcommands: `ccb start`, `wait`, `send`, `tail`, `result`, `interrupt`, `stop`, `list`, `usage`, `models`, `model`.

Connect an MCP client to `http://127.0.0.1:9012/mcp/` with the token as a bearer header:

```json
{
  "mcpServers": {
    "ccbridge": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:9012/mcp/",
      "headers": { "Authorization": "Bearer YOUR_CCBRIDGE_TOKEN" }
    }
  }
}
```

The key names above follow the common `mcpServers` convention; adjust them to your client's format. `cc_start` defaults to `backend="claude"`; pass `backend="ollama"` for an Ollama session. A typical loop is `cc_start` → `cc_wait(since=next_since)` while state is `working` → `cc_result` at the end, with `cc_send` at any point to steer.

## Ollama backend

The `ollama` backend runs the same Claude Code harness against Ollama Cloud's Anthropic-compatible endpoint. Work is billed to the Ollama plan, not Claude.

| | `claude` | `ollama` |
|---|---|---|
| Auth | local Claude Code login | `OLLAMA_API_KEY` |
| Model | Claude Code default (`--model` optional) | `ollama_default_model` |
| Settings | normal user settings, hooks, MCP servers, CLAUDE.md | `--bare` by default |
| Billing | Claude plan | Ollama plan |
| Default concurrency | 3 | 6 |

For `backend=ollama` the daemon strips inherited `ANTHROPIC_*` variables and sets:

| Variable | Value |
|---|---|
| `ANTHROPIC_BASE_URL` | `ollama_base_url` (default `https://ollama.com`) |
| `ANTHROPIC_AUTH_TOKEN` | `OLLAMA_API_KEY` |
| `ANTHROPIC_API_KEY` | empty |
| `ANTHROPIC_DEFAULT_OPUS_MODEL`, `..._SONNET_MODEL`, `..._HAIKU_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL` | the session model |
| `DISABLE_TELEMETRY`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | `1` |

Ollama sessions start with `--bare` (no hooks, plugins, user MCP servers or CLAUDE.md) unless you pass `--full` to `ccb run` or `ccb start`.

**Model switching.** The default lives in `config.json` as `ollama_default_model` (currently `deepseek-v4.1-flash`) and is re-read per session, so no daemon restart is needed.

```bash
ccb model                                  # show default + fallbacks
ccb model probe NAME                       # answers, and emits a tool call?
ccb model set NAME --fallbacks a,b         # probe first, then save to config.json
ccb model set NAME --no-probe              # save without probing
ccb models                                 # list models on Ollama Cloud
ccb run -m NAME 'task'                     # override for one session
```

MCP `cc_start(model=...)` and the REST `model` field do the same per session. `ccb model set` writes `config.json` only after the probe passes (unless `--no-probe`).

**Fallbacks.** `ollama_fallback_models` is passed as `--fallback-model` (the session's current model is skipped). When a turn is served by a different model, the session records a `FALLBACK` system event. If that happens every turn, the default model is probably unavailable or deprecated: probe and switch.

**Usage guard.** Point `usage_url` at an HTML page that renders `Session usage N% used` and `Weekly usage N% used` (an optional `<span id="snap" data-time="...Z">` is used for the snapshot age). New `ollama` sessions are refused when weekly usage is at or above `ollama_weekly_max_pct` (80) or 5-hour session usage is at or above `ollama_session_max_pct` (90); resuming a closed ollama session is checked the same way. An empty `usage_url` disables the guard. Inspect it with `ccb usage`, the `cc_usage` MCP tool or `GET /api/usage`; `force=true` (MCP), `--force` (CLI) or `force` (REST) bypasses it for one session.

## Configuration

`config.json` is optional — the built-in defaults are shown below. `config.example.json` ships a copy with example values and an inline `_comment` guide.

| Key | Default | Meaning |
|---|---|---|
| `claude_exe` | `""` | Claude Code executable. Empty = auto-detect: config value → `PATH` → `~/.local/bin/claude(.exe)` → `claude`. |
| `default_cwd` | `<home>/ccbridge-work` | Working directory for new sessions when the caller does not pass one. |
| `ollama_base_url` | `https://ollama.com` | Anthropic-compatible endpoint used by the `ollama` backend. |
| `ollama_default_model` | `deepseek-v4.1-flash` | Default model for the `ollama` backend. |
| `ollama_fallback_models` | `["deepseek-v4.1-flash"]` | Models tried in order when the default is unavailable; the current model is skipped. |
| `usage_url` | `""` | Usage page for the guard. Empty disables it. |
| `ollama_weekly_max_pct` | `80.0` | Block new `ollama` sessions at or above this weekly usage percentage. |
| `ollama_session_max_pct` | `90.0` | Block new `ollama` sessions at or above this 5-hour session usage percentage. |
| `max_concurrent` | `{"claude": 3, "ollama": 6}` | Maximum simultaneously working sessions per backend. |
| `idle_ttl_s` | `1200` | Close an idle session process after this many seconds; it resumes on the next message. |
| `max_events_kept` | `4000` | Recent events kept in memory per session (all events are still appended to `events.jsonl`). |

Environment:

| Variable | Default | Meaning |
|---|---|---|
| `CCBRIDGE_TOKEN` | *(required)* | Bearer token for `/api/*` and `/mcp/`. The daemon will not start without it. |
| `OLLAMA_API_KEY` | — | Ollama Cloud API key, used only by the `ollama` backend. |
| `CCBRIDGE_HOST` | `0.0.0.0` | Bind address. |
| `CCBRIDGE_PORT` | `9012` | Bind port. |
| `CCBRIDGE_HOME` | auto | Directory holding `.env`, `config.json` and `data/`. |
| `CCBRIDGE_URL` | `http://127.0.0.1:9012` | Daemon URL used by the `ccb` CLI. |

`CCBRIDGE_TOKEN` and `OLLAMA_API_KEY` can be set in the environment or in `.env`; the other variables are read from the process environment.

## Security

Sessions run with `--permission-mode bypassPermissions` (and `AskUserQuestion` disabled), so **anyone with `CCBRIDGE_TOKEN` can run arbitrary commands, read and write files, and reach the network as the user running the daemon.** Treat the token like shell access to that account.

- Bind to `127.0.0.1` or a private network (WireGuard, Tailscale, a LAN you control). The default is `0.0.0.0:9012`; restrict it with `CCBRIDGE_HOST` and a firewall. Do not expose it to the internet.
- Only `/health` is unauthenticated. Everything else requires `Authorization: Bearer <token>`; the daemon refuses to start without a token, and the comparison is constant-time.
- Run the daemon as a dedicated, unprivileged user; it has no sandbox beyond Claude Code's permission mode.
- Generate a long random token, keep `.env` out of git (it is gitignored), and rotate the token if it leaks. `OLLAMA_API_KEY` is also visible to the child processes it spawns.
- DNS-rebinding protection is disabled on the MCP transport; the bearer token is the access boundary. Terminate TLS or use a VPN if traffic crosses an untrusted network.

## Running as a service

Linux, systemd user unit:

```ini
# ~/.config/systemd/user/ccbridge.service
[Unit]
Description=ccbridge daemon
After=network-online.target

[Service]
ExecStart=%h/.local/bin/ccbridge
Environment=CCBRIDGE_HOST=127.0.0.1
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now ccbridge
loginctl enable-linger "$USER"    # start at boot without a login session
```

Adjust `ExecStart` if pip installed `ccbridge` somewhere else; the token and `config.json` are read from `~/.ccbridge` (or `CCBRIDGE_HOME`).

Windows, NSSM:

```bat
nssm install CCBridge "C:\path\to\python.exe" -m ccbridge
nssm set CCBridge AppDirectory "C:\ccbridge"
nssm set CCBridge AppEnvironmentExtra CCBRIDGE_HOME=C:\ccbridge
nssm set CCBridge AppRotateOnline 0
nssm start CCBridge
```

Put `CCBRIDGE_TOKEN` and `OLLAMA_API_KEY` in `C:\ccbridge\.env`. The bind address still defaults to `0.0.0.0`; add `CCBRIDGE_HOST=127.0.0.1` to `AppEnvironmentExtra` (for example with `nssm edit CCBridge`) to keep it on loopback. `AppRotateOnline 0` avoids an NSSM stop hang when online log rotation is enabled.

## Status

Early (0.1.0), working, tested locally: 48 pytest tests pass and the transcript above is from a live daemon session. Windows 11 is the tested platform; Linux and macOS should work but have not been exercised. Expect config and API changes before 1.0.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 computator1200.
