"""Unit tests for ccbridge/core.py + cli.py: no network, no real claude processes, no real data dir."""
from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ccbridge import core

# ───────────────────────────── fixtures ─────────────────────────────

ACME = {
    "base_url": "https://acme.example/api",
    "api_key_env": "ACME_API_KEY",
    "default_model": "acme-large",
    "fallback_models": ["acme-large", "acme-small"],
    "models_path": "/v1/models",
    "usage_url": "https://usage.example/acme",
    "usage_weekly_max_pct": 80.0,
    "usage_session_max_pct": 90.0,
    "bare": True,
}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Never read the live config.json, never hit the network, never leak the usage cache."""
    monkeypatch.setattr(core, "reload_cfg", lambda: core.CFG)

    def no_network(req, timeout=None):
        raise AssertionError(f"unexpected network call in tests: {req}")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    core._usage_cache.clear()
    yield
    core._usage_cache.clear()


@pytest.fixture
def acme(monkeypatch):
    """One fake provider named 'acme' with claude as the CLI default backend."""
    monkeypatch.setitem(core.CFG, "providers", {"acme": json.loads(json.dumps(ACME))})
    monkeypatch.setitem(core.CFG, "cli_default_backend", "claude")
    monkeypatch.setitem(core.CFG, "max_concurrent", {"claude": 3, "*": 3})
    monkeypatch.delenv("ACME_API_KEY", raising=False)
    monkeypatch.delitem(core.ENV, "ACME_API_KEY", raising=False)
    return core.CFG["providers"]["acme"]


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point core.DATA at a tmp dir so nothing touches the real data/sessions."""
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr(core, "DATA", d)
    return d


class FakeResponse:
    """Minimal stand-in for the urlopen() context manager."""

    def __init__(self, body: bytes):
        self._body = body

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


USAGE_HTML = b"""<html><body>
<span id="snap" data-time="2026-12-12T10:00:00Z">as of 10:00</span>
<div class="row"><span>Session usage</span><span>12.5% used</span></div>
<div class="row"><span>Weekly usage</span><span>81% used</span></div>
</body></html>"""


# ─────────────────── 0. generic defaults, backends, auto-detect ───────────────────

def test_default_cfg_is_generic():
    assert core.DEFAULT_CFG["claude_exe"] == ""
    assert core.DEFAULT_CFG["default_cwd"] == str(Path.home() / "ccbridge-work")
    assert core.DEFAULT_CFG["idle_ttl_s"] == 1200
    assert core.DEFAULT_CFG["max_events_kept"] == 4000
    assert core.DEFAULT_CFG["providers"] == {}
    assert core.DEFAULT_CFG["cli_default_backend"] == "claude"
    assert core.DEFAULT_CFG["max_concurrent"] == {"claude": 3, "codex": 3, "*": 3}
    assert core.DEFAULT_CFG["codex"]["approval_policy"] == "never"
    assert core.DEFAULT_CFG["codex"]["default_model"] == ""


def test_resolve_claude_exe_prefers_configured(monkeypatch):
    monkeypatch.setitem(core.CFG, "claude_exe", "/custom/claude")
    monkeypatch.setattr(core.shutil, "which", lambda name: "/usr/bin/claude")
    assert core.resolve_claude_exe() == "/custom/claude"


def test_resolve_claude_exe_uses_path(monkeypatch):
    monkeypatch.setitem(core.CFG, "claude_exe", "")
    monkeypatch.setattr(core.shutil, "which", lambda name: "/usr/bin/claude")
    assert core.resolve_claude_exe() == "/usr/bin/claude"


def test_resolve_claude_exe_uses_local_bin(monkeypatch, tmp_path):
    exe = tmp_path / "claude"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setitem(core.CFG, "claude_exe", "")
    monkeypatch.setattr(core.shutil, "which", lambda name: None)
    monkeypatch.setattr(core, "_local_claude_candidates", lambda: [exe])
    assert core.resolve_claude_exe() == str(exe)


def test_resolve_claude_exe_falls_back_to_bare_name(monkeypatch):
    monkeypatch.setitem(core.CFG, "claude_exe", "  ")
    monkeypatch.setattr(core.shutil, "which", lambda name: None)
    monkeypatch.setattr(core, "_local_claude_candidates", lambda: [])
    assert core.resolve_claude_exe() == "claude"


def test_resolve_backend(acme):
    assert core.resolve_backend("") == "claude"
    assert core.resolve_backend("claude") == "claude"
    assert core.resolve_backend("anthropic") == "claude"
    assert core.resolve_backend("acme") == "acme"
    with pytest.raises(ValueError, match="unknown backend 'ghost'"):
        core.resolve_backend("ghost")


def test_provider_cfg_rejects_unknown(acme):
    assert core.provider_cfg("acme")["default_model"] == "acme-large"
    with pytest.raises(ValueError, match="unknown provider 'ghost'"):
        core.provider_cfg("ghost")


def test_start_rejects_unknown_backend(mgr, acme):
    with pytest.raises(ValueError, match="unknown backend 'nope'"):
        mgr.start("hello", backend="nope")
    assert not mgr.sessions


# ─────────────────────────── 1. provider_env() ───────────────────────────

def test_provider_env_sets_anthropic_vars(acme, monkeypatch):
    monkeypatch.setitem(core.ENV, "ACME_API_KEY", "sk-acme")
    env = core.provider_env("acme", "acme-large", base={"ANTHROPIC_BASE_URL": "http://leak",
                                                        "CLAUDE_CODE_SUBAGENT_MODEL": "leak",
                                                        "PATH": "/bin"})
    assert env["ANTHROPIC_BASE_URL"] == "https://acme.example/api"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-acme"
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "acme-large"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "acme-large"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "acme-large"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "acme-large"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "acme-large"
    assert env["DISABLE_TELEMETRY"] == "1"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["PATH"] == "/bin"


def test_provider_key_falls_back_to_process_env(acme, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", "sk-process")
    assert core.provider_key("acme") == "sk-process"
    assert core.provider_env("acme", "acme-small", base={})["ANTHROPIC_AUTH_TOKEN"] == "sk-process"


def test_provider_key_missing_is_empty(acme):
    assert core.provider_key("acme") == ""
    assert core.provider_env("acme", "acme-small", base={})["ANTHROPIC_AUTH_TOKEN"] == ""


def test_manager_env_for_claude_scrubs_inherited_redirects(mgr, data_dir, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://leak")
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "leak-model")
    env = mgr._env(_session(data_dir))
    assert "ANTHROPIC_BASE_URL" not in env
    assert "CLAUDE_CODE_SUBAGENT_MODEL" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_manager_env_for_provider_points_at_the_provider(mgr, data_dir, acme, monkeypatch):
    monkeypatch.setitem(core.ENV, "ACME_API_KEY", "sk-acme")
    env = mgr._env(_session(data_dir, model="acme-large", backend="acme"))
    assert env["ANTHROPIC_BASE_URL"] == "https://acme.example/api"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-acme"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "acme-large"


# ─────────────────────── 2. provider_usage() ───────────────────────

def test_provider_usage_parses_page(acme, monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append((req, timeout))
        return FakeResponse(USAGE_HTML)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    u = core.provider_usage("acme", force=True)

    assert u["ok"] is True
    assert u["provider"] == "acme"
    assert u["session"] == 12.5
    assert u["weekly"] == 81.0
    assert u["snapshot"] == "2026-12-12T10:00:00Z"
    assert isinstance(u["age_h"], float)
    assert "error" not in u
    assert seen and seen[0][1] == 10  # 10s timeout


def test_provider_usage_network_error(acme, monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    u = core.provider_usage("acme", force=True)

    assert u["ok"] is False
    assert "connection refused" in u["error"]
    assert "weekly" not in u and "session" not in u


def test_provider_usage_cache_and_force(acme, monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        return FakeResponse(USAGE_HTML)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    first = core.provider_usage("acme")
    second = core.provider_usage("acme")           # served from cache
    assert first == second
    assert len(calls) == 1
    core.provider_usage("acme", force=True)        # bypasses cache
    assert len(calls) == 2


def test_provider_usage_without_usage_url(acme, monkeypatch):
    monkeypatch.setitem(core.CFG["providers"]["acme"], "usage_url", "")

    def boom(req, timeout=None):
        raise AssertionError("urlopen must not be called without a usage_url")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    u = core.provider_usage("acme", force=True)
    assert u["ok"] is False
    assert "no usage_url" in u["error"]


def test_provider_usage_unknown_provider(acme):
    with pytest.raises(ValueError, match="unknown provider 'ghost'"):
        core.provider_usage("ghost")


# ─────────────────────── 3. provider_guard() ───────────────────────

def test_guard_disabled_without_usage_url(acme, monkeypatch):
    monkeypatch.setitem(core.CFG["providers"]["acme"], "usage_url", "")

    def boom(*a, **k):
        raise AssertionError("provider_usage must not be called when usage_url is empty")

    monkeypatch.setattr(core, "provider_usage", boom)
    assert core.provider_guard("acme") == (True, "no usage source configured for acme; guard disabled")


def test_guard_allowed_below_caps(acme, monkeypatch):
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": True, "weekly": 12.0, "session": 34.0, "age_h": 0.5, "snapshot": "x"})
    ok, note = core.provider_guard("acme")
    assert ok is True
    assert "acme weekly 12.0% / session 34.0%" in note
    assert "snapshot 0.5h old" in note


def test_guard_uses_provider_caps(acme, monkeypatch):
    monkeypatch.setitem(core.CFG["providers"]["acme"], "usage_weekly_max_pct", 50.0)
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": True, "weekly": 50.0, "session": 1.0, "age_h": 0.1})
    ok, note = core.provider_guard("acme")
    assert ok is False
    assert note.startswith("BLOCKED:")
    assert "weekly cap 50.0%" in note


def test_guard_blocked_at_weekly_cap(acme, monkeypatch):
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": True, "weekly": 80.0, "session": 1.0, "age_h": 0.1})
    ok, note = core.provider_guard("acme")
    assert ok is False
    assert note.startswith("BLOCKED:")
    assert "weekly cap 80.0%" in note


def test_guard_blocked_at_session_cap(acme, monkeypatch):
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": True, "weekly": 10.0, "session": 90.0, "age_h": 0.1})
    ok, note = core.provider_guard("acme")
    assert ok is False
    assert note.startswith("BLOCKED:")
    assert "session cap 90.0%" in note


def test_guard_is_per_provider(acme, monkeypatch):
    # a second provider with no usage_url: its guard stays open whatever acme reports
    monkeypatch.setitem(core.CFG["providers"], "beta",
                        {"base_url": "https://beta.example", "api_key_env": "BETA_API_KEY"})
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": True, "weekly": 99.0, "session": 0.0, "age_h": 0.0})
    assert core.provider_guard("acme")[0] is False
    ok, note = core.provider_guard("beta")
    assert ok is True
    assert "guard disabled" in note


def test_guard_unknown_usage_allowed(acme, monkeypatch):
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": False, "error": "timed out"})
    ok, note = core.provider_guard("acme")
    assert ok is True
    assert note == "usage unknown for acme (timed out); allowed"


def test_guard_unknown_usage_without_error(acme, monkeypatch):
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {"ok": False})
    ok, note = core.provider_guard("acme")
    assert ok is True
    assert note == "usage unknown for acme (parse failed); allowed"


def test_start_blocked_by_provider_guard_unless_force(mgr, acme, monkeypatch):
    monkeypatch.setattr(core, "provider_guard", lambda name: (False, f"BLOCKED: {name} over cap"))
    with pytest.raises(PermissionError, match="BLOCKED: acme over cap"):
        mgr.start("hello", backend="acme")
    assert not mgr.sessions

    monkeypatch.setattr(core.Manager, "_spawn", lambda self, s: None)
    monkeypatch.setattr(core.Manager, "_send_user", lambda self, s, text: None)
    s, note = mgr.start("hello", backend="acme", force=True)
    assert note == "BLOCKED: acme over cap"
    assert s.backend == "acme"


# ─────────────────────── 4. model listing + probing ───────────────────────

def test_provider_req_builds_url_and_auth(acme, monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"), timeout=timeout)
        return FakeResponse(b'{"data": []}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setitem(core.ENV, "ACME_API_KEY", "sk-acme")
    assert core.list_provider_models("acme") == []
    assert seen["url"] == "https://acme.example/api/v1/models"
    assert seen["auth"] == "Bearer sk-acme"
    assert seen["timeout"] == 20


def test_list_provider_models_from_data(acme, monkeypatch):
    monkeypatch.setattr(core, "_provider_req", lambda *a, **k: {"data": [{"id": "b"}, {"id": "a"}]})
    assert core.list_provider_models("acme") == ["a", "b"]


def test_list_provider_models_from_models(acme, monkeypatch):
    monkeypatch.setattr(core, "_provider_req", lambda *a, **k: {"models": [{"name": "x"}, {}]})
    assert core.list_provider_models("acme") == ["x"]


def test_list_provider_models_empty_payload(acme, monkeypatch):
    monkeypatch.setattr(core, "_provider_req", lambda *a, **k: [])
    assert core.list_provider_models("acme") == []


def test_probe_model_ok_with_tool_use(acme, monkeypatch):
    calls = []

    def fake_req(provider, path, body=None, timeout=60):
        calls.append((provider, path, body))
        return {"content": [{"type": "text", "text": "ok"},
                            {"type": "tool_use", "name": "echo", "input": {"text": "PROBE"}}]}

    monkeypatch.setattr(core, "_provider_req", fake_req)
    out = core.probe_model("acme", "acme-large")

    assert out["ok"] is True
    assert out["tool_call"] is True
    assert out["provider"] == "acme"
    assert out["model"] == "acme-large"
    assert isinstance(out["latency_s"], float) and out["latency_s"] >= 0
    assert calls[0][:2] == ("acme", "/v1/messages")
    assert calls[0][2]["model"] == "acme-large"
    assert calls[0][2]["tools"][0]["name"] == "echo"


def test_probe_model_no_tool_use_is_not_ok(acme, monkeypatch):
    monkeypatch.setattr(core, "_provider_req",
                        lambda *a, **k: {"content": [{"type": "text", "text": "I refuse"}]})
    out = core.probe_model("acme", "acme-large")
    assert out["ok"] is False and out["tool_call"] is False
    assert "error" not in out


def test_probe_model_http_404(acme, monkeypatch):
    def fake_req(*a, **k):
        raise urllib.error.HTTPError("https://acme.example/api/v1/messages", 404, "Not Found", {},
                                     io.BytesIO(b'{"error":"model not found"}'))

    monkeypatch.setattr(core, "_provider_req", fake_req)
    out = core.probe_model("acme", "ghost")

    assert out["ok"] is False
    assert out["error"].startswith("HTTP 404:")
    assert "model not found" in out["error"]
    assert isinstance(out["latency_s"], float)


def test_probe_model_generic_error(acme, monkeypatch):
    def fake_req(*a, **k):
        raise RuntimeError("socket exploded")

    monkeypatch.setattr(core, "_provider_req", fake_req)
    out = core.probe_model("acme", "acme-large")
    assert out["ok"] is False
    assert out["error"] == "socket exploded"


# ─────────────────────────── 5. render() ───────────────────────────

def _snap(events, state="idle", last_result="", error="", turns=2):
    return {"id": "abcd1234", "backend": "claude", "model": "default", "cwd": "C:/x",
            "title": "t", "requester": "", "bare": False, "state": state, "turns": turns,
            "next_since": 9, "error": error, "events": events,
            "last_result": last_result, "last_result_error": False}


def _ev(seq, kind, text="", **kw):
    return {"seq": seq, "t": 0.0, "kind": kind, "text": text, **kw}


def test_render_header_and_all_event_kinds():
    events = [
        _ev(1, "user", "do the thing"),
        _ev(2, "user", "also this", steer=True),
        _ev(3, "text", "working on it"),
        _ev(4, "tool", "Bash: ls -la"),
        _ev(5, "tool_result", "fine output"),
        _ev(6, "tool_result", "kaboom", error=True),
        _ev(7, "tool_result", "sub detail", sub=True),
        _ev(8, "system", "init model=default claude_session=cs1"),
        _ev(9, "result", "all done", num_turns=3, duration_s=1.5),
        _ev(10, "exit", "rc=0"),
    ]
    out = core.render(_snap(events, error=""))
    lines = out.splitlines()

    assert lines[0] == ("session abcd1234 [claude:default] state=idle turns=2 next_since=9")
    assert "[1] 👤 do the thing" in out
    assert "[2] 👤 (steer) also this" in out
    assert "[3] 💬 working on it" in out
    assert "[4] 🔧 Bash: ls -la" in out
    assert "[5]   → fine output" in out
    assert "[6]   → ERR kaboom" in out
    assert "[7]  ↳   → sub detail" in out
    assert "[8] · system: init model=default claude_session=cs1" in out
    assert "[9] ✔ turn done (3 steps, 1.5s)" in out
    assert "[10] · exit: rc=0" in out


def test_render_header_shows_error():
    out = core.render(_snap([], error="process exited mid-turn (rc=1)"))
    assert "state=idle" in out.splitlines()[0]
    assert "error=process exited mid-turn (rc=1)" in out.splitlines()[0]


def test_render_result_error_marker():
    out = core.render(_snap([_ev(1, "result", "bad", error=True, num_turns=1, duration_s=0.2)]))
    assert "✔ turn done (1 steps, 0.2s) ERROR" in out


def test_render_final_reply_only_when_not_working():
    evs = [_ev(1, "text", "hi")]
    idle = core.render(_snap(evs, state="idle", last_result="the final answer"))
    assert "=== FINAL REPLY (last turn) ===\nthe final answer" in idle

    working = core.render(_snap(evs, state="working", last_result="the final answer"))
    assert "FINAL REPLY" not in working
    assert "the final answer" not in working

    for state in ("failed", "stopped"):
        assert "FINAL REPLY" in core.render(_snap(evs, state=state, last_result="r"))


def test_render_include_result_false_and_empty_result():
    evs = [_ev(1, "text", "hi")]
    assert "FINAL REPLY" not in core.render(_snap(evs, last_result="r"), include_result=False)
    assert "FINAL REPLY" not in core.render(_snap(evs, last_result=""))


def test_render_elides_long_text_bodies():
    body = "z" * 2000
    out = core.render(_snap([_ev(1, "text", body, )], state="working"))
    line = out.splitlines()[1]
    assert line.startswith("[1] 💬 z")
    assert line.endswith("…")
    assert len(line) <= len("[1] 💬 ") + 600 + 1
    assert body not in out


def test_render_elides_whole_body_when_over_max_chars():
    evs = [_ev(i, "text", "y" * 40, ) for i in range(1, 21)]
    out = core.render(_snap(evs, state="working"), max_chars=120)
    assert "…(earlier events elided)…" in out
    # only the tail survives
    assert "[1] 💬" not in out
    assert "[20] 💬" in out


# ─────────────── 6. Session.add_event / Manager._handle ───────────────

def _session(data_dir, sid="s1", model="default", backend="claude", bare=False):
    return core.Session(id=sid, backend=backend, model=model, cwd=str(data_dir / "cwd"),
                        title="t", requester="req", bare=bare)


def test_add_event_appends_and_persists(data_dir):
    s = _session(data_dir)
    before = s.seq
    t0 = time.time()
    s.add_event("text", "hello", sub=False)
    s.add_event("tool", "Bash: pwd", extra_field=7)

    assert s.seq == before + 2
    assert [e["kind"] for e in s.events] == ["text", "tool"]
    assert s.events[-1]["extra_field"] == 7
    assert all(e["t"] >= round(t0 - 1, 2) for e in s.events)
    assert s.last_activity >= t0

    raw = (data_dir / s.id / "events.jsonl").read_text(encoding="utf-8").splitlines()
    saved = [json.loads(x) for x in raw]
    assert saved == s.events


def test_add_event_trims_to_max_events_kept(data_dir, monkeypatch):
    monkeypatch.setitem(core.CFG, "max_events_kept", 3)
    s = _session(data_dir)
    for i in range(5):
        s.add_event("text", f"e{i}")
    assert [e["text"] for e in s.events] == ["e2", "e3", "e4"]
    assert s.seq == 5
    assert len((data_dir / s.id / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 5


@pytest.fixture
def mgr(data_dir):
    return core.Manager()


def test_manager_loads_existing_sessions_from_tmp_data(tmp_path, monkeypatch):
    d = tmp_path / "sessions"
    sd = d / "old00001"
    sd.mkdir(parents=True)
    (sd / "meta.json").write_text(json.dumps({
        "id": "old00001", "backend": "claude", "model": "default", "cwd": "C:/x",
        "title": "old title", "requester": "r", "bare": False, "state": "working",
        "created": 100.0, "last_activity": 200.0, "turns": 3,
        "total_cost_usd": 0.5, "error": "", "last_seq": 2,
    }), encoding="utf-8")
    (sd / "events.jsonl").write_text(
        '{"seq": 1, "kind": "text", "text": "a"}\n{"seq": 5, "kind": "result", "text": "b"}\n',
        encoding="utf-8")
    (d / "notasession").mkdir()
    monkeypatch.setattr(core, "DATA", d)

    before = set(threading.enumerate())
    m = core.Manager()

    assert list(m.sessions) == ["old00001"]
    s = m.get("old00001")
    assert s.state == "stopped"            # stale state never resumes as working
    assert s.turns == 3 and s.seq == 5     # seq reconciled with events
    assert [e["kind"] for e in s.events] == ["text", "result"]

    new_threads = [t for t in threading.enumerate() if t not in before]
    assert len(new_threads) == 1
    assert new_threads[0].daemon is True   # reaper must not keep the daemon alive


def test_handle_system_init(mgr, data_dir):
    s = _session(data_dir)
    mgr._handle(s, {"type": "system", "subtype": "init", "session_id": "cs-42", "model": "default"})

    assert s.claude_session_id == "cs-42"
    ev = s.events[-1]
    assert ev["kind"] == "system"
    assert ev["text"] == "init model=default claude_session=cs-42"
    meta = json.loads((data_dir / s.id / "meta.json").read_text(encoding="utf-8"))
    assert meta["claude_session_id"] == "cs-42"


def test_handle_assistant_text_and_tool_use(mgr, data_dir):
    s = _session(data_dir)
    mgr._handle(s, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "I will look now"},
        {"type": "text", "text": "   "},                      # whitespace-only is dropped
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "F:/x/y.py"}},
        {"type": "thinking", "thinking": "secret"},
    ]}})

    assert [(e["kind"], e["text"]) for e in s.events] == [
        ("text", "I will look now"),
        ("tool", "Bash: ls -la"),
        ("tool", "Read: F:/x/y.py"),
    ]
    assert all(e["sub"] is False for e in s.events)


def test_handle_assistant_subagent_marks_sub(mgr, data_dir):
    s = _session(data_dir)
    mgr._handle(s, {"type": "assistant", "parent_tool_use_id": "toolu_1",
                    "message": {"content": [{"type": "text", "text": "sub says hi"}]}})
    assert s.events[-1]["sub"] is True


def test_handle_user_tool_result(mgr, data_dir):
    s = _session(data_dir)
    mgr._handle(s, {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "boom", "is_error": True},
        {"type": "tool_result", "content": [{"type": "text", "text": "a"},
                                            {"type": "text", "text": "b"}]},
        {"type": "text", "text": "ignored"},
    ]}})
    assert [(e["text"], e["error"]) for e in s.events] == [("boom", True), ("a b", False)]


def test_handle_result_zero_then_one_queued(mgr, data_dir):
    s = _session(data_dir)
    s.state = "working"
    mgr._handle(s, {"type": "result", "result": "done #1", "is_error": False,
                    "total_cost_usd": 0.01, "session_id": "cs-9", "num_turns": 2,
                    "duration_ms": 1500, "queued_turn_count": 0})

    assert s.turns == 1
    assert s.pending == 0 and s.state == "idle"
    assert s.last_result == "done #1" and s.last_result_error is False
    assert s.claude_session_id == "cs-9"
    assert s.total_cost_usd == pytest.approx(0.01)
    ev = s.events[-1]
    assert ev["kind"] == "result" and ev["num_turns"] == 2 and ev["duration_s"] == 1.5
    assert ev["error"] is False

    # a steer landed mid-turn: the CLI reports one queued turn, so stay working
    s.state = "working"
    mgr._handle(s, {"type": "result", "result": "done #2", "total_cost_usd": 0.02,
                    "queued_turn_count": 1})
    assert s.turns == 2
    assert s.pending == 1
    assert s.state == "working"
    assert s.total_cost_usd == pytest.approx(0.03)
    assert s.last_result == "done #2"


def test_handle_result_without_queued_turn_count_defaults_to_idle(mgr, data_dir):
    s = _session(data_dir)
    s.state = "working"
    mgr._handle(s, {"type": "result", "result": "ok"})
    assert s.pending == 0 and s.state == "idle"


def test_handle_result_model_fallback(mgr, data_dir):
    s = _session(data_dir, model="acme-large", backend="acme")
    mgr._handle(s, {"type": "result", "result": "ok", "queued_turn_count": 0,
                    "modelUsage": {"acme-mini": {"input_tokens": 1}}})
    fallback = [e for e in s.events if e["kind"] == "system" and e["text"].startswith("FALLBACK:")]
    assert len(fallback) == 1
    assert "acme-large" in fallback[0]["text"]
    assert "['acme-mini']" in fallback[0]["text"]


def test_handle_result_no_fallback_when_model_used_or_default(mgr, data_dir):
    used = _session(data_dir, sid="s2", model="acme-large", backend="acme")
    mgr._handle(used, {"type": "result", "result": "ok",
                       "modelUsage": {"acme-large": {}, "other": {}}})
    assert not any(e["kind"] == "system" and e["text"].startswith("FALLBACK:") for e in used.events)

    default = _session(data_dir, sid="s3", model="default")
    mgr._handle(default, {"type": "result", "result": "ok", "modelUsage": {"claude-opus": {}}})
    assert not any(e["kind"] == "system" and e["text"].startswith("FALLBACK:") for e in default.events)


def test_handle_system_non_init_subtypes(mgr, data_dir):
    s = _session(data_dir)
    mgr._handle(s, {"type": "system", "subtype": "api_error", "error": "rate limited"})
    mgr._handle(s, {"type": "system", "subtype": "init_marker", "noise": 1})  # ignored
    assert len(s.events) == 1
    assert "api_error" in s.events[0]["text"] or "rate limited" in s.events[0]["text"]


# ─────────── 7. spawn: flags, provider defaults, failed spawns ───────────

def _fake_popen(seen):
    class FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            seen["env"] = kw.get("env")
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    return FakePopen


def test_spawn_passes_replay_user_messages(mgr, data_dir, monkeypatch):
    seen = {}
    monkeypatch.setattr(core.subprocess, "Popen", _fake_popen(seen))
    mgr._spawn(_session(data_dir))

    assert "--replay-user-messages" in seen["cmd"]
    assert seen["cmd"][1:3] == ["-p", "--input-format"]


def test_spawn_autodetects_claude_exe(mgr, data_dir, monkeypatch):
    seen = {}
    monkeypatch.setattr(core, "resolve_claude_exe", lambda: "/auto/claude")
    monkeypatch.setattr(core.subprocess, "Popen", _fake_popen(seen))
    mgr._spawn(_session(data_dir))

    assert seen["cmd"][0] == "/auto/claude"


def test_spawn_passes_filtered_fallback_models(mgr, data_dir, acme, monkeypatch):
    seen = {}
    monkeypatch.setattr(core.subprocess, "Popen", _fake_popen(seen))
    mgr._spawn(_session(data_dir, model="acme-large", backend="acme", bare=True))
    cmd = seen["cmd"]

    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "acme-large"
    assert cmd[cmd.index("--fallback-model") + 1] == "acme-small"   # own model skipped
    assert "--bare" in cmd


def test_spawn_keeps_all_fallbacks_for_other_model(mgr, data_dir, acme, monkeypatch):
    seen = {}
    monkeypatch.setattr(core.subprocess, "Popen", _fake_popen(seen))
    mgr._spawn(_session(data_dir, sid="s2", model="acme-mini", backend="acme"))
    cmd = seen["cmd"]

    assert cmd[cmd.index("--fallback-model") + 1] == "acme-large,acme-small"


def test_spawn_claude_backend_has_no_fallback_flag(mgr, data_dir, acme, monkeypatch):
    seen = {}
    monkeypatch.setattr(core.subprocess, "Popen", _fake_popen(seen))
    mgr._spawn(_session(data_dir))

    assert "--fallback-model" not in seen["cmd"]
    assert "--bare" not in seen["cmd"]


def test_spawn_provider_session_gets_provider_env(mgr, data_dir, acme, monkeypatch):
    seen = {}
    monkeypatch.setitem(core.ENV, "ACME_API_KEY", "sk-acme")
    monkeypatch.setattr(core.subprocess, "Popen", _fake_popen(seen))
    mgr._spawn(_session(data_dir, model="acme-large", backend="acme"))

    assert seen["env"]["ANTHROPIC_BASE_URL"] == "https://acme.example/api"
    assert seen["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-acme"


def test_start_uses_provider_default_model_and_bare(mgr, acme, monkeypatch):
    seen = {}
    monkeypatch.setattr(core.Manager, "_spawn", lambda self, s: seen.update(session=s))
    monkeypatch.setattr(core.Manager, "_send_user", lambda self, s, text: None)
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {
        "ok": True, "weekly": 1.0, "session": 2.0, "age_h": 0.0})

    s, note = mgr.start("hello", backend="acme")
    assert (s.backend, s.model, s.bare) == ("acme", "acme-large", True)
    assert note == "acme weekly 1.0% / session 2.0% (snapshot 0.0h old)"
    assert seen["session"] is s


def test_start_provider_bare_false_from_config(mgr, acme, monkeypatch):
    monkeypatch.setitem(core.CFG["providers"]["acme"], "bare", False)
    monkeypatch.setattr(core.Manager, "_spawn", lambda self, s: None)
    monkeypatch.setattr(core.Manager, "_send_user", lambda self, s, text: None)
    monkeypatch.setattr(core, "provider_usage", lambda name, force=False: {"ok": True, "weekly": 0.0,
                                                                          "session": 0.0, "age_h": 0.0})
    s, _ = mgr.start("hello", backend="acme")
    assert s.bare is False


def test_start_spawn_failure_marks_failed_and_frees_the_slot(mgr, data_dir, monkeypatch):
    monkeypatch.setitem(core.CFG, "max_concurrent", {"claude": 1, "*": 1})

    def boom(self, s):
        raise OSError("bad cwd or claude.exe missing")

    monkeypatch.setattr(core.Manager, "_spawn", boom)
    with pytest.raises(OSError):
        mgr.start("do the thing", backend="claude")

    s = list(mgr.sessions.values())[0]
    assert s.state == "failed"
    assert "bad cwd" in s.error
    meta = json.loads((data_dir / s.id / "meta.json").read_text(encoding="utf-8"))
    assert meta["state"] == "failed" and "bad cwd" in meta["error"]

    # the failed session has no live proc, so it must not count against the cap
    mgr._check_concurrency("claude")


def test_send_spawn_failure_marks_failed(mgr, data_dir, monkeypatch):
    s = _session(data_dir)
    s.state = "stopped"
    mgr.sessions[s.id] = s

    def boom(self, sess):
        raise FileNotFoundError("claude.exe")

    monkeypatch.setattr(core.Manager, "_spawn", boom)
    with pytest.raises(FileNotFoundError):
        mgr.send(s.id, "hello again")

    assert s.state == "failed" and "claude.exe" in s.error
    meta = json.loads((data_dir / s.id / "meta.json").read_text(encoding="utf-8"))
    assert meta["state"] == "failed"


def test_concurrency_uses_star_default_for_providers(mgr, acme, monkeypatch):
    monkeypatch.setitem(core.CFG, "max_concurrent", {"claude": 3, "*": 1})

    class LiveProc:
        def poll(self):
            return None

    s = core.Session(id="live0001", backend="acme", model="acme-large", cwd=".",
                     title="t", requester="", bare=True)
    s.state = "working"
    s.proc = LiveProc()
    mgr.sessions[s.id] = s
    with pytest.raises(RuntimeError, match="1 acme sessions already working \\(cap 1\\)"):
        mgr._check_concurrency("acme")


# ─────────── 8. replay-echo accounting: inflight/pending ───────────

def _replay(text):
    """What --replay-user-messages emits once the CLI has consumed a message we wrote."""
    return {"type": "user", "message": {"role": "user", "content": text},
            "session_id": "cs-1", "parent_tool_use_id": None, "uuid": "u", "isReplay": True}


def test_steer_consumed_then_result_goes_idle(mgr, data_dir):
    s = _session(data_dir)
    s.state, s.pending, s.inflight = "working", 1, 1

    mgr._handle(s, _replay("steer mid-turn"))

    assert s.inflight == 0
    assert s.events == []          # the echo is not logged as a second 'user' event

    mgr._handle(s, {"type": "result", "result": "ok", "queued_turn_count": 0})
    assert s.pending == 0 and s.state == "idle"


def test_result_before_echo_stays_working_then_goes_idle(mgr, data_dir):
    s = _session(data_dir)
    s.state, s.pending, s.inflight = "working", 1, 1

    # the turn ended before the CLI read our message: 1 queued + 1 still in flight
    mgr._handle(s, {"type": "result", "result": "turn1", "queued_turn_count": 1})
    assert s.pending == 2
    assert s.state == "working"    # the old bug marked this idle

    mgr._handle(s, _replay("steer mid-turn"))
    assert s.inflight == 0 and s.state == "working"

    mgr._handle(s, {"type": "result", "result": "turn2", "queued_turn_count": 0})
    assert s.pending == 0 and s.state == "idle"
    assert s.last_result == "turn2"


def test_string_user_event_counts_as_replay_without_isreplay(mgr, data_dir):
    s = _session(data_dir)
    s.inflight = 1
    mgr._handle(s, {"type": "user", "message": {"role": "user", "content": "echo"}})
    assert s.inflight == 0
    assert not s.events


def test_replay_echo_never_makes_inflight_negative(mgr, data_dir):
    s = _session(data_dir)
    mgr._handle(s, _replay("unsolicited"))
    assert s.inflight == 0


def test_tool_result_does_not_touch_inflight(mgr, data_dir):
    s = _session(data_dir)
    s.inflight = 2
    mgr._handle(s, {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "ls output"}]}})
    assert s.inflight == 2
    assert [e["kind"] for e in s.events] == ["tool_result"]


# ─────────── 9. config writes + CLI defaults ───────────

def test_save_provider_writes_nested_entry(acme, tmp_path, monkeypatch):
    cp = tmp_path / "config.json"
    cp.write_text(json.dumps({"cli_default_backend": "claude",
                              "providers": {"acme": dict(acme)}}), encoding="utf-8")
    monkeypatch.setattr(core, "CFG_PATH", cp)

    core.save_provider("acme", default_model="acme-max", fallback_models=["acme-max"])
    saved = json.loads(cp.read_text(encoding="utf-8"))
    assert saved["providers"]["acme"]["default_model"] == "acme-max"
    assert saved["providers"]["acme"]["fallback_models"] == ["acme-max"]
    assert saved["providers"]["acme"]["base_url"] == "https://acme.example/api"
    assert saved["cli_default_backend"] == "claude"


def test_default_backend_from_config_and_env(acme, monkeypatch):
    monkeypatch.setitem(core.CFG, "cli_default_backend", "acme")
    monkeypatch.delenv("CCB_BACKEND", raising=False)
    assert core.default_backend() == "acme"

    monkeypatch.setenv("CCB_BACKEND", "claude")
    assert core.default_backend() == "claude"

    monkeypatch.setitem(core.CFG, "cli_default_backend", "")
    monkeypatch.delenv("CCB_BACKEND", raising=False)
    assert core.default_backend() == "claude"


def test_default_provider_prefers_cli_default_backend(acme, monkeypatch):
    monkeypatch.setitem(core.CFG, "cli_default_backend", "acme")
    assert core.default_provider() == "acme"


def test_default_provider_uses_the_only_provider(acme, monkeypatch):
    monkeypatch.setitem(core.CFG, "cli_default_backend", "claude")
    assert core.default_provider() == "acme"


def test_default_provider_errors_when_unresolvable(monkeypatch):
    monkeypatch.setitem(core.CFG, "cli_default_backend", "claude")
    monkeypatch.setitem(core.CFG, "providers", {"a": {}, "b": {}})
    with pytest.raises(ValueError, match="--provider"):
        core.default_provider()

    monkeypatch.setitem(core.CFG, "providers", {})
    with pytest.raises(ValueError, match="no providers configured"):
        core.default_provider()


def test_cli_provider_arg_defaults_and_exits(acme, monkeypatch):
    from ccbridge import cli

    monkeypatch.setitem(core.CFG, "cli_default_backend", "claude")
    assert cli.provider_arg("") == "acme"           # the only configured provider
    assert cli.provider_arg("acme") == "acme"
    assert cli.provider_arg("claude") == "claude"   # explicit values are never second-guessed

    monkeypatch.setitem(core.CFG, "providers", {"a": {}, "b": {}})
    with pytest.raises(SystemExit, match="--provider"):
        cli.provider_arg("")


def test_cli_parser_backend_default_and_flags(acme, monkeypatch):
    from ccbridge import cli

    monkeypatch.setitem(core.CFG, "cli_default_backend", "acme")
    monkeypatch.delenv("CCB_BACKEND", raising=False)
    assert cli.build_parser().parse_args(["run", "hi"]).backend == "acme"

    monkeypatch.setenv("CCB_BACKEND", "claude")
    assert cli.build_parser().parse_args(["start", "hi"]).backend == "claude"

    a = cli.build_parser().parse_args(
        ["model", "set", "acme-large", "--provider", "acme", "--fallbacks", "a,b", "--no-probe"])
    assert (a.action, a.name, a.provider, a.fallbacks, a.no_probe) == (
        "set", "acme-large", "acme", "a,b", True)
    assert cli.build_parser().parse_args(["models", "--provider", "acme"]).provider == "acme"
    assert cli.build_parser().parse_args(["usage", "--provider", "acme"]).provider == "acme"


# ─────────── 10. /api/wait timeout clip + until validation ───────────

def _wait_request(qs: str):
    from starlette.requests import Request
    return Request({"type": "http", "method": "GET", "path": "/api/wait",
                    "query_string": qs.encode(), "headers": []})


def test_api_wait_rejects_bad_until_and_timeout():
    import asyncio

    from ccbridge import server

    assert asyncio.run(server.api_wait(_wait_request("id=x&until=forever"))).status_code == 400
    assert asyncio.run(server.api_wait(_wait_request("id=x&timeout=abc"))).status_code == 400
    assert asyncio.run(server.api_wait(_wait_request("id=x&since=zz"))).status_code == 400


def test_api_wait_clips_timeout_to_max_wait(monkeypatch):
    import asyncio

    from ccbridge import server

    calls = {}

    class FakeM:
        def wait(self, sid, since, timeout, until):
            calls.update(sid=sid, since=since, timeout=timeout, until=until)
            return {"id": sid, "events": []}

    monkeypatch.setattr(server, "M", FakeM())
    r = asyncio.run(server.api_wait(_wait_request("id=abc&since=5&timeout=99999&until=event")))

    assert r.status_code == 200
    assert calls == {"sid": "abc", "since": 5, "timeout": server.MAX_WAIT, "until": "event"}


# ─────────────────── codex backend (against a fake app-server) ───────────────────

FAKE_CODEX = Path(__file__).parent / "fake_codex_app_server.py"


@pytest.fixture
def codex(monkeypatch, tmp_path):
    """Point the codex backend at the fake app-server; guard allowed unless a test says otherwise."""
    import sys

    monkeypatch.setitem(core.CFG, "codex", {"command": [sys.executable, str(FAKE_CODEX)],
                                            "home": str(tmp_path / "codexhome")})
    monkeypatch.setitem(core.CFG, "default_cwd", str(tmp_path / "work"))
    monkeypatch.setitem(core.CFG, "max_concurrent", {"claude": 3, "codex": 3, "*": 3})
    monkeypatch.setattr(core, "codex_guard", lambda: (True, "codex ok"))
    return core.CFG["codex"]


def _wait_idle(mgr, sid, timeout=15):
    snap = mgr.wait(sid, 0, timeout, "idle")
    assert snap["state"] == "idle", snap
    return snap


def _wait_for(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_resolve_backend_codex(acme):
    assert core.resolve_backend("codex") == "codex"
    assert core.resolve_backend("openai") == "codex"


def test_provider_named_after_builtin_is_ignored(monkeypatch):
    monkeypatch.setitem(core.CFG, "providers", {"codex": {"base_url": "x"}, "acme": dict(ACME)})
    assert core.provider_names() == ["acme"]
    assert core.resolve_backend("codex") == "codex"


def test_codex_env_sets_codex_home(monkeypatch, tmp_path):
    monkeypatch.setitem(core.CFG, "codex", {"home": str(tmp_path / "h")})
    assert core.codex_env({"PATH": "x"})["CODEX_HOME"] == str(tmp_path / "h")
    monkeypatch.setitem(core.CFG, "codex", {})
    assert core.codex_env({"CODEX_HOME": "/elsewhere"})["CODEX_HOME"] == "/elsewhere"
    assert core.codex_env({})["CODEX_HOME"] == str(Path.home() / ".codex")


def test_resolve_codex_cmd(monkeypatch):
    monkeypatch.setitem(core.CFG, "codex", {"exe": "/opt/codex"})
    assert core.resolve_codex_cmd() == ["/opt/codex"]
    monkeypatch.setitem(core.CFG, "codex", {"command": ["py", "fake.py"], "exe": "/opt/codex"})
    assert core.resolve_codex_cmd() == ["py", "fake.py"]
    monkeypatch.setitem(core.CFG, "codex", {})
    monkeypatch.setattr(core.shutil, "which", lambda name: None)
    assert core.resolve_codex_cmd() == ["codex"]


def test_codex_session_runs_a_turn(mgr, data_dir, codex):
    s, note = mgr.start("hi there", backend="codex")
    assert note == "codex ok"
    snap = _wait_idle(mgr, s.id)
    assert snap["last_result"] == "done: hi there"
    assert s.thread_id == "th-1" and s.model == "default" and s.tokens == 1234
    kinds = [(e["kind"], e["text"]) for e in snap["events"]]
    assert ("tool", "shell: echo hello") in kinds
    assert ("tool_result", "hello") in kinds
    assert ("text", "working on it") in kinds
    res = [e for e in snap["events"] if e["kind"] == "result"][-1]
    assert res["num_turns"] == 1 and res["status"] == "completed" and res["duration_s"] == 1.5
    assert "CODEX_HOME" not in snap["events"][0]["text"]
    mgr.stop(s.id)


def test_codex_model_and_effort_passed(mgr, data_dir, codex):
    s, _ = mgr.start("x", backend="codex", model="gpt-a", effort="low")
    _wait_idle(mgr, s.id)
    started = [e["text"] for e in s.events if e["text"].startswith("process started")]
    assert "model=gpt-a" in started[0]
    mgr.stop(s.id)


def test_codex_default_model_from_config(mgr, data_dir, codex):
    codex["default_model"] = "gpt-b"
    s, _ = mgr.start("x", backend="codex")
    assert s.model == "gpt-b"
    _wait_idle(mgr, s.id)
    mgr.stop(s.id)


def test_codex_steer_folds_into_running_turn(mgr, data_dir, codex):
    s, _ = mgr.start("WAITSTEER task", backend="codex")
    assert _wait_for(lambda: s.turn_id is not None)
    mgr.send(s.id, "also this")
    snap = _wait_idle(mgr, s.id)
    assert snap["last_result"] == "done: WAITSTEER task + also this"
    assert s.turns == 1  # the steer did not start a second turn
    assert any(e["kind"] == "user" and e.get("steer") for e in snap["events"])
    mgr.stop(s.id)


def test_codex_follow_up_after_idle_starts_new_turn(mgr, data_dir, codex):
    s, _ = mgr.start("one", backend="codex")
    _wait_idle(mgr, s.id)
    mgr.send(s.id, "two")
    assert _wait_for(lambda: s.turns == 2)
    snap = _wait_idle(mgr, s.id)
    assert snap["last_result"] == "done: two"
    mgr.stop(s.id)


def test_codex_interrupt(mgr, data_dir, codex):
    s, _ = mgr.start("SLOW job", backend="codex")
    assert _wait_for(lambda: s.turn_id is not None)
    mgr.interrupt(s.id)
    snap = _wait_idle(mgr, s.id)
    res = [e for e in snap["events"] if e["kind"] == "result"][-1]
    assert res["status"] == "interrupted"
    assert any(e["text"] == "interrupt requested" for e in snap["events"])
    mgr.stop(s.id)


def test_codex_failed_turn_is_an_error_result(mgr, data_dir, codex):
    s, _ = mgr.start("FAIL now", backend="codex")
    snap = _wait_idle(mgr, s.id)
    assert snap["last_result_error"] is True
    assert "boom" in snap["last_result"]
    mgr.stop(s.id)


def test_codex_approval_request_is_answered(mgr, data_dir, codex):
    s, _ = mgr.start("APPROVE it", backend="codex")
    snap = _wait_idle(mgr, s.id)
    assert '"decision": "accept"' in snap["last_result"]
    mgr.stop(s.id)


def test_codex_resume_after_process_closed(mgr, data_dir, codex):
    s, _ = mgr.start("first", backend="codex")
    _wait_idle(mgr, s.id)
    mgr.stop(s.id)
    assert _wait_for(lambda: s.proc is None)
    mgr.send(s.id, "second")
    assert _wait_for(lambda: s.turns == 2)
    snap = _wait_idle(mgr, s.id)
    assert snap["last_result"] == "resumed done: second"
    assert any("process started (resumed)" in e["text"] for e in snap["events"])
    mgr.stop(s.id)


def test_codex_start_blocked_by_guard_unless_force(mgr, data_dir, codex, monkeypatch):
    monkeypatch.setattr(core, "codex_guard", lambda: (False, "BLOCKED: codex over cap"))
    with pytest.raises(PermissionError):
        mgr.start("x", backend="codex")
    s, note = mgr.start("x", backend="codex", force=True)
    assert note.startswith("BLOCKED")
    _wait_idle(mgr, s.id)
    mgr.stop(s.id)


def test_codex_usage_and_guard_via_app_server(codex, monkeypatch):
    monkeypatch.undo()  # restore the real codex_guard, keep nothing else from the fixture
    import sys

    monkeypatch.setattr(core, "reload_cfg", lambda: core.CFG)
    monkeypatch.setitem(core.CFG, "codex", {"command": [sys.executable, str(FAKE_CODEX)],
                                            "usage_weekly_max_pct": 50, "usage_session_max_pct": 95})
    monkeypatch.setenv("FAKE_CODEX_WEEKLY", "20")
    u = core.codex_usage(force=True)
    assert u["ok"] and u["weekly"] == 20.0 and u["session"] == 5.0 and u["plan"] == "plus"
    assert core.codex_guard()[0] is True
    monkeypatch.setenv("FAKE_CODEX_WEEKLY", "60")
    core.codex_usage(force=True)
    ok, note = core.codex_guard()
    assert not ok and "weekly cap 50.0%" in note


def test_codex_guard_blocks_when_limit_reached(monkeypatch):
    monkeypatch.setattr(core, "codex_usage", lambda force=False: {
        "ok": True, "weekly": 10.0, "session": 100.0, "reached": "primary"})
    ok, note = core.codex_guard()
    assert not ok and "limit reached" in note


def test_codex_guard_unknown_usage_allowed(monkeypatch):
    monkeypatch.setattr(core, "codex_usage", lambda force=False: {"ok": False, "error": "offline"})
    ok, note = core.codex_guard()
    assert ok and "offline" in note


def test_codex_models_lists_ids(codex):
    assert core.codex_models() == ["gpt-a", "gpt-b"]


def test_parse_rate_limits():
    from ccbridge import codex as cx

    v = cx.parse_rate_limits({"rateLimits": {
        "primary": {"usedPercent": 3, "windowDurationMins": 300, "resetsAt": 0},
        "secondary": {"usedPercent": 41, "windowDurationMins": 10080},
        "rateLimitReachedType": None, "planType": "pro"}})
    assert v["ok"] and v["session"] == 3.0 and v["weekly"] == 41.0 and v["plan"] == "pro"
    assert "reached" not in v
    assert cx.parse_rate_limits({})["ok"] is False


def test_codex_item_mapping():
    from ccbridge import codex as cx

    ps = '"C:\\\\WINDOWS\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe" -Command \'ping -n 1 x\''
    assert cx.item_started({"type": "commandExecution", "command": ps}) == [("tool", "shell: ping -n 1 x", {})]
    assert cx.item_completed({"type": "commandExecution", "exitCode": 2, "aggregatedOutput": "no"}) == [
        ("tool_result", "no", {"error": True})]
    edits = cx.item_completed({"type": "fileChange", "status": "completed", "changes": [
        {"path": "a.py", "kind": {"type": "update"}}, {"path": "b.py", "kind": {"type": "add"}}]})
    assert edits == [("tool", "apply_patch: update a.py, add b.py", {"error": False})]
    assert cx.item_completed({"type": "agentMessage", "text": "  "}) == []
    assert cx.item_completed({"type": "reasoning"}) == []
    assert cx.last_agent_text({"items": [{"type": "agentMessage", "text": "a"},
                                         {"type": "commandExecution"}]}) == "a"


def test_codex_clean_stderr():
    from ccbridge import codex as cx

    assert cx.clean_stderr("\x1b[2m2026\x1b[0m \x1b[31mERROR\x1b[0m codex_core: bad") == "2026 ERROR codex_core: bad"
    assert cx.clean_stderr("2026 ERROR rmcp::transport::worker: closed") is None
    assert cx.clean_stderr("2026 INFO fine") is None


def test_codex_rpc_fails_pending_requests_on_close():
    from ccbridge import codex as cx

    class P:
        stdin = io.StringIO()

    rpc = cx.CodexRpc(P())  # type: ignore[arg-type]
    errs = []
    t = threading.Thread(target=lambda: errs.append(pytest.raises(cx.CodexRpcError, rpc.request, "x",
                                                                  None, 5)))
    t.start()
    assert _wait_for(lambda: rpc._pending)
    rpc.close()
    t.join(5)
    assert errs and "exited" in str(errs[0].value)
    with pytest.raises(cx.CodexRpcError):
        rpc.request("y")


# ─────────── concurrency slots and failed first turns ───────────

def test_parallel_starts_cannot_exceed_the_cap(mgr, data_dir, codex, monkeypatch):
    monkeypatch.setitem(core.CFG, "max_concurrent", {"codex": 1})
    results = []

    def go():
        try:
            results.append(mgr.start("SLOW job", backend="codex")[0])
        except core.CapacityError as e:
            results.append(e)
    ts = [threading.Thread(target=go) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    ok = [r for r in results if isinstance(r, core.Session)]
    assert len(ok) == 1 and len(results) == 4
    mgr.stop(ok[0].id)


def test_follow_up_to_an_idle_session_needs_a_slot_but_steering_does_not(mgr, data_dir, codex, monkeypatch):
    monkeypatch.setitem(core.CFG, "max_concurrent", {"codex": 1})
    a, _ = mgr.start("first", backend="codex")
    _wait_idle(mgr, a.id)
    b, _ = mgr.start("WAITSTEER", backend="codex")
    with pytest.raises(core.CapacityError):
        mgr.send(a.id, "follow-up")
    mgr.send(b.id, "steer")
    _wait_idle(mgr, b.id)
    mgr.send(a.id, "follow-up")
    _wait_idle(mgr, a.id)
    for s in (a, b):
        mgr.stop(s.id)


def test_failed_first_turn_leaves_no_process(mgr, data_dir, codex, monkeypatch):
    def boom(self, s, text):
        raise core.cx.CodexRpcError("turn/start: no")
    monkeypatch.setattr(core.Manager, "_send_codex", boom)
    with pytest.raises(core.cx.CodexRpcError):
        mgr.start("x", backend="codex")
    s = list(mgr.sessions.values())[0]
    assert s.state == "failed" and not s.admitted
    _wait_for(lambda: s.proc is None or s.proc.poll() is not None)


def test_steer_that_arrives_after_the_turn_ended_needs_a_slot(mgr, data_dir, codex, monkeypatch):
    """send() sees a working session; before it takes the lock to write, the turn ends and another
    session takes the slot. The message is then a new turn and must not get past the cap."""
    monkeypatch.setitem(core.CFG, "max_concurrent", {"codex": 1})
    a, _ = mgr.start("WAITSTEER", backend="codex")
    lock, other = a.lock, []

    class Window:
        """a.lock, except that the race happens just before the sender takes it for the second time."""
        entered = 0

        def __enter__(self):
            if threading.current_thread() is me:
                self.entered += 1
                if self.entered == 2:
                    a.lock = lock
                    mgr.send(a.id, "finish")
                    _wait_idle(mgr, a.id)
                    other.append(mgr.start("WAITSTEER", backend="codex")[0])
            return lock.__enter__()

        def __exit__(self, *exc):
            lock.__exit__(*exc)
    me = threading.current_thread()
    a.lock = Window()
    with pytest.raises(core.CapacityError):
        mgr.send(a.id, "late steer")
    assert a.state == "idle" and other[0].state == "working"
    for s in (a, other[0]):
        mgr.stop(s.id)


def test_failed_save_after_the_prompt_is_out_keeps_the_session(mgr, data_dir, codex, monkeypatch):
    real = core.Session.save_meta
    broken = threading.Event()
    me = threading.current_thread()

    def save(self):
        if broken.is_set() and threading.current_thread() is me:
            raise OSError("disk full")
        real(self)
    monkeypatch.setattr(core.Session, "save_meta", save)
    sent = core.Manager._send_user

    def send_user(self, s, text):
        sent(self, s, text)
        broken.set()
    monkeypatch.setattr(core.Manager, "_send_user", send_user)
    s, _ = mgr.start("one", backend="codex")
    _wait_idle(mgr, s.id)
    broken.clear()
    mgr.send(s.id, "two")
    _wait_idle(mgr, s.id)
    assert s.turns == 2 and s.state == "idle"
    broken.clear()
    mgr.stop(s.id)
