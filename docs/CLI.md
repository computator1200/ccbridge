# CLI (`ccb`)

`ccb` is a thin client for a running ccbridge daemon. It speaks the [REST API](REST-API.md) and prints the same digest as the MCP tools. The installed console script and `python -m ccbridge.cli` run the same code.

```
ccb run    [-b NAME] [-C DIR] [-m MODEL] [-t SECS] [--progress] PROMPT|-|@file
ccb start  [same flags] PROMPT
ccb wait   ID [-t SECS] [--since N] [--event] [--progress]
ccb send   ID MESSAGE [-t SECS]
ccb tail   ID [--since N]
ccb result ID
ccb interrupt ID
ccb stop ID
ccb list
ccb usage  [--provider NAME]
ccb model  [show|set|probe] [NAME] [--provider NAME] [--fallbacks a,b] [--no-probe]
ccb models [--provider NAME]
```

`NAME` is a backend: `claude` (the default) or the name of a provider from `config.json`.

Connection settings come from the environment:

| Variable | Default | Meaning |
|---|---|---|
| `CCBRIDGE_URL` | `http://127.0.0.1:9012` | Daemon base URL. |
| `CCBRIDGE_TOKEN` | value from `.env` in `CCBRIDGE_HOME` | Bearer token for every request. |
| `CCB_BACKEND` | `cli_default_backend` from `config.json` | Overrides the default backend for `run` and `start`. |

If the daemon cannot be reached, `ccb` exits with `ccb: daemon unreachable at <url> (<reason>). Check that the ccbridge server is running.`

## Prompt argument

For `ccb run` and `ccb start`, the positional `PROMPT` can be:

- a literal string;
- `-` to read the prompt from stdin;
- `@path` to read it from a file, when the file exists. Otherwise `@path` is treated as literal text.

## ccb run

Start a session and block until the first turn finishes. The final reply goes to stdout; a one-line status goes to stderr.

| Flag | Default | Meaning |
|---|---|---|
| `-b`, `--backend` | `cli_default_backend` (`claude`) | `claude` or a provider name from `config.json`. `CCB_BACKEND` overrides the config value. |
| `-C`, `--cwd` | current directory | Working directory for the session on the host. |
| `-m`, `--model` | empty | Model override for this session. Empty uses the backend default. |
| `--title` | empty | Session title; otherwise the first prompt line. |
| `--effort` | empty | Passed to the CLI as `--effort`. |
| `--full` | off | Provider sessions only: do **not** use `--bare`, so user settings, hooks, MCP servers and `CLAUDE.md` load. |
| `--system` | empty | Extra text appended to the session's system prompt. |
| `--force` | off | Bypass the provider usage cap for this session. |
| `-t`, `--timeout` | `540` | Seconds to wait for the turn. |
| `--progress` | off | Print new events to stderr while waiting. |

At the timeout, if the session is still working, `ccb run` prints the session id and the command to continue with, and exits 3. The turn keeps running.

```bash
ccb run -C /srv/repo "Find the slowest test and explain why it is slow"
ccb run -b claude --progress - < brief.md
```

## ccb start

The same task flags as `run` (`-b`, `-C`, `-m`, `--title`, `--effort`, `--full`, `--system`, `--force`), but it returns immediately. It has no timeout or progress flag. Prints only the session id on stdout, so it can be captured:

```bash
sid=$(ccb start -b claude -C /srv/repo "Run the full test suite and report failures")
ccb wait "$sid"
```

## ccb wait

| Flag | Default | Meaning |
|---|---|---|
| `-t`, `--timeout` | `540` | Give up waiting after this many seconds. |
| `--since` | `0` | Only show events with a sequence number greater than this. |
| `--event` | off | Return as soon as anything new happens instead of waiting for idle. Prints the digest and exits 0. |
| `--progress` | off | Stream new events to stderr while waiting. |

Without `--event`, the exit code follows the session (see below). With `--event`, the exit code is 0.

## ccb send

```bash
ccb send ID "also update the docstring"
```

If the session is working, the message steers it at the next tool step. If it is idle, stopped or failed, it starts a follow-up turn in the same conversation (respawning with `--resume` if needed). The command then waits like `ccb wait` for the turn to finish, with `-t/--timeout` (default 540).

## ccb tail

Print the digest of events so far and return immediately (the wait endpoint with `timeout=0`). `--since N` limits it to newer events. The final-reply section is included if the last turn has finished.

## ccb result

Print the full final reply of the last finished turn on stdout. If there is no finished turn, prints the digest instead. Always exits 0 unless the daemon call itself fails.

## ccb interrupt / ccb stop

```bash
ccb interrupt ID
ccb stop ID
```

Both print the session's metadata as JSON (id, state, counters, `alive`, and so on). `interrupt` keeps the process and conversation; `stop` closes the process and keeps the conversation.

## ccb list

Print recent sessions, most recently active first:

```
<id>  <state>   <backend>:<model>        turns=<n>  live    <title>
```

The word `live` appears only while the process is alive.

## ccb usage

```bash
ccb usage                 # every provider with a usage_url, plus its default model
ccb usage --provider acme # one provider
```

Prints JSON with `indent=1`: for each reported provider, `allowed`, `note`, and the parsed usage (`weekly`, `session`, `snapshot`, `age_h`, `ok`, and `error` when parsing failed), plus the provider's default model. With no provider named, every provider that has a `usage_url` is reported. The guard never applies to `claude`.

## ccb model / ccb models

`ccb model` (or `ccb model show`) prints the default model and fallbacks for the selected provider.

`ccb model set NAME [--fallbacks a,b] [--no-probe]` switches the default model. `NAME` may be omitted when only `--fallbacks` is given, which replaces the fallback list and leaves the default model alone. Unless `--no-probe` is given, every new model is probed first (it must answer and emit a tool call); a failed probe aborts the change. The new value is written to `config.json` under `providers.<name>.default_model` (and `fallback_models`) and applies to the next session; no restart is needed.

`ccb model probe NAME` prints `{"model": ..., "ok": ..., "tool_call": ..., "latency_s": ...}` and exits 1 when the probe fails.

`ccb models` lists the models the provider's `models_path` reports and shows the current default and fallbacks.

`--provider NAME` selects the provider for any of these commands. Without it, the command uses `cli_default_backend` when that is a provider, otherwise the only configured provider, otherwise it exits with an error.

```bash
ccb model --provider acme
ccb model probe --provider acme acme-large-1
ccb model set --provider acme acme-large-2 --fallbacks acme-small-1
ccb models --provider acme
```

## Exit codes

| Code | When |
|---|---|
| `0` | Success: the turn finished without an error, or the command is informational (`start`, `tail`, `list`, `usage`, `models`, `interrupt`, `stop`, a successful `model` command). |
| `1` | The session ended `failed`, the last result was flagged as an error, the daemon returned an error (bad request, 401, 403, 404, 429), or `ccb model probe` reported `ok: false`. |
| `2` | Usage error from `argparse` (missing subcommand, unknown flag). |
| `3` | Still working when `-t/--timeout` expired. The session id is printed; continue with `ccb wait ID` or `ccb send ID ...`. |

The timeout in `run`/`wait`/`send` is the CLI's own budget (default 540 s), not the server limit. Single REST waits are internally chunked, so a long `ccb wait` does not depend on one long HTTP request.
