# Security

## Supported versions

This is a 0.1.x project. Fixes go to the latest release on `main`; there are no backports to
older tags.

## Threat model

**A bearer token is remote code execution.** Sessions are started with
`--permission-mode bypassPermissions`, so a session never asks before running Bash commands,
editing files, or fetching URLs. It runs as the operating-system account that started the
daemon, in whatever working directory the caller names (`cwd`), and can read and write
anything that account can reach. Anyone who can send a request with the right
`Authorization: Bearer <CCBRIDGE_TOKEN>` header can therefore run code on the host, as that
account.

There is no per-session scoping, no read-only mode, and no command allowlist. Concurrency
caps (`max_concurrent`) limit how many sessions run at once; they are not a security
control. `AskUserQuestion` is disabled, so a session cannot stop and ask a human for
permission.

Concretely, a token holder can:

- start a session with any prompt, in any `cwd` the account can write to;
- steer or interrupt existing sessions, and resume stored conversations;
- stop sessions, including someone else's;
- change a provider's default model (`POST /api/model`), which is written to `config.json`;
- fill the disk with session events and raw CLI output (`raw.jsonl` has no size cap).

Without a token, the only reachable route is `/health`, which returns
`{"ok": true, "sessions": N}` and nothing else. The token is compared with
`secrets.compare_digest`, and the server refuses to start when `CCBRIDGE_TOKEN` is empty
rather than running unauthenticated. DNS-rebinding protection on the MCP transport is
disabled, so the bind address and the token are the controls that matter; there is no Host
header check to fall back on.

A provider session's environment contains the key named by that provider's `api_key_env` as
`ANTHROPIC_AUTH_TOKEN`, so the session can read that key. Treat the key and the token as
equally sensitive, and do not share a provider key across trust boundaries.

Session data under `data/sessions/<id>/` contains full prompts, replies, tool output and raw
CLI JSON. It is not encrypted and is not pruned, so treat it as sensitive as the tokens.

## Deployment advice

- **Bind to loopback or a private network.** The daemon listens on `0.0.0.0:9012` by
  default. Set `CCBRIDGE_HOST=127.0.0.1` unless a remote client needs it, and if one does,
  restrict the port to a VPN or private interface with a firewall rule. Do not expose it to
  the internet.
- **Run as a dedicated, low-privilege account.** Not root and not `LocalSystem` unless you
  accept that every session has those rights. Give that account only the directories it
  needs; `default_cwd` and any `cwd` a caller can name should be inside them.
- **Use a strong, unique token.** 32 random bytes, as `.env.example` suggests:
  `python -c "import secrets;print(secrets.token_urlsafe(32))"`. Keep it in `.env`, which is
  gitignored; restrict file permissions; rotate it if it may have leaked. Do not reuse the
  token for another service.
- **Encrypt the hop if it leaves the host.** The server speaks plain HTTP. Put TLS in a
  reverse proxy or use a VPN or tunnel; a bearer token sent in the clear over a network you
  do not control is a leaked token.
- **Isolate the whole thing if the prompts are untrusted.** A container or VM per daemon is
  the only real boundary here; the permission model inside a session is "allow everything".
- **Watch what runs.** Review `ccb list`, `ccb tail <id>`, `GET /api/usage` and the server
  log. Stop sessions you do not recognise with `ccb stop <id>`.

The optional usage guard is a cost control, not a security control. It parses one HTML
page per provider; if that page is unreadable or changes format, the guard reports "usage
unknown" and allows new sessions.

## Reporting a vulnerability

Please use GitHub's private reporting: open a
[security advisory](https://github.com/computator1200/ccbridge/security/advisories/new)
on the repository (Security tab, "Report a vulnerability"). Do not open a public issue for
a suspected vulnerability.

Include the version or commit, what an attacker needs (a token, network access, a prompt),
the steps to reproduce, and the impact you observed. Redact your own tokens, keys, hostnames
and paths.

There is no bug bounty. Reports are handled on a best-effort basis; you will get an
acknowledgement and, if the report is valid, a fix on `main` plus credit in the release
notes unless you prefer otherwise.

## Out of scope

- Code execution by someone holding a valid token. That is the documented design; see the
  threat model above.
- Denial of service from a token holder (filling the disk, starting sessions up to the
  concurrency cap, long-running prompts).
- Issues that require an already-compromised host or an already-leaked token.
