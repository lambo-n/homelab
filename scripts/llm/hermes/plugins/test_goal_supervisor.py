"""goal-supervisor in a real Hermes gateway, against a loopback mock model.

Two /goal sessions run in one gateway at the same time. Session A's agent re-sends one tool call until the plugin
force-ends its turn; session B's finishes cleanly. Checks that the guard, the steer, the judge's model and the done
verdict each stay with their own session.

Needs Hermes' source tree at the pinned tag with patches/ applied (its tests/ hold the gateway fixtures). From there:
  cp <this file> tests/gateway/ && GOAL_SUPERVISOR_PLUGIN=<.../plugins/goal-supervisor> pytest tests/gateway/test_goal_supervisor.py
"""
import asyncio
import json
import os
import shutil
import signal
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket

PLUGIN = Path(os.environ.get("GOAL_SUPERVISOR_PLUGIN", ""))
SOUL = "SUPERVISOR-SOUL"
SUMMARY_REQUEST = "maximum number of tool-calling iterations"


def _text(content):
    return content if isinstance(content, str) else json.dumps(content)


class _Peer(Model):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body.get("messages", [])
        if not messages:   # a server-capability probe, not a completion
            self.send_error(404)
            return
        everything = "\n".join(_text(m.get("content") or "") for m in messages)
        who = "A" if "goal-alpha" in everything else "B"
        system = "\n".join(_text(m.get("content") or "") for m in messages if m.get("role") == "system")
        calls = None
        if SOUL in system:
            kind, text = "review", json.dumps({"decision": "continue", "reason": f"fine {who}", "message": "",
                                               "focus": f"task-{who}", "focus_check": "seen"})
        elif "tools" not in body and "judge" in everything.lower() and SUMMARY_REQUEST not in everything:
            kind, text = "judge", json.dumps({"done": True, "verdict": "done", "reason": f"finished {who}"})
        else:
            kind, text = "work", f"REPLY {who}"
            steered = any(m.get("role") == "user" and "That call is ruled out" in _text(m.get("content")) for m in messages)
            if SUMMARY_REQUEST in everything and not steered:
                text = "SUMMARY A"
            elif who == "A" and not steered:
                calls = [{"index": 0, "id": f"c{len(messages)}", "type": "function", "function": {
                    "name": "read_file", "arguments": json.dumps({"path": "notes.txt"})}}]
        with self.server.lock:
            self.server.seen.append({"who": who, "kind": kind, "model": body.get("model"), "messages": messages})
        message = {"role": "assistant", "content": None if calls else text, **({"tool_calls": calls} if calls else {})}
        finish = "tool_calls" if calls else "stop"
        if body.get("stream"):
            payload = ("data: " + json.dumps({"id": "j", "choices": [
                {"index": 0, "delta": message, "finish_reason": finish}]}) + "\n\ndata: [DONE]\n\n").encode()
            mime = "text/event-stream"
        else:
            payload = json.dumps({"id": "j", "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                                  "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode()
            mime = "application/json"
        try:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.mark.platforms("linux")
@pytest.mark.skipif(not (PLUGIN / "plugin.yaml").is_file(), reason="GOAL_SUPERVISOR_PLUGIN is not set")
def test_two_goal_sessions_in_one_gateway(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / "state", tmp_path / "user"
    home.mkdir(mode=0o700)
    user.mkdir()
    works = {}
    for who in "AB":
        works[who] = tmp_path / f"work{who}"
        works[who].mkdir()
        (works[who] / "notes.txt").write_text(f"notes {who}\n")
    shutil.copytree(PLUGIN, home / "plugins" / "goal-supervisor", ignore=shutil.ignore_patterns("__pycache__"))
    (home / "profiles" / "supervisor").mkdir(parents=True)
    (home / "profiles" / "supervisor" / "SOUL.md").write_text(SOUL)
    peer = ThreadingHTTPServer(("127.0.0.1", 0), _Peer)
    peer.seen, peer.lock = [], threading.Lock()
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{peer.server_port}/v1"
    (home / "config.yaml").write_text(json.dumps({
        "gateway": {"multiplex_profiles": False},
        "providers": {"llama": {"name": "llama", "base_url": url, "key_env": "OPENAI_API_KEY"}},
        "model": {"provider": "llama", "default": "config-model"},
        "plugins": {"enabled": ["goal-supervisor"], "hook_callback_timeout": 300},
        "auxiliary": {"title_generation": {"enabled": False}, "goal_judge": {"provider": "llama"}}}))
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY="loopback-test", OPENAI_BASE_URL=url, PYTHONUNBUFFERED="1")
    log = home / "goal-supervisor" / "log.jsonl"
    sids, status = {}, {}

    def entries():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    async def probe(desc):
        async with websocket(home, desc) as ws:
            for who, name in (("A", "goal-alpha"), ("B", "goal-beta")):
                sids[who] = (await rpc(ws, "session.create", request_id=f"s{who}", source="tui", toolsets=["file"],
                                       cwd=str(works[who]), model=f"live-{who}"))["result"]["session_id"]
                await rpc(ws, "slash.exec", session_id=sids[who], command=f"goal finish {name}")
            for who, name in (("A", "goal-alpha"), ("B", "goal-beta")):
                await rpc(ws, "prompt.submit", session_id=sids[who], input_id=f"i{who}", text=f"start {name}")
            deadline = time.monotonic() + 150
            while {x["who"] for x in list(peer.seen) if x["kind"] == "judge"} != {"A", "B"}:
                assert time.monotonic() < deadline, ([(x["who"], x["kind"]) for x in peer.seen], entries())
                await asyncio.sleep(.2)
            await asyncio.sleep(1)
            status["text"] = await rpc(ws, "slash.exec", session_id=sids["A"], command="supervisor status")

    try:
        with daemon(root, home, env, barrier=False) as (proc, desc):
            asyncio.run(probe(desc))
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=30)
    finally:
        peer.shutdown()
        peer.server_close()
        thread.join(timeout=5)

    seen, rows = peer.seen, entries()
    dump = json.dumps(rows, indent=1)
    guards = [r["guard"] for r in rows if "guard" in r]
    assert guards.count("nudge") == 2 and guards.count("force_end") == 1, dump
    assert all(r["delivered"] for r in rows if r.get("guard") == "nudge"), dump
    reviews = [r for r in rows if "decision" in r]
    by = {who: [r for r in reviews if r["reason"].startswith(f"fine {who}")] for who in "AB"}
    # A: the forced end turns "continue" into a steer, delivered as the next turn without a judge call in between.
    assert [(r["decision"], r["forced_end"]) for r in by["A"]] == [("steer", True), ("continue", False)], dump
    assert [(r["decision"], r["forced_end"]) for r in by["B"]] == [("continue", False)], dump
    order = [x["kind"] for x in seen if x["who"] == "A" and x["kind"] != "work"]
    assert order == ["review", "review", "judge"], order
    # The nudge reached A's model inside the turn, and never B's.
    nudged = {x["who"] for x in seen if x["kind"] == "work" and "You have re-sent the same tool call" in json.dumps(x["messages"])}
    assert nudged == {"A"}
    # The judge and the review use the session's own model, not model.default (one loaded model on the GPU box).
    assert {(x["who"], x["model"]) for x in seen} == {("A", "live-A"), ("B", "live-B")}, {(x["who"], x["kind"], x["model"]) for x in seen}
    assert "Goal supervisor: ON" in json.dumps(status["text"]) and "task-A" in json.dumps(status["text"]), status
