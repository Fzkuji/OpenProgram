"""Unit tests for Iteration 2 loading speed & cache invalidation optimizations."""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_project_settings_cache_returns_copies_and_invalidates_on_save(monkeypatch, tmp_path):
    from openprogram.state.store.project import project_store as ps

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    ps.clear_project_settings_cache()
    proj = ps.get_default_project()
    ps.save_project_settings(proj.id, {"permission_mode": "auto", "nested": {"k": 1}})

    first = ps.load_project_settings(proj.id)
    assert first["permission_mode"] == "auto"
    # Mutating returned dict must not corrupt the in-memory cache.
    first["nested"]["k"] = 999

    second = ps.load_project_settings(proj.id)
    assert second["nested"]["k"] == 1

    ps.save_project_settings(proj.id, {"permission_mode": "bypass"})
    third = ps.load_project_settings(proj.id)
    assert third["permission_mode"] == "bypass"
    ps.clear_project_settings_cache()


def test_agent_registry_cache_returns_copies_and_invalidates_on_update_and_delete(monkeypatch, tmp_path):
    from openprogram.runtime.agent_registry import manager

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    manager.clear_cache()

    created = manager.create("alpha", name="Alpha", model_id="m1")
    first = manager.get("alpha")
    assert first is not None and first.name == "Alpha"
    # Mutating returned object must not affect cached copy.
    first.name = "Mutated"

    second = manager.get("alpha")
    assert second is not None and second.name == "Alpha"

    updated = manager.update("alpha", {"name": "Alpha Two"}, expected_revision=created.revision)
    assert updated.name == "Alpha Two"
    assert manager.get("alpha").name == "Alpha Two"

    manager.delete("alpha")
    assert manager.get("alpha") is None
    manager.clear_cache()


def test_function_catalog_cache_reuses_entries_and_invalidates_on_clear(monkeypatch):
    from openprogram.interfaces.server import function_catalog as fc

    fc.clear_discover_cache()
    calls = 0

    def fake_iter():
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr("openprogram.programs._host.registry.iter_program_files", fake_iter)
    monkeypatch.setattr(fc, "_discover_package_functions", lambda seen: [{"name": "demo_fn", "category": "tool"}])

    first = fc._discover_functions()
    assert calls == 1
    first[0]["name"] = "mutated"

    second = fc._discover_functions()
    assert calls == 1  # cache hit
    assert second[0]["name"] == "demo_fn"

    fc.clear_discover_cache()
    third = fc._discover_functions()
    assert calls == 2
    assert third[0]["name"] == "demo_fn"


def test_session_loaded_embeds_agent_settings_matching_http_endpoint(monkeypatch, tmp_path):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes.execution import runtime as _runtime
    from openprogram.interfaces.server.websocket_actions.session.load import _session_loaded_data

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(_s, "_init_providers", lambda: None)
    monkeypatch.setattr(_s, "_get_thinking_config_for_model", lambda p, m: {"supported": False})
    _rm = _s.runtime_management
    monkeypatch.setattr(_rm, "_chat_provider", "openai")
    monkeypatch.setattr(_rm, "_chat_model", "gpt-5.4")
    monkeypatch.setattr(_rm, "_exec_provider", "openai")
    monkeypatch.setattr(_rm, "_exec_model", "gpt-5.4")
    monkeypatch.setattr(_rm, "_enabled_model_keys", lambda: {("openai", "gpt-5.4")})

    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    sid = "sess-embedded-settings"
    db.create_session(sid, "main", title="Test")
    conv = {"id": sid, "title": "Test", "provider_name": "openai"}
    with _s._sessions_lock:
        _s._sessions[sid] = conv
    try:
        data, _run_task, _refresh_ctx = _session_loaded_data(
            _s,
            {"request_id": "req-1"},
            conv,
            sid,
            {"turns": [], "window": None},
            None,
            False,
            None,
        )
        assert "agent_settings" in data
        assert "branches" in data
        assert "graph" not in data["branches"]
        embedded = data["agent_settings"]

        app = FastAPI()
        _runtime.register(app)
        client = TestClient(app)
        http_payload = client.get(f"/api/agent_settings?session_id={sid}").json()
        assert embedded["chat"]["provider"] == http_payload["chat"]["provider"]
        assert embedded["chat"]["model"] == http_payload["chat"]["model"]
        assert embedded["active_branch_id"] == http_payload["active_branch_id"]
        assert embedded["exec"] == http_payload["exec"]
    finally:
        with _s._sessions_lock:
            _s._sessions.pop(sid, None)


def test_build_branches_payload_skips_graph_for_single_branch(monkeypatch, tmp_path):
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.graph import branches as _branches
    from openprogram.state.store.session.graph import builder as _builder

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    db = default_db()
    sid = "sess-single-branch-fast"
    db.create_session(sid, "main", title="Branch Fast")
    db.append_message(sid, {"id": "u1", "role": "user", "content": "hello"})
    db.append_message(sid, {"id": "a1", "role": "assistant", "content": "hi", "predecessor": "u1"})

    def _boom(*args, **kwargs):
        raise AssertionError("build_session_graph should not run when include_graph=False on single branch")

    monkeypatch.setattr(_builder, "build_session_graph", _boom)
    payload = _branches.build_branches_payload(sid, include_graph=False)
    assert "graph" not in payload
    assert payload["active"] == "a1"
    assert payload["trunk_head"] == "a1"
    assert len(payload["branches"]) == 1


def test_one_session_loaded_frame_reuses_reads_and_the_next_sees_writes(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session.load import _session_loaded_data
    from openprogram.state.store import SessionStore
    from tests.support.store_costs import Work

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    work = Work(monkeypatch)
    db = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    sid = "frame"
    cmd = {"fields": ["title", "branches", "todos", "settings"]}
    frames = []

    def read():
        data, _, _ = _session_loaded_data(server, cmd, {"id": sid}, sid, {"turns": []}, None, False, None)
        frames.append(data)

    try:
        db.create_session(sid, "main", title="Before")
        db.ensure_branch_config(sid)
        read()
        first = work.of(read)[1]
        writer = SessionStore(tmp_path / "sessions")
        try:
            writer.update_session(sid, title="After", thinking_effort="high")
        finally:
            writer.close()
        second = work.of(read)[1]
        assert frames[1]["title"] == "Before"
        assert frames[2]["title"] == "After"
        assert frames[2]["settings"]["thinking_effort"] == "high"
        assert frames[2]["settings"]["resolved"]["values"]["thinking_effort"] == "high"
        assert all("branches" in frame for frame in frames)
        assert max(first, second) <= 70, (first, second)
    finally:
        db.close()
