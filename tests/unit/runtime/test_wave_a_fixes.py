"""Unit regression tests for Wave A fixes (OAuth refresh, LibreOffice thumb, RunTables compact, jobs prune)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace


def test_github_copilot_refresh_validates_token(monkeypatch):
    from openprogram.models.providers.oauth import github_copilot as gc
    from openprogram.models.providers.oauth.types import OAuthCredentials

    class DummyResp:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    def make_client(replies):
        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def get(self, url, headers=None):
                return replies.pop(0)

        return lambda _name: _Client()

    future_exp = int(time.time()) + 7200
    monkeypatch.setattr(gc, "safe_async_client", make_client([DummyResp(200, {"expires_at": future_exp})]))
    refreshed = asyncio.run(gc.refresh_github_copilot_token(OAuthCredentials(refresh="", access="tok", expires=0)))
    assert refreshed.access == "tok"
    assert refreshed.expires == future_exp * 1000

    monkeypatch.setattr(gc, "safe_async_client", make_client([DummyResp(401)]))
    try:
        asyncio.run(gc.refresh_github_copilot_token(OAuthCredentials(refresh="", access="bad", expires=0)))
    except RuntimeError as exc:
        assert "invalid or revoked" in str(exc)
    else:
        raise AssertionError("expected RuntimeError on 401")


def test_libreoffice_thumbnail_fallback(tmp_path, monkeypatch):
    from openprogram.interfaces.server.routes.files import file_thumbnail as ft

    doc = tmp_path / "deck.pptx"
    doc.write_bytes(b"pptx")

    monkeypatch.setattr(ft.shutil, "which", lambda cmd: "/usr/bin/soffice" if cmd == "soffice" else None)

    def fake_run(cmd, **_kwargs):
        outdir = cmd[cmd.index("--outdir") + 1]
        from pathlib import Path
        (Path(outdir) / "deck.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ft.subprocess, "run", fake_run)
    pic = ft._libreoffice_thumbnail(doc)  # noqa: SLF001
    assert pic is not None and pic[1] == "image/png"


def test_run_tables_compact_storage_prunes_deleted_sessions(tmp_path):
    from openprogram.runtime.execution.store import run_tables as rt

    log = rt.RunLogFiles(tmp_path / "runs")
    (tmp_path / "runs" / "sessions").mkdir(parents=True, exist_ok=True)
    # Keep s-live log on disk, leave s-gone missing so RunLogFiles.session_gone("s-gone") is True
    (tmp_path / "runs" / "sessions" / "s-live.jsonl").write_text("", encoding="utf-8")
    log.index_path.write_text(
        json.dumps({"e": "e1", "s": "s-live"}) + "\n"
        + json.dumps({"e": "e1", "s": "s-live"}) + "\n"
        + json.dumps({"e": "e2", "s": "s-gone"}) + "\n",
        encoding="utf-8",
    )
    tables = rt.RunTables(log)
    now = time.time()
    with tables.transaction() as handle:
        handle.insert("budget_scopes", {
            "budget_scope_id": "bs-gone", "scope_kind": "session",
            "session_id": "s-gone", "created_at": now,
        })
        handle.insert("budget_scopes", {
            "budget_scope_id": "bs-live", "scope_kind": "session",
            "session_id": "s-live", "created_at": now,
        })

    stats = tables.compact_storage()
    assert stats == {"index_pruned": 1, "budget_scopes_pruned": 1}
    assert tables._index == {"e1": "s-live"}  # noqa: SLF001
    assert tables.handle.get("budget_scopes", "bs-gone") is None
    assert tables.handle.get("budget_scopes", "bs-live") is not None


def test_jobs_store_prune_terminal_jobs_preserves_live():
    from openprogram.runtime.jobs import store

    jobs = {
        "run-1": {"id": "run-1", "status": "running", "updated_at": 1.0},
        "term-old": {"id": "term-old", "status": "completed", "updated_at": 10.0},
        "term-mid": {"id": "term-mid", "status": "errored", "updated_at": 20.0},
        "term-new": {"id": "term-new", "status": "cancelled", "updated_at": 30.0},
    }
    pruned = store._prune_terminal_jobs(jobs, limit=2)  # noqa: SLF001
    assert set(pruned) == {"run-1", "term-mid", "term-new"}
