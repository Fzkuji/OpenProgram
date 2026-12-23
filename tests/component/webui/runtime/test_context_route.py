"""GET /api/sessions/{id}/context — 现算当前会话的 input token 分类分解。

mock default_db 返回一条带 tools_available（藏在 extra JSON 里）的分支，
断言端点解出工具集并算出 breakdown（分类 + per-tool）。
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from tests.support.conversations import HeldStore
from tests.support.owner_client import owner_client


class _FakeDB(HeldStore):
    def get_branch(self, session_id, head_id=None):
        return [
            {"role": "user", "content": "研究一下 X 主题", "extra": None},
            {
                "role": "llm",
                "content": "好的，我来研究",
                "extra": json.dumps({
                    "tool_calls": [],
                    "blocks": [],
                    "tools_available": ["bash", "read", "web_search"],
                    "system_prompt": "You are a research agent. Be thorough and cite sources.",
                }),
            },
        ]

    def get_session(self, session_id):
        return {"model": ""}


@pytest.fixture
def client(monkeypatch):
    import openprogram.runtime.context.session_database as _sdb
    monkeypatch.setattr(_sdb, "default_db", lambda: _FakeDB())

    app = FastAPI()
    from openprogram.interfaces.server.routes.files import tree as _tree
    _tree.register(app)
    return owner_client(app)


def test_context_endpoint_returns_breakdown(client):
    r = client.get("/api/sessions/s1/context")
    assert r.status_code == 200
    d = r.json()
    assert "error" not in d, d.get("error")
    # 工具集从 extra.tools_available 解出
    names = {t["name"] for t in d["tools"]}
    assert names == {"bash", "read", "web_search"}
    # 分类字段齐、总量为正
    assert d["messages"] > 0
    assert d["system_prompt"] > 0   # system 类真实值（存了原料，不再是假 0）
    assert d["input_used"] > 0
    assert d["session_id"] == "s1"


@pytest.mark.parametrize("url, query", [("/api/sessions/s1/context", {}), ("/api/context/draft", {"provider": "p", "model": "m"})])
def test_the_ring_reads_the_numbers_alone(client, url, query):
    whole = client.get(url, params=query).json()
    answer = client.get(url, params={**query, "figures": 1})
    assert whole["tools"] and len(answer.content) <= 1_024
    figures = answer.json()
    assert {"total_used", "window", "basis"} <= figures.keys() and "tools" not in figures
    assert figures == {name: whole[name] for name in figures}


def test_context_endpoint_uses_the_current_model_window(client, monkeypatch):
    from openprogram.interfaces.server import server as srv

    srv._sessions["s1"] = {
        "provider_name": "provider",
        "model_override": "large-model",
    }
    monkeypatch.setattr(
        srv,
        "_resolve_context_window",
        lambda provider, model: 1_000_000
        if (provider, model) == ("provider", "large-model") else 200_000,
    )
    try:
        response = client.get("/api/sessions/s1/context")
    finally:
        srv._sessions.pop("s1", None)

    assert response.status_code == 200
    assert response.json()["context_window"] == 1_000_000
    assert response.json()["window"] == 1_000_000
