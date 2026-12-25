"""The session control wire identifies a direct caller, never a broadcast."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.websocket_actions import branch, machines, project, worktree
from openprogram.state.worktree import manager
from openprogram.state.worktree.types import WorktreeStatus


class Socket:
    def __init__(self):
        self.frames = []

    async def send_text(self, text):
        self.frames.append(json.loads(text))


@pytest.mark.parametrize(("handler", "response", "args"), [
    (machines.handle_list_machines, "machines", {}),
    (project.handle_list_projects, "projects_list", {}),
    (project.handle_move_session_to_project, "session_moved", {"session_id": "s"}),
    (branch.handle_list_branches, "branches_list", {"include_graph": False}),
    (branch.handle_checkout_branch, "branch_checked_out", {"session_id": "s"}),
    (branch.handle_rename_branch, "branch_renamed", {}),
    (branch.handle_auto_name_branch, "branch_renamed", {}),
    (branch.handle_delete_branch, "branch_deleted", {}),
    (worktree.handle_list_worktrees, "worktrees_list", {"session_id": "s"}),
    (worktree.handle_keep_worktree, "keep_worktree_result", {}),
    (worktree.handle_merge_worktree, "merge_worktree_result", {}),
    (worktree.handle_discard_worktree, "discard_worktree_result", {}),
    (worktree.handle_keep_worktree, "keep_worktree_result", {"worktree_id": "wt"}),
    (worktree.handle_merge_worktree, "merge_worktree_result", {"worktree_id": "wt"}),
    (worktree.handle_discard_worktree, "discard_worktree_result", {"worktree_id": "wt"}),
])
def test_direct_reply_is_scoped_without_changing_anonymous_shape(monkeypatch, handler, response, args):
    monkeypatch.setattr(machines, "_snapshot", lambda: {"items": []})
    monkeypatch.setattr(project, "_projects_snapshot", lambda *a, **kw: {"status": "error", "projects": None})
    fake = SimpleNamespace(
        list_worktrees=lambda **kw: [],
        keep_worktree=lambda wid: SimpleNamespace(status=WorktreeStatus.KEPT),
        merge_worktree=lambda wid, **kw: SimpleNamespace(status=WorktreeStatus.MERGED, results=[], results_at=None, results_in_trash=[]),
        discard_worktree=lambda wid, **kw: SimpleNamespace(status=WorktreeStatus.DISCARDED, results=[], results_at=None, results_in_trash=[]),
    )
    monkeypatch.setattr(manager, "get_manager", lambda: fake)

    action = handler.__name__.removeprefix("handle_")

    def send(**fields):
        socket = Socket()
        asyncio.run(handler(socket, {"action": action, **args, **fields}))
        (frame,) = socket.frames
        assert frame["type"] == response
        return frame["data"]

    legacy = send()
    assert "request_id" not in legacy
    assert send(request_id="broken\nid") == legacy
    identified = {**legacy, "request_id": "op-01", "action": action}
    assert send(request_id="op-01") == identified
    assert send(request_id="op-01", action="not_the_handler") == identified


def test_move_followup_list_is_not_the_request_receipt(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.session import listing

    monkeypatch.setattr(project, "_move_session_to_project", lambda *a: (True, None, "p1", "node"))
    monkeypatch.setattr(project, "_projects_changed", lambda *a: None)
    monkeypatch.setattr(listing, "broadcast_session_upsert", lambda *a: None)
    monkeypatch.setattr(project, "_projects_snapshot", lambda *a, **kw: {"status": "ready", "projects": []})
    monkeypatch.setattr(project, "_claim_reconcile", lambda: None)
    ws = Socket()
    asyncio.run(project.handle_move_session_to_project(ws, {
        "action": "move_session_to_project", "session_id": "s", "project_id": "p2", "request_id": "op-02",
    }))
    moved, projects = ws.frames
    assert moved["type"] == "session_moved"
    assert moved["data"]["action"] == "move_session_to_project"
    assert moved["data"]["ok"] and moved["data"]["request_id"] == "op-02"
    assert projects == {"type": "projects_list", "data": {"session_id": "s", "status": "ready", "projects": []}}


@pytest.mark.parametrize("action", ["rename_branch", "auto_name_branch", "delete_branch"])
@pytest.mark.parametrize(("fields", "active", "expected_head"), [
    ({"expected_branch_id": "left"}, "right", None),
    ({"expected_branch_id": "left"}, None, None),
    ({"expected_branch_id": None}, None, None),
    ({"expected_branch_id": "left"}, "left", "first"),
    ({"expected_branch_id": "left", "head_msg_id": "explicit"}, "right", "explicit"),
    ({}, "right", "first"),
])
def test_branch_control_resolves_one_selected_head(monkeypatch, action, fields, active, expected_head):
    from openprogram.runtime.context import session_database

    reads = []
    targets = []

    def read(sid):
        reads.append(sid)
        if len(reads) == 1:
            return {"active_branch_id": active, "head_id": "first"}
        return {"active_branch_id": "different", "head_id": "later"}

    def target(sid, head, *args, **kwargs):
        targets.append((sid, head))
        # Stop before title generation or acquiring a branch deletion lease.
        if action != "rename_branch":
            raise ValueError("target recorded")

    db = SimpleNamespace(get_session=read, set_branch_name=target, get_branch=target, branch_tail=target)
    monkeypatch.setattr(session_database, "default_db", lambda: db)
    ws = Socket()
    asyncio.run(getattr(branch, f"handle_{action}")(ws, {
        "action": action, "session_id": "s", "request_id": "control", "name": "Branch", **fields,
    }))
    (frame,) = ws.frames
    data = frame["data"]
    assert data["request_id"] == "control" and data["action"] == action
    assert reads == ([] if "head_msg_id" in fields else ["s"])
    if expected_head is None:
        assert not targets
        assert data["ok"] is False and "branch" in data["error"].lower()
    else:
        assert targets == [("s", expected_head)]
        assert data["head_msg_id"] == expected_head
        if action == "rename_branch":
            assert data["ok"] is True
