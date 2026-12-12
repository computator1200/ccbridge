# Contributing to ccbridge

Bug reports and pull requests are welcome. This is a small project; a focused patch with a
test is easier to review than a broad one.

## Layout

| File | What it does |
| --- | --- |
| `ccbridge/core.py` | config and `.env` loading, the `Session`/`Manager` classes, process spawn and stream-json handling, the Ollama usage guard, digest rendering |
| `ccbridge/server.py` | FastMCP tools at `/mcp/`, the `/api/*` routes, bearer-token middleware |
| `ccbridge/cli.py` | the `ccb` client; talks to a running daemon over HTTP |
| `tests/test_core.py` | unit tests for `core.py` |
| `docs/assets/demo-transcript.txt` | a real session digest, useful as a rendering reference |

The server and CLI have no automated tests yet; changes there need a manual check against a
running daemon (see the Quick usage section of
[the release notes](.github/release-notes/v0.1.0.md)).

## Development setup

Requires Python 3.10 or newer. The `claude` CLI is only needed to try things end to end; the
test suite does not spawn it.

With pip:

```sh
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

With uv:

```sh
uv venv
uv pip install -e ".[test]"
```

Either way you get `ccbridge` (server) and `ccb` (client) as editable console scripts.

## Running the tests

```sh
pytest tests -q
```

The suite is 48 tests and finishes in about a second. It must stay that way: tests may not
use the network, real secrets, a real `claude` process, or the real `data/sessions`
directory. The existing tests show the pattern:

- `data_dir` points `core.DATA` at a `tmp_path`.
- `stable_caps` keeps `ollama_guard` independent of the on-disk `config.json`.
- `FakeResponse` stands in for `urllib.request.urlopen`, so the usage-page parser is tested
  without an HTTP request.
- Spawn tests monkeypatch `Manager._spawn` or `resolve_claude_exe` instead of starting a
  process.

If a test needs a credential or an internet connection, it is testing the wrong layer.

## Linting

There is no ruff configuration in `pyproject.toml`; defaults are fine. Ruff is not a
dependency, so install it when you need it:

```sh
pip install ruff
ruff check .
```

Keep lines wrapped at roughly 100 columns, match the surrounding style (type hints on
public functions, `from __future__ import annotations`), and avoid adding runtime
dependencies unless the feature genuinely needs them.

## Pull requests

- Branch from `main`, keep the change scoped to one concern.
- Add or update tests for anything that changes behaviour in `core.py`; describe the manual
  check you ran for changes in `server.py` or `cli.py`.
- Include a short note on what you ran (`pytest`, `ccb ...`) and what you could not verify.
- If behaviour visible to callers changes (a tool signature, a route, a config key), say so
  in the PR description; it will go into `CHANGELOG.md`.
- Do not commit `.env`, `config.json`, `data/`, or anything containing a token, an API key,
  a private hostname or a home directory path. They are in `.gitignore`; check
  `git status` before pushing.
- Never paste real session transcripts with secrets, IPs or personal paths into tests or
  docs. `docs/assets/demo-transcript.txt` is the sanitised reference.

## Reporting bugs

Open an issue with the version (`python -c "import ccbridge; print(ccbridge.__version__)"`),
the OS, the backend in use, and the smallest prompt that reproduces the problem. Redact
tokens and paths. For anything security-related, follow [SECURITY.md](SECURITY.md) instead
of opening a public issue.
