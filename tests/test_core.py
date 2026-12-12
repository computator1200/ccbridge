"""Unit tests for ccbridge/core.py — no network, no real claude processes, no real data dir."""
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

@pytest.fixture(autouse=True)
def _reset_usage_cache():
    """The module-level usage cache must not leak between tests."""
    core._usage_cache.update(t=0.0, v=None)
    yield
    core._usage_cache.update(t=0.0, v=None)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point core.DATA at a tmp dir so nothing touches the real data/sessions."""
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr(core, "DATA", d)
    return d


@pytest.fixture
def stable_caps(monkeypatch):
    """Keep ollama_guard independent of the on-disk config.json."""
    monkeypatch.setattr(core, "reload_cfg", lambda: core.CFG)
    monkeypatch.setitem(core.CFG, "usage_url", "https://usage.example/")
    monkeypatch.setitem(core.CFG, "ollama_weekly_max_pct", 80.0)
    monkeypatch.setitem(core.CFG, "ollama_session_max_pct", 90.0)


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


# ─────────────────── 0. generic defaults + auto-detect ───────────────────

def test_default_cfg_is_generic():
    assert core.DEFAULT_CFG["claude_exe"] == ""
    assert core.DEFAULT_CFG["default_cwd"] == str(Path.home() / "ccbridge-work")
    assert core.DEFAULT_CFG["usage_url"] == ""
    assert core.DEFAULT_CFG["ollama_default_model"] == "deepseek-v4.1-flash"
    assert core.DEFAULT_CFG["ollama_fallback_models"] == ["deepseek-v4.1-flash"]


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


def test_guard_disabled_without_usage_url(monkeypatch):
    monkeypatch.setattr(core, "reload_cfg", lambda: core.CFG)
    monkeypatch.setitem(core.CFG, "usage_url", "")

    def boom(force=False):
        raise AssertionError("ollama_usage must not be called when usage_url is empty")

    monkeypatch.setattr(core, "ollama_usage", boom)
    assert core.ollama_guard() == (True, "no usage source configured; guard disabled")


# ─────────────────────── 1. ollama_usage() ───────────────────────

def test_ollama_usage_parses_page(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append((req, timeout))
        return FakeResponse(USAGE_HTML)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    u = core.ollama_usage(force=True)

    assert u["ok"] is True
    assert u["session"] == 12.5
    assert u["weekly"] == 81.0
    assert u["snapshot"] == "2026-12-12T10:00:00Z"
    assert isinstance(u["age_h"], float)
    assert "error" not in u
    assert seen and seen[0][1] == 10  # 10s timeout


def test_ollama_usage_network_error(monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    u = core.ollama_usage(force=True)

    assert u["ok"] is False
    assert "connection refused" in u["error"]
    assert "weekly" not in u and "session" not in u


def test_ollama_usage_cache_and_force(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        return FakeResponse(USAGE_HTML)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    first = core.ollama_usage()
    second = core.ollama_usage()           # served from cache
    assert first == second
    assert len(calls) == 1
    core.ollama_usage(force=True)          # bypasses cache
    assert len(calls) == 2


# ─────────────────────── 2. ollama_guard() ───────────────────────

def test_guard_allowed_below_caps(monkeypatch, stable_caps):
    monkeypatch.setattr(core, "ollama_usage", lambda force=False: {
        "ok": True, "weekly": 12.0, "session": 34.0, "age_h": 0.5, "snapshot": "x"})
    ok, note = core.ollama_guard()
    assert ok is True
    assert "weekly 12.0% / session 34.0%" in note
    assert "snapshot 0.5h old" in note


def test_guard_blocked_at_weekly_cap(monkeypatch, stable_caps):
    monkeypatch.setattr(core, "ollama_usage", lambda force=False: {
        "ok": True, "weekly": 80.0, "session": 1.0, "age_h": 0.1})
    ok, note = core.ollama_guard()
    assert ok is False
    assert note.startswith("BLOCKED:")
    assert "weekly cap 80.0%" in note


def test_guard_blocked_at_session_cap(monkeypatch, stable_caps):
    monkeypatch.setattr(core, "ollama_usage", lambda force=False: {
        "ok": True, "weekly": 10.0, "session": 90.0, "age_h": 0.1})
    ok, note = core.ollama_guard()
    assert ok is False
    assert note.startswith("BLOCKED:")
    assert "session cap 90.0%" in note


def test_guard_unknown_usage_allowed(monkeypatch, stable_caps):
    monkeypatch.setattr(core, "ollama_usage", lambda force=False: {
        "ok": False, "error": "timed out"})
    ok, note = core.ollama_guard()
    assert ok is True
    assert note == "usage unknown (timed out); allowed"


def test_guard_unknown_usage_without_error(monkeypatch, stable_caps):
    monkeypatch.setattr(core, "ollama_usage", lambda force=False: {"ok": False})
    ok, note = core.ollama_guard()
    assert ok is True
    assert note == "usage unknown (parse failed); allowed"


# ─────────────────────────── 3. render() ───────────────────────────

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


# ─────────────── 4. Session.add_event / Manager._handle ───────────────

def _session(data_dir, sid="s1", model="default"):
    return core.Session(id=sid, backend="claude", model=model, cwd=str(data_dir / "cwd"),
                        title="t", requester="req", bare=False)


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
    s = _session(data_dir, model="deepseek-v4.1-flash")
    mgr._handle(s, {"type": "result", "result": "ok", "queued_turn_count": 0,
                    "modelUsage": {"deepseek-v4.1": {"input_tokens": 1}}})
    fallback = [e for e in s.events if e["kind"] == "system" and e["text"].startswith("FALLBACK:")]
    assert len(fallback) == 1
    assert "deepseek-v4.1-flash" in fallback[0]["text"]
    assert "['deepseek-v4.1']" in fallback[0]["text"]


def test_handle_result_no_fallback_when_model_used_or_default(mgr, data_dir):
    used = _session(data_dir, sid="s2", model="deepseek-v4.1-flash")
    mgr._handle(used, {"type": "result", "result": "ok",
                       "modelUsage": {"deepseek-v4.1-flash": {}, "other": {}}})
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


# ─────────────────────── 5. probe_model() ───────────────────────

def test_probe_model_ok_with_tool_use(monkeypatch):
    calls = []

    def fake_req(path, body=None, timeout=60):
        calls.append((path, body))
        return {"content": [{"type": "text", "text": "ok"},
                            {"type": "tool_use", "name": "echo", "input": {"text": "PROBE"}}]}

    monkeypatch.setattr(core, "_ollama_req", fake_req)
    out = core.probe_model("deepseek-v4.1-flash")

    assert out["ok"] is True
    assert out["tool_call"] is True
    assert out["model"] == "deepseek-v4.1-flash"
    assert isinstance(out["latency_s"], float) and out["latency_s"] >= 0
    assert calls[0][0] == "/v1/messages"
    assert calls[0][1]["model"] == "deepseek-v4.1-flash"
    assert calls[0][1]["tools"][0]["name"] == "echo"


def test_probe_model_no_tool_use_is_not_ok(monkeypatch):
    monkeypatch.setattr(core, "_ollama_req",
                        lambda *a, **k: {"content": [{"type": "text", "text": "I refuse"}]})
    out = core.probe_model("m")
    assert out["ok"] is False and out["tool_call"] is False
    assert "error" not in out


def test_probe_model_http_404(monkeypatch):
    def fake_req(*a, **k):
        raise urllib.error.HTTPError("https://ollama.com/v1/messages", 404, "Not Found", {},
                                     io.BytesIO(b'{"error":"model not found"}'))

    monkeypatch.setattr(core, "_ollama_req", fake_req)
    out = core.probe_model("ghost")

    assert out["ok"] is False
    assert out["error"].startswith("HTTP 404:")
    assert "model not found" in out["error"]
    assert isinstance(out["latency_s"], float)


def test_probe_model_generic_error(monkeypatch):
    def fake_req(*a, **k):
        raise RuntimeError("socket exploded")

    monkeypatch.setattr(core, "_ollama_req", fake_req)
    out = core.probe_model("m")
    assert out["ok"] is False
    assert out["error"] == "socket exploded"


# ─────────── 6. spawn failures never eat a slot (#3) ───────────

def test_start_spawn_failure_marks_failed_and_frees_the_slot(mgr, data_dir, monkeypatch):
    monkeypatch.setitem(core.CFG, "max_concurrent", {"claude": 1, "ollama": 1})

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


# ─────────── 7. replay-echo accounting: inflight/pending (#4) ───────────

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


def test_spawn_passes_replay_user_messages(mgr, data_dir, monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(core.subprocess, "Popen", FakePopen)
    s = _session(data_dir)
    mgr._spawn(s)

    assert "--replay-user-messages" in seen["cmd"]
    assert seen["cmd"][1:3] == ["-p", "--input-format"]


def test_spawn_autodetects_claude_exe(mgr, data_dir, monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(core, "resolve_claude_exe", lambda: "/auto/claude")
    monkeypatch.setattr(core.subprocess, "Popen", FakePopen)
    mgr._spawn(_session(data_dir))

    assert seen["cmd"][0] == "/auto/claude"


# ─────────── 8. /api/wait timeout clip + until validation (#8) ───────────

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
