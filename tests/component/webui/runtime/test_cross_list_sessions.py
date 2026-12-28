"""Tests that ``list_sessions_summary`` and ``GET /api/sessions/cross/list`` stay catalog-only."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes import sessions as sessions_routes
from openprogram.state.store.catalog import catalog as catalog_module
from openprogram.state.store.record import close_all
from openprogram.state.store.record.database import Database
from openprogram.state.store.session.session_store import SessionStore


def _make_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[SessionStore, dict[str, str]]:
    store = SessionStore(tmp_path / "state")
    dirs = {
        "home": str(tmp_path / "home-work"),
        "codex": str(tmp_path / "codex-repo"),
        "claude": str(tmp_path / "claude-repo"),
        "queued": str(tmp_path / "queued-work"),
    }
    store.create_session(
        "s_home",
        "main",
        title="Home Session",
        provider_override="openai",
        model_override="gpt-5",
    )
    store.update_session("s_home", work_dir=dirs["home"])
    store.append_message("s_home", {"id": "u1", "role": "user", "output": "hello home"})
    store.set_branch_name("s_home", "u1", "Refactor parser")

    store.create_session(
        "s_imported",
        "main",
        title="Codex Imported",
        harness="codex",
        provider_override="codex-harness",
        model_override="gpt-5.4",
        imported_from={"agent": "codex", "cwd": dirs["codex"]},
    )
    store.append_message("s_imported", {"id": "u2", "role": "user", "output": "hello codex"})

    store.create_session(
        "s_archived",
        "main",
        title="Archived Claude",
        harness="claude-code",
        provider_override="claude-code-harness",
        model_override="claude-opus-4-6",
        imported_from={"agent": "claude-code", "cwd": dirs["claude"]},
    )
    store.append_message("s_archived", {"id": "u3", "role": "user", "output": "hello claude"})
    store.set_archived("s_archived", True)

    store.create_session(
        "s_queued",
        "main",
        title="Queued Session",
    )
    store.update_session("s_queued", work_dir=dirs["queued"])
    store.append_message("s_queued", {"id": "u4", "role": "user", "output": "hello queued"})
    store.state_file("s_queued", "inbox.json").write_text(
        json.dumps({"version": 1, "entries": [{"id": "e1", "message": "ping"}]}),
        encoding="utf-8",
    )

    close_all()
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(sessions_routes, "_project_path_maps", lambda: ({}, {}, set()))
    monkeypatch.setattr(sessions_routes, "_nonterminal_sessions", lambda: set())
    return store, dirs


def test_list_sessions_summary_avoids_record_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, dirs = _make_store(tmp_path, monkeypatch)
    try:
        meta_calls: list[str] = []
        opened_records: list[str] = []

        orig_meta = store.get_session_meta
        orig_get = store.get_session
        orig_connect = Database._connect_once

        def track_meta(sid: str) -> Any:
            meta_calls.append(sid)
            return orig_meta(sid)

        def track_get(sid: str) -> Any:
            meta_calls.append(sid)
            return orig_get(sid)

        def track_connect(self: Database, mode: str) -> Any:
            if self.path.endswith("record.sqlite"):
                opened_records.append(self.path)
            return orig_connect(self, mode)

        monkeypatch.setattr(store, "get_session_meta", track_meta)
        monkeypatch.setattr(store, "get_session", track_get)
        monkeypatch.setattr(Database, "_connect_once", track_connect)

        # 1. Active list: home, imported, and queued sessions served from catalog without get_session_meta.
        active = sessions_routes.list_sessions_summary(store, scope="active")
        by_id = {row["id"]: row for row in active["sessions"]}
        assert set(by_id) == {"s_home", "s_imported", "s_queued"}
        assert by_id["s_home"]["harness"] == "openprogram"
        assert by_id["s_home"]["model"] == "openai/gpt-5"
        assert by_id["s_home"]["harness_model"] == "openprogram/openai/gpt-5"
        assert by_id["s_home"]["workdir"] == dirs["home"]
        assert by_id["s_home"]["queued"] == 0

        assert by_id["s_imported"]["harness"] == "codex"
        assert by_id["s_imported"]["model"] == "gpt-5.4"
        assert by_id["s_imported"]["harness_model"] == "codex/gpt-5.4"
        assert by_id["s_imported"]["workdir"] == dirs["codex"]
        assert by_id["s_imported"]["queued"] == 0

        assert by_id["s_queued"]["queued"] == 1
        assert meta_calls == []
        # Only the 1 session with open inbox.json may touch its record; none of the others.
        assert all("s_queued" in path for path in opened_records), opened_records

        # 2. Harness filter across all scopes: 0 meta calls, 0 record opens.
        opened_records.clear()
        codex_only = sessions_routes.list_sessions_summary(store, scope="all", harness="codex")
        assert [row["id"] for row in codex_only["sessions"]] == ["s_imported"]
        assert meta_calls == [] and opened_records == []

        # 3. Query filter matching branch name and imported cwd: 0 meta calls, 0 record opens.
        by_branch = sessions_routes.list_sessions_summary(store, scope="all", query="refactor parser")
        assert [row["id"] for row in by_branch["sessions"]] == ["s_home"]
        by_cwd = sessions_routes.list_sessions_summary(store, scope="all", query=dirs["claude"])
        assert [row["id"] for row in by_cwd["sessions"]] == ["s_archived"]
        assert meta_calls == [] and opened_records == []
    finally:
        store.close()
        close_all()


def test_list_sessions_summary_falls_back_only_for_older_catalog_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, dirs = _make_store(tmp_path, monkeypatch)
    try:
        # Downgrade only s_imported to an older catalog rule and strip its new fields in catalog.
        with store.catalog.write() as w:
            w.sql(
                "UPDATE conversation SET rule=?, more=? WHERE id='s_imported'",
                (catalog_module.RULE - 1, json.dumps({"origin": "codex"})),
            )

        meta_calls: list[str] = []
        orig_meta = store.get_session_meta
        monkeypatch.setattr(store, "get_session_meta", lambda sid: meta_calls.append(sid) or orig_meta(sid))

        payload = sessions_routes.list_sessions_summary(store, scope="active")
        by_id = {row["id"]: row for row in payload["sessions"]}
        assert meta_calls == ["s_imported"]
        assert by_id["s_imported"]["harness"] == "codex"
        assert by_id["s_imported"]["workdir"] == dirs["codex"]
        assert by_id["s_home"]["workdir"] == dirs["home"]
    finally:
        store.close()
        close_all()


def test_cross_list_http_route_serves_catalog_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, dirs = _make_store(tmp_path, monkeypatch)
    try:
        meta_calls: list[str] = []
        orig_meta = store.get_session_meta
        monkeypatch.setattr(store, "get_session_meta", lambda sid: meta_calls.append(sid) or orig_meta(sid))
        monkeypatch.setattr(sessions_routes, "_authorize_owner", lambda request, scope="chat:read": ({"role": "owner"}, None))

        app = FastAPI()
        sessions_routes.register(app)
        client = TestClient(app)

        resp = client.get("/api/sessions/cross/list", params={"scope": "all", "query": "Refactor parser"})
        assert resp.status_code == 200
        data = resp.json()
        assert [row["id"] for row in data["sessions"]] == ["s_home"]
        assert data["sessions"][0]["workdir"] == dirs["home"]
        assert meta_calls == []
    finally:
        store.close()
        close_all()


def test_list_sessions_summary_supports_mock_db_without_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions_routes, "_project_path_maps", lambda: ({}, {}, set()))
    monkeypatch.setattr(sessions_routes, "_nonterminal_sessions", lambda: set())
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.inbox.pending_count", lambda sid: 0)

    class _MockDb:
        def list_sessions(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return [{"id": "m1", "title": "Mock"}]

        def get_session_meta(self, sid: str) -> dict[str, Any]:
            return {
                "id": sid,
                "title": "Mock",
                "harness": "codex",
                "model_override": "o3",
                "work_dir": "/tmp/mock-dir",
            }

    payload = sessions_routes.list_sessions_summary(_MockDb(), scope="active", harness="codex")
    assert len(payload["sessions"]) == 1
    assert payload["sessions"][0]["harness"] == "codex"
    assert payload["sessions"][0]["workdir"] == "/tmp/mock-dir"
