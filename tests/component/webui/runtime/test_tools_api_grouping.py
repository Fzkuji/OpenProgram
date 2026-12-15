"""Component test for /api/tools dynamic module grouping."""
from __future__ import annotations

from fastapi import FastAPI
from tests.support.owner_client import owner_client


def test_api_tools_dynamic_module_grouping():
    from openprogram.interfaces.server.routes.files.tree import register

    app = FastAPI()
    register(app)
    client = owner_client(app)
    resp = client.get("/api/tools")
    assert resp.status_code == 200
    by_name = {row["name"]: row["group"] for row in resp.json()}
    assert by_name["bash"] == "file"
    assert by_name["worktree_create"] == "worktree"
    assert by_name["memory_search"] == "memory"
    assert by_name["computer_use"] == "interaction"
    assert by_name["tool_search"] == "mcp"
