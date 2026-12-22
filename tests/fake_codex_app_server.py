"""A tiny stand-in for `codex app-server` (stdio JSON-RPC) used by the tests.

Run as: python fake_codex_app_server.py app-server

Prompt keywords change what a turn does:
  WAITSTEER  wait up to 5 s for a turn/steer before finishing; the steer text is echoed
  SLOW       run until turn/interrupt (or 10 s)
  APPROVE    ask the client to approve a command and echo the decision
  FAIL       finish the turn with status "failed"
The final reply is "done: <prompt>[ + <steer>...]", prefixed with "resumed " on a resumed thread.
"""
from __future__ import annotations

import json
import os
import sys
import threading

out_lock = threading.Lock()
state = {"thread": None, "resumed": False, "turn": None, "steers": [], "interrupt": threading.Event(),
         "steered": threading.Event(), "n": 0, "replies": {}}


def send(obj: dict) -> None:
    with out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def note(method: str, params: dict) -> None:
    send({"method": method, "params": params})


def run_turn(tid: str, text: str) -> None:
    th = state["thread"]
    note("turn/started", {"threadId": th, "turn": {"id": tid, "status": "inProgress", "items": []}})
    note("item/started", {"threadId": th, "turnId": tid, "item": {
        "type": "commandExecution", "id": "c1", "command": "echo hello", "status": "inProgress"}})
    note("item/completed", {"threadId": th, "turnId": tid, "completedAtMs": 0, "item": {
        "type": "commandExecution", "id": "c1", "command": "echo hello", "aggregatedOutput": "hello\n",
        "exitCode": 0, "status": "completed"}})
    note("item/completed", {"threadId": th, "turnId": tid, "completedAtMs": 0, "item": {
        "type": "agentMessage", "id": "m1", "text": "working on it"}})
    note("thread/tokenUsage/updated", {"threadId": th, "turnId": tid, "tokenUsage": {
        "total": {"totalTokens": 1234}, "last": {"totalTokens": 1234}}})
    status = "completed"
    extra = ""
    if "WAITSTEER" in text:
        state["steered"].wait(5)
    if "SLOW" in text:
        if state["interrupt"].wait(10):
            status = "interrupted"
    if "APPROVE" in text:
        state["replies"]["900"] = threading.Event()
        send({"id": 900, "method": "item/commandExecution/requestApproval",
              "params": {"threadId": th, "turnId": tid, "itemId": "c2"}})
        state["replies"]["900"].wait(5)
        extra = " decision=" + json.dumps(state.get("reply900"))
    if "FAIL" in text:
        status = "failed"
    final = ("resumed " if state["resumed"] else "") + "done: " + text + "".join(
        " + " + s for s in state["steers"]) + extra
    turn = {"id": tid, "status": status, "items": [], "durationMs": 1500}
    if status == "failed":
        turn["error"] = {"message": "boom"}
    else:
        note("item/completed", {"threadId": th, "turnId": tid, "completedAtMs": 0, "item": {
            "type": "agentMessage", "id": "m2", "text": final}})
    state["turn"] = None
    note("turn/completed", {"threadId": th, "turn": turn})


def handle(o: dict) -> None:
    m, rid, p = o.get("method"), o.get("id"), o.get("params") or {}
    if m is None:  # a reply to one of our requests
        if rid == 900:
            state["reply900"] = o.get("result")
            state["replies"]["900"].set()
        return
    if m == "initialize":
        send({"id": rid, "result": {"userAgent": "fake", "codexHome": os.environ.get("CODEX_HOME", "")}})
    elif m == "initialized":
        pass
    elif m in ("thread/start", "thread/resume"):
        state["thread"] = p.get("threadId") or "th-1"
        state["resumed"] = m == "thread/resume"
        send({"id": rid, "result": {"thread": {"id": state["thread"]}, "model": p.get("model") or "gpt-fake",
                                    "reasoningEffort": "low", "cwd": p.get("cwd")}})
    elif m == "turn/start":
        state["n"] += 1
        tid = f"turn-{state['n']}"
        state["turn"], state["steers"] = tid, []
        state["interrupt"].clear()
        state["steered"].clear()
        send({"id": rid, "result": {"turn": {"id": tid, "status": "inProgress", "items": []}}})
        text = " ".join(i.get("text", "") for i in p.get("input") or [])
        threading.Thread(target=run_turn, args=(tid, text), daemon=True).start()
    elif m == "turn/steer":
        if state["turn"] and p.get("expectedTurnId") == state["turn"]:
            state["steers"].append(" ".join(i.get("text", "") for i in p.get("input") or []))
            state["steered"].set()
            send({"id": rid, "result": {"turnId": state["turn"]}})
        else:
            send({"id": rid, "error": {"code": -32600, "message": "no active turn"}})
    elif m == "turn/interrupt":
        state["interrupt"].set()
        send({"id": rid, "result": {}})
    elif m == "account/rateLimits/read":
        send({"id": rid, "result": {"rateLimits": {
            "primary": {"usedPercent": int(os.environ.get("FAKE_CODEX_SESSION", "5")), "windowDurationMins": 300},
            "secondary": {"usedPercent": int(os.environ.get("FAKE_CODEX_WEEKLY", "20")),
                          "windowDurationMins": 10080},
            "planType": "plus"}}})
    elif m == "model/list":
        send({"id": rid, "result": {"data": [{"id": "gpt-b"}, {"id": "gpt-a"}], "nextCursor": None}})
    else:
        send({"id": rid, "error": {"code": -32601, "message": f"unknown method {m}"}})


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if line:
            handle(json.loads(line))


if __name__ == "__main__":
    main()
