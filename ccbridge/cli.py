"""ccb - CLI for a ccbridge daemon (default http://127.0.0.1:9012, override with CCBRIDGE_URL).

  ccb run  [-b ollama|claude] [-C DIR] [-m MODEL] [-t SECS] [--progress] PROMPT|-|@file
           start a session and block until the turn finishes; prints the final reply.
           If it is still working at the timeout, prints the session id so you can `ccb wait` it.
  ccb start  [same flags] PROMPT        start and return the id immediately
  ccb wait   ID [-t SECS] [--since N] [--event]   block until idle (or next event), print digest
  ccb send   ID MESSAGE [-t SECS]       steer a working session / follow up an idle one
  ccb tail   ID [--since N]             digest of events so far, no waiting
  ccb result ID                         final reply of the last finished turn
  ccb interrupt ID | ccb stop ID
  ccb list | ccb usage
  ccb model                             show the default Ollama model + fallbacks
  ccb model set NAME [--fallbacks a,b] [--no-probe]   switch default (probed for tool-calling first)
  ccb model probe NAME                  does NAME answer + tool-call on Ollama's Anthropic endpoint?
  ccb models                            list every model on Ollama Cloud

Default backend for ccb is ollama (the "ollama-subagent"): it exists to save Claude usage.
The default model lives in config.json next to the install (ollama_default_model); switches apply
immediately, no restart. -m NAME overrides it per session.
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

from .core import ENV, render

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


def main() -> int:
    ap = argparse.ArgumentParser(prog="ccb", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def startflags(p):
        p.add_argument("prompt")
        p.add_argument("-b", "--backend", default="ollama")
        p.add_argument("-C", "--cwd", default=os.getcwd())
        p.add_argument("-m", "--model", default="")
        p.add_argument("--title", default="")
        p.add_argument("--effort", default="")
        p.add_argument("--full", action="store_true",
                       help="ollama backend: load user settings/hooks/MCPs/CLAUDE.md (not --bare)")
        p.add_argument("--system", default="", help="extra text appended to the system prompt")
        p.add_argument("--force", action="store_true", help="bypass the Ollama usage cap")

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
    sub.add_parser("usage")
    sub.add_parser("models")
    mo = sub.add_parser("model")
    mo.add_argument("action", nargs="?", choices=["show", "set", "probe"], default="show")
    mo.add_argument("name", nargs="?")
    mo.add_argument("--fallbacks", default=None)
    mo.add_argument("--no-probe", action="store_true")
    a = ap.parse_args()

    if a.cmd in ("run", "start"):
        body = {"prompt": read_prompt(a.prompt), "backend": a.backend, "cwd": a.cwd, "model": a.model,
                "title": a.title, "effort": a.effort, "append_prompt": a.system, "force": a.force,
                "requester": "Claude Code (Opus) via ccb"}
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
        m = call("GET", "/api/models", timeout=40)
        print(f"default: {m['default']}   fallbacks: {', '.join(m['fallbacks']) or '-'}")
        print("available:", " ".join(m["available"]))
        return 0
    if a.cmd == "model":
        if a.action == "show":
            m = call("GET", "/api/models", timeout=40)
            print(f"default: {m['default']}   fallbacks: {', '.join(m['fallbacks']) or '-'}")
            return 0
        if not a.name and not (a.action == "set" and a.fallbacks):
            sys.exit("ccb: model name required")
        if a.action == "probe":
            r = call("POST", "/api/probe", {"model": a.name}, timeout=90)
            print(json.dumps(r))
            return 0 if r.get("ok") else 1
        body: dict = {"probe": not a.no_probe}
        if a.name:
            body["model"] = a.name
        if a.fallbacks is not None:
            body["fallbacks"] = [x.strip() for x in a.fallbacks.split(",") if x.strip()]
        print(json.dumps(call("POST", "/api/model", body, timeout=180)))
        return 0
    if a.cmd == "usage":
        print(json.dumps(call("GET", "/api/usage"), indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
