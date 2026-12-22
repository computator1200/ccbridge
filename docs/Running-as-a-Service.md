# Running as a service

The daemon is a long-lived process that owns the sessions, so run it under a service manager rather than in a terminal. It must run as the user that is logged in to Claude Code (and to Codex, if you use the `codex` backend), because the CLIs read their credentials from that user's profile.

Two supported setups are described: a systemd user unit on Linux and NSSM on Windows. Windows is the tested platform; the systemd unit follows the same pattern but has seen less use.

Set `CCBRIDGE_HOME` explicitly in the service. Otherwise the daemon falls back to the source checkout or `~/.ccbridge` (see [Configuration](Configuration.md#where-files-live-ccbridge_home)), and the CLI must use the same value to find `.env`.

## systemd (user unit)

`~/.config/systemd/user/ccbridge.service`:

```ini
[Unit]
Description=ccbridge daemon

[Service]
Type=simple
WorkingDirectory=%h/ccbridge
Environment=CCBRIDGE_HOME=%h/ccbridge
Environment=CCBRIDGE_HOST=127.0.0.1
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-%h/ccbridge/.env
ExecStart=%h/ccbridge/.venv/bin/ccbridge
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now ccbridge
systemctl --user status ccbridge
journalctl --user -u ccbridge -f
```

Notes:

- `EnvironmentFile` supplies `CCBRIDGE_TOKEN`, and any provider keys you keep there, from `.env`. Provider key variables are named by each provider's `api_key_env`. The leading `-` makes the file optional; the daemon still refuses to start without a token.
- A user unit starts when the user logs in. `loginctl enable-linger <user>` makes it start at boot and keep running without an active login; it still runs as that user, which is what Claude Code needs.
- `PATH` matters: the Claude Code binary, the Codex binary and git must be reachable. `claude_exe` and `codex.exe` in `config.json` are the alternatives when a binary lives somewhere unusual.
- A user unit already runs with the user's profile, so the Codex login under `~/.codex` is found without extra settings. If you set `CODEX_HOME` elsewhere, either export it in the unit or set `codex.home` in `config.json`.
- Binding to `127.0.0.1` keeps the daemon local. For another machine, bind to a private interface and firewall the port; do not expose `9012` publicly.

## NSSM (Windows)

NSSM wraps a normal executable as a Windows service. Install the console script or run the module with the virtualenv's Python.

```bat
nssm install CCBridge C:\ccbridge\.venv\Scripts\python.exe
nssm set CCBridge AppParameters "-m ccbridge"
nssm set CCBridge AppDirectory C:\ccbridge
nssm set CCBridge AppEnvironmentExtra CCBRIDGE_HOME=C:\ccbridge USERPROFILE=C:\Users\<claude-user> HOME=C:\Users\<claude-user>
nssm set CCBridge AppStdout C:\ccbridge\logs\ccbridge.out.log
nssm set CCBridge AppStderr C:\ccbridge\logs\ccbridge.err.log
nssm set CCBridge AppRotateFiles 1
nssm set CCBridge AppRotateOnline 0
nssm set CCBridge Start SERVICE_AUTO_START
nssm start CCBridge
```

Verify:

```bat
sc query CCBridge
curl http://localhost:9012/health
ccb list
```

### Gotcha: `AppRotateOnline` must stay 0

With online log rotation enabled (`AppRotateOnline=1`), `nssm stop CCBridge` was observed to hang in `STOP_PENDING`. Leave `AppRotateOnline` at `0` and rotate offline (on restart) via `AppRotateFiles` and `AppRotateBytes`, or log elsewhere.

If a service is already stuck in `STOP_PENDING`, kill the underlying processes (see next point) and restart the service.

### Gotcha: force-killing the NSSM host orphans Python

Killing the NSSM host process (rather than stopping the service) can leave the Python child running. The orphan keeps port 9012 bound and continues to serve the **old code**, while the next service start either fails to bind or silently loses traffic to the orphan. Symptoms: changes do not take effect, `netstat` shows a listener you cannot account for, and the process list shows an extra Python process.

Find and kill the listener before restarting:

```bat
netstat -ano | findstr :9012
taskkill /PID <pid> /F
```

Then `nssm start CCBridge` and confirm with `curl http://localhost:9012/health`.

### Gotcha: the service account and `USERPROFILE`

The Claude Code login lives in the service account's profile. If the service runs as `LocalSystem` while Claude Code was logged in as a normal user, the CLI cannot find its credentials and sessions fail at startup. Two ways out:

- run the service as that user (NSSM: `nssm set CCBridge ObjectName .\<user> <password>`), or
- keep the service account but point `USERPROFILE` (and `HOME`) at that user's profile directory, as in the example above. This was the setup used in local testing.

The Codex login works the same way, with one difference: Codex reads `CODEX_HOME`, not `USERPROFILE`, so pointing `USERPROFILE` at the user's profile is not enough. Set `codex.home` in `config.json` to that account's Codex folder (normally `<profile>\.codex`), or set `CODEX_HOME` in the service environment. Without it, a codex session fails at start because the service account has no Codex login of its own.

The same rule applies to git: commits and config are read from that profile.

### Gotcha: `PATH`

A service does not inherit the interactive shell's `PATH`. The Python interpreter is known because NSSM starts it by full path, but `claude`, `codex` and `git` are looked up by name. Set them explicitly:

```bat
nssm set CCBridge AppEnvironmentExtra CCBRIDGE_HOME=C:\ccbridge USERPROFILE=C:\Users\<claude-user> HOME=C:\Users\<claude-user> PATH=C:\ccbridge\.venv\Scripts;C:\Program Files\Git\cmd;C:\Windows\System32;C:\Windows
```

Or set `claude_exe` and `codex.exe` in `config.json` to absolute paths. A later `AppEnvironmentExtra` command replaces the whole list, so pass every variable you need in one command. Changes to the service environment require a service restart.

## Operational notes

- Run exactly one daemon per `CCBRIDGE_HOME`. Two daemons share the same `data/sessions` and `config.json` and will fight over both.
- Session data accumulates in `data/sessions/<id>/` with no automatic pruning. Stop the daemon before deleting old session directories.
- A restart does not lose conversations: sessions are reloaded from disk as `stopped` and resume on the next message.
- Logs: `journalctl --user -u ccbridge -f` on Linux, the `AppStdout`/`AppStderr` files on Windows.

## Security reminder

The daemon runs Claude Code with `--permission-mode bypassPermissions`, and codex sessions with `approval_policy` `never` and the `danger-full-access` sandbox. Anyone with `CCBRIDGE_TOKEN` can execute commands as the service user. Bind to localhost or a private network, restrict the port at the firewall, and do not run the service as an administrator/root account unless the tasks genuinely need it.
