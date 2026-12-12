"""ccbridge core: long-lived, steerable Claude Code sessions over the stream-json duplex.

A Session wraps one `claude -p --input-format stream-json --output-format stream-json`
process. Messages written to stdin while a turn is running are injected at the next
tool boundary (steering); messages written while idle start a new turn (follow-up).
Processes idle for longer than IDLE_TTL are closed and transparently re-spawned with
`--resume <claude_session_id>` on the next send, so sessions outlive the process.

Backends:
  claude  - the user's Claude subscription (normal settings, hooks, MCP servers)
  ollama  - Claude Code harness pointed at Ollama Cloud's Anthropic-compatible API
            (default model deepseek-v4.1-flash); billed to the Ollama plan, not Claude.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _home() -> Path:
    """Where .env, config.json and data/ live: $CCBRIDGE_HOME, else the source checkout
    (if running from one), else ~/.ccbridge for pip installs."""
    env = os.environ.get("CCBRIDGE_HOME")
    if env:
        return Path(env).expanduser().resolve()
    checkout = Path(__file__).resolve().parent.parent
    if (checkout / "pyproject.toml").exists():
        return checkout
    return Path.home() / ".ccbridge"


ROOT = _home()
ROOT.mkdir(parents=True, exist_ok=True)
DATA = ROOT / "data" / "sessions"
DATA.mkdir(parents=True, exist_ok=True)


def load_env_file() -> dict[str, str]:
    out: dict[str, str] = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    return out


ENV = load_env_file()
CFG_PATH = ROOT / "config.json"
DEFAULT_CFG: dict[str, Any] = {
    "claude_exe": "",  # empty: auto-detect at spawn time (see resolve_claude_exe)
    "default_cwd": str(Path.home() / "ccbridge-work"),
    "ollama_base_url": "https://ollama.com",
    "ollama_default_model": "deepseek-v4.1-flash",  # the ONE place the default model lives
    # tried in order when the default is unavailable (skipped when == default)
    "ollama_fallback_models": ["deepseek-v4.1-flash"],
    "usage_url": "",  # optional HTML usage page; empty disables the usage guard
    "ollama_weekly_max_pct": 80.0,   # refuse new ollama sessions at/above this weekly usage
    "ollama_session_max_pct": 90.0,  # ...or at/above this 5h-session usage
    "max_concurrent": {"claude": 3, "ollama": 6},
    "idle_ttl_s": 1200,
    "max_events_kept": 4000,
}


def load_cfg() -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    if CFG_PATH.exists():
        try:
            cfg.update(json.loads(CFG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


CFG = load_cfg()


def reload_cfg() -> dict[str, Any]:
    """Re-read config.json so model switches apply without restarting the daemon."""
    CFG.update(load_cfg())
    return CFG


def save_cfg(**changes: Any) -> dict[str, Any]:
    cur = json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {}
    cur.update(changes)
    CFG_PATH.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return reload_cfg()


def _local_claude_candidates() -> list[Path]:
    base = Path.home() / ".local" / "bin"
    return [base / "claude", base / "claude.exe"]


def resolve_claude_exe() -> str:
    """Return the Claude Code executable: config value, PATH, ~/.local/bin, or bare 'claude'."""
    exe = str(CFG.get("claude_exe") or "").strip()
    if exe:
        return exe
    found = shutil.which("claude")
    if found:
        return found
    for candidate in _local_claude_candidates():
        if candidate.exists():
            return str(candidate)
    return "claude"


def _ollama_req(path: str, body: dict | None = None, timeout: float = 60) -> dict:
    key = ENV.get("OLLAMA_API_KEY") or os.environ.get("OLLAMA_API_KEY", "")
    req = urllib.request.Request(CFG["ollama_base_url"].rstrip("/") + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                          "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def list_ollama_models() -> list[str]:
    return sorted(m["name"] for m in _ollama_req("/api/tags", timeout=20).get("models", []))


def probe_model(model: str) -> dict[str, Any]:
    """Check a model works for the harness: answers, and emits a tool call on the Anthropic endpoint."""
    t0 = time.time()
    out: dict[str, Any] = {"model": model}
    try:
        r = _ollama_req("/v1/messages", {
            "model": model, "max_tokens": 200,
            "tools": [{"name": "echo", "description": "Echo a string back.",
                       "input_schema": {"type": "object",
                                        "properties": {"text": {"type": "string"}},
                                        "required": ["text"]}}],
            "messages": [{"role": "user", "content": "Call the echo tool with text PROBE."}]})
        out["tool_call"] = any(b.get("type") == "tool_use" for b in r.get("content", []))
        out["ok"] = bool(out["tool_call"])
    except urllib.error.HTTPError as e:
        out.update(ok=False, error=f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}")
    except Exception as e:
        out.update(ok=False, error=str(e))
    out["latency_s"] = round(time.time() - t0, 2)
    return out


def _short(s: Any, n: int) -> str:
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    s = s.replace("\r", "")
    return s if len(s) <= n else s[: n - 1] + "…"


# ───────────────────────── Ollama usage guard ─────────────────────────

_usage_cache: dict[str, Any] = {"t": 0.0, "v": None}


def ollama_usage(force: bool = False) -> dict[str, Any]:
    """Parse the configured HTML usage page. Returns {weekly, session, snapshot, age_h, ok, error}.

    The page is expected to show text like "Session usage 12% used" and
    "Weekly usage 34% used" (as a provider's usage/settings page typically does).
    """
    now = time.time()
    if not force and _usage_cache["v"] and now - _usage_cache["t"] < 120:
        return _usage_cache["v"]
    v: dict[str, Any] = {"ok": False}
    try:
        with urllib.request.urlopen(CFG["usage_url"], timeout=10) as r:
            html = r.read().decode("utf-8", "replace")
        flat = re.sub(r"<[^>]+>", " ", html)
        flat = re.sub(r"\s+", " ", flat)
        for label, key in (("Session usage", "session"), ("Weekly usage", "weekly")):
            m = re.search(label + r"\s+([0-9.]+)% used", flat)
            if m:
                v[key] = float(m.group(1))
        m = re.search(r'id="snap"\s+data-time="([^"]+)"', html)
        if m:
            v["snapshot"] = m.group(1)
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
            v["age_h"] = round((now - ts) / 3600, 1)
        v["ok"] = "weekly" in v
    except Exception as e:  # network down etc. -> unknown, caller decides
        v["error"] = str(e)
    _usage_cache.update(t=now, v=v)
    return v


def ollama_guard() -> tuple[bool, str]:
    reload_cfg()
    if not str(CFG.get("usage_url") or "").strip():
        return True, "no usage source configured; guard disabled"
    u = ollama_usage()
    if not u.get("ok"):
        return True, f"usage unknown ({u.get('error', 'parse failed')}); allowed"
    w, s = u.get("weekly", 0.0), u.get("session", 0.0)
    note = f"ollama weekly {w}% / session {s}% (snapshot {u.get('age_h', '?')}h old)"
    if w >= CFG["ollama_weekly_max_pct"]:
        return False, (f"BLOCKED: {note} >= weekly cap {CFG['ollama_weekly_max_pct']}%. "
                       "Use the claude backend or pass force=true.")
    if s >= CFG["ollama_session_max_pct"]:
        return False, (f"BLOCKED: {note} >= session cap {CFG['ollama_session_max_pct']}%; "
                       "wait for the 5h window or pass force=true.")
    return True, note


# ───────────────────────── Sessions ─────────────────────────


@dataclass
class Session:
    id: str
    backend: str
    model: str
    cwd: str
    title: str
    requester: str
    bare: bool
    effort: str | None = None
    append_prompt: str = ""
    claude_session_id: str | None = None
    state: str = "starting"  # starting|working|idle|stopped|failed
    created: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    turns: int = 0
    last_result: str = ""
    last_result_error: bool = False
    total_cost_usd: float = 0.0
    error: str = ""
    events: list[dict] = field(default_factory=list)
    seq: int = 0
    pending: int = 0  # user messages written whose turn hasn't produced a result yet
    inflight: int = 0  # messages written to stdin that the CLI hasn't echoed back (--replay-user-messages)
    closing: bool = False  # a _close_proc is in progress: treat the proc as dead
    proc: subprocess.Popen | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    cond: threading.Condition = field(init=False)

    def __post_init__(self) -> None:
        self.cond = threading.Condition(self.lock)

    @property
    def dir(self) -> Path:
        d = DATA / self.id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def meta(self) -> dict:
        return {
            "id": self.id, "backend": self.backend, "model": self.model, "cwd": self.cwd,
            "title": self.title, "requester": self.requester, "bare": self.bare,
            "effort": self.effort, "claude_session_id": self.claude_session_id,
            "state": self.state, "created": self.created, "last_activity": self.last_activity,
            "turns": self.turns, "total_cost_usd": round(self.total_cost_usd, 4),
            "error": self.error, "last_seq": self.seq, "pending": self.pending,
            "inflight": self.inflight,
            "alive": bool(self.proc and self.proc.poll() is None),
        }

    def save_meta(self) -> None:
        m = self.meta()
        m["last_result"] = self.last_result
        m["append_prompt"] = self.append_prompt
        (self.dir / "meta.json").write_text(json.dumps(m, indent=1), encoding="utf-8")

    def add_event(self, kind: str, text: str = "", **extra: Any) -> None:
        with self.lock:
            self.seq += 1
            ev = {"seq": self.seq, "t": round(time.time(), 2), "kind": kind, "text": text, **extra}
            self.events.append(ev)
            if len(self.events) > CFG["max_events_kept"]:
                del self.events[: len(self.events) - CFG["max_events_kept"]]
            self.last_activity = time.time()
            with open(self.dir / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.cond.notify_all()


class Manager:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.lock = threading.RLock()
        self._load_existing()
        threading.Thread(target=self._reaper, daemon=True).start()

    # ── persistence ──
    def _load_existing(self) -> None:
        for d in DATA.iterdir():
            mp = d / "meta.json"
            if not mp.exists():
                continue
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                s = Session(id=m["id"], backend=m["backend"], model=m["model"], cwd=m["cwd"],
                            title=m.get("title", ""), requester=m.get("requester", ""),
                            bare=m.get("bare", False), effort=m.get("effort"),
                            append_prompt=m.get("append_prompt", ""))
                s.claude_session_id = m.get("claude_session_id")
                s.state = m["state"] if m["state"] in ("failed",) else "stopped"
                s.created, s.last_activity = m["created"], m["last_activity"]
                s.turns, s.last_result = m.get("turns", 0), m.get("last_result", "")
                s.total_cost_usd, s.error = m.get("total_cost_usd", 0.0), m.get("error", "")
                s.seq = m.get("last_seq", 0)
                ev = d / "events.jsonl"
                if ev.exists():
                    lines = ev.read_text(encoding="utf-8").splitlines()[-500:]
                    s.events = [json.loads(x) for x in lines if x.strip()]
                    if s.events:
                        s.seq = max(s.seq, s.events[-1]["seq"])
                self.sessions[s.id] = s
            except Exception:
                continue

    def _reaper(self) -> None:
        while True:
            time.sleep(30)
            try:
                now = time.time()
                for s in list(self.sessions.values()):
                    if (s.state == "idle" and s.proc and s.proc.poll() is None
                            and now - s.last_activity > CFG["idle_ttl_s"]):
                        self._close_proc(s, reason="idle ttl")
            except Exception as e:  # never let one bad session kill the only idle reaper
                print(f"ccbridge: reaper error: {e!r}", flush=True)

    # ── process control ──
    def _env(self, s: Session) -> dict[str, str]:
        env = dict(os.environ)
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDECODE",
                  "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                  "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
            env.pop(k, None)
        env["PYTHONIOENCODING"] = "utf-8"
        if s.backend == "ollama":
            key = ENV.get("OLLAMA_API_KEY") or os.environ.get("OLLAMA_API_KEY", "")
            env.update({
                "ANTHROPIC_BASE_URL": CFG["ollama_base_url"],
                "ANTHROPIC_AUTH_TOKEN": key,
                "ANTHROPIC_API_KEY": "",
                # anything that asks for a Claude alias (subagents, small-fast model) stays on Ollama
                "ANTHROPIC_DEFAULT_OPUS_MODEL": s.model,
                "ANTHROPIC_DEFAULT_SONNET_MODEL": s.model,
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": s.model,
                "ANTHROPIC_SMALL_FAST_MODEL": s.model,
                "CLAUDE_CODE_SUBAGENT_MODEL": s.model,
                "DISABLE_TELEMETRY": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            })
        return env

    def _spawn(self, s: Session) -> None:
        sys_note = (
            f"You are running headless under ccbridge (session {s.id}), driven by {s.requester or 'another agent'}. "
            "No human is at the keyboard and AskUserQuestion is unavailable. If you need a decision, state the "
            "question clearly at the end of your reply and stop; the requester can answer with a follow-up message. "
            "Messages may arrive mid-task: treat them as steering from the requester and adapt. "
            "Finish every turn with a concise report of what you did, what changed (file paths), "
            "and anything unverified."
        )
        if s.append_prompt:
            sys_note += "\n\n" + s.append_prompt
        cmd = [resolve_claude_exe(), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--replay-user-messages", "--permission-mode", "bypassPermissions",
               "--disallowedTools", "AskUserQuestion", "--append-system-prompt", sys_note]
        if s.bare:
            cmd.append("--bare")
        if s.model and not (s.backend == "claude" and s.model == "default"):
            cmd += ["--model", s.model]
        if s.backend == "ollama":
            fb = [m for m in CFG.get("ollama_fallback_models", []) if m and m != s.model]
            if fb:
                cmd += ["--fallback-model", ",".join(fb)]
        if s.effort:
            cmd += ["--effort", s.effort]
        if s.claude_session_id:
            cmd += ["--resume", s.claude_session_id]
        os.makedirs(s.cwd, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        s.proc = subprocess.Popen(cmd, cwd=s.cwd, env=self._env(s), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  encoding="utf-8", errors="replace", bufsize=1, creationflags=flags)
        s.pending = 0
        s.inflight = 0
        s.closing = False
        threading.Thread(target=self._read_stdout, args=(s, s.proc), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(s, s.proc), daemon=True).start()
        s.add_event("system", "process started" + (" (resumed)" if s.claude_session_id else ""))

    def _write(self, s: Session, obj: dict) -> None:
        """Callers must hold s.lock: the write and the pending/inflight bookkeeping are one step."""
        if not s.proc or not s.proc.stdin:
            raise RuntimeError("session process has no stdin")
        s.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        s.proc.stdin.flush()

    def _send_user(self, s: Session, text: str) -> None:
        # hold the lock across write+count so a replay echo processed by the reader thread can
        # never decrement inflight for a message that has not been counted yet
        with s.lock:
            self._write(s, {"type": "user", "message": {"role": "user", "content": text},
                            "parent_tool_use_id": None, "session_id": s.claude_session_id or ""})
            s.pending += 1
            s.inflight += 1
            s.state = "working"
            s.cond.notify_all()

    def _close_proc(self, s: Session, reason: str, force: bool = False) -> bool:
        """Close stdin so the CLI exits. Returns True if a close was actually started.

        The lock is held only to re-check state and raise s.closing; the wait happens unlocked
        because the stdout reader thread needs s.lock in its finally block.
        """
        with s.lock:
            p = s.proc
            if not p or s.closing or p.poll() is not None:
                return False
            if not force and s.state != "idle":
                return False  # a turn started while the reaper was deciding
            s.closing = True
        try:
            p.stdin.close()  # type: ignore[union-attr]
            p.wait(timeout=15)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        s.add_event("system", f"process closed ({reason}); resumable")
        return True

    def _read_stderr(self, s: Session, p: subprocess.Popen) -> None:
        assert p.stderr
        try:
            for line in p.stderr:
                line = line.strip()
                if line and "unrecognized_model" not in line:
                    s.add_event("stderr", _short(line, 400))
        except Exception:  # the pipe may be closed from under us by _read_stdout's cleanup
            pass

    def _read_stdout(self, s: Session, p: subprocess.Popen) -> None:
        assert p.stdout
        raw = open(s.dir / "raw.jsonl", "a", encoding="utf-8")
        try:
            for line in p.stdout:
                line = line.strip()
                if not line:
                    continue
                raw.write(line + "\n")
                raw.flush()
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    s.add_event("stdout", _short(line, 300))
                    continue
                self._handle(s, o)
        finally:
            raw.close()
            rc = p.wait()
            for f in (p.stdout, p.stderr):  # nothing else owns these handles once the pipes hit EOF
                try:
                    f.close()
                except Exception:
                    pass
            with s.lock:
                if s.proc is p:
                    s.proc = None
                    s.closing = False
                    if s.state == "working":
                        s.state = "failed"
                        s.error = s.error or f"process exited mid-turn (rc={rc})"
                    elif s.state != "failed":
                        s.state = "stopped"
                s.add_event("exit", f"rc={rc}", state=s.state)
                s.save_meta()

    def _handle(self, s: Session, o: dict) -> None:
        ty = o.get("type")
        if ty == "system":
            st = o.get("subtype")
            if st == "init":
                s.claude_session_id = o.get("session_id") or s.claude_session_id
                s.add_event("system", f"init model={o.get('model')} claude_session={s.claude_session_id}")
                s.save_meta()
            elif st in ("compact_boundary", "api_error", "error"):
                s.add_event("system", _short(o, 300))
        elif ty == "assistant":
            for b in (o.get("message") or {}).get("content") or []:
                bt = b.get("type")
                if bt == "text" and b.get("text", "").strip():
                    s.add_event("text", b["text"], sub=bool(o.get("parent_tool_use_id")))
                elif bt == "tool_use":
                    inp = b.get("input") or {}
                    summary = (inp.get("description") or inp.get("command") or inp.get("file_path")
                               or inp.get("pattern") or inp.get("prompt") or inp)
                    s.add_event("tool", f"{b.get('name')}: {_short(summary, 240)}",
                                sub=bool(o.get("parent_tool_use_id")))
        elif ty == "user":
            c = (o.get("message") or {}).get("content")
            if o.get("isReplay") or (isinstance(c, str) and not o.get("parent_tool_use_id")):
                # --replay-user-messages echoes every user message we wrote once the CLI has
                # consumed it; count it as delivered and don't log a duplicate 'user' event
                with s.lock:
                    s.inflight = max(0, s.inflight - 1)
                return
            if isinstance(c, list):
                for b in c:
                    if b.get("type") == "tool_result":
                        cc = b.get("content")
                        if isinstance(cc, list):
                            cc = " ".join(x.get("text", "") for x in cc if isinstance(x, dict))
                        s.add_event("tool_result", _short(cc or "", 300), error=bool(b.get("is_error")),
                                    sub=bool(o.get("parent_tool_use_id")))
        elif ty == "result":
            with s.lock:
                s.turns += 1
                s.last_result = o.get("result") or ""
                s.last_result_error = bool(o.get("is_error"))
                s.total_cost_usd += float(o.get("total_cost_usd") or 0)
                s.claude_session_id = o.get("session_id") or s.claude_session_id
                used = list((o.get("modelUsage") or {}).keys())
                if used and s.model != "default" and s.model not in used:
                    s.add_event("system", f"FALLBACK: {s.model} unavailable/busy this turn, served by {used}. "
                                          "If this persists, the default model may be deprecated: ccb model probe/set.")
                # steering messages are folded into the running turn (no extra result), so trust
                # the CLI's own count of turns still queued plus the writes it hasn't echoed yet
                # (inflight); counting only the former marked the session idle while a message we
                # had just written was still in flight
                s.pending = int(o.get("queued_turn_count") or 0) + s.inflight
                if s.pending == 0:
                    s.state = "idle"
                s.add_event("result", s.last_result, error=s.last_result_error,
                            num_turns=o.get("num_turns"), duration_s=round((o.get("duration_ms") or 0) / 1000, 1))
                s.save_meta()

    # ── public API ──
    def _check_concurrency(self, backend: str) -> None:
        # count live processes, not states: a session whose spawn failed stays 'starting'/'working'
        # forever and must not eat a slot
        with self.lock:
            live = sum(1 for x in self.sessions.values()
                       if x.backend == backend and x.state in ("starting", "working")
                       and x.proc is not None and x.proc.poll() is None)
        cap = CFG["max_concurrent"].get(backend, 3)
        if live >= cap:
            raise RuntimeError(f"{live} {backend} sessions already working (cap {cap}); "
                               "wait for one or raise max_concurrent in config.json")

    def start(self, prompt: str, backend: str = "claude", cwd: str | None = None, model: str | None = None,
              title: str = "", requester: str = "", bare: bool | None = None, effort: str | None = None,
              append_prompt: str = "", force: bool = False) -> tuple[Session, str]:
        backend = {"deepseek": "ollama", "anthropic": "claude"}.get(backend, backend)
        if backend not in ("claude", "ollama"):
            raise ValueError("backend must be 'claude' or 'ollama'")
        note = ""
        reload_cfg()
        if backend == "ollama":
            ok, note = ollama_guard()
            if not ok and not force:
                raise PermissionError(note)
        self._check_concurrency(backend)
        if not model:
            model = CFG["ollama_default_model"] if backend == "ollama" else "default"
        if bare is None:
            bare = backend == "ollama"  # lean subagent: no hooks/plugins/user MCPs/CLAUDE.md
        sid = secrets.token_hex(4)
        s = Session(id=sid, backend=backend, model=model, cwd=cwd or CFG["default_cwd"],
                    title=title or _short(prompt.splitlines()[0] if prompt else "", 80),
                    requester=requester, bare=bare, effort=effort, append_prompt=append_prompt)
        with self.lock:
            self.sessions[sid] = s
        s.add_event("user", prompt)
        try:
            self._spawn(s)
        except Exception as e:
            s.state, s.error = "failed", str(e)
            s.save_meta()
            raise
        self._send_user(s, prompt)
        s.save_meta()
        return s, note

    def get(self, sid: str) -> Session:
        s = self.sessions.get(sid)
        if not s:
            # allow prefix / title match
            cands = [x for x in self.sessions.values()
                     if x.id.startswith(sid) or (sid and sid.lower() in x.title.lower())]
            if len(cands) == 1:
                return cands[0]
            raise KeyError(f"no session {sid!r}")
        return s

    def send(self, sid: str, message: str) -> Session:
        s = self.get(sid)
        with s.lock:
            alive = s.proc is not None and not s.closing and s.proc.poll() is None
        if not alive and s.backend == "ollama":
            ok, note = ollama_guard()  # network call: never under s.lock
            if not ok:
                raise PermissionError(note)
        with s.lock:  # alive-check + respawn + write are one step: no concurrent double spawn
            alive = s.proc is not None and not s.closing and s.proc.poll() is None
            was = s.state
            if not alive:
                s.state = "starting"
                try:
                    self._spawn(s)
                except Exception as e:
                    s.state, s.error = "failed", str(e)
                    s.save_meta()
                    raise
            s.add_event("user", message, steer=(was == "working"))
            self._send_user(s, message)
            s.save_meta()
        return s

    def interrupt(self, sid: str) -> Session:
        s = self.get(sid)
        with s.lock:
            if s.proc and not s.closing and s.proc.poll() is None:
                self._write(s, {"type": "control_request", "request_id": secrets.token_hex(4),
                                "request": {"subtype": "interrupt"}})
                s.add_event("system", "interrupt requested")
        return s

    def stop(self, sid: str) -> Session:
        s = self.get(sid)
        if s.proc and s.proc.poll() is None:
            if s.state == "working":
                self.interrupt(sid)
                time.sleep(1.5)
            with s.lock:
                s.state = "stopped" if s.state != "failed" else s.state
            self._close_proc(s, "stopped by request", force=True)
        s.save_meta()
        return s

    def wait(self, sid: str, since: int = 0, timeout: float = 60, until: str = "idle") -> dict:
        """Block until (until='idle') the session is not working, or (until='event') any new event."""
        s = self.get(sid)
        deadline = time.time() + max(0.0, timeout)
        with s.cond:
            while True:
                busy = s.state in ("starting", "working")
                if until == "event" and s.seq > since:
                    break
                if until == "idle" and not busy:
                    break
                rem = deadline - time.time()
                if rem <= 0:
                    break
                s.cond.wait(timeout=min(rem, 5))
        return self.snapshot(s, since)

    def snapshot(self, s: Session, since: int = 0) -> dict:
        with s.lock:
            evs = [e for e in s.events if e["seq"] > since]
            return {**s.meta(), "events": evs, "next_since": s.seq,
                    "last_result": s.last_result if s.state != "working" else "",
                    "last_result_error": s.last_result_error}

    def list(self, limit: int = 30) -> list[dict]:
        ss = sorted(self.sessions.values(), key=lambda x: x.last_activity, reverse=True)[:limit]
        return [s.meta() for s in ss]


def render(snap: dict, max_chars: int = 8000, include_result: bool = True) -> str:
    """Compact human/agent-readable digest of a snapshot."""
    head = (f"session {snap['id']} [{snap['backend']}:{snap['model']}] state={snap['state']} "
            f"turns={snap['turns']} next_since={snap['next_since']}"
            + (f" error={snap['error']}" if snap.get("error") else ""))
    lines = []
    for e in snap["events"]:
        k, t = e["kind"], e.get("text", "")
        pre = "  ↳" if e.get("sub") else ""
        if k == "result":
            lines.append(f"[{e['seq']}]{pre} ✔ turn done ({e.get('num_turns')} steps, {e.get('duration_s')}s)"
                         + (" ERROR" if e.get("error") else ""))
        elif k == "text":
            lines.append(f"[{e['seq']}]{pre} 💬 {_short(t, 600)}")
        elif k == "tool":
            lines.append(f"[{e['seq']}]{pre} 🔧 {t}")
        elif k == "tool_result":
            lines.append(f"[{e['seq']}]{pre}   → {'ERR ' if e.get('error') else ''}{_short(t, 200)}")
        elif k == "user":
            lines.append(f"[{e['seq']}] 👤 {'(steer) ' if e.get('steer') else ''}{_short(t, 300)}")
        else:
            lines.append(f"[{e['seq']}] · {k}: {_short(t, 200)}")
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = "…(earlier events elided)…\n" + body[-max_chars:]
    out = head + ("\n" + body if body else "")
    if include_result and snap.get("last_result") and snap["state"] != "working":
        out += "\n\n=== FINAL REPLY (last turn) ===\n" + snap["last_result"]
    return out
