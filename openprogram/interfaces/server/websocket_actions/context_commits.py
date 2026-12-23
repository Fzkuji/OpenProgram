"""What the model was sent for each round, for the right dock's ``Context`` tab.

Both answers are read from the conversation's record
(``runtime.context.past_requests``): the list names the newest requests, the
detail puts one of them together. Each request also carries
``turn_group_id``: requests behind the same fork of the conversation share it,
and the tab shows them as one row with a switcher.
"""
from __future__ import annotations

import json


async def handle_list_commits(ws, cmd: dict):
    session_id = cmd.get("session_id")
    requests: list[dict] = []
    err: str | None = None
    try:
        def collect() -> None:
            from openprogram.runtime.context.past_requests import fork_groups, past_requests
            from openprogram.runtime.context.session_database import default_db
            pair = default_db()._open(session_id)
            if pair is None:
                return
            found = past_requests(pair[1])
            groups = fork_groups(pair[1], dict.fromkeys(request["head_node_id"] for request in found))
            requests.extend({**request, "turn_group_id": groups[request["head_node_id"]]} for request in found)

        if session_id:
            # In the conversation's lane, off the event loop.
            from openprogram.state.store.session.conversation_work import run_for_conversation
            await run_for_conversation(session_id, collect)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    await ws.send_text(json.dumps({
        "type": "context_commits_list",
        "data": {
            "session_id": session_id,
            "commits": requests,
            "error": err,
        },
    }, default=str))


async def handle_get_commit_detail(ws, cmd: dict):
    session_id, request_id = cmd.get("session_id"), cmd.get("commit_id")
    payload: dict = {"id": request_id, "session_id": session_id, "error": None, "items": []}

    def collect() -> None:
        from openprogram.runtime.context.past_requests import request_items
        from openprogram.runtime.context.session_database import default_db
        pair = default_db()._open(session_id)
        items = None if pair is None else request_items(pair[1], request_id)
        if items is None:
            payload["error"] = f"request {request_id!r} not found"
        else:
            payload["items"] = items

    try:
        if not session_id or not request_id:
            payload["error"] = "session_id and commit_id required"
        else:
            from openprogram.state.store.session.conversation_work import run_for_conversation
            await run_for_conversation(session_id, collect)
    except Exception as e:
        payload["error"] = f"{type(e).__name__}: {e}"
    await ws.send_text(json.dumps({
        "type": "context_commit_detail",
        "data": payload,
    }, default=str))


ACTIONS = {
    "list_context_commits": handle_list_commits,
    "get_context_commit_detail": handle_get_commit_detail,
}
