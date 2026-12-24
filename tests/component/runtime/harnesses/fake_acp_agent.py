"""A stand-in for any agent's ACP server (JSON-RPC 2.0 lines on stdio).

``FAKE_ACP_SCRIPT`` names a JSON file with what this agent offers and does:

* ``capabilities``: its ``agentCapabilities``; ``auth``: its ``authMethods``;
* ``signed_in``: ``false`` answers ``auth_required`` until ``authenticate``;
* ``session``: what ``session/new``, ``session/load`` and ``session/resume`` answer beside the id;
* ``status``: what ``auth/status`` answers;
* ``saved``: the sessions ``session/list`` lists, each with the ``updates`` a load replays;
* ``efforts``: thinking levels by model, offered as an option of the current model;
* ``prompts``: one list of steps per ``session/prompt``, counted across processes:
  ``{"update": {...}}``, ``{"permission": {"toolCall", "options"}}`` (asks and waits),
  ``{"wait_cancel": true}``, ``{"error": "<message>"}`` and
  ``{"tool": {"name", "arguments"}}``, a call of the first MCP server the session was given.

``FAKE_ACP_LOG`` gets every line read and written, with the arguments and ``XAI_API_KEY``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

LOG = os.environ["FAKE_ACP_LOG"]
with open(os.environ["FAKE_ACP_SCRIPT"], encoding="utf-8") as _handle:
    SCRIPT = json.load(_handle)
state = {"signed_in": SCRIPT.get("signed_in", True), "model": None, "effort": "default"}


def log(direction: str, message: dict) -> None:
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"dir": direction, "argv": sys.argv[1:], "extra": os.environ.get("EXTRA"),
                                 **message}) + "\n")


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


def offer() -> dict:
    session = json.loads(json.dumps(SCRIPT.get("session") or {}))
    options = session.get("configOptions") or []
    for option in options:
        if option.get("category") == "model":
            state["model"] = state["model"] or option["currentValue"]
            option["currentValue"] = state["model"]
    levels = (SCRIPT.get("efforts") or {}).get(state["model"])
    if levels:
        options.append({"id": "effort", "name": "Effort", "category": "thought_level", "type": "select",
                        "currentValue": state["effort"],
                        "options": [{"value": level, "name": level} for level in ["default", *levels]]})
    return session


def prompt_index() -> int:
    with open(LOG, encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle]
    return sum(1 for row in rows if row["dir"] == "in" and row.get("method") == "session/prompt") - 1


def call_tool(call: dict) -> None:
    """Start the session's MCP server on stdio as an agent does, and call one of its tools."""
    server = state["servers"][0]
    process = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               env={**os.environ, **{row["name"]: row["value"] for row in server["env"]}})
    assert process.stdin is not None and process.stdout is not None

    def ask(number: int, method: str, params: dict) -> dict:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}).encode()
                            + b"\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    ask(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake"}})
    process.stdin.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
    tools = ask(2, "tools/list", {})
    log("mcp", {"tools": tools, "answer": ask(3, "tools/call", call)})
    process.stdin.close()
    process.wait(timeout=20)


def run_prompt(request_id, session_id: str) -> None:
    index = prompt_index()
    prompts = SCRIPT.get("prompts") or []
    for step in prompts[index] if index < len(prompts) else []:
        if "update" in step:
            send({"method": "session/update", "params": {"sessionId": session_id, "update": step["update"]}})
        elif "permission" in step:
            send({"id": 900, "method": "session/request_permission",
                  "params": {"sessionId": session_id, **step["permission"]}})
            while "result" not in read():
                pass
        elif "tool" in step:
            call_tool(step["tool"])
        elif step.get("wait_cancel"):
            while read().get("method") != "session/cancel":
                pass
            send({"id": request_id, "result": {"stopReason": "cancelled"}})
            return
        elif "error" in step:
            send({"id": request_id, "error": {"code": -32603, "message": step["error"]}})
            return
    send({"id": request_id, "result": {"stopReason": "end_turn"}})


def main() -> None:
    if sys.argv[1:3] == ["session", "delete"]:
        log("run", {})
        return
    count = 0
    while True:
        message = read()
        method, request_id, params = message.get("method"), message.get("id"), message.get("params") or {}
        if request_id is None or method is None:
            continue
        if method == "initialize":
            send({"id": request_id, "result": {
                "protocolVersion": 1, "agentInfo": {"name": "fake", "version": "1.2.3"},
                "authMethods": SCRIPT.get("auth") or [],
                "agentCapabilities": SCRIPT.get("capabilities") or {}}})
        elif method == "authenticate":
            state["signed_in"] = True
            send({"id": request_id, "result": {}})
        elif method == "auth/status":
            send({"id": request_id, "result": {"state": SCRIPT["status"]}})
        elif method == "session/list":
            send({"id": request_id, "result": {"sessions": [
                {k: v for k, v in row.items() if k != "updates"} for row in SCRIPT.get("saved") or []]}})
        elif method == "session/delete":
            send({"id": request_id, "result": {}})
        elif not state["signed_in"]:
            send({"id": request_id, "error": {"code": -32000, "message": "Authentication required"}})
        elif method == "session/new":
            count += 1
            state["servers"] = params.get("mcpServers") or []
            send({"id": request_id, "result": {"sessionId": f"a-{os.getpid()}-{count}", **offer()}})
        elif method in ("session/load", "session/resume"):
            state["servers"] = params.get("mcpServers") or []
            saved = next((row for row in SCRIPT.get("saved") or [] if row["sessionId"] == params["sessionId"]), None)
            if saved:
                for update in saved["updates"]:
                    send({"method": "session/update", "params": {"sessionId": params["sessionId"], "update": update}})
            elif method == "session/load":
                send({"method": "session/update", "params": {"sessionId": params["sessionId"], "update": {
                    "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "old answer"}}}})
            send({"id": request_id, "result": offer()})
        elif method == "session/set_config_option":
            state["model" if params["configId"] == "model" else "effort"] = params["value"]
            send({"id": request_id, "result": {"configOptions": offer().get("configOptions") or []}})
        elif method == "session/set_model":
            state["model"] = params["modelId"]
            send({"id": request_id, "result": {}})
        elif method == "session/prompt":
            run_prompt(request_id, params["sessionId"])
        else:
            send({"id": request_id, "error": {"code": -32601, "message": f"unknown method {method}"}})


if __name__ == "__main__":
    main()
