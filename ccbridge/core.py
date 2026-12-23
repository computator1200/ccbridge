"""ccbridge core: long-lived, steerable coding-agent sessions.

A Session wraps one agent process. For Claude Code that is
`claude -p --input-format stream-json --output-format stream-json`: messages written to stdin
while a turn is running are injected at the next tool boundary (steering); messages written
while idle start a new turn (follow-up). For Codex it is `codex app-server`, driven over
JSON-RPC with turn/start, turn/steer and turn/interrupt. Processes idle for longer than
IDLE_TTL are closed and transparently re-spawned on the next send (`--resume` for Claude Code,
`thread/resume` for Codex), so sessions outlive the process.

Backends:
  claude  - the local Claude Code login (normal settings, hooks, MCP servers)
  codex   - the local Codex CLI login (ChatGPT plan or OpenAI API key; GPT models)
  <name>  - any entry under "providers" in config.json: the Claude Code harness pointed at an
            Anthropic-compatible endpoint through ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKEN.
"""
from __future__ import annotations

import json
import os
import queue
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

from . import codex as cx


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
    "idle_ttl_s": 1200,
    "max_events_kept": 4000,
    # simultaneous working sessions per backend name; "*" is the default for any provider
    "max_concurrent": {"claude": 3, "codex": 3, "*": 3},
    "cli_default_backend": "claude",  # default -b for the ccb CLI; CCB_BACKEND overrides
    "providers": {},  # backend name -> provider entry, see config.example.json
    "codex": {
        "exe": "",  # empty: auto-detect `codex` on PATH
        "home": "",  # CODEX_HOME for sessions; empty: inherit $CODEX_HOME, else ~/.codex
        "default_model": "",  # empty: whatever model the Codex config.toml selects
        "sandbox": "danger-full-access",  # read-only | workspace-write | danger-full-access
        "approval_policy": "never",  # unattended: nobody is there to approve
        "usage_weekly_max_pct": 90.0,  # guard: refuse new sessions at or above these
        "usage_session_max_pct": 95.0,
    },
}

RESERVED_BACKENDS = ("claude", "codex")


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


def save_provider(name: str, **changes: Any) -> dict[str, Any]:
    """Update one providers.<name> entry in config.json, e.g. default_model/fallback_models."""
    cur = json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {}
    provs = cur.get("providers")
    if not isinstance(provs, dict):
        provs = {}
    entry = provs.get(name)
    if not isinstance(entry, dict):
        entry = {}
    entry.update(changes)
    provs[name] = entry
    cur["providers"] = provs
    CFG_PATH.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return reload_cfg()


# ───────────────────────── backends and providers ─────────────────────────


def providers() -> dict[str, dict]:
    """Configured providers, keyed by backend name (config.json 'providers'). Entries named
    after a built-in backend are ignored."""
    p = CFG.get("providers")
    if not isinstance(p, dict):
        return {}
    return {k: v for k, v in p.items() if k not in RESERVED_BACKENDS}


def provider_names() -> list[str]:
    return list(providers())


def is_provider(name: str) -> bool:
    return name in providers()


def provider_cfg(name: str) -> dict[str, Any]:
    """Config entry for a configured provider; ValueError when there is none by that name."""
    p = providers().get(name)
    if not isinstance(p, dict):
        known = ", ".join(provider_names()) or "(none configured)"
        raise ValueError(f"unknown provider {name!r}; configured: {known}")
    return p


def resolve_backend(name: str) -> str:
    """Normalise a backend name: 'claude', 'codex', or the name of a configured provider."""
    name = (name or "claude").strip() or "claude"
    name = {"anthropic": "claude", "openai": "codex"}.get(name, name)
    if name in RESERVED_BACKENDS or is_provider(name):
        return name
    known = ", ".join([*RESERVED_BACKENDS, *provider_names()])
    raise ValueError(f"unknown backend {name!r}; expected 'claude', 'codex' or a configured provider ({known})")


def default_backend() -> str:
    """Default -b for the ccb CLI: $CCB_BACKEND, else cli_default_backend, else 'claude'."""
    env = os.environ.get("CCB_BACKEND", "").strip()
    if env:
        return env
    return str(CFG.get("cli_default_backend") or "claude").strip() or "claude"


def default_provider() -> str:
    """Default --provider for the ccb CLI: cli_default_backend when it names a provider,
    else the only configured provider, else an error."""
    names = provider_names()
    want = str(CFG.get("cli_default_backend") or "").strip()
    if want in names:
        return want
    if len(names) == 1:
        return names[0]
    if not names:
        raise ValueError("no providers configured; add one under 'providers' in config.json")
    raise ValueError(f"several providers configured ({', '.join(names)}); pass --provider NAME")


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


# ───────────────────────── codex ─────────────────────────


def codex_cfg() -> dict[str, Any]:
    """The 'codex' config block merged over its defaults."""
    out = dict(DEFAULT_CFG["codex"])
    c = CFG.get("codex")
    if isinstance(c, dict):
        out.update(c)
    return out


def resolve_codex_cmd() -> list[str]:
    """Argv prefix for Codex: codex.command (a list, for wrappers and tests), codex.exe,
    or `codex` from PATH."""
    c = codex_cfg()
    cmd = c.get("command")
    if isinstance(cmd, list) and cmd:
        return [str(x) for x in cmd]
    exe = str(c.get("exe") or "").strip() or shutil.which("codex") or "codex"
    return [exe]


def codex_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Env for a Codex process. CODEX_HOME is set explicitly because a service account's
    profile folder is not the user's, so Codex would not find its login otherwise."""
    env = clean_env(base)
    home = str(codex_cfg().get("home") or "").strip() or env.get("CODEX_HOME") or str(Path.home() / ".codex")
    env["CODEX_HOME"] = home
    return env


def codex_call(calls: list[tuple[str, dict | None]], timeout: float = 45) -> list[dict]:
    """Run app-server requests in a short-lived process (usage, model list)."""
    cwd = CFG.get("default_cwd") or str(Path.home())
    os.makedirs(cwd, exist_ok=True)
    return cx.oneshot(resolve_codex_cmd() + ["app-server"], codex_env(), cwd, calls, timeout)


def codex_usage(force: bool = False) -> dict[str, Any]:
    """Codex plan usage from account/rateLimits/read: {session, weekly, plan, reached, ok}."""
    now = time.time()
    cached = _usage_cache.get("codex")
    if not force and cached and cached.get("v", {}).get("ok") and now - cached["t"] < 120:
        return cached["v"]
    try:
        v = cx.parse_rate_limits(codex_call([("account/rateLimits/read", None)])[0])
    except Exception as e:
        v = {"provider": "codex", "ok": False, "error": str(e)}
    _usage_cache["codex"] = {"t": now, "v": v}
    return v


def note_codex_rate_limits(params: dict) -> None:
    """Live sessions report rate limits as they go; keep the guard's cache warm with them."""
    v = cx.parse_rate_limits(params)
    if v.get("ok"):
        _usage_cache["codex"] = {"t": time.time(), "v": v}


def codex_guard() -> tuple[bool, str]:
    """Refuse a new/resumed Codex session at or above the configured plan caps."""
    reload_cfg()
    c = codex_cfg()
    u = codex_usage()
    if not u.get("ok"):
        return True, f"usage unknown for codex ({u.get('error', 'no rate limits reported')}); allowed"
    w, s = u.get("weekly", 0.0), u.get("session", 0.0)
    note = f"codex weekly {w}% / 5h {s}%" + (f" ({u['plan']} plan)" if u.get("plan") else "")
    if u.get("reached"):
        return False, f"BLOCKED: {note}: limit reached ({u['reached']}). Pass force=true to override."
    wmax = float(c.get("usage_weekly_max_pct", 90.0))
    smax = float(c.get("usage_session_max_pct", 95.0))
    if w >= wmax:
        return False, f"BLOCKED: {note} >= weekly cap {wmax}%. Use another backend or pass force=true."
    if s >= smax:
        return False, f"BLOCKED: {note} >= 5h cap {smax}%; wait for the window to reset or pass force=true."
    return True, note


def codex_models() -> list[str]:
    """Model ids the Codex login can use (model/list, all pages)."""
    out: list[str] = []
    cursor = None
    for _ in range(10):
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        res = codex_call([("model/list", params)])[0]
        out += [str(m["id"]) for m in res.get("data") or [] if isinstance(m, dict) and m.get("id")]
        cursor = res.get("nextCursor")
        if not cursor:
            break
    return sorted(set(out))


def save_codex(**changes: Any) -> dict[str, Any]:
    """Update the 'codex' block in config.json, e.g. default_model."""
    cur = json.loads(CFG_PATH.read_text(encoding="utf-8")) if CFG_PATH.exists() else {}
    block = cur.get("codex") if isinstance(cur.get("codex"), dict) else {}
    block.update(changes)
    cur["codex"] = block
    CFG_PATH.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return reload_cfg()


def backend_guard(backend: str) -> tuple[bool, str]:
    """The usage guard for a backend: none for claude."""
    if backend == "codex":
        return codex_guard()
    if is_provider(backend):
        return provider_guard(backend)
    return True, ""


# ───────────────────────── provider env ─────────────────────────

_ENV_SCRUB = (
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL", "DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
)


def clean_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Base env for a claude-backend session: inherited vars that would redirect the CLI dropped."""
    env = dict(os.environ if base is None else base)
    for k in _ENV_SCRUB:
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def provider_key(provider: str) -> str:
    """The provider's API key: the value of its api_key_env from .env, then from the process env."""
    name = str(provider_cfg(provider).get("api_key_env") or "").strip()
    if not name:
        return ""
    return ENV.get(name) or os.environ.get(name, "")


def provider_env(provider: str, model: str, base: dict[str, str] | None = None) -> dict[str, str]:
    """Env for a provider session: the Claude Code harness pointed at the provider's
    Anthropic-compatible endpoint, with every model alias pinned to the session model."""
    p = provider_cfg(provider)
    env = clean_env(base)
    env.update({
        "ANTHROPIC_BASE_URL": str(p.get("base_url") or ""),
        "ANTHROPIC_AUTH_TOKEN": provider_key(provider),
        "ANTHROPIC_API_KEY": "",
        # anything that asks for a Claude alias (subagents, small-fast model) stays on the provider
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "DISABLE_TELEMETRY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    })
    return env


def _provider_req(provider: str, path: str, body: dict | None = None, timeout: float = 60) -> Any:
    p = provider_cfg(provider)
    base = str(p.get("base_url") or "").strip().rstrip("/")
    if not base:
        raise ValueError(f"provider {provider!r} has no base_url configured")
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {provider_key(provider)}",
                                          "Content-Type": "application/json",
                                          "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def list_provider_models(provider: str) -> list[str]:
    """Model ids from the provider's models_path: {"data":[{"id"}]} or {"models":[{"name"}]}."""
    data = _provider_req(provider, str(provider_cfg(provider).get("models_path") or "/v1/models"),
                         timeout=20)
    if not isinstance(data, dict):
        return []
    rows = data.get("data") if isinstance(data.get("data"), list) else data.get("models")
    out = []
    for row in rows or []:
        if isinstance(row, dict):
            mid = row.get("id") or row.get("name")
            if mid:
                out.append(str(mid))
    return sorted(out)


def probe_model(provider: str, model: str) -> dict[str, Any]:
    """Check a model works for the harness: answers, and emits a tool call, on the provider's endpoint."""
    t0 = time.time()
    out: dict[str, Any] = {"provider": provider, "model": model}
    try:
        r = _provider_req(provider, "/v1/messages", {
            "model": model, "max_tokens": 200,
            "tools": [{"name": "echo", "description": "Echo a string back.",
                       "input_schema": {"type": "object",
                                        "properties": {"text": {"type": "string"}},
                                        "required": ["text"]}}],
            "messages": [{"role": "user", "content": "Call the echo tool with text PROBE."}]})
        out["tool_call"] = any(b.get("type") == "tool_use" for b in (r.get("content") or []))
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


# ───────────────────────── per-provider usage guard ─────────────────────────

_usage_cache: dict[str, Any] = {}  # provider name -> {"t": fetched at, "v": parsed usage}


def provider_usage(provider: str, force: bool = False) -> dict[str, Any]:
    """Parse the provider's HTML usage page. Returns {provider, weekly, session, snapshot, age_h, ok, error}.

    The page is expected to show text like "Session usage 12% used" and
    "Weekly usage 34% used" (as a provider's usage/settings page typically does).
    """
    now = time.time()
    cached = _usage_cache.get(provider)
    if not force and cached and cached.get("v") and now - cached["t"] < 120:
        return cached["v"]
    p = provider_cfg(provider)
    v: dict[str, Any] = {"provider": provider, "ok": False}
    url = str(p.get("usage_url") or "").strip()
    if not url:
        v["error"] = "no usage_url configured"
        _usage_cache[provider] = {"t": now, "v": v}
        return v
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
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
    _usage_cache[provider] = {"t": now, "v": v}
    return v


def provider_guard(provider: str) -> tuple[bool, str]:
    """Refuse a new/resumed provider session at or above this provider's own caps."""
    reload_cfg()
    p = provider_cfg(provider)
    if not str(p.get("usage_url") or "").strip():
        return True, f"no usage source configured for {provider}; guard disabled"
    u = provider_usage(provider)
    if not u.get("ok"):
        return True, f"usage unknown for {provider} ({u.get('error', 'parse failed')}); allowed"
    w, s = u.get("weekly", 0.0), u.get("session", 0.0)
    note = f"{provider} weekly {w}% / session {s}% (snapshot {u.get('age_h', '?')}h old)"
    wmax = float(p.get("usage_weekly_max_pct", 80.0))
    smax = float(p.get("usage_session_max_pct", 90.0))
    if w >= wmax:
        return False, (f"BLOCKED: {note} >= weekly cap {wmax}%. "
                       "Use another backend or pass force=true.")
    if s >= smax:
        return False, (f"BLOCKED: {note} >= session cap {smax}%; "
                       "wait for the window to reset or pass force=true.")
    return True, note


# ───────────────────────── Sessions ─────────────────────────


class CapacityError(RuntimeError):
    """max_concurrent is reached for the backend; the caller may retry later."""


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
    thread_id: str | None = None  # codex: app-server thread id, used to resume
    turn_id: str | None = None  # codex: the running turn, target of turn/steer and turn/interrupt
    turn_text: str = ""  # codex: latest assistant message of the running turn
    turn_steps: int = 0  # codex: tool items in the running turn
    tokens: int = 0  # codex: total tokens used by the thread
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
    owner: str = ""  # room that owns this session; only the owner may send to it
    admitted: bool = False  # holds a concurrency slot while its process or turn is being started
    closing: bool = False  # a _close_proc is in progress: treat the proc as dead
    proc: subprocess.Popen | None = None
    rpc: cx.CodexRpc | None = None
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
            "thread_id": self.thread_id, "tokens": self.tokens,
            "state": self.state, "created": self.created, "last_activity": self.last_activity,
            "turns": self.turns, "total_cost_usd": round(self.total_cost_usd, 4),
            "error": self.error, "last_seq": self.seq, "pending": self.pending,
            "inflight": self.inflight, "owner": self.owner,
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
                            append_prompt=m.get("append_prompt", ""), owner=m.get("owner", ""))
                s.claude_session_id = m.get("claude_session_id")
                s.thread_id, s.tokens = m.get("thread_id"), m.get("tokens", 0)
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
        if s.backend == "claude":
            return clean_env()
        if s.backend == "codex":
            return codex_env()
        return provider_env(s.backend, s.model)  # ValueError surfaces as a failed spawn

    @staticmethod
    def _sys_note(s: Session) -> str:
        note = (
            f"You are running headless under ccbridge (session {s.id}), driven by {s.requester or 'another agent'}. "
            "No human is at the keyboard and nobody can answer interactive questions. If you need a decision, "
            "state the question clearly at the end of your reply and stop; the requester can answer with a "
            "follow-up message. Messages may arrive mid-task: treat them as steering from the requester and "
            "adapt. Finish every turn with a concise report of what you did, what changed (file paths), "
            "and anything unverified."
        )
        if s.append_prompt:
            note += "\n\n" + s.append_prompt
        return note

    def _spawn(self, s: Session) -> None:
        if s.backend == "codex":
            self._spawn_codex(s)
            return
        sys_note = self._sys_note(s)
        cmd = [resolve_claude_exe(), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--replay-user-messages", "--permission-mode", "bypassPermissions",
               "--disallowedTools", "AskUserQuestion", "--append-system-prompt", sys_note]
        if s.bare:
            cmd.append("--bare")
        if s.model and not (s.backend == "claude" and s.model == "default"):
            cmd += ["--model", s.model]
        if s.backend != "claude":
            fb = [str(m) for m in (provider_cfg(s.backend).get("fallback_models") or [])
                  if isinstance(m, str) and m and m != s.model]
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

    # ── codex (app-server JSON-RPC) ──
    def _spawn_codex(self, s: Session) -> None:
        """Start `codex app-server`, then start or resume the session's thread. Called with
        s.lock held (or before the session is visible): replies are routed by the stdout reader
        without the lock, everything else goes through a dispatcher thread that takes it."""
        c = codex_cfg()
        os.makedirs(s.cwd, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(resolve_codex_cmd() + ["app-server"], cwd=s.cwd, env=self._env(s),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=flags)
        rpc = cx.CodexRpc(proc)
        s.proc, s.rpc = proc, rpc
        s.pending, s.inflight, s.closing = 0, 0, False
        s.turn_id, s.turn_text, s.turn_steps = None, "", 0
        inbox: queue.Queue = queue.Queue()
        threading.Thread(target=self._read_stdout, args=(s, proc, inbox), daemon=True).start()
        threading.Thread(target=self._dispatch_codex, args=(s, proc, inbox), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(s, proc), daemon=True).start()
        try:
            rpc.handshake(timeout=60)
            params: dict[str, Any] = {
                "cwd": s.cwd, "approvalPolicy": c.get("approval_policy") or "never",
                "sandbox": c.get("sandbox") or "danger-full-access",
                "developerInstructions": self._sys_note(s), "serviceName": "ccbridge"}
            if s.model and s.model != "default":
                params["model"] = s.model
            if s.thread_id:
                res = rpc.request("thread/resume", {**params, "threadId": s.thread_id, "excludeTurns": True},
                                  timeout=120)
            else:
                res = rpc.request("thread/start", params, timeout=120)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            raise
        th = res.get("thread") or {}
        resumed = bool(s.thread_id)
        s.thread_id = th.get("id") or s.thread_id
        s.add_event("system", f"process started{' (resumed)' if resumed else ''}: model={res.get('model')} "
                              f"effort={s.effort or res.get('reasoningEffort')} thread={s.thread_id}")
        s.save_meta()

    def _send_codex(self, s: Session, text: str) -> None:
        """Steer the running turn, or start a new one. Callers hold s.lock."""
        if s.rpc is None:
            raise RuntimeError("codex session has no app-server")
        inp = [{"type": "text", "text": text, "text_elements": []}]
        if s.turn_id:
            try:
                s.rpc.request("turn/steer", {"threadId": s.thread_id, "expectedTurnId": s.turn_id,
                                             "input": inp}, timeout=30)
                s.state = "working"
                s.cond.notify_all()
                return
            except cx.CodexRpcError as e:
                # the turn ended between our check and the steer: run the message as a new turn
                s.add_event("system", f"steer not accepted ({_short(str(e), 160)}); starting a new turn")
        params: dict[str, Any] = {"threadId": s.thread_id, "input": inp}
        if s.effort:
            params["effort"] = s.effort
        res = s.rpc.request("turn/start", params, timeout=60)
        s.turn_id = (res.get("turn") or {}).get("id")
        s.turn_text, s.turn_steps = "", 0
        s.pending = 1
        s.state = "working"
        s.cond.notify_all()

    def _dispatch_codex(self, s: Session, p: subprocess.Popen, inbox: queue.Queue) -> None:
        while True:
            o = inbox.get()
            if o is None:
                return
            try:
                self._handle_codex(s, p, o)
            except Exception as e:  # one odd message must not stop the session's event flow
                s.add_event("system", f"ccbridge: could not handle {o.get('method')}: {e!r}")

    def _handle_codex(self, s: Session, p: subprocess.Popen, o: dict) -> None:
        m = o.get("method") or ""
        pr = o.get("params") or {}
        if "id" in o:  # a request from the app-server (approvals, user input)
            res, err = cx.answer_server_request(m)
            rpc = s.rpc
            if rpc is not None and s.proc is p:
                rpc.respond(o["id"], res, err)
            s.add_event("system", f"answered {m}: {_short(res if err is None else err, 120)}")
            return
        if m == "item/started":
            for kind, text, extra in cx.item_started(pr.get("item") or {}):
                s.add_event(kind, text, **extra)
                if kind == "tool":
                    with s.lock:
                        s.turn_steps += 1
        elif m == "item/completed":
            item = pr.get("item") or {}
            for kind, text, extra in cx.item_completed(item):
                s.add_event(kind, text, **extra)
                if kind == "tool" and item.get("type") == "fileChange":
                    with s.lock:
                        s.turn_steps += 1
            if item.get("type") == "agentMessage" and str(item.get("text") or "").strip():
                with s.lock:
                    if pr.get("turnId") in (None, s.turn_id):
                        s.turn_text = str(item["text"])
        elif m == "turn/started":
            with s.lock:
                tid = (pr.get("turn") or {}).get("id")
                if tid and not s.turn_id:
                    s.turn_id = tid
                    s.state = "working"
        elif m == "turn/completed":
            self._codex_turn_done(s, pr.get("turn") or {})
        elif m == "thread/tokenUsage/updated":
            total = ((pr.get("tokenUsage") or {}).get("total") or {})
            with s.lock:
                s.tokens = int(total.get("totalTokens") or s.tokens)
        elif m == "account/rateLimits/updated":
            note_codex_rate_limits(pr)
        elif m == "model/rerouted":
            s.add_event("system", f"FALLBACK: {pr.get('fromModel')} rerouted to {pr.get('toModel')} "
                                  f"({_short(pr.get('reason'), 80)})")
        elif m == "error":
            err = pr.get("error") or {}
            s.add_event("system", f"error: {_short(err.get('message') or err, 300)}"
                                  + (" (retrying)" if pr.get("willRetry") else ""))
        elif m in ("warning", "deprecationNotice"):
            s.add_event("system", f"{m}: {_short(pr.get('message') or pr, 300)}")
        elif m == "thread/started":
            with s.lock:
                s.thread_id = s.thread_id or (pr.get("thread") or {}).get("id")

    def _codex_turn_done(self, s: Session, turn: dict) -> None:
        status = turn.get("status")
        err = (turn.get("error") or {}).get("message") if isinstance(turn.get("error"), dict) else None
        with s.lock:
            mine = turn.get("id") in (None, s.turn_id)
            text = (s.turn_text if mine else "") or cx.last_agent_text(turn)
            if status == "interrupted":
                text = (text + "\n\n" if text else "") + "(interrupted)"
            elif status == "failed":
                text = (text + "\n\n" if text else "") + f"(turn failed: {err or 'unknown error'})"
            s.turns += 1
            s.last_result = text
            s.last_result_error = status == "failed"
            steps = s.turn_steps if mine else None
            if mine:
                s.turn_id, s.turn_text, s.turn_steps = None, "", 0
                s.pending = 0
                s.state = "idle"
            s.add_event("result", text, error=s.last_result_error, num_turns=steps, status=status,
                        duration_s=round((turn.get("durationMs") or 0) / 1000, 1))
            s.save_meta()

    def _write(self, s: Session, obj: dict) -> None:
        """Callers must hold s.lock: the write and the pending/inflight bookkeeping are one step."""
        if not s.proc or not s.proc.stdin:
            raise RuntimeError("session process has no stdin")
        s.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        s.proc.stdin.flush()

    def _send_user(self, s: Session, text: str) -> None:
        if s.backend == "codex":
            with s.lock:
                self._send_codex(s, text)
            return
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
                if s.backend == "codex":
                    line = cx.clean_stderr(line) or ""
                line = line.strip()
                if line and "unrecognized_model" not in line:
                    s.add_event("stderr", _short(line, 400))
        except Exception:  # the pipe may be closed from under us by _read_stdout's cleanup
            pass

    def _read_stdout(self, s: Session, p: subprocess.Popen, inbox: queue.Queue | None = None) -> None:
        """Parse stdout lines. Claude Code events are handled inline; Codex replies go straight
        to the waiting request and everything else to the dispatcher (inbox), because this
        thread must never wait for s.lock while a request holding it waits for a reply."""
        assert p.stdout
        rpc = s.rpc if inbox is not None else None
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
                    if inbox is None:
                        s.add_event("stdout", _short(line, 300))
                    continue
                if inbox is not None:
                    if not (rpc and rpc.feed(o)):
                        inbox.put(o)
                    continue
                self._handle(s, o)
        finally:
            raw.close()
            rc = p.wait()
            if inbox is not None:
                if rpc:
                    rpc.close()
                inbox.put(None)
            for f in (p.stdout, p.stderr):  # nothing else owns these handles once the pipes hit EOF
                try:
                    f.close()
                except Exception:
                    pass
            with s.lock:
                if s.proc is p:
                    s.proc = None
                    s.rpc = None
                    s.turn_id = None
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
    def _check_concurrency(self, backend: str, skip: Session | None = None) -> None:
        # count live processes, not states: a session whose spawn failed stays 'starting'/'working'
        # forever and must not eat a slot. Sessions being started right now count as admitted.
        with self.lock:
            live = sum(1 for x in list(self.sessions.values())
                       if x is not skip and x.backend == backend and (x.admitted or (
                           x.state in ("starting", "working")
                           and (p := x.proc) is not None and p.poll() is None)))
        caps = CFG.get("max_concurrent") or {}
        cap = caps.get(backend, caps.get("*", 3))
        if live >= cap:
            raise CapacityError(f"{live} {backend} sessions already working (cap {cap}); "
                               "wait for one or raise max_concurrent in config.json")

    def _admit(self, s: Session) -> None:
        """Check the cap and take the slot in one step. The caller clears s.admitted once the turn
        is running (it then counts as a live working session) or has failed to start."""
        with self.lock:
            self._check_concurrency(s.backend, skip=s)
            s.admitted = True

    def _fail_start(self, s: Session, e: Exception) -> None:
        """Starting a process or its first turn failed: record it and leave no process behind."""
        s.state, s.error = "failed", str(e)
        self._close_proc(s, "failed to start", force=True)
        s.save_meta()

    def start(self, prompt: str, backend: str = "claude", cwd: str | None = None, model: str | None = None,
              title: str = "", requester: str = "", bare: bool | None = None, effort: str | None = None,
              append_prompt: str = "", force: bool = False, owner: str = "") -> tuple[Session, str]:
        reload_cfg()  # pick up provider edits without a daemon restart
        backend = resolve_backend(backend)
        note = ""
        prov = provider_cfg(backend) if is_provider(backend) else None
        if backend != "claude":
            ok, note = backend_guard(backend)
            if not ok and not force:
                raise PermissionError(note)
        if not model:
            if prov is not None:
                model = str(prov.get("default_model") or "")
            elif backend == "codex":
                model = str(codex_cfg().get("default_model") or "") or "default"
            else:
                model = "default"
        if bare is None:
            # provider sessions are lean by default: no hooks/plugins/user MCPs/CLAUDE.md
            bare = bool(prov.get("bare", True)) if prov is not None else False
        sid = secrets.token_hex(4)
        s = Session(id=sid, backend=backend, model=model, cwd=cwd or CFG["default_cwd"],
                    title=title or _short(prompt.splitlines()[0] if prompt else "", 80),
                    requester=requester, bare=bare, effort=effort, append_prompt=append_prompt,
                    owner=owner)
        with self.lock:
            self._admit(s)
            self.sessions[sid] = s
        try:
            s.add_event("user", prompt)
            self._spawn(s)
            self._send_user(s, prompt)
        except Exception as e:
            self._fail_start(s, e)
            raise
        finally:
            s.admitted = False
        self._save_running(s)
        return s, note

    @staticmethod
    def _save_running(s: Session) -> None:
        """save_meta once a prompt is out: the turn is running, so a failed write must neither hide the
        session from the caller nor look like a failed send. The end of the turn saves again."""
        try:
            s.save_meta()
        except OSError as e:
            print(f"ccbridge: could not save session {s.id}: {e!r}", flush=True)

    def claim(self, sid: str, owner: str) -> None:
        """Mark a session as owned by a room (rooms from before sessions had owners)."""
        s = self.sessions.get(sid)
        if s and not s.owner:
            s.owner = owner
            s.save_meta()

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

    def send(self, sid: str, message: str, owner: str = "") -> Session:
        s = self.get(sid)
        if s.owner and s.owner != owner:
            raise PermissionError(f"session {s.id} belongs to room {s.owner}; post to the room instead "
                                  f"(ccb room say {s.owner} ... / cc_room_say)")
        with s.lock:
            alive = s.proc is not None and not s.closing and s.proc.poll() is None
        if not alive and s.backend != "claude":
            ok, note = backend_guard(s.backend)  # network call: never under s.lock
            if not ok:
                raise PermissionError(note)
        spawned = False
        try:
            # alive-check + slot + respawn + write are one step: no concurrent double spawn, and the
            # turn cannot end between deciding that this is a steer (needs no slot) and sending it.
            # Lock order is s.lock, then self.lock; nothing takes them the other way round.
            with s.lock:
                alive = s.proc is not None and not s.closing and s.proc.poll() is None
                was = s.state
                if not (alive and was == "working"):
                    self._admit(s)
                if not alive:
                    s.state, spawned = "starting", True
                    self._spawn(s)
                s.add_event("user", message, steer=(was == "working"))
                self._send_user(s, message)
                self._save_running(s)
        except Exception as e:
            if spawned:
                self._fail_start(s, e)
            raise
        finally:
            s.admitted = False
        return s

    def interrupt(self, sid: str) -> Session:
        s = self.get(sid)
        if s.backend == "codex":
            with s.lock:
                live = s.proc is not None and not s.closing and s.proc.poll() is None
                rpc, turn = s.rpc, s.turn_id
            if live and rpc and turn:
                try:
                    rpc.request("turn/interrupt", {"threadId": s.thread_id, "turnId": turn}, timeout=20)
                    s.add_event("system", "interrupt requested")
                except cx.CodexRpcError as e:
                    s.add_event("system", f"interrupt failed: {_short(str(e), 200)}")
            return s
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
