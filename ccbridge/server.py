"""ccbridge HTTP server: MCP (streamable HTTP, /mcp) for MCP clients + REST (/api/*) for the ccb CLI.

Every call is short: start/send return after at most `wait_seconds`, and the session keeps
running in the daemon, so nothing depends on one long-held HTTP request.
"""
from __future__ import annotations

import contextlib
import os
import secrets

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from .core import (
    ENV,
    Manager,
    codex_cfg,
    codex_guard,
    codex_models,
    codex_usage,
    default_provider,
    list_provider_models,
    probe_model,
    provider_cfg,
    provider_guard,
    provider_usage,
    providers,
    reload_cfg,
    render,
    save_codex,
    save_provider,
)

M = Manager()
TOKEN = (ENV.get("CCBRIDGE_TOKEN") or os.environ.get("CCBRIDGE_TOKEN") or "").strip()
MAX_WAIT = 240  # keep each MCP call under common client tool timeouts


def _clip(w: float) -> float:
    return max(0.0, min(float(w), MAX_WAIT))


mcp = FastMCP(
    "ccbridge",
    instructions=(
        "Drive coding-agent sessions (Claude Code or Codex) on the host running ccbridge. Sessions are "
        "asynchronous and steerable: cc_start returns after wait_seconds even if the task is still running; "
        "poll with cc_wait (pass next_since to get only new events); cc_send while it is working steers it "
        "mid-task, while idle it asks a follow-up in the same conversation. backend='claude' uses the local "
        "Claude Code login; backend='codex' uses the local Codex CLI login (GPT models); any other backend "
        "names a provider configured in config.json, which runs the Claude Code harness against that "
        "provider's endpoint."
    ),
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@mcp.tool()
async def cc_start(prompt: str, backend: str = "claude", cwd: str = "", model: str = "", title: str = "",
                   wait_seconds: float = 90, effort: str = "", force: bool = False) -> str:
    """Start an agent session with a task and wait up to wait_seconds (max 240) for it.

    backend: 'claude' (local Claude Code login, default), 'codex' (local Codex CLI login, GPT models;
    model='' uses the Codex default) or the name of a configured provider.
    effort: reasoning effort, e.g. low|medium|high (Codex also accepts xhigh).
    cwd: working directory on the host (defaults to default_cwd in config.json).
    Returns a digest: session id, state (working|idle|failed), progress events, and the final reply
    once idle. If still working, call cc_wait(session, since=next_since). Write self-contained prompts:
    the session has none of your conversation context.
    """
    s, note = await anyio.to_thread.run_sync(lambda: M.start(
        prompt, backend=backend, cwd=cwd or None, model=model or None, title=title,
        requester="MCP client", effort=effort or None, force=force))
    snap = await anyio.to_thread.run_sync(lambda: M.wait(s.id, 0, _clip(wait_seconds), "idle"))
    return (f"[{note}]\n" if note else "") + render(snap)


@mcp.tool()
async def cc_wait(session: str, since: int = 0, wait_seconds: float = 120, until: str = "idle") -> str:
    """Wait for a session. until='idle' returns when the current turn finishes (or wait_seconds passes);
    until='event' returns as soon as anything new happens. Pass since=next_since from the previous
    digest to receive only new events."""
    snap = await anyio.to_thread.run_sync(lambda: M.wait(session, since, _clip(wait_seconds), until))
    return render(snap)


@mcp.tool()
async def cc_send(session: str, message: str, wait_seconds: float = 60, since: int = -1) -> str:
    """Send a message to a session. If it is working, this STEERS it (injected at the next tool step);
    if idle or stopped, it starts a follow-up turn in the same conversation (auto-resumes)."""
    s = await anyio.to_thread.run_sync(lambda: M.send(session, message))
    base = s.seq if since < 0 else since
    snap = await anyio.to_thread.run_sync(lambda: M.wait(s.id, base - 1, _clip(wait_seconds), "idle"))
    return render(snap)


@mcp.tool()
async def cc_interrupt(session: str) -> str:
    """Interrupt the current turn (like pressing Esc). The session stays open for cc_send."""
    s = await anyio.to_thread.run_sync(lambda: M.interrupt(session))
    snap = await anyio.to_thread.run_sync(lambda: M.wait(s.id, s.seq, 20, "idle"))
    return render(snap, include_result=False)


@mcp.tool()
async def cc_result(session: str) -> str:
    """Full final reply of the session's last finished turn, plus its state."""
    s = M.get(session)
    return f"session {s.id} state={s.state} turns={s.turns}\n\n{s.last_result or '(no finished turn yet)'}"


@mcp.tool()
async def cc_list(limit: int = 15) -> str:
    """List recent sessions (newest first)."""
    rows = M.list(limit)
    return "\n".join(f"{r['id']}  {r['state']:<8} {r['backend']}:{r['model']:<20} turns={r['turns']:<3} "
                     f"{'live' if r['alive'] else '    '}  {r['title']}" for r in rows) or "(none)"


@mcp.tool()
async def cc_stop(session: str) -> str:
    """Stop a session's process (conversation is kept; cc_send resumes it later)."""
    s = await anyio.to_thread.run_sync(lambda: M.stop(session))
    return f"session {s.id} state={s.state}"


@mcp.tool()
async def cc_usage(provider: str = "") -> str:
    """Usage as seen by the guard for Codex and every provider with a usage_url (or just the named
    one, e.g. provider='codex'), whether new sessions on it are allowed, and the default models."""
    reload_cfg()
    if provider in ("", "codex"):
        ok, note = await anyio.to_thread.run_sync(codex_guard)
        u = await anyio.to_thread.run_sync(lambda: codex_usage(force=True))
        line = f"{'ALLOWED' if ok else 'BLOCKED'}: {note}\n  raw={u}\n  codex default model: " \
               f"{codex_cfg().get('default_model') or '(Codex config default)'}"
        if provider == "codex":
            return line
    provs = {n: p for n, p in providers().items() if isinstance(p, dict)}
    names = [provider] if provider else [n for n, p in provs.items()
                                         if str(p.get("usage_url") or "").strip()]
    lines = [line]
    for name in names:
        try:
            ok, note = await anyio.to_thread.run_sync(lambda n=name: provider_guard(n))
            u = await anyio.to_thread.run_sync(lambda n=name: provider_usage(n, force=True))
        except ValueError as e:
            return f"error: {e}"
        lines.append(f"{'ALLOWED' if ok else 'BLOCKED'}: {note}\n  raw={u}")
    if len(lines) == 1:
        lines.append("(no provider has a usage_url configured)")
    defaults = [f"{n}={p.get('default_model') or '-'} (fallbacks {p.get('fallback_models') or []})"
                for n, p in provs.items()]
    lines.append("default models: " + ("; ".join(defaults) if defaults else "(no providers configured)"))
    return "\n".join(lines)


# ───────── REST for the CLI ─────────

async def _json(req: Request) -> dict:
    try:
        return await req.json()
    except Exception:
        return {}


def _err(e: Exception) -> JSONResponse:
    code = (403 if isinstance(e, PermissionError) else 404 if isinstance(e, KeyError)
            else 429 if isinstance(e, RuntimeError) else 400)
    return JSONResponse({"error": str(e).strip("'\"")}, status_code=code)


async def api_start(req: Request):
    b = await _json(req)
    try:
        s, note = await anyio.to_thread.run_sync(lambda: M.start(
            b["prompt"], backend=b.get("backend", "claude"), cwd=b.get("cwd") or None,
            model=b.get("model") or None, title=b.get("title", ""),
            requester=b.get("requester", "Claude Code (ccb CLI)"),
            bare=b.get("bare"), effort=b.get("effort") or None, append_prompt=b.get("append_prompt", ""),
            force=bool(b.get("force"))))
    except Exception as e:
        return _err(e)
    return JSONResponse({"id": s.id, "note": note, **s.meta()})


async def api_send(req: Request):
    b = await _json(req)
    try:
        s = await anyio.to_thread.run_sync(lambda: M.send(b["id"], b["message"]))
    except Exception as e:
        return _err(e)
    return JSONResponse(s.meta())


async def api_simple(req: Request):
    b = await _json(req)
    op = req.path_params["op"]
    if op not in ("interrupt", "stop"):
        return JSONResponse({"error": "unknown op"}, status_code=404)
    try:
        s = await anyio.to_thread.run_sync(lambda: getattr(M, op)(b["id"]))
    except Exception as e:
        return _err(e)
    return JSONResponse(s.meta())


async def api_wait(req: Request):
    q = req.query_params
    until = q.get("until", "idle")
    if until not in ("idle", "event"):
        return JSONResponse({"error": "until must be 'idle' or 'event'"}, status_code=400)
    try:
        since, timeout = int(q.get("since", 0)), _clip(float(q.get("timeout", 60)))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad since/timeout"}, status_code=400)
    try:
        snap = await anyio.to_thread.run_sync(lambda: M.wait(q["id"], since, timeout, until))
    except Exception as e:
        return _err(e)
    return JSONResponse(snap)


async def api_list(req: Request):
    return JSONResponse(M.list(int(req.query_params.get("limit", 30))))


def _provider_arg(req: Request) -> str:
    """The ?provider= query param, or the CLI-configured default provider."""
    return (req.query_params.get("provider") or "").strip() or default_provider()


async def _codex_usage_json() -> dict:
    ok, note = await anyio.to_thread.run_sync(codex_guard)
    u = await anyio.to_thread.run_sync(lambda: codex_usage(force=True))
    return {"allowed": ok, "note": note, **u}


async def api_usage(req: Request):
    reload_cfg()
    name = (req.query_params.get("provider") or "").strip()
    if name == "codex":
        return JSONResponse(await _codex_usage_json())
    if not name:
        provs = providers()
        out = {"codex": await _codex_usage_json()}
        for n in [n for n, p in provs.items()
                  if isinstance(p, dict) and str(p.get("usage_url") or "").strip()]:
            ok, note = await anyio.to_thread.run_sync(lambda n=n: provider_guard(n))
            u = await anyio.to_thread.run_sync(lambda n=n: provider_usage(n, force=True))
            out[n] = {"allowed": ok, "note": note, **u}
        return JSONResponse({"providers": out})
    try:
        ok, note = await anyio.to_thread.run_sync(lambda: provider_guard(name))
        u = await anyio.to_thread.run_sync(lambda: provider_usage(name, force=True))
    except Exception as e:
        return _err(e)
    return JSONResponse({"allowed": ok, "note": note, **u})


async def api_models(req: Request):
    reload_cfg()
    try:
        name = _provider_arg(req)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if name == "codex":
        try:
            avail = await anyio.to_thread.run_sync(codex_models)
        except Exception as e:
            avail = [f"(listing failed: {e})"]
        return JSONResponse({"provider": "codex", "default": str(codex_cfg().get("default_model") or ""),
                             "fallbacks": [], "available": avail})
    try:
        avail = await anyio.to_thread.run_sync(lambda: list_provider_models(name))
    except Exception as e:
        avail = [f"(listing failed: {e})"]
    p = provider_cfg(name)
    return JSONResponse({"provider": name, "default": str(p.get("default_model") or ""),
                         "fallbacks": [str(m) for m in (p.get("fallback_models") or [])],
                         "available": avail})


async def api_probe(req: Request):
    b = await _json(req)
    try:
        name = (b.get("provider") or "").strip() or default_provider()
        if name == "codex":
            avail = await anyio.to_thread.run_sync(codex_models)
            return JSONResponse({"provider": "codex", "model": b["model"], "ok": b["model"] in avail,
                                 "note": "codex: checked against model/list"})
        out = await anyio.to_thread.run_sync(lambda: probe_model(name, b["model"]))
    except Exception as e:
        return _err(e)
    return JSONResponse(out)


async def api_model(req: Request):
    """Set a provider's default model (and optionally fallbacks). Probes first unless probe=false."""
    b = await _json(req)
    try:
        name = (b.get("provider") or "").strip() or default_provider()
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if name == "codex":
        if "fallbacks" in b:
            return JSONResponse({"error": "codex has no fallback list; Codex reroutes models itself"},
                                status_code=400)
        model = str(b.get("model") or "")
        if model and b.get("probe", True):
            avail = await anyio.to_thread.run_sync(codex_models)
            if model not in avail:
                return JSONResponse({"error": f"{model} is not in the Codex model list: {avail}"}, status_code=400)
        cfg = await anyio.to_thread.run_sync(lambda: save_codex(default_model=model))
        return JSONResponse({"provider": "codex", "default": str((cfg.get("codex") or {}).get("default_model") or ""),
                             "fallbacks": []})
    try:
        provider_cfg(name)  # writing into an unknown provider is an error, not a new entry
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    changes: dict = {}
    for key, cfgkey in (("model", "default_model"), ("fallbacks", "fallback_models")):
        if key not in b:
            continue
        models = [b[key]] if key == "model" else list(b[key])
        if b.get("probe", True):
            for m in models:
                r = await anyio.to_thread.run_sync(lambda m=m: probe_model(name, m))
                if not r.get("ok"):
                    return JSONResponse({"error": f"probe failed for {m}: {r}"}, status_code=400)
        changes[cfgkey] = models[0] if key == "model" else models
    try:
        cfg_provs = save_provider(name, **changes).get("providers") or {}
    except OSError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    p = cfg_provs.get(name) or {}
    return JSONResponse({"provider": name, "default": str(p.get("default_model") or ""),
                         "fallbacks": [str(m) for m in (p.get("fallback_models") or [])]})


async def health(req: Request):
    return JSONResponse({"ok": True, "sessions": len(M.sessions)})


class Auth(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)
        if not TOKEN:  # never fail open: the daemon starts bypassPermissions agents
            return JSONResponse({"error": "CCBRIDGE_TOKEN not configured"}, status_code=500)
        got = request.headers.get("authorization", "")
        if not secrets.compare_digest(got.encode("utf-8", "replace"), f"Bearer {TOKEN}".encode("utf-8")):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


@contextlib.asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        yield


app = Starlette(
    routes=[
        Route("/health", health),
        Route("/api/start", api_start, methods=["POST"]),
        Route("/api/send", api_send, methods=["POST"]),
        Route("/api/wait", api_wait),
        Route("/api/list", api_list),
        Route("/api/usage", api_usage),
        Route("/api/models", api_models),
        Route("/api/probe", api_probe, methods=["POST"]),
        Route("/api/model", api_model, methods=["POST"]),
        Route("/api/{op:str}", api_simple, methods=["POST"]),
        Mount("/mcp", app=mcp.streamable_http_app()),
    ],
    lifespan=lifespan,
)
app.add_middleware(Auth)


def main() -> None:
    if not TOKEN:
        raise SystemExit("ccbridge: CCBRIDGE_TOKEN is empty; refusing to start (set it in .env)")
    uvicorn.run(app, host=os.environ.get("CCBRIDGE_HOST", "0.0.0.0"),
                port=int(os.environ.get("CCBRIDGE_PORT", "9012")), log_level="info")


if __name__ == "__main__":
    main()
