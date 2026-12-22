# Troubleshooting

## Symptom, cause, fix

| Symptom | Likely cause | Fix |
|---|---|---|
| `ccb: daemon unreachable at http://127.0.0.1:9012 (...)` | Daemon not running, wrong host/port, or firewall. | Check the service, `curl http://localhost:9012/health`, then set `CCBRIDGE_URL` for the CLI. |
| `401 {"error": "unauthorized"}` from every route | Missing or wrong bearer token, or the daemon was started before `.env` changed. | Send `Authorization: Bearer <CCBRIDGE_TOKEN>`; restart the daemon after changing the token; update clients. |
| `ccbridge: CCBRIDGE_TOKEN is empty; refusing to start (set it in .env)` | No token in `.env` or the environment, or the wrong `CCBRIDGE_HOME` is being used. | Generate one with `python -c "import secrets;print(secrets.token_urlsafe(32))"`, put it in `<CCBRIDGE_HOME>/.env`, restart. |
| `500 {"error": "CCBRIDGE_TOKEN not configured"}` on `/api/*` | The app is running without a token, which the normal entry point prevents. | Same as above; make sure the service runs `ccbridge`/`python -m ccbridge`, not a custom wrapper that skips the check. |
| Start returns `BLOCKED: <provider> weekly ...` or `... session ...` | Usage guard hit that provider's `usage_weekly_max_pct` or `usage_session_max_pct`. | Use `backend=claude`, wait for the usage window to reset, raise the caps, or pass `force` if the overspend is acceptable. |
| Start returns `BLOCKED: codex weekly <n>% / 5h <n>% (plan): limit reached ...` | The Codex plan reported a rate limit reached, so the guard refuses new or resumed codex sessions. | `ccb usage --provider codex` shows the numbers and reset times. Wait for the window to reset, use another backend, or pass `force` if the overspend is acceptable. |
| Start returns `BLOCKED: codex weekly <n>% / 5h <n>% ... >= weekly cap ...` or `... >= 5h cap ...` | Codex usage is at or above `codex.usage_weekly_max_pct` (default 90) or `codex.usage_session_max_pct` (default 95). | Wait for the window to reset, raise the caps in `config.json`, use another backend, or pass `force`. |
| Guard message `usage unknown (...); allowed` | `usage_url` unreachable or the page format changed; for codex, app-server did not report rate limits. | Fix the URL or the page; the guard fails open by design, so sessions still start. |
| `FALLBACK: <model> unavailable/busy this turn, served by [...]` | The endpoint was busy, or the default model name is wrong or retired. | `ccb model probe --provider <name> <model>`; if it fails, `ccb model set --provider <name> <other> --fallbacks <model>`. |
| Start error `N <backend> sessions already working (cap M)` | Concurrency cap reached (`max_concurrent`). | Wait for a turn to finish, `ccb stop` a session you no longer need, or raise the cap in `config.json` (applies without restart). |
| Session state `failed`, error `process exited mid-turn (rc=...)` | The `claude` or `codex app-server` process crashed or was killed: logged-out CLI, model/api error, OOM. | Read the last `stderr`/`api_error`/`error` events (and `raw.jsonl`), fix the cause, then `cc_send` to resume the conversation. |
| `claude` not found after a Claude Code self-update | The binary moved, or the service `PATH` does not include the new location. | Set `claude_exe` in `config.json` to the absolute path; for Windows services also update the service `PATH`. |
| codex session fails at start: Codex not logged in for the service account (set `codex.home`) | `CODEX_HOME` resolves to the service account's own profile folder, which has no Codex login. | Set `codex.home` in `config.json` to the `CODEX_HOME` of the account that ran `codex login`, or run the service as that account. |
| `codex` not found when starting a codex session | The Codex CLI is not on the service `PATH`, or several installs exist. | Set `codex.exe` in `config.json` to the absolute path; for Windows services also update the service `PATH`. |
| A steer seemed ignored | It arrived after the last tool step of the turn, so the CLI queued it as a follow-up turn instead of injecting it mid-turn. | Expected behaviour. The event is still marked `(steer)` (the session was working when it was written), but it produces an extra turn and its own result. Send steers while tool events are still arriving, or `cc_interrupt` first. |
| `process closed (idle ttl); resumable` and the process disappears | The idle reaper closed a session idle for `idle_ttl_s` (default 1200 s). | Expected. The next `cc_send` respawns and resumes (`--resume` for Claude Code, `thread/resume` for Codex); raise `idle_ttl_s` if restarts are expensive. |
| Session stays `working` and never reaches idle | A message was written but the CLI never finished or never echoed it; or a tool is hung. | `ccb tail ID`, inspect `raw.jsonl`; `ccb interrupt ID`, then `ccb stop ID` if needed. |
| Tool call fails with `no session 'x'` or an ambiguity error | Wrong id, or a prefix/title matching several sessions. | `ccb list`, then use the full 8-character id. |
| Provider errors (`401`, model not found) during a session | The key named by `api_key_env` is missing or expired, or the model name is not served. | Set the key in the environment or `.env`, then start a new session; `ccb model probe --provider NAME MODEL`, `ccb models --provider NAME`. |
| Start error `unknown backend 'x'` | A typo in the backend name. | Use `claude`, `codex` (alias `openai`) or a provider name from `config.json`. |
| codex reply mentions `FALLBACK: <model> rerouted to <model>` | Codex rerouted the request itself, usually because a model was unavailable. | Expected; there is no fallback list for codex. `ccb models --provider codex` shows what the login offers, and `ccb model set NAME --provider codex` changes the default. |
| codex model rejected by `ccb model set --provider codex` | The name is not in the `model/list` reply. | Run `ccb models --provider codex` and use a listed name, or pass `--no-probe` to set it anyway. |
| Port 9012 already in use, or changes do not take effect | An orphaned Python process is still serving the port with old code. | Find the listening PID (`netstat -ano` on Windows, `ss -ltnp` on Linux), kill it, then restart the service. |
| `nssm stop` hangs in `STOP_PENDING` | `AppRotateOnline=1`. | Set it to `0`, kill the processes, restart. See [Running as a service](Running-as-a-Service.md#gotcha-approtateonline-must-stay-0). |
| Model writes text but never edits files or runs commands | The model does not emit tool calls. | `ccb model probe --provider NAME MODEL` must return `ok: true`; switch to a model that passes. |
| Empty final reply | The turn ended without assistant text (for example it only ran tools). | `ccb result ID` or read the digest events; the work may still have happened. |
| MCP client connects but tools are missing, or connect fails | Wrong URL (missing `/mcp/`), or no auth header. | Use `http://<host>:9012/mcp/` with `Authorization: Bearer <token>`; see [Agent integration](Agent-Integration.md). |

## Diagnostics

Start with the cheap checks:

```bash
curl http://localhost:9012/health                 # open, no token
ccb list                                          # sessions and states
ccb tail <id> --since 0                           # digest of everything
ccb result <id>                                   # untruncated last reply
ccb usage --provider codex                        # Codex plan usage and guard state
ccb usage --provider <name>                       # guard state for one provider
```

On disk, each session keeps everything needed to reconstruct what happened:

```
<CCBRIDGE_HOME>/data/sessions/<id>/
  meta.json      state, model, counters, claude_session_id/thread_id, last_result
  events.jsonl   all events, append-only
  raw.jsonl      raw stdout lines: stream-json for claude, JSON-RPC for codex
```

`raw.jsonl` is the first place to look when an event looks wrong or missing; note that `unrecognized_model` stderr lines are filtered out of the `stderr` events on purpose, so model-name complaints may only appear there. For codex, only stderr lines carrying `ERROR` are logged, minus MCP transport chatter and the background model-catalog refresh.

## About steering

A message written to a working `claude` session is consumed by the CLI at its next tool boundary, inside the running turn. If the model finishes the turn before reading it, the CLI treats it as a queued follow-up turn; the session then produces one more result instead of folding it in. This is why `pending` includes both the CLI's `queued_turn_count` and the messages not yet echoed (`inflight`), and why a steer sent very late in a turn can look like a new turn in the digest.

On codex the message goes out as `turn/steer` with the running turn id. If that turn has already finished, app-server rejects the steer, the session logs `steer not accepted (...)` and the message starts a new turn, again producing one more result.

To steer reliably, send while tool events are still arriving, or use `cc_interrupt` first and then `cc_send` with the new direction.

## See also

- [Configuration](Configuration.md) for the limits named above, including the `codex` block.
- [Providers](Providers.md) for probes, fallbacks and the usage guard.
- [Running as a service](Running-as-a-Service.md) for restarts, orphans and Windows service issues.
