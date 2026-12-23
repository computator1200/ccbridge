"""Tests for ccbridge/rooms.py: scripted members, no network and no real agents."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ccbridge import cli, core, rooms


class FakeSessions:
    """Stands in for core.Manager. `script[name]` is a list of replies: str, Exception, or a
    callable(prompt). An empty list answers PASS."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.prompts = {k: [] for k in script}
        self.calls = []
        self.reply = {}
        self.release = threading.Event()
        self.interrupted = []
        self.owners = set()
        self.seq = {}
        self.deaf = False  # interrupts have no effect, only stop() does

    def _take(self, name, prompt):
        self.calls.append(name)
        self.seq[name] = self.seq.get(name, 0) + 1
        self.prompts[name].append(prompt)
        q = self.script[name]
        r = q.pop(0) if q else "PASS"
        self.reply[name] = r(prompt) if callable(r) else r

    def start(self, prompt, title="", owner="", **kw):
        name = title.split("] ")[1]
        self.owners.add(owner)
        if self.script[name][:1] == ["NOSTART"]:
            self.script[name].pop(0)
            raise RuntimeError("spawn failed")
        if self.script[name][:1] == ["FULL"]:
            self.script[name].pop(0)
            raise core.CapacityError("cap")
        self._take(name, prompt)
        return SimpleNamespace(id=name), ""

    def send(self, sid, prompt, owner=""):
        self.owners.add(owner)
        self._take(sid, prompt)

    def claim(self, sid, owner):
        self.owners.add(owner)

    def _snap(self, text, **kw):
        return {"state": "idle", "events": [{"kind": "result", "text": text, **kw}]}

    def wait(self, sid, since=0, timeout=60, until="idle"):
        r = self.reply[sid]
        if r == "HANG":
            done = self.release.wait(min(timeout, 5))
            return self._snap("late") if done else {"state": "working", "events": []}
        if r == "CUT":
            return self._snap("half an ans (interrupted)", status="interrupted")
        if r == "GONE":  # process closed mid-turn: no result event for this turn
            return {"state": "stopped", "events": [], "last_result": "the previous reply"}
        if isinstance(r, Exception):
            return self._snap(str(r), error=True)
        return self._snap(r)

    def get(self, sid):
        return SimpleNamespace(seq=self.seq.get(sid, 0))

    def interrupt(self, sid):
        self.interrupted.append(sid)
        if not self.deaf:
            self.release.set()

    def stop(self, sid):
        self.interrupted.append("stop " + sid)
        self.release.set()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    (tmp_path / "sessions").mkdir()
    monkeypatch.setattr(core, "DATA", tmp_path / "sessions")
    monkeypatch.setattr(core, "reload_cfg", lambda: core.CFG)
    monkeypatch.setattr(core, "backend_guard", lambda b: (True, ""))
    monkeypatch.setitem(core.CFG, "providers", {"acme": {"base_url": "https://acme.example"}})
    monkeypatch.setitem(core.CFG, "room", {})


TRIO = ["claude", "codex", "acme"]


def run(script, members=TRIO, **kw):
    fake = FakeSessions(script)
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("solve it", members=members, **kw)
    snap = rm.wait(room.id, timeout=10)
    assert snap["state"] != "running"
    return fake, rm, room, snap


def test_parse_member_specs():
    m = rooms.parse_member("third=acme:big:0813@high")
    assert (m.name, m.backend, m.model, m.effort) == ("third", "acme", "big:0813", "high")
    assert rooms.parse_member("openai").name == "codex"
    assert [m.name for m in rooms.parse_members(["claude", "claude:x", "claude"])] == ["claude", "claude-2", "claude-3"]
    for bad in ("", "host=claude", "a b=claude", "ghost"):
        with pytest.raises(ValueError):
            rooms.parse_member(bad)
    with pytest.raises(ValueError, match="two members"):
        rooms.parse_members(["claude"])


def test_is_pass():
    assert all(rooms.is_pass(t) for t in ("PASS", " pass.\n", "**PASS**"))
    assert not rooms.is_pass("I pass this to @codex") and not rooms.is_pass("")


def test_opening_is_blind_then_everyone_reads_everyone():
    fake, _, room, snap = run({"claude": ["A1", "PASS", "ANSWER"], "codex": ["B1"], "acme": ["C1"]})
    for name in TRIO:
        assert "solve it" in fake.prompts[name][0]
        assert not any(x in fake.prompts[name][0] for x in ("A1", "B1", "C1"))
    second = fake.prompts["codex"][1]
    assert "A1" in second and "C1" in second and "B1" not in second
    assert snap["state"] == "done" and snap["result"] == "ANSWER"
    assert snap["turns"] == 7  # 3 openings, 3 passes, 1 closing
    assert [x["kind"] for x in snap["messages"]][-1] == "final"


def test_mention_gets_the_floor_and_passes_end_the_room():
    script = {"claude": ["A1, what do you say @acme?"], "codex": ["B1", lambda p: "END" if "closed" in p else "PASS",
                                                                  "END"], "acme": ["C1"]}
    fake, _, _, snap = run(script, lead="codex")
    assert fake.calls[3] == "acme"
    assert fake.calls[-1] == "codex" and snap["result"] == "END"


def test_next_speaker_prefers_mention_then_longest_silent():
    ms = rooms.parse_members(TRIO)
    r = rooms.Room(id="r1", topic="t", members=ms, cwd=".", title="t", lead="claude", max_turns=9)
    for m in ms:
        m.spoke = r.post(m.name, "opening")["seq"]
    assert r.next_speaker().name == "claude"
    ms[0].seen = r.seq
    ms[0].spoke = r.post("claude", "@acme why? mail a@codex.example")["seq"]
    assert r.next_speaker().name in ("acme", "codex")
    r.messages[-1]["text"] = "@acme why?"
    assert r.next_speaker().name == "acme"
    for m in ms:
        m.seen = r.seq
    assert r.next_speaker() is None


def test_budget_is_never_exceeded_and_keeps_the_closing_turn():
    chatty = {n: [f"{n}{i}" for i in range(50)] for n in TRIO}
    fake, _, _, snap = run(chatty, max_turns=8)
    assert snap["turns"] == 7 == len(fake.calls)  # the eighth is the fallback's, and was not needed
    assert snap["state"] == "done" and fake.calls[-1] == "claude"


def test_budget_limits_are_enforced():
    rm = rooms.RoomManager(FakeSessions({}))
    with pytest.raises(ValueError, match="over the limit"):
        rm.start("t", members=TRIO, max_turns=31)
    with pytest.raises(ValueError, match="at least 4"):
        rm.start("t", members=TRIO, max_turns=3)
    with pytest.raises(ValueError, match="not a member"):
        rm.start("t", members=TRIO, lead="gemini")


@pytest.mark.parametrize("verdict", [(False, "BLOCKED: over"), (True, "usage unknown for codex (x); allowed")])
def test_blocked_or_unknown_usage_refuses_the_room(monkeypatch, verdict):
    monkeypatch.setattr(core, "backend_guard", lambda b: verdict if b == "codex" else (True, ""))
    rm = rooms.RoomManager(FakeSessions({}))
    with pytest.raises(PermissionError, match="BLOCKED"):
        rm.start("t", members=TRIO)
    assert rm.rooms == {}


def test_member_over_its_cap_mid_room_leaves(monkeypatch):
    def over(_):
        monkeypatch.setattr(core, "backend_guard", lambda b: (b != "codex", "BLOCKED: over"))
        return "A1"
    fake, _, _, snap = run({"claude": [over, "A2", "END"], "codex": ["B1", "never"], "acme": ["C1"]})
    codex = next(m for m in snap["members"] if m["name"] == "codex")
    assert codex["out"].startswith("BLOCKED") and "never" not in json.dumps(snap["messages"])
    assert snap["state"] == "done"


def test_failed_turns_drop_a_member_but_not_the_room():
    err = RuntimeError("api down")
    fake, _, _, snap = run({"claude": ["A1", "PASS", "END"], "codex": [err, err, "x"], "acme": ["C1"]})
    assert next(m for m in snap["members"] if m["name"] == "codex")["out"] == "too many failed turns"
    assert fake.calls.count("codex") == 2 and snap["state"] == "done"


def test_closing_falls_back_when_the_lead_fails():
    err = RuntimeError("down")
    _, _, _, snap = run({"claude": ["A1", "PASS", err], "codex": ["B1", "PASS", "B-END"], "acme": ["C1"]})
    assert snap["result"] == "B-END"


def test_timeout_interrupts_the_member(monkeypatch):
    monkeypatch.setitem(core.CFG, "room", {"turn_timeout_s": 0.1})
    fake, _, _, snap = run({"claude": ["A1", "PASS", "END"], "codex": ["HANG"], "acme": ["C1"]})
    assert fake.interrupted == ["codex"] and snap["state"] == "done"
    assert any("no reply within" in x["text"] for x in snap["messages"])
    assert "late" not in [x["text"] for x in snap["messages"]]


def test_one_room_at_a_time_and_stop():
    fake = FakeSessions({"claude": ["HANG"], "codex": ["B1"], "acme": ["C1"]})
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("first", members=TRIO)
    with pytest.raises(RuntimeError, match="still running"):
        rm.start("second", members=TRIO)
    while fake.reply.get("claude") != "HANG" or not room.member("claude").session:
        time.sleep(0.01)
    assert rm.stop(room.id).state == "stopped"
    assert len(fake.calls) == 3 and room.result == ""
    assert "late" not in [x["text"] for x in room.messages]


def test_host_message_reaches_a_running_room():
    gate = threading.Event()

    def slow(_):
        gate.wait(5)
        return "A1"
    fake = FakeSessions({"claude": [slow], "codex": ["B1"], "acme": ["C1"]})
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("t", members=TRIO)
    rm.say(room.id, "@codex mind the budget")
    gate.set()
    rm.wait(room.id, timeout=10)
    assert fake.calls[3] == "codex"
    assert all("mind the budget" in fake.prompts[n][1] for n in TRIO)


def test_say_reopens_a_finished_room_with_a_fresh_small_budget():
    fake, rm, room, snap = run({"claude": ["A1", "PASS", "END"], "codex": ["B1"], "acme": ["C1"]})
    before = snap["turns"]
    fake.script["claude"] = ["PASS", "END2"]
    rm.say(room.id, "one more thing")
    snap = rm.wait(room.id, since=snap["next_since"], timeout=10)
    assert snap["result"] == "END2" and snap["max_turns"] == before + 5 and snap["turns"] <= snap["max_turns"]
    assert "END" in fake.prompts["codex"][-1] and "one more thing" in fake.prompts["codex"][-1]


@pytest.mark.parametrize("broken", ["CUT", "GONE", ""])
def test_cut_off_turns_are_never_posted(broken):
    _, _, _, snap = run({"claude": ["A1", "PASS", broken], "codex": ["B1", "PASS", "B-END"], "acme": ["C1"]})
    texts = [x["text"] for x in snap["messages"] if x["kind"] in rooms.SPOKEN]
    assert snap["result"] == "B-END"
    assert not any("half an ans" in t or t == "the previous reply" or not t for t in texts)


def test_closing_fallback_has_a_turn_even_when_discussion_uses_its_budget():
    err = RuntimeError("down")
    lead = ["A1", *[lambda p: err if "closed" in p else "more"] * 9]
    script = {"claude": lead, **{n: [f"{n}{i}" for i in range(9)] for n in ("codex", "acme")}}
    fake, _, _, snap = run(script, max_turns=8)
    assert snap["state"] == "done" and snap["turns"] == 8 == len(fake.calls)
    assert snap["result"] and fake.calls[-2] == "claude" != fake.calls[-1]


def test_two_members_cannot_keep_the_floor_between_them():
    fake, _, _, _ = run({"claude": ["A1"] + ["@codex x"] * 20, "codex": ["B1"] + ["@claude y"] * 20,
                         "acme": ["C1", "C2"]}, max_turns=12)
    assert "acme" in fake.calls[3:8]  # at most one turn in order, then two queue jumps


def test_full_backend_is_waited_for_not_dropped(monkeypatch):
    monkeypatch.setattr(rooms.time, "sleep", lambda s: None)
    _, _, _, snap = run({"claude": ["A1", "PASS", "END"], "codex": ["FULL", "FULL", "B1"], "acme": ["C1"]})
    assert not any(m["out"] for m in snap["members"]) and "B1" in [x["text"] for x in snap["messages"]]


@pytest.mark.parametrize("event", ["stop", "guard"])
def test_nothing_starts_after_a_slot_wait_if_the_room_stopped_or_the_guard_closed(monkeypatch, event):
    fake = FakeSessions({"claude": ["A1", "PASS", "END"], "codex": ["FULL", "never"], "acme": ["C1"]})
    rm = rooms.RoomManager(fake)

    def sleep(_):  # what happens while codex waits for a slot
        if event == "stop":
            next(iter(rm.rooms.values())).stop = True
        else:
            monkeypatch.setattr(core, "backend_guard", lambda b: (b != "codex", "BLOCKED: over"))
    monkeypatch.setattr(rooms.time, "sleep", sleep)
    room, _ = rm.start("t", members=TRIO)
    snap = rm.wait(room.id, timeout=10)
    assert "codex" not in fake.calls
    assert snap["state"] == ("stopped" if event == "stop" else "done")


def test_waiting_for_a_slot_does_not_eat_the_reply_time(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(rooms, "time", SimpleNamespace(
        time=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + 600)))
    fake = FakeSessions({"claude": ["FULL", "A1"], "codex": ["B1"]})
    rm = rooms.RoomManager(fake)
    seen = []
    real = fake.wait
    fake.wait = lambda sid, since=0, timeout=60, until="idle": seen.append(timeout) or real(sid, since, timeout)
    room = rooms.Room(id="r1", topic="t", members=rooms.parse_members(["claude", "codex"]), cwd=".", title="t",
                      lead="claude", max_turns=9)
    fake.reply["claude"] = "HANG"
    fake.script["claude"][1] = "HANG"
    fake.release.set()
    monkeypatch.setitem(core.CFG, "room", {"turn_timeout_s": 600})
    rm._ask(room, room.members[0], "x")
    assert clock[0] == 1600.0 and seen[0] == 1.0  # a full slice, not the zero that was left over


def test_default_reopen_budget_respects_a_low_limit(monkeypatch):
    monkeypatch.setitem(core.CFG, "room", {"max_turns": 4, "max_turns_limit": 4})
    fake, rm, room, _ = run({"claude": ["A1", "END"], "codex": ["B1"], "acme": ["C1"]})
    fake.script["claude"] = ["END2", "END2"]
    rm.say(room.id, "more")
    assert rm.wait(room.id, timeout=10)["state"] == "done" and room.max_turns == 8
    with pytest.raises(ValueError, match="over the limit"):
        rm.say(room.id, "more", 5)


def test_member_cut_off_in_its_opening_gets_the_task_again():
    fake, _, _, _ = run({"claude": ["A1", "PASS", "END"], "codex": ["GONE", "B1"], "acme": ["C1"]})
    assert "solve it" in fake.prompts["codex"][1]
    assert "solve it" not in fake.prompts["acme"][1]


def test_failed_write_at_launch_frees_the_room_slot(monkeypatch):
    rm = rooms.RoomManager(FakeSessions({"claude": ["A1", "PASS", "END"], "codex": ["B1"], "acme": ["C1"]}))
    with monkeypatch.context() as mp:
        def full(self):
            raise OSError("disk full")
        mp.setattr(rooms.Room, "save", full)
        with pytest.raises(OSError):
            rm.start("t", members=TRIO)
    assert [r.state for r in rm.rooms.values()] == ["failed"]
    room, _ = rm.start("t", members=TRIO)
    assert rm.wait(room.id, timeout=10)["state"] == "done"


def test_stop_escalates_when_the_interrupt_is_ignored():
    fake = FakeSessions({"claude": ["HANG"], "codex": ["B1"], "acme": ["C1"]})
    fake.deaf = True
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("t", members=TRIO)
    while not room.member("claude").session:
        time.sleep(0.01)
    assert rm.stop(room.id).state == "stopped"
    assert fake.interrupted == ["claude", "stop claude"]


def test_reopen_gives_a_member_that_never_started_the_task_and_the_message():
    fake, rm, room, _ = run({"claude": ["A1", "PASS", "END"], "codex": ["NOSTART", "B1"], "acme": ["C1"]})
    assert room.member("codex").out
    fake.script["claude"] = ["PASS", "END2"]
    rm.say(room.id, "@codex and you?")
    snap = rm.wait(room.id, timeout=10)
    assert "solve it" in fake.prompts["codex"][0] and "and you?" in fake.prompts["codex"][0]
    assert snap["result"] == "END2" and "B1" in [x["text"] for x in snap["messages"]]


def test_unread_messages_survive_a_failed_turn():
    fake, _, _, _ = run({"claude": ["A1", RuntimeError("blip"), "PASS", "END"], "codex": ["B1"], "acme": ["C1"]})
    assert "B1" in fake.prompts["claude"][1] and "B1" in fake.prompts["claude"][2]


def test_lead_hears_about_dropouts():
    fake, _, _, _ = run({"claude": ["A1", "PASS", "END"], "codex": ["NOSTART"], "acme": ["C1"]})
    assert "codex left the room" in fake.prompts["claude"][-1]
    assert "codex left the room" not in fake.prompts["claude"][1]


def test_say_returns_the_seq_of_its_own_post(monkeypatch):
    _, rm, room, snap = run({"claude": ["A1", "PASS", "END"], "codex": ["B1"], "acme": ["C1"]})
    _, seq = rm.say(room.id, "again")
    assert next(x for x in room.messages if x["seq"] == seq)["text"] == "again"
    assert rm.wait(room.id, since=seq, timeout=10)["messages"][0]["seq"] == seq + 1


def test_provider_removed_from_config_is_blocked():
    assert rooms.strict_guard("acme")[0]
    core.CFG["providers"].pop("acme")
    assert not rooms.strict_guard("acme")[0]


def test_rooms_survive_a_restart():
    _, _, room, _ = run({"claude": ["A1", "PASS", "END"], "codex": ["B1"], "acme": ["C1"]})
    p = room.dir / "room.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["state"] = "running"
    p.write_text(json.dumps(d), encoding="utf-8")
    again = rooms.RoomManager(FakeSessions({})).get(room.id)
    assert again.state == "stopped" and again.result == "END" and again.members == room.members
    assert "B1" in (room.dir / "transcript.md").read_text(encoding="utf-8")


def test_rules_follow_the_edit_flag():
    ms = rooms.parse_members(TRIO)
    r = rooms.Room(id="r1", topic="t", members=ms, cwd=".", title="t", lead="claude", max_turns=9)
    assert "read-only" in rooms.rules(r, ms[0]) and "@codex (codex)" in rooms.rules(r, ms[0])
    r.edit = True
    assert "read-only" not in rooms.rules(r, ms[0])


def test_real_manager_with_the_fake_codex_app_server(monkeypatch):
    """Through core.Manager: sessions start, get the room rules, keep context and are reused."""
    fake = Path(__file__).with_name("fake_codex_app_server.py")
    monkeypatch.setitem(core.CFG, "codex", {"command": [sys.executable, str(fake)]})
    monkeypatch.setitem(core.CFG, "default_cwd", str(core.DATA))
    monkeypatch.setitem(core.CFG, "max_concurrent", {"codex": 3})
    m = core.Manager()
    rm = rooms.RoomManager(m)
    room, _ = rm.start("hello", members=["a=codex", "b=codex"], max_turns=6)
    snap = rm.wait(room.id, timeout=30)
    assert snap["state"] == "done" and snap["turns"] == 5 and snap["result"].startswith("done: ")
    assert len(m.sessions) == 2 and sum(s.turns for s in m.sessions.values()) == 5
    assert all("group chat" in s.append_prompt for s in m.sessions.values())
    sid = room.member("a").session
    with pytest.raises(PermissionError, match="belongs to room"):
        m.send(sid, "hijack")
    m2 = core.Manager()
    assert m2.sessions[sid].owner == room.id  # survives a restart
    m2.sessions[sid].owner = ""
    rooms.RoomManager(m2)
    assert m2.sessions[sid].owner == room.id  # rooms from before ownership are claimed on load
    for s in list(m.sessions.values()):
        m.stop(s.id)


def test_cli_room_run(monkeypatch, capsys):
    sent = []
    snap = {"id": "r1", "state": "done", "phase": "closing", "turns": 4, "max_turns": 9, "next_since": 3,
            "members": [], "error": "", "waiting": False, "seat": "", "lead": "claude",
            "unread": [], "unheard": [], "transcript": "t.md", "messages": [], "result": "ANSWER"}

    def call(method, path, body=None, timeout=30):
        sent.append((method, path, body))
        return {**snap, "note": ""}
    monkeypatch.setattr(cli, "call", call)
    monkeypatch.setattr(sys, "argv", ["ccb", "room", "run", "-M", "claude,acme:x", "--edit", "-n", "9", "task"])
    assert cli.main() == 0
    assert "ANSWER" in capsys.readouterr().out
    assert sent[0][2]["members"] == ["claude", "acme:x"] and sent[0][2]["edit"] and sent[0][2]["max_turns"] == 9


# ───────────────────────── the caller takes a seat ─────────────────────────

def joined(script, **kw):
    fake = FakeSessions(script)
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("solve it", join="Planner", **{"members": ["claude", "codex"], **kw})
    return fake, rm, room, rm.wait(room.id, timeout=10)


def test_joined_caller_discusses_and_closes_itself():
    fake, rm, room, snap = joined({"claude": ["A1"], "codex": ["B1"]}, take="MY TAKE")
    # the others open blind, then read the take; the caller's turn comes with everything it has not read
    assert not any("MY TAKE" in fake.prompts[n][0] for n in ("claude", "codex"))
    assert all("MY TAKE" in fake.prompts[n][1] for n in ("claude", "codex"))
    assert snap["state"] == "running" and snap["waiting"]
    assert {x["text"] for x in snap["unread"]} == {"A1", "B1"}
    assert "YOUR TURN, @planner" in rooms.render_room(snap, brief=True)
    fake.script["codex"] = ["B2"]
    rm.say(room.id, "@codex are you sure?")
    snap = rm.wait(room.id, timeout=10)
    assert snap["waiting"] and [x["text"] for x in snap["unread"]] == ["B2"]
    rm.say(room.id, "pass")
    snap = rm.wait(room.id, timeout=10)
    assert snap["state"] == "done" and snap["result"] == ""
    assert not any("discussion is closed" in p for ps in fake.prompts.values() for p in ps)  # no paid closing
    assert snap["turns"] == len(fake.calls)
    assert "you write the final answer" in rooms.render_room(snap)


def test_defaults_leave_out_the_seat_the_caller_takes(monkeypatch):
    monkeypatch.setitem(core.CFG, "room", {"members": ["claude", "codex"]})
    rm = rooms.RoomManager(FakeSessions({"claude": [], "codex": []}))
    monkeypatch.setattr(rm, "_launch", lambda room, **kw: 0)
    names = {j: [m.name for m in rm.start("t", join=j)[0].members] for j in ("claude", "codex", "planner")}
    assert names == {"claude": ["claude", "codex"], "codex": ["codex", "claude"],
                     "planner": ["planner", "claude", "codex"]}
    assert [m.backend for m in rm.start("t", join="claude")[0].members] == ["caller", "codex"]
    assert [m.name for m in rm.start("t", join="claude", members=["claude", "codex"])[0].members] == [
        "claude", "claude-2", "codex"]


def test_joined_room_with_another_lead_still_gets_a_closing():
    fake, rm, room, snap = joined({"claude": ["A1"], "codex": ["B1", lambda p: "END" if "closed" in p else "PASS"]},
                                  take="T", lead="codex")
    assert snap["waiting"]
    fake.script["codex"] = [lambda p: "END" if "closed" in p else "PASS"] * 3
    rm.say(room.id, "PASS")
    snap = rm.wait(room.id, timeout=10)
    assert snap["state"] == "done" and snap["result"] == "END"


def test_absent_caller_stops_the_room(monkeypatch):
    monkeypatch.setitem(core.CFG, "room", {"caller_timeout_s": 0.05})
    fake, rm, room, _ = joined({"claude": ["A1"] + ["x"] * 9, "codex": ["B1"] + ["y"] * 9})
    with room.cond:
        room.cond.wait_for(lambda: room.state != "running", timeout=10)
    assert room.state == "stopped" and len(fake.calls) == 2  # no take: the caller had the floor first


def test_stop_while_the_caller_has_the_floor():
    _, rm, room, snap = joined({"claude": ["A1"], "codex": ["B1"]})
    assert snap["waiting"]
    t0 = time.time()
    assert rm.stop(room.id).state == "stopped" and time.time() - t0 < 2


def test_joined_room_reopens_with_the_callers_message():
    fake, rm, room, _ = joined({"claude": ["A1"], "codex": ["B1"]})
    rm.say(room.id, "PASS")
    rm.wait(room.id, timeout=10)
    with pytest.raises(ValueError, match="nothing to pass"):
        rm.say(room.id, "PASS")
    fake.script["claude"] = ["A9"]
    rm.say(room.id, "one more")
    snap = rm.wait(room.id, timeout=10)
    assert snap["waiting"] and snap["unread"][-1]["text"] == "A9"
    assert "[#" in fake.prompts["codex"][-1] and "@planner]\none more" in fake.prompts["codex"][-1]
    rm.say(room.id, "from the human", host=True)
    assert room.messages[-1]["from"] == "host" and room.waiting


def test_joined_room_fails_when_everyone_else_is_gone():
    _, _, _, snap = joined({"claude": ["NOSTART"], "codex": ["NOSTART"]}, take="T")
    assert snap["state"] == "failed" and "every member dropped out" in snap["error"]


def test_take_needs_join():
    with pytest.raises(ValueError, match="join"):
        rooms.RoomManager(FakeSessions({})).start("t", members=["claude", "codex"], take="x")


def test_late_answer_after_a_timeout_does_not_hide_what_the_caller_never_read(monkeypatch):
    fake, rm, room, _ = joined({"claude": ["A1"], "codex": ["B1"]})
    rm.say(room.id, "NEW CONSTRAINT", host=True)
    monkeypatch.setitem(core.CFG, "room", {})
    rm.stop(room.id)
    rm.say(room.id, "my answer to the openings")
    snap = rm.wait(room.id, timeout=10)
    assert "NEW CONSTRAINT" in [x["text"] for x in snap["unread"]]


def test_posts_are_read_or_refused_never_swallowed():
    """While the room winds down, is stopping, or is on its last paid turn, say() must refuse."""
    fake = FakeSessions({"claude": ["A1"], "codex": ["HANG"]})
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("t", members=["claude", "codex"], join="planner", max_turns=2)
    while fake.reply.get("codex") != "HANG" or room.turns < 2:
        time.sleep(0.01)
    with pytest.raises(RuntimeError, match="last turn"):
        rm.say(room.id, "too late")
    room.phase = "closing"
    with pytest.raises(RuntimeError, match="finishing"):
        rm.say(room.id, "x")
    room.phase, room.stop = "discussion", True
    with pytest.raises(RuntimeError, match="finishing"):
        rm.say(room.id, "x")
    assert rm.wait(room.id, timeout=10)["state"] == "stopped"


def test_end_of_discussion_and_refusing_posts_are_one_step():
    r = rooms.Room(id="r1", topic="t", members=rooms.parse_members(["claude", "codex"]), cwd=".", title="t",
                   lead="claude", max_turns=9)
    rm = rooms.RoomManager(FakeSessions({}))
    assert rm._next(r) is None and r.phase == "closing"


def test_mcp_say_gives_no_cursor_that_could_skip_messages(monkeypatch):
    import asyncio

    from ccbridge import server
    _, rm, room, _ = joined({"claude": ["A1"], "codex": ["B1"]})
    monkeypatch.setattr(server, "R", rm)
    out = asyncio.run(server.cc_room_say(room.id, "PASS"))
    assert "next_since=" not in out and "LAST cc_room_wait" in out


def test_no_posts_during_openings_that_use_up_the_budget(monkeypatch):
    """The openings are not charged yet, but there is no turn left in which anyone could read a post."""
    gate = threading.Event()
    calls = []

    def guard(b):
        calls.append(b)
        if len(calls) > 1:  # the first call is start() itself
            gate.wait(5)
        return True, ""
    monkeypatch.setattr(core, "backend_guard", guard)
    rm = rooms.RoomManager(FakeSessions({"claude": ["A1"]}))
    room, _ = rm.start("t", members=["claude"], join="me", max_turns=1)
    assert room.turns == 0
    with pytest.raises(RuntimeError, match="last turn"):
        rm.say(room.id, "check X")
    gate.set()
    assert rm.wait(room.id, timeout=10)["state"] == "done"


def test_the_callers_thinking_time_is_not_the_rooms(monkeypatch):
    monkeypatch.setitem(core.CFG, "room", {"max_duration_s": 0.15})
    fake, rm, room, snap = joined({"claude": ["A1"], "codex": ["B1"]})
    assert snap["waiting"]
    time.sleep(0.3)
    rm.say(room.id, "check X")
    rm.wait(room.id, timeout=10)
    assert any("check X" in p for p in fake.prompts["claude"] + fake.prompts["codex"])


def test_posts_nobody_read_are_reported():
    fake = FakeSessions({"claude": ["HANG"], "codex": ["B1"]})
    rm = rooms.RoomManager(fake)
    room, _ = rm.start("t", members=["claude", "codex"], join="me")
    seq = rm.say(room.id, "check X")[1]
    assert rm.wait(room.id, timeout=0)["unheard"] == []
    rm.stop(room.id)
    snap = rm.wait(room.id)
    assert snap["unheard"] == [seq] and f"Nobody read #{seq}" in rooms.render_room(snap, brief=True)
