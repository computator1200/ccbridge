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
from .rooms import RoomManager, render_room

M = Manager()
R = RoomManager(M)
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
        "provider's endpoint. For a hard problem that deserves several models at once, cc_room_start opens a "
        "group chat between them and returns one answer."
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


@mcp.tool()
async def cc_room_start(task: str, members: list[str] | None = None, cwd: str = "", title: str = "",
                        max_turns: int = 0, lead: str = "", edit: bool = False, wait_seconds: float = 0,
                        join: str = "", take: str = "") -> str:
    """Open a room: a group chat in which agents on different models work on one task together. They
    answer independently first, then discuss until nobody has anything to add. It spends turns on every
    member's plan and takes minutes, so use it for hard or high-stakes problems, not routine work.

    To get other models' help on your own task, take a seat: join='<your name>', and take='<your own view
    so far>' (the others see it only after giving theirs). Then loop: cc_room_wait until it says YOUR TURN,
    answer with cc_room_say (or PASS), and write the final answer yourself when the discussion is over.
    Without join you only watch, and the lead writes the final answer.

    members: specs `[name=]backend[:model][@effort]`; default from config.json. lead: member who writes the
    answer (default: the first). max_turns: total turns for the whole room (0 = configured default).
    edit: let members change files in cwd, one at a time, once the independent opening is over.
    The task must be self-contained. Follow with cc_room_wait(room, since=next_since)."""
    r, note = await anyio.to_thread.run_sync(lambda: R.start(
        task, members=members, cwd=cwd or None, title=title, max_turns=max_turns or None, lead=lead, edit=edit,
        requester="MCP client", join=join, take=take))
    snap = await anyio.to_thread.run_sync(lambda: R.wait(r.id, 0, _clip(wait_seconds)))
    return f"[{note}]\n{render_room(snap)}"


@mcp.tool()
async def cc_room_wait(room: str, since: int = 0, wait_seconds: float = 120, until: str = "done") -> str:
    """Wait for a room to finish (until='done') or for the next message (until='event'), and return the
    messages after `since`. Also returns as soon as it is your turn, if you joined. The message marked
    'final answer' is the room's result."""
    return render_room(await anyio.to_thread.run_sync(lambda: R.wait(room, since, _clip(wait_seconds), until)))


@mcp.tool()
async def cc_room_say(room: str, message: str, max_turns: int = 0) -> str:
    """Post to a room, as yourself if you joined it (this is also how you take your turn; exactly PASS
    if you have nothing to add), else as the requester. While it runs, members read it at the next
    change of floor (write @name to have one member answer). A finished room
    reopens for max_turns more turns (0 = enough for everyone to answer once and close)."""
    r, seq = await anyio.to_thread.run_sync(lambda: R.say(room, message, max_turns or None))
    # no cursor here: something may have arrived between the caller's last wait and this post
    return (f"posted as #{seq}; room {r.id} state={r.state} turns={r.turns}/{r.max_turns}. Now call cc_room_wait "
            "with the next_since of your LAST cc_room_wait (or 0), so that you miss nothing.")


@mcp.tool()
async def cc_room_stop(room: str) -> str:
    """Stop a room and interrupt whoever is working. cc_room_say reopens it later."""
    r = await anyio.to_thread.run_sync(lambda: R.stop(room))
    return f"room {r.id} state={r.state}"


@mcp.tool()
async def cc_room_list(limit: int = 10) -> str:
    """List recent rooms (newest first)."""
    return "\n".join(f"{r['id']}  {r['state']:<8} turns={r['turns']}/{r['max_turns']}  {r['title']}"
                     for r in R.list(limit)) or "(none)"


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


async def api_room_post(req: Request):
    """POST /api/room/start|say|stop"""
    b = await _json(req)
    op = req.path_params["op"]
    try:
        if op == "start":
            r, note = await anyio.to_thread.run_sync(lambda: R.start(
                b["task"], members=b.get("members") or None, cwd=b.get("cwd") or None, title=b.get("title", ""),
                max_turns=b.get("max_turns") or None, lead=b.get("lead", ""), edit=bool(b.get("edit")),
                requester=b.get("requester", ""), join=b.get("join", ""), take=b.get("take", "")))
            return JSONResponse({**r.meta(), "note": note})
        if op == "say":
            r, seq = await anyio.to_thread.run_sync(
                lambda: R.say(b["id"], b["message"], b.get("max_turns") or None, bool(b.get("host"))))
            return JSONResponse({**r.meta(), "posted_seq": seq})
        elif op == "stop":
            r = await anyio.to_thread.run_sync(lambda: R.stop(b["id"]))
        else:
            return JSONResponse({"error": "unknown op"}, status_code=404)
    except Exception as e:
        return _err(e)
    return JSONResponse(r.meta())


async def api_room_wait(req: Request):
    q = req.query_params
    until = q.get("until", "done")
    if until not in ("done", "event"):
        return JSONResponse({"error": "until must be 'done' or 'event'"}, status_code=400)
    try:
        since, timeout = int(q.get("since", 0)), _clip(float(q.get("timeout", 60)))
    except (TypeError, ValueError):
        return JSONResponse({"error": "bad since/timeout"}, status_code=400)
    try:
        return JSONResponse(await anyio.to_thread.run_sync(lambda: R.wait(q["id"], since, timeout, until)))
    except Exception as e:
        return _err(e)


async def api_room_list(req: Request):
    return JSONResponse(R.list(int(req.query_params.get("limit", 20))))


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
        Route("/api/room/wait", api_room_wait),
        Route("/api/room/list", api_room_list),
        Route("/api/room/{op:str}", api_room_post, methods=["POST"]),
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
