"""ccb - CLI for a ccbridge daemon (default http://127.0.0.1:9012, override with CCBRIDGE_URL).

  ccb run  [-b BACKEND] [-C DIR] [-m MODEL] [-t SECS] [--progress] PROMPT|-|@file
           start a session and block until the turn finishes; prints the final reply.
           If it is still working at the timeout, prints the session id so you can `ccb wait` it.
  ccb start  [same flags] PROMPT        start and return the id immediately
  ccb wait   ID [-t SECS] [--since N] [--event]   block until idle (or next event), print digest
  ccb send   ID MESSAGE [-t SECS]       steer a working session / follow up an idle one
  ccb tail   ID [--since N]             digest of events so far, no waiting
  ccb result ID                         final reply of the last finished turn
  ccb interrupt ID | ccb stop ID
  ccb list
  ccb room run [-M SPEC,SPEC,...] [-C DIR] [-n TURNS] [--lead NAME] [--edit] [-t SECS] [--progress] TASK|-|@file
           group chat: several models work on one task together and return one answer
  ccb room start [same flags] TASK      open the room and return its id immediately
           --join NAME [--take TEXT|@file]: take a seat yourself. You get the floor in turn (exit code 4
           means it is your turn: answer with `ccb room say`) and write the final answer.
  ccb room wait ID [-t SECS] [--progress] | say ID MESSAGE [-n TURNS] | show ID | stop ID | list
  ccb usage [--provider NAME]           usage caps as the guard sees them (NAME may be codex)
  ccb models [--provider NAME]          list every model the provider (or codex) offers
  ccb model [show|set|probe] [NAME] [--provider NAME] [--fallbacks a,b] [--no-probe]
                                        show or switch a provider's (or codex's) default model

A backend is 'claude' (the local Claude Code login), 'codex' (the local Codex CLI login, GPT
models) or the name of a provider configured under "providers" in config.json. -b defaults
to cli_default_backend (CCB_BACKEND overrides it); --provider defaults to cli_default_backend
when that is a provider, else the only configured provider. The default model lives in
config.json; switches apply immediately, no restart. -m NAME overrides it per session.
CCB_REQUESTER names the caller in the session's system prompt.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .core import ENV, default_backend, default_provider, render
from .rooms import format_message, render_room

BASE = os.environ.get("CCBRIDGE_URL", "http://127.0.0.1:9012")
TOKEN = os.environ.get("CCBRIDGE_TOKEN") or ENV.get("CCBRIDGE_TOKEN", "")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass


def call(method: str, path: str, body: dict | None = None, timeout: float = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:
            msg = str(e)
        sys.exit(f"ccb: {msg}")
    except urllib.error.URLError as e:
        sys.exit(f"ccb: daemon unreachable at {BASE} ({e.reason}). Check that the ccbridge server is running.")


def wait(sid: str, since: int, total: float, until: str = "idle", progress: bool = False) -> dict:
    deadline = time.time() + total
    snap: dict = {}
    while True:
        rem = deadline - time.time()
        chunk = max(1.0, min(rem, 50))
        qs = urllib.parse.urlencode({"id": sid, "since": since, "timeout": chunk,
                                     "until": "event" if progress else until})
        snap = call("GET", f"/api/wait?{qs}", timeout=chunk + 30)
        if progress and snap["events"]:
            digest = render({**snap, "last_result": ""}, include_result=False).split("\n", 1)[-1]
            print(digest, file=sys.stderr, flush=True)
            since = snap["next_since"]
        if snap["state"] not in ("starting", "working") or time.time() >= deadline:
            return snap
        if until == "event" and not progress and snap["events"]:
            return snap


def read_prompt(p: str) -> str:
    if p == "-":
        return sys.stdin.read()
    if p.startswith("@") and Path(p[1:]).exists():
        return Path(p[1:]).read_text(encoding="utf-8")
    return p


def finish(snap: dict, sid: str) -> int:
    if snap["state"] in ("starting", "working"):
        print(f"[ccb] session {sid} still working after timeout; "
              f"continue with: ccb wait {sid}  (or ccb send {sid} '<steer>')")
        return 3
    res = snap.get("last_result") or ""
    print(res if res else render(snap))
    stats = f"[ccb] session {sid} {snap['state']} · {snap['backend']}:{snap['model']} · turns={snap['turns']}"
    print(stats, file=sys.stderr)
    return 1 if snap["state"] == "failed" or snap.get("last_result_error") else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ccb", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def startflags(p):
        p.add_argument("prompt")
        p.add_argument("-b", "--backend", default=default_backend(),
                       help="'claude', 'codex' or a configured provider name (default: cli_default_backend)")
        p.add_argument("-C", "--cwd", default=os.getcwd())
        p.add_argument("-m", "--model", default="")
        p.add_argument("--title", default="")
        p.add_argument("--effort", default="")
        p.add_argument("--full", action="store_true",
                       help="provider backends: load user settings/hooks/MCPs/CLAUDE.md (not --bare)")
        p.add_argument("--system", default="", help="extra text appended to the system prompt")
        p.add_argument("--force", action="store_true", help="bypass the provider/codex usage cap")

    r = sub.add_parser("run")
    startflags(r)
    r.add_argument("-t", "--timeout", type=float, default=540)
    r.add_argument("--progress", action="store_true")
    s = sub.add_parser("start")
    startflags(s)
    w = sub.add_parser("wait")
    w.add_argument("id")
    w.add_argument("-t", "--timeout", type=float, default=540)
    w.add_argument("--since", type=int, default=0)
    w.add_argument("--event", action="store_true")
    w.add_argument("--progress", action="store_true")
    se = sub.add_parser("send")
    se.add_argument("id")
    se.add_argument("message")
    se.add_argument("-t", "--timeout", type=float, default=540)
    t = sub.add_parser("tail")
    t.add_argument("id")
    t.add_argument("--since", type=int, default=0)
    for n in ("result", "interrupt", "stop"):
        sub.add_parser(n).add_argument("id")
    sub.add_parser("list")
    room = sub.add_parser("room").add_subparsers(dest="room_cmd", required=True)
    for n in ("run", "start"):
        p = room.add_parser(n)
        p.add_argument("task")
        p.add_argument("-M", "--members", default="",
                       help="comma-separated [name=]backend[:model][@effort] (default: room.members in config.json)")
        p.add_argument("-C", "--cwd", default=os.getcwd())
        p.add_argument("-n", "--max-turns", type=int, default=0, help="total turns for the whole room")
        p.add_argument("--lead", default="", help="member who writes the final answer (default: the first)")
        p.add_argument("--edit", action="store_true", help="members may change files, one at a time")
        p.add_argument("--title", default="")
        p.add_argument("--join", default="", metavar="NAME", help="take a seat in the room under this name")
        p.add_argument("--take", default="", help="with --join: your own view, shown after the others gave theirs")
    for n in ("wait", "show", "stop"):
        room.add_parser(n).add_argument("id")
    p = room.add_parser("say")
    p.add_argument("id")
    p.add_argument("message")
    p.add_argument("-n", "--max-turns", type=int, default=0, help="extra turns when this reopens a finished room")
    p.add_argument("--host", action="store_true", help="post as the requester although an agent has joined")
    p.add_argument("-w", "--wait", action="store_true", help="then wait like `ccb room wait`")
    room.add_parser("list")
    for n in ("run", "wait", "say"):
        room.choices[n].add_argument("-t", "--timeout", type=float, default=540)
        room.choices[n].add_argument("--progress", action="store_true", help="print messages to stderr as they come")
    u = sub.add_parser("usage")
    u.add_argument("--provider", default="", help="provider to report (see default rules above)")
    ms = sub.add_parser("models")
    ms.add_argument("--provider", default="", help="provider to list (see default rules above)")
    mo = sub.add_parser("model")
    mo.add_argument("action", nargs="?", choices=["show", "set", "probe"], default="show")
    mo.add_argument("name", nargs="?")
    mo.add_argument("--provider", default="", help="provider to act on (see default rules above)")
    mo.add_argument("--fallbacks", default=None)
    mo.add_argument("--no-probe", action="store_true")
    return ap


def provider_arg(name: str) -> str:
    """Resolve --provider: the given name, else the configured default provider."""
    try:
        return (name or "").strip() or default_provider()
    except ValueError as e:
        sys.exit(f"ccb: {e}")


def models_info(provider: str) -> dict:
    qs = urllib.parse.urlencode({"provider": provider})
    return call("GET", f"/api/models?{qs}", timeout=40)


def room_wait(rid: str, total: float, progress: bool = False) -> int:
    """Wait for a room and print its answer. Same exit codes as finish(), plus 4 when a joined
    caller has the floor."""
    deadline, since = time.time() + total, 0
    while True:
        chunk = max(1.0, min(deadline - time.time(), 50))
        qs = urllib.parse.urlencode({"id": rid, "since": since, "timeout": chunk,
                                     "until": "event" if progress else "done"})
        snap = call("GET", f"/api/room/wait?{qs}", timeout=chunk + 30)
        since = snap["next_since"]
        if progress:
            for x in snap["messages"]:
                print(format_message(x) + "\n", file=sys.stderr, flush=True)
        if snap["state"] != "running" or snap["waiting"]:
            break
        if time.time() >= deadline:
            print(f"[ccb] room {rid} still talking ({snap['turns']}/{snap['max_turns']} turns); continue with: "
                  f"ccb room wait {rid}  (or ccb room say {rid} '<message>')")
            return 3
    print(render_room(snap, brief=True))
    if snap["state"] == "running":
        return 4
    return 0 if snap["state"] == "done" else 1


def room_main(a: argparse.Namespace) -> int:
    if a.room_cmd in ("run", "start"):
        info = call("POST", "/api/room/start", {
            "task": read_prompt(a.task), "members": [x for x in a.members.split(",") if x.strip()], "cwd": a.cwd,
            "max_turns": a.max_turns, "lead": a.lead, "edit": a.edit, "title": a.title,
            "join": a.join, "take": read_prompt(a.take),
            "requester": os.environ.get("CCB_REQUESTER") or "an agent using the ccb CLI"}, timeout=120)
        if info.get("note"):
            print(f"[ccb] {info['note']}", file=sys.stderr)
        if a.room_cmd == "start":
            print(info["id"])
            return 0
        print(f"[ccb] room {info['id']}, live transcript: {info['transcript']}", file=sys.stderr, flush=True)
        return room_wait(info["id"], a.timeout, a.progress)
    if a.room_cmd == "wait":
        return room_wait(a.id, a.timeout, a.progress)
    if a.room_cmd == "show":
        print(render_room(call("GET", "/api/room/wait?" + urllib.parse.urlencode({"id": a.id, "timeout": 0}))))
        return 0
    if a.room_cmd == "list":
        for r in call("GET", "/api/room/list"):
            print(f"{r['id']}  {r['state']:<8} turns={r['turns']}/{r['max_turns']:<4} "
                  f"{'+'.join(m['name'] for m in r['members'])}  {r['title']}")
        return 0
    body = {"id": a.id}
    if a.room_cmd == "say":
        body.update(message=read_prompt(a.message), max_turns=a.max_turns, host=a.host)
    r = call("POST", f"/api/room/{a.room_cmd}", body, timeout=120)
    print(f"room {r['id']} {r['state']} turns={r['turns']}/{r['max_turns']}")
    return room_wait(r["id"], a.timeout, a.progress) if a.room_cmd == "say" and a.wait else 0


def main() -> int:
    a = build_parser().parse_args()
    if a.cmd == "room":
        return room_main(a)

    if a.cmd in ("run", "start"):
        body = {"prompt": read_prompt(a.prompt), "backend": a.backend, "cwd": a.cwd, "model": a.model,
                "title": a.title, "effort": a.effort, "append_prompt": a.system, "force": a.force,
                "requester": os.environ.get("CCB_REQUESTER") or "an agent using the ccb CLI"}
        if a.full:
            body["bare"] = False
        info = call("POST", "/api/start", body)
        if info.get("note"):
            print(f"[ccb] {info['note']}", file=sys.stderr)
        if a.cmd == "start":
            print(info["id"])
            return 0
        return finish(wait(info["id"], 0, a.timeout, progress=a.progress), info["id"])
    if a.cmd == "wait":
        snap = wait(a.id, a.since, a.timeout, "event" if a.event else "idle", a.progress)
        if a.event:
            print(render(snap))
            return 0
        return finish(snap, a.id)
    if a.cmd == "send":
        m = call("POST", "/api/send", {"id": a.id, "message": a.message})
        return finish(wait(m["id"], m["last_seq"], a.timeout), m["id"])
    if a.cmd == "tail":
        print(render(call("GET", f"/api/wait?id={a.id}&since={a.since}&timeout=0")))
        return 0
    if a.cmd == "result":
        snap = call("GET", f"/api/wait?id={a.id}&timeout=0")
        print(snap.get("last_result") or render(snap))
        return 0
    if a.cmd in ("interrupt", "stop"):
        print(json.dumps(call("POST", f"/api/{a.cmd}", {"id": a.id})))
        return 0
    if a.cmd == "list":
        for r_ in call("GET", "/api/list"):
            print(f"{r_['id']}  {r_['state']:<8} {r_['backend']}:{r_['model']:<20} "
                  f"turns={r_['turns']:<3} {'live' if r_['alive'] else '    '}  {r_['title']}")
        return 0
    if a.cmd == "models":
        m = models_info(provider_arg(a.provider))
        print(f"default: {m['default']}   fallbacks: {', '.join(m['fallbacks']) or '-'}")
        print("available:", " ".join(m["available"]))
        return 0
    if a.cmd == "model":
        prov = provider_arg(a.provider)
        if a.action == "show":
            m = models_info(prov)
            print(f"default: {m['default']}   fallbacks: {', '.join(m['fallbacks']) or '-'}")
            return 0
        if not a.name and not (a.action == "set" and a.fallbacks):
            sys.exit("ccb: model name required")
        if a.action == "probe":
            r = call("POST", "/api/probe", {"provider": prov, "model": a.name}, timeout=90)
            print(json.dumps(r))
            return 0 if r.get("ok") else 1
        body: dict = {"provider": prov, "probe": not a.no_probe}
        if a.name:
            body["model"] = a.name
        if a.fallbacks is not None:
            body["fallbacks"] = [x.strip() for x in a.fallbacks.split(",") if x.strip()]
        print(json.dumps(call("POST", "/api/model", body, timeout=180)))
        return 0
    if a.cmd == "usage":
        qs = urllib.parse.urlencode({"provider": provider_arg(a.provider)})
        print(json.dumps(call("GET", f"/api/usage?{qs}", timeout=60), indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
