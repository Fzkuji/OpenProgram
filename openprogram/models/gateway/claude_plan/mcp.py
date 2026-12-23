"""The stdio MCP server a Claude plan run's Claude Code starts for the caller's tools.

After yetone/magpie ``internal/tuitools/mcp.go`` (``RunMCP``) (MIT License,
Copyright (c) yetone). Run as a script by path, standard library only, so it
starts fast and imports nothing of OpenProgram's::

    python claude_plan_mcp.py <callback file> <tools file> [<listed file>]

The callback file holds the gateway's address for the run's tool calls (its
token in it, kept off the command line, which every user of the computer can
list). ``tools/list`` answers the tools file; a ``tools/call`` is handed back to
the gateway over HTTP and blocks there until the caller's next request brings
its result (``claude_plan.py``). For the interactive mode a third file is
written once Claude Code has listed the tools, which its first message waits
for (``claude_plan_tui.py``). It implements only the MCP methods Claude Code
needs. The callback is this computer's gateway, never through a proxy: Claude
Code hands down the ``*_PROXY`` it was given, and a call sent to a proxy never
reached the run (magpie #2440).
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.request


def _call_id() -> str:
    return "call_" + secrets.token_hex(12)


def run(callback: str, tools_path: str, listed: str = "") -> int:
    if not callback.startswith(("http://", "https://")):
        with open(callback, encoding="utf-8") as handle:
            callback = handle.read().strip()
    with open(tools_path, encoding="utf-8") as handle:
        tools = json.load(handle)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    out_lock = threading.Lock()

    def respond(value: dict) -> None:
        with out_lock:
            sys.stdout.write(json.dumps(value) + "\n")
            sys.stdout.flush()

    def handle(request: dict) -> None:
        result, error = None, None
        method = request.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": True}},
                      "serverInfo": {"name": "openprogram", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": tools}
            if listed and not os.path.exists(listed):
                with open(listed, "w", encoding="utf-8"):
                    pass
        elif method == "tools/call":
            params = request.get("params") or {}
            meta = params.get("_meta") or {}
            # Claude Code names the call it is making
            call_id = meta.get("claudecode/toolUseId") if isinstance(meta, dict) else None
            payload = json.dumps({"tool_call_id": call_id or _call_id(), "name": params.get("name") or "",
                                  "arguments": params.get("arguments") or {}}).encode("utf-8")
            sent = urllib.request.Request(callback, data=payload, method="POST",
                                          headers={"Content-Type": "application/json"})
            try:
                with opener.open(sent, timeout=None) as reply:
                    answer = json.loads(reply.read(32 << 20) or b"{}")
                result = {"content": answer.get("content") or [], "isError": bool(answer.get("is_error"))}
            except urllib.error.HTTPError as exc:
                error = {"code": -32000, "message": exc.read(4096).decode("utf-8", "replace") or str(exc)}
            except (OSError, ValueError) as exc:
                error = {"code": -32000, "message": str(exc)}
        else:
            error = {"code": -32601, "message": "method not found"}
        response = {"jsonrpc": "2.0", "id": request.get("id")}
        if error is not None:
            response["error"] = error
        else:
            response["result"] = result
        respond(response)

    # Requests are UTF-8 whatever the system's code page.
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        # notifications have no id and get no answer
        if not isinstance(request, dict) or request.get("id") is None:
            continue
        threading.Thread(target=handle, args=(request,), daemon=True).start()
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.stderr.write("the Claude plan MCP helper takes a callback file, a tools file and a listed file\n")
        sys.exit(2)
    sys.exit(run(*sys.argv[1:]))
