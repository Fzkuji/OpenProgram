"""A stand-in for ``hermes acp`` speaking ACP's JSON-RPC 2.0 lines as Hermes Agent does.

As Hermes's ACP server (acp_adapter/server.py, permissions.py): a session made
by ``session/new`` is kept in memory until its first prompt, which writes it
and the person's message to ``$HERMES_HOME/state.db`` as the turn starts and
the reply as it ends; ``session/load`` of a stored id streams its history back
as ``session/update`` before answering, and answers ``null`` for an unknown
one. A dangerous command asks ``session/request_permission`` about a check of
its own (``perm-check-N``, options ``allow_once``, ``allow_session``,
``allow_always``, ``deny``) and closes that check with a ``tool_call_update``.

``FAKE_HERMES_SCENARIO`` names a JSON file: a list with one entry per
``session/prompt`` (counted across processes), each a list of steps:

* ``{"update": {...}}`` sends a ``session/update`` of the prompt's session;
* ``{"permission": "<command>"}`` asks about that command and waits;
* ``{"run": [...]}`` runs a program to its end, as a tool of the agent does;
* ``{"wait_cancel": true}`` reads until ``session/cancel`` and ends the prompt as ``cancelled``;
* ``{"error": "<message>"}`` fails the prompt with that message.

Otherwise the prompt ends as ``end_turn`` with its token use. Every line read and
written is appended to ``FAKE_HERMES_LOG``. ``FAKE_HERMES_NO_IMAGES`` set: its
``initialize`` says it reads no images.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

LOG = os.environ.get("FAKE_HERMES_LOG")
SCENARIO = os.environ.get("FAKE_HERMES_SCENARIO")
HOME = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, model TEXT, parent_session_id TEXT,
    started_at REAL NOT NULL, ended_at REAL, end_reason TEXT, cwd TEXT, billing_provider TEXT,
    title TEXT, last_activity_at REAL, hidden INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
    content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL NOT NULL,
    reasoning TEXT, active INTEGER NOT NULL DEFAULT 1, compacted INTEGER NOT NULL DEFAULT 0,
    display_kind TEXT, display_metadata TEXT);
"""
MODELS = {"availableModels": [{"modelId": "openrouter:z-ai/glm-5.1", "name": "GLM 5.1"},
                              {"modelId": "nous:hermes-4-405b", "name": "Hermes 4 405B"}],
          "currentModelId": "openrouter:z-ai/glm-5.1"}
OPTIONS = [{"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
           {"optionId": "allow_session", "kind": "allow_always", "name": "Allow for session"},
           {"optionId": "allow_always", "kind": "allow_always", "name": "Allow always"},
           {"optionId": "deny", "kind": "reject_once", "name": "Deny"}]
_memory: dict[str, str] = {}  # sessions made here and not yet stored: id -> cwd
_checks = 0


def log(direction: str, message: dict) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"dir": direction, "pid": os.getpid(), "argv": sys.argv[1:], **message}) + "\n")


def send(message: dict) -> None:
    message = {"jsonrpc": "2.0", **message}
    log("out", message)
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read() -> dict:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    log("in", message)
    return message


def db() -> sqlite3.Connection:
    HOME.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(HOME / "state.db", isolation_level=None)
    con.executescript(SCHEMA)
    return con


def write(session_id: str, role: str, content: str) -> None:
    con = db()
    try:
        con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                    (session_id, role, content, time.time()))
    finally:
        con.close()


def stored(session_id: str) -> bool:
    con = db()
    try:
        return con.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None
    finally:
        con.close()


def history(session_id: str) -> list[tuple[str, str]]:
    con = db()
    try:
        return [(str(r), str(c or "")) for r, c in con.execute(
            "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id", (session_id,))]
    finally:
        con.close()


def scenario() -> list:
    if SCENARIO and os.path.exists(SCENARIO):
        return json.loads(open(SCENARIO).read())
    return []


def prompt_index() -> int:
    """This prompt's place among every process's: each turn starts a process of its own."""
    if not LOG or not os.path.exists(LOG):
        return 0
    rows = [json.loads(line) for line in open(LOG, encoding="utf-8")]
    return sum(1 for r in rows if r["dir"] == "in" and r.get("method") == "session/prompt") - 1


def update(session_id: str, body: dict) -> None:
    send({"method": "session/update", "params": {"sessionId": session_id, "update": body}})


def run_prompt(request_id, session_id: str, prompt: list) -> None:
    global _checks
    if session_id in _memory:  # stored with its first prompt
        con = db()
        try:
            con.execute("INSERT INTO sessions (id, source, model, started_at, cwd) VALUES (?, 'acp', ?, ?, ?)",
                        (session_id, MODELS["currentModelId"], time.time(), _memory.pop(session_id)))
        finally:
            con.close()
    elif not stored(session_id):
        send({"id": request_id, "result": {"stopReason": "refusal"}})
        return
    write(session_id, "user", "\n".join(b.get("text", "") for b in prompt if b.get("type") == "text"))
    index = prompt_index()
    steps = scenario()[index] if index < len(scenario()) else []
    said: list[str] = []
    for step in steps:
        if "update" in step:
            body = step["update"]
            if body.get("sessionUpdate") == "agent_message_chunk":
                said.append(body["content"]["text"])
            update(session_id, body)
        elif "permission" in step:
            _checks += 1
            check = f"perm-check-{_checks}"
            send({"id": 900 + index, "method": "session/request_permission", "params": {
                "sessionId": session_id, "options": OPTIONS, "toolCall": {
                    "toolCallId": check, "title": step["permission"], "kind": "execute", "status": "pending",
                    "rawInput": {"command": step["permission"], "description": ""}}}})
            while True:
                answer = read()
                if "result" in answer:
                    break
            outcome = (answer["result"] or {}).get("outcome") or {}
            allowed = outcome.get("optionId", "").startswith("allow")
            update(session_id, {"sessionUpdate": "tool_call_update", "toolCallId": check,
                                "status": "completed" if allowed else "failed"})
        elif "run" in step:
            subprocess.run(step["run"], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        elif step.get("wait_cancel"):
            while read().get("method") != "session/cancel":
                pass
            write(session_id, "assistant", "".join(said))
            send({"id": request_id, "result": {"stopReason": "cancelled"}})
            return
        elif "error" in step:
            write(session_id, "assistant", f"Error: {step['error']}")
            send({"id": request_id, "error": {"code": -32603, "message": step["error"]}})
            return
    write(session_id, "assistant", "".join(said))
    send({"id": request_id, "result": {"stopReason": "end_turn", "usage": {
        "inputTokens": 1200, "outputTokens": 30, "cachedReadTokens": 800, "totalTokens": 1230}}})


def main() -> None:
    sessions = 0
    while True:
        message = read()
        method, request_id, params = message.get("method"), message.get("id"), message.get("params") or {}
        if request_id is None:
            continue
        if method == "initialize":
            send({"id": request_id, "result": {
                "protocolVersion": 1, "agentInfo": {"name": "hermes-agent", "version": "0.12.0"},
                "authMethods": [],
                "agentCapabilities": {"loadSession": True, "promptCapabilities": {
                    "image": not os.environ.get("FAKE_HERMES_NO_IMAGES")}}}})
        elif method == "session/new":
            sessions += 1
            session_id = f"20261129_120000_{os.getpid()}{sessions}"
            _memory[session_id] = str(params.get("cwd") or "")
            send({"id": request_id, "result": {"sessionId": session_id, "models": MODELS}})
        elif method == "session/load":
            session_id = str(params.get("sessionId") or "")
            if not stored(session_id):
                send({"id": request_id, "result": None})
                continue
            for role, content in history(session_id):  # before the answer, as Hermes streams it
                kind = "user_message_chunk" if role == "user" else "agent_message_chunk"
                update(session_id, {"sessionUpdate": kind, "content": {"type": "text", "text": f"old {content}"}})
            send({"id": request_id, "result": {"models": MODELS}})
        elif method == "session/prompt":
            run_prompt(request_id, str(params.get("sessionId") or ""), params.get("prompt") or [])
        else:
            send({"id": request_id, "result": {}})


if __name__ == "__main__":
    main()
