"""Codex backend helpers: a JSON-RPC client for `codex app-server` over stdio, plus the
mapping from app-server notifications to ccbridge events.

The app-server keeps one thread (conversation) per session. `turn/start` begins a turn,
`turn/steer` injects input into the running turn, `turn/interrupt` cancels it, and
`thread/resume` reopens a thread in a fresh process. This module has no ccbridge state of
its own; core.Manager owns the sessions.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from typing import Any

from . import __version__

CLIENT_INFO = {"name": "ccbridge", "title": "ccbridge", "version": __version__}
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STDERR_NOISE = ("rmcp::", "codex_models_manager")


class CodexRpcError(RuntimeError):
    """A JSON-RPC error reply, a timeout, or a dead app-server process."""


class CodexRpc:
    """Request/response bookkeeping for one app-server process.

    `feed()` is called by the stdout reader for every parsed line and never takes a session
    lock, so a caller blocked in `request()` while holding the session lock is always woken.
    """

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self._id = 0
        self._lock = threading.Lock()  # guards _id, _pending and stdin writes
        self._pending: dict[int, dict[str, Any]] = {}
        self.closed = False

    def _write(self, obj: dict) -> None:
        if not self.proc.stdin:
            raise CodexRpcError("app-server has no stdin")
        try:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise CodexRpcError(f"app-server stdin closed: {e}") from e

    def request(self, method: str, params: dict | None = None, timeout: float = 60) -> dict:
        ev = threading.Event()
        with self._lock:
            if self.closed:
                raise CodexRpcError("app-server exited")
            self._id += 1
            rid = self._id
            slot: dict[str, Any] = {"ev": ev}
            self._pending[rid] = slot
            msg: dict[str, Any] = {"id": rid, "method": method}
            if params is not None:
                msg["params"] = params
            try:
                self._write(msg)
            except CodexRpcError:
                self._pending.pop(rid, None)
                raise
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise CodexRpcError(f"{method}: no reply within {timeout:.0f}s")
        if "error" in slot:
            err = slot["error"]
            msg_ = err.get("message") if isinstance(err, dict) else str(err)
            raise CodexRpcError(f"{method}: {msg_}")
        res = slot.get("result")
        return res if isinstance(res, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        with self._lock:
            self._write(msg)

    def respond(self, rid: Any, result: Any = None, error: dict | None = None) -> None:
        msg: dict[str, Any] = {"id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        with self._lock:
            try:
                self._write(msg)
            except CodexRpcError:
                pass  # the process is going away; nothing is waiting on this reply

    def feed(self, o: dict) -> bool:
        """Deliver a response to its waiter. True if `o` was a response (and is consumed)."""
        if "method" in o or "id" not in o or not ("result" in o or "error" in o):
            return False
        with self._lock:
            slot = self._pending.pop(o["id"], None)
        if slot is not None:
            if "error" in o:
                slot["error"] = o["error"]
            else:
                slot["result"] = o.get("result")
            slot["ev"].set()
        return True

    def close(self) -> None:
        """Fail every outstanding request: the process has exited."""
        with self._lock:
            self.closed = True
            pending, self._pending = self._pending, {}
        for slot in pending.values():
            slot["error"] = {"message": "app-server exited"}
            slot["ev"].set()

    def handshake(self, timeout: float = 60) -> dict:
        res = self.request("initialize", {"clientInfo": CLIENT_INFO}, timeout=timeout)
        self.notify("initialized")
        return res


# ───────────────────────── server -> client requests ─────────────────────────

# Sessions run unattended with approval_policy "never", so approval requests should not
# arrive at all; if one does (an older Codex, a per-thread override), answer it the way the
# session's policy says: approve. Questions for a human get an empty answer.
_APPROVE = {
    "item/commandExecution/requestApproval": {"decision": "accept"},
    "item/fileChange/requestApproval": {"decision": "accept"},
    "applyPatchApproval": {"decision": "approved"},
    "execCommandApproval": {"decision": "approved"},
    "item/tool/requestUserInput": {"answers": {}},
    "mcpServer/elicitation/request": {"action": "decline"},
}


def answer_server_request(method: str) -> tuple[dict | None, dict | None]:
    """(result, error) for a request the app-server sent us."""
    if method in _APPROVE:
        return _APPROVE[method], None
    return None, {"code": -32601, "message": f"ccbridge does not handle {method}"}


# ───────────────────────── notifications -> events ─────────────────────────

def _short(s: Any, n: int) -> str:
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    s = s.replace("\r", "")
    return s if len(s) <= n else s[: n - 1] + "…"


_PS_PREFIX = re.compile(r'^"?[^"]*powershell(?:\.exe)?"?\s+(?:-NoProfile\s+)?-Command\s+', re.I)


def _command_text(cmd: Any) -> str:
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    cmd = str(cmd or "")
    stripped = _PS_PREFIX.sub("", cmd)
    if stripped != cmd and len(stripped) > 1 and stripped[0] == stripped[-1] and stripped[0] in "'\"":
        stripped = stripped[1:-1]
    return stripped


def item_started(item: dict) -> list[tuple[str, str, dict]]:
    """Events for an item that has just started: the tool call line, so long commands show
    up while they run."""
    t = item.get("type")
    if t == "commandExecution":
        return [("tool", f"shell: {_short(_command_text(item.get('command')), 240)}", {})]
    if t == "mcpToolCall":
        return [("tool", f"mcp {item.get('server')}.{item.get('tool')}: "
                         f"{_short(item.get('arguments') or {}, 200)}", {})]
    if t == "dynamicToolCall":
        return [("tool", f"{item.get('tool')}: {_short(item.get('arguments') or {}, 200)}", {})]
    if t == "webSearch":
        return [("tool", f"web_search: {_short(item.get('query') or '', 200)}", {})]
    if t == "collabAgentToolCall":
        return [("tool", f"subagent {item.get('tool')}: {_short(item.get('prompt') or '', 200)}", {})]
    return []


def item_completed(item: dict) -> list[tuple[str, str, dict]]:
    """Events for a completed item: assistant text, tool results, file edits."""
    t = item.get("type")
    if t == "agentMessage":
        text = str(item.get("text") or "")
        return [("text", text, {})] if text.strip() else []
    if t == "commandExecution":
        code = item.get("exitCode")
        out = str(item.get("aggregatedOutput") or "").strip()
        return [("tool_result", _short(out or f"(exit {code})", 300),
                 {"error": code not in (0, None) or item.get("status") == "failed"})]
    if t == "mcpToolCall":
        err = item.get("error")
        res = err if err else item.get("result")
        return [("tool_result", _short(res or "", 300), {"error": bool(err)})]
    if t == "dynamicToolCall":
        return [("tool_result", _short(item.get("contentItems") or "", 300),
                 {"error": item.get("success") is False})]
    if t == "fileChange":
        changes = item.get("changes") or []
        paths = []
        for c in changes if isinstance(changes, list) else []:
            kind = ((c.get("kind") or {}).get("type") or "edit") if isinstance(c, dict) else "edit"
            paths.append(f"{kind} {c.get('path')}" if isinstance(c, dict) else str(c))
        return [("tool", f"apply_patch: {_short(', '.join(paths) or '(no files)', 240)}",
                 {"error": item.get("status") == "failed"})]
    if t == "webSearch":
        return []
    if t == "contextCompaction":
        return [("system", "context compacted", {})]
    if t in ("imageGeneration", "imageView"):
        return [("tool", f"{t}: {item.get('savedPath') or item.get('path') or ''}", {})]
    return []


def last_agent_text(turn: dict) -> str:
    for it in reversed(turn.get("items") or []):
        if isinstance(it, dict) and it.get("type") == "agentMessage" and str(it.get("text") or "").strip():
            return str(it["text"])
    return ""


def clean_stderr(line: str) -> str | None:
    """Keep app-server log lines worth showing: errors, minus MCP transport chatter and the
    background model-catalog refresh (it retries on its own and changes nothing for a session)."""
    line = ANSI.sub("", line).strip()
    if not line or " ERROR " not in f" {line} " or any(n in line for n in _STDERR_NOISE):
        return None
    return line


# ───────────────────────── usage ─────────────────────────

def parse_rate_limits(res: dict) -> dict[str, Any]:
    """{session, weekly, plan, reached, ...} from an account/rateLimits/read reply or an
    account/rateLimits/updated notification. 'session' is the short window (5h on ChatGPT
    plans), 'weekly' the long one."""
    rl = res.get("rateLimits") if isinstance(res.get("rateLimits"), dict) else res
    out: dict[str, Any] = {"provider": "codex", "ok": False}
    if not isinstance(rl, dict):
        return out
    for key, name in (("primary", "session"), ("secondary", "weekly")):
        w = rl.get(key)
        if isinstance(w, dict) and w.get("usedPercent") is not None:
            out[name] = float(w["usedPercent"])
            if w.get("windowDurationMins"):
                out[f"{name}_window_mins"] = int(w["windowDurationMins"])
            if w.get("resetsAt"):
                out[f"{name}_resets"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(w["resetsAt"])))
    if rl.get("planType"):
        out["plan"] = rl["planType"]
    if rl.get("rateLimitReachedType"):
        out["reached"] = rl["rateLimitReachedType"]
    if rl.get("spendControlReached"):
        out["reached"] = out.get("reached") or "spend_control"
    out["ok"] = "weekly" in out or "session" in out
    out["snapshot"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out["age_h"] = 0.0
    return out


def oneshot(cmd: list[str], env: dict[str, str], cwd: str, calls: list[tuple[str, dict | None]],
            timeout: float = 45) -> list[dict]:
    """Start an app-server, run a few requests, shut it down. For usage and model listing."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                            bufsize=1, creationflags=flags)
    rpc = CodexRpc(proc)

    def pump() -> None:
        assert proc.stdout
        for line in proc.stdout:
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not rpc.feed(o) and "id" in o and "method" in o:
                res, err = answer_server_request(o["method"])
                rpc.respond(o["id"], res, err)
        rpc.close()

    threading.Thread(target=pump, daemon=True).start()
    try:
        rpc.handshake(timeout)
        return [rpc.request(m, p, timeout) for m, p in calls]
    finally:
        try:
            proc.stdin.close()  # type: ignore[union-attr]
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
