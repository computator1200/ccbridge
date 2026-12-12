# Ollama backend

The `ollama` backend runs the same Claude Code harness, pointed at Ollama Cloud's Anthropic-compatible endpoint. It exists so a Claude Code session can use cheap or flat-rate models as subagents without spending Claude plan usage.

```
backend=claude   -> your normal Claude Code login (settings, hooks, MCP servers, plan usage)
backend=ollama   -> claude harness -> https://ollama.com/v1/messages, billed to the Ollama plan
```

## How it works

Ollama Cloud serves `POST /v1/messages` with the Anthropic Messages API. Claude Code can be redirected there with environment variables, so ccbridge starts the same `claude -p --input-format stream-json --output-format stream-json` process with a modified environment and a different model. Nothing else in the session machinery changes: the same steering, interrupts, idle reaping and `--resume` apply.

## Environment set for `ollama` sessions

The daemon first removes inherited variables that could leak the Claude login or model aliases into the subprocess: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`, `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_HAIKU_MODEL`, `CLAUDE_CODE_SUBAGENT_MODEL`.

It then sets, for the `ollama` backend only:

| Variable | Value |
|---|---|
| `ANTHROPIC_BASE_URL` | `ollama_base_url` from `config.json` (default `https://ollama.com`) |
| `ANTHROPIC_AUTH_TOKEN` | `OLLAMA_API_KEY` |
| `ANTHROPIC_API_KEY` | empty string |
| `ANTHROPIC_DEFAULT_OPUS_MODEL` | the session model |
| `ANTHROPIC_DEFAULT_SONNET_MODEL` | the session model |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL` | the session model |
| `ANTHROPIC_SMALL_FAST_MODEL` | the session model |
| `CLAUDE_CODE_SUBAGENT_MODEL` | the session model |
| `DISABLE_TELEMETRY` | `1` |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | `1` |

The model aliases are all pointed at the session model so that anything asking for "opus", "sonnet", "haiku", the small/fast model, or a subagent model stays on Ollama instead of falling back to a Claude model name that Ollama does not serve. `PYTHONIOENCODING=utf-8` is set for every backend.

The `claude` backend gets none of this; it uses the normal login and settings.

## `--bare` by default

`ollama` sessions run with `--bare` unless the caller asks otherwise:

- MCP `cc_start(..., backend="ollama")` uses `--bare`.
- `ccb run -b ollama` uses `--bare`.
- `ccb run --full` sends `bare: false`, so the session loads user settings, hooks, plugins, MCP servers and `CLAUDE.md` like a normal interactive session.
- `POST /api/start` with `"bare": false` does the same; `"bare": true` forces the lean mode for a `claude` session.

`--bare` keeps a subagent fast and isolated: no user hooks, no user MCP servers, no `CLAUDE.md`, and no WebSearch or WebFetch. If a task needs to search the web, use the `claude` backend or run with `--full` and check that the configured tools behave with the Ollama model.

## Model selection

The model comes from, in order:

1. `model` on the session (`ccb run -m` / MCP `model` / REST `model`);
2. `ollama_default_model` in `config.json` for the `ollama` backend;
3. `default` for the `claude` backend, which means "let the CLI choose" and is not passed as `--model`.

The default is configuration, not a prompt constant: it lives in `ollama_default_model`, which is why switching it is a config change rather than a code change.

## Fallbacks

`ollama_fallback_models` is a list. At spawn, the daemon removes the current model from the list and, if anything remains, passes it as a single `--fallback-model a,b` argument (ollama sessions only).

When the CLI reports which models actually served the turn (`modelUsage` in the `result` event), ccbridge compares the keys with the requested model. If the requested model is missing, it logs a `system` event:

```
FALLBACK: deepseek-v4.1-flash unavailable/busy this turn, served by ['deepseek-v4.1']. If this persists, the default model may be deprecated: ccb model probe/set.
```

This is informational. A single fallback is normal when a model is busy; a fallback on every turn usually means the default model name is wrong or retired. Probe it, then switch:

```bash
ccb model probe deepseek-v4.1-flash
ccb model set <name> --fallbacks deepseek-v4.1-flash
```

## Switching and probing models

```bash
ccb model                       # show default and fallbacks
ccb model probe NAME            # does NAME answer and emit a tool call?
ccb model set NAME [--fallbacks a,b] [--no-probe]
ccb models                      # every model on Ollama Cloud
```

The same operations are available as `GET /api/models`, `POST /api/probe` and `POST /api/model` (see [REST API](REST-API.md)).

A probe sends a tiny request to `/v1/messages` with `max_tokens: 200`, one `echo` tool, and the instruction to call it. The model passes only if the response contains a `tool_use` block; a model that chats but never calls tools is not usable by the harness. The result includes `model`, `tool_call`, `ok` and `latency_s`, plus `error` on an HTTP or network failure.

Unless `--no-probe` (or `"probe": false`) is passed, `ccb model set` probes every model it is about to save and refuses the change if any probe fails. Changes are written to `config.json` and apply to the next session; running sessions keep their model, and no restart is needed.

`ccb models` / `GET /api/models` and `ccb model probe` / `POST /api/probe` need `OLLAMA_API_KEY`. The usage guard reads `usage_url` and does not use the key.

## Usage guard

The guard is optional. It is enabled by setting `usage_url` in `config.json` to an HTML page that reports usage as text, for example:

```
Session usage 12.5% used
Weekly usage 34.0% used
```

Parsing is deliberately simple: tags are stripped, whitespace collapsed, then `Session usage <number>% used` and `Weekly usage <number>% used` are matched. An element with `id="snap" data-time="..."` is optional and only used to report the snapshot age. Results are cached for 120 seconds; `cc_usage` and `GET /api/usage` force a fresh read.

Decision, evaluated when a new `ollama` session starts and when a stopped `ollama` session is respawned:

| Condition | Result |
|---|---|
| no `usage_url` | allowed, `no usage source configured; guard disabled` |
| page unreachable or unparsable | allowed, `usage unknown (...); allowed` (fail-open) |
| weekly >= `ollama_weekly_max_pct` | blocked, message starts `BLOCKED:` |
| session >= `ollama_session_max_pct` | blocked, message starts `BLOCKED:` |
| otherwise | allowed, with weekly/session percentages and snapshot age |

A blocked start fails (MCP error, REST 403) with a hint to use the `claude` backend or pass `force`. `force=true` / `ccb --force` bypasses the check for that start only; the next start or respawn is checked again. It does not change the caps or the usage page.

The guard only governs `ollama` sessions. `claude` sessions never touch it.

## Limitations

- **No WebSearch or WebFetch with `--bare`.** Web tools are not available in that mode, so tasks that need the open web should use the `claude` backend (or `--full`, if your tools and the model handle it).
- **No user context with `--bare`.** User hooks, plugins, MCP servers and `CLAUDE.md` are not loaded. Put everything the task needs in the prompt and the working directory.
- **Tool calling is required.** A model that does not emit tool calls cannot edit files or run commands; that is exactly what the probe checks.
- **Model names move.** Ollama Cloud's catalogue changes. A retired default shows up as `FALLBACK:` events or `api_error` entries in the session log; probe and switch.
- **Harness compatibility.** Claude Code is running against a third-party endpoint. Claude-specific behaviour may differ, and prompt caching, thinking and similar features are whatever the endpoint supports.
- **Weaker judgement.** These models are cheaper for a reason. Keep tasks scoped, state the working directory, and review the reported file changes.
- **Same permissions.** `ollama` sessions also run with `--permission-mode bypassPermissions`. A cheaper model with unrestricted shell access is still remote code execution; see [Home](Home.md#security).

## Example

```bash
# one-off subagent job on the configured default model
ccb run -b ollama -C /srv/repo "Add type hints to utils.py and run the tests"

# start async, steer mid-task, then read the result
sid=$(ccb start -b ollama -C /srv/repo "Rewrite the README examples")
ccb send "$sid" "keep the existing table of contents"
ccb wait "$sid"
```
