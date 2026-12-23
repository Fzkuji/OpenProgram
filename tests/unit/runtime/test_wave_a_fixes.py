"""Unit regression tests for Wave A fixes (OAuth refresh, LibreOffice thumb, RunTables compact, jobs prune)."""
from __future__ import annotations

import asyncio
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


def test_the_global_file_loses_the_budgets_of_deleted_conversations_and_old_lines(tmp_path):
    from openprogram.runtime.execution.store import run_tables as rt

    records = rt.RunRecords(tmp_path / "runs")
    tables = rt.RunTables(records)
    now = time.time()
    records.sessions.create_session("s-gone", "main")
    records.sessions.delete_session("s-gone")
    for used in range(3):
        with tables.transaction() as handle:
            for name in ("gone", "live"):
                handle.insert("budget_scopes", {
                    "budget_scope_id": f"bs-{name}", "scope_kind": "session",
                    "session_id": f"s-{name}", "created_at": now, "turns_used": used,
                }, on_conflict="replace")

    assert tables.compact_global() == 5
    assert len(records.global_path.read_text(encoding="utf-8").splitlines()) == 1
    for found in (tables, rt.RunTables(records)):
        assert found.handle.get("budget_scopes", "bs-gone") is None
        assert found.handle.get("budget_scopes", "bs-live")["turns_used"] == 2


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
