"""Cross-stream end-to-end integration tests for Memory vNext.

Verifies the seams between:
- arch-cleaner (`_io.py`, `block_views.py`/`workspace.py` `core-pins.json` sync,
  bounded `writer-slot-00..63.lock` pool)
- pipeline-engineer (`core_pins.py`, `derived_views.py` stripped Core budget,
  `inspect.py` `explain=True` + CJK bypass, `recall_usage.py` core exemption,
  `writer_status.py` `wait_s`, `writing.py`)
- ux-tools-engineer (`routes/settings/memory.py`, `cli/commands/maintenance/memory.py`,
  `programs/tools/knowledge/memory/memory.py`, `search_sessions.py`)
"""
from __future__ import annotations

import json
import os
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch, chats):
    import openprogram.state.paths as paths
    from openprogram.state.memory import store
    from openprogram.state.memory.retrieval import inspect as mem_inspect

    mem_inspect._clear_search_index_cache_for_tests()
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    root = store.ensure()
    chats.say("s1", "m1", "initial user message for citations")
    yield tmp_path, root
    mem_inspect._clear_search_index_cache_for_tests()


def _make_client():
    from openprogram.interfaces.server.routes.settings import memory as routes

    app = FastAPI()
    routes.register(app)
    return TestClient(app)


def test_e2e_core_pin_survives_staged_topic_commit_and_stripped_budget(
    isolated_env, monkeypatch,
):
    """(a) POST /api/memory/core/pin survives a subsequent staged Topic commit
    with core-pins.json sync and stripped-token Core budget."""
    _tmp_path, root = isolated_env
    from openprogram.state.memory.management import MemoryWorkspace
    from openprogram.state.memory.management.config import MemoryConfig
    from openprogram.state.memory.runtime import core_pins, memory_guide
    from openprogram.state.memory.workspace_layout import runtime_dir

    # Tight stripped-token budget so only ~2 of 3 paragraphs fit; heavy footnotes
    # ensure stripped budget is used rather than raw footnote tokens.
    tight_cfg = MemoryConfig(core_max_tokens=36)
    monkeypatch.setattr(
        "openprogram.state.memory.management.config.load_memory_config",
        lambda: tight_cfg,
    )

    core_doc = (
        "# Core\n\n"
        "First standing preference: always format architecture RFCs with numbered trade-offs and explicit rollback criteria.[^e-1111111111] ^core0001\n\n"
        "Second standing preference: summarize every pull request diff with risk level and test coverage counts.[^e-2222222222] ^core0002\n\n"
        "Third pinned rule: respond in plain concise prose without emojis and keep links clickable.[^e-3333333333] ^core0003\n\n"
        "[^e-1111111111]: Time: `2026-03-01`; Sources: [architecture rfc convention](/s/s1#m1)\n"
        "[^e-2222222222]: Time: `2026-03-02`; Sources: [pull request summary format](/s/s1#m1)\n"
        "[^e-3333333333]: Time: `2026-03-03`; Sources: [plain prose preference](/s/s1#m1)\n"
    )
    client = _make_client()
    put_res = client.put("/api/memory/core", json={"content": core_doc})
    assert put_res.status_code == 200, put_res.text

    before_pin = client.get("/api/memory/core").json()
    assert before_pin["master_raw_tokens"] > before_pin["master_tokens"]
    assert len(before_pin["core_blocks"]) == 3
    target_id = before_pin["core_blocks"][2]["memory_id"]
    assert target_id in before_pin["dropped_blocks"]

    # Pin the 3rd block via HTTP route.
    pin_res = client.post(
        "/api/memory/core/pin", json={"block_id": target_id, "pinned": True},
    )
    assert pin_res.status_code == 200, pin_res.text
    pin_body = pin_res.json()
    assert pin_body["pinned_blocks"] == [target_id]
    assert target_id not in pin_body["dropped_blocks"]
    assert pin_body["rendered_tokens"] <= tight_cfg.core_max_tokens

    pins_file = runtime_dir(root) / "core-pins.json"
    assert pins_file.is_file()
    if os.name != "nt":
        assert (pins_file.stat().st_mode & 0o777) == 0o600

    # Now perform a subsequent staged Topic write commit through MemoryWorkspace.
    with closing(MemoryWorkspace(root, config=tight_cfg)) as ws:
        tx = ws.update(
            memory_changes=[{
                "op": "create_record",
                "content": "Staging deployment runs in Frankfurt on Postgres 17.",
                "time": "2026-03-10",
                "sources": [{"source": "/s/s1#m1", "label": "deploy"}],
                "destination": {
                    "topic_path": "topics/deploy.md",
                    "headings": ["Deploy"],
                    "position": "end",
                },
            }],
            commit_message="memory: add deploy note",
            git_commit="on",
        )
    assert tx.memory_committed is True

    # Pin and rendered core selection must survive the staged commit untouched.
    assert core_pins.load_pinned(root) == [target_id]
    _map_part, rendered_core = memory_guide.split(
        (root / "MEMORY.md").read_text(encoding="utf-8")
    )
    assert f"^{target_id}" in rendered_core
    after_commit = client.get("/api/memory/core").json()
    assert after_commit["pinned_blocks"] == [target_id]
    block3 = next(b for b in after_commit["core_blocks"] if b["memory_id"] == target_id)
    assert block3["pinned"] is True
    assert block3["kept"] is True


def test_e2e_recall_explain_hybrid_cjk_bypass_and_filtered_out(
    isolated_env, monkeypatch,
):
    """(b) POST /api/memory/recall (explain=true) returns calibrated hybrid /
    CJK-bypassed scores and filtered_out reasons."""
    _tmp_path, root = isolated_env
    from openprogram.state.memory.retrieval import embedding_model, inspect as mem_inspect

    (root / "topics" / "deploy.md").write_text(
        "# Deploy\n\n"
        "Production billing API runs in Frankfurt on Postgres 17 with daily snapshots.[^e-1111111111] ^dep00001\n\n"
        "Weekend coffee notes mention Frankfurt airport lounge briefly.[^e-1111111111] ^dep00002\n\n"
        "[^e-1111111111]: Time: `2026-03-01`; Sources: [deploy](/s/s1#m1)\n",
        encoding="utf-8",
    )
    (root / "topics" / "zh_prefs.md").write_text(
        "# 偏好设置\n\n"
        "用户偏好在代码评审时使用简洁的中文列表并附带测试命令。[^e-2222222222] ^zh000001\n\n"
        "[^e-2222222222]: Time: `2026-03-02`; Sources: [偏好](/s/s1#m1)\n",
        encoding="utf-8",
    )

    client = _make_client()

    # 1. BM25 explain mode: separates high-coverage hit from low-coverage candidate.
    res_bm25 = client.post("/api/memory/recall", json={
        "query": "Frankfurt Postgres 17 billing snapshots",
        "method": "bm25",
        "top_k": 5,
        "explain": True,
    })
    assert res_bm25.status_code == 200, res_bm25.text
    bm25_data = res_bm25.json()
    assert bm25_data["resolved_method"] == "bm25"
    assert any(
        str(h["event_id"]).startswith("dep00001") and h["passed_recall"] is True
        for h in bm25_data["results"]
    )
    assert any(
        str(h["event_id"]).startswith("dep00002")
        and h["passed_recall"] is False
        and bool(h["filter_reason"])
        for h in bm25_data["filtered_out"]
    )

    # 2. English-only encoder + CJK query on method="hybrid" -> cjk_bypassed=True!
    en_spec = embedding_model.resolve_model_spec("all-minilm")
    monkeypatch.setattr(embedding_model, "resolve_model_spec", lambda configured=None: en_spec)
    monkeypatch.setattr(mem_inspect, "embedding_is_available", lambda: True)

    res_cjk = client.post("/api/memory/recall", json={
        "query": "代码评审中文列表",
        "method": "hybrid",
        "top_k": 5,
        "explain": True,
    })
    assert res_cjk.status_code == 200, res_cjk.text
    cjk_data = res_cjk.json()
    assert cjk_data["cjk_bypassed"] is True
    assert cjk_data["resolved_method"] == "bm25"
    assert cjk_data["multilingual"] is False
    assert any(str(h["event_id"]).startswith("zh000001") for h in cjk_data["results"])

    # 3. Calibrated hybrid mode with embedding channel returning strong + weak hits.
    def fake_embedding_search(
        _root, _query, _top_k, _prefix, _dfrom, _dto, _wait,
    ):
        return [
            {
                "event_id": "dep00001:1",
                "path": "topics/deploy.md",
                "content": "Production billing API runs in Frankfurt on Postgres 17 with daily snapshots.",
                "similarity": 0.78,
                "score": 0.78,
            },
            {
                "event_id": "dep00002:1",
                "path": "topics/deploy.md",
                "content": "Weekend coffee notes mention Frankfurt airport lounge briefly.",
                "similarity": 0.21,
                "score": 0.21,
            },
        ]

    monkeypatch.setattr(mem_inspect, "_embedding_search", fake_embedding_search)
    res_hybrid = client.post("/api/memory/recall", json={
        "query": "production database region",
        "method": "hybrid",
        "top_k": 5,
        "explain": True,
    })
    assert res_hybrid.status_code == 200, res_hybrid.text
    hyb = res_hybrid.json()
    assert hyb["resolved_method"] == "hybrid"
    assert hyb["cjk_bypassed"] is False
    assert any(
        str(h["event_id"]).startswith("dep00001")
        and "embedding" in (h.get("matched_by") or [])
        and h["passed_recall"] is True
        for h in hyb["results"]
    )
    assert any(
        str(h["event_id"]).startswith("dep00002")
        and h["passed_recall"] is False
        and "low_similarity" in str(h.get("filter_reason") or "")
        for h in hyb["filtered_out"]
    )


def test_e2e_memory_get_updates_recall_usage_while_core_exempt_from_stale(
    isolated_env, monkeypatch,
):
    """(c) memory_get updates recall_usage citations while topics/core.md
    remains strictly exempt from stale_blocks."""
    _tmp_path, root = isolated_env
    from openprogram.programs.tools.knowledge.memory import memory as mem_tool
    from openprogram.state.memory.runtime import recall_usage
    from openprogram.state.memory.workspace_layout import runtime_dir

    (root / "topics" / "core.md").write_text(
        "# Core\n\n"
        "Never skip verification checks before merging.[^e-1111111111] ^corerul1\n\n"
        "[^e-1111111111]: Time: `2024-01-01`; Sources: [rule](/s/s1#m1)\n",
        encoding="utf-8",
    )
    (root / "topics" / "legacy.md").write_text(
        "# Legacy\n\n"
        "Old staging cluster used Redis 5 in Dublin.[^e-2222222222] ^oldblk01\n\n"
        "[^e-2222222222]: Time: `2024-01-01`; Sources: [old](/s/s1#m1)\n",
        encoding="utf-8",
    )
    (root / "topics" / "active.md").write_text(
        "# Active\n\n"
        "Current billing worker runs in Frankfurt.[^e-3333333333] ^actblk01\n\n"
        "[^e-3333333333]: Time: `2026-03-01`; Sources: [active](/s/s1#m1)\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(mem_tool, "_turn", lambda: ("s1", "m1"))
    out = mem_tool.memory_get(path="topics/active.md#^actblk01")
    assert "Current billing worker runs in Frankfurt" in out

    usage = recall_usage.load(root)
    assert usage["blocks"]["actblk01"]["citations"] == 1
    assert usage["blocks"]["actblk01"]["topic"] == "topics/active.md"
    usage_file = runtime_dir(root) / recall_usage.USAGE_FILE
    if os.name != "nt":
        assert (usage_file.stat().st_mode & 0o777) == 0o600

    # Uses have been counted for longer than a block may go unused.
    long_ago = datetime.now(timezone.utc) - timedelta(days=recall_usage.STALE_DAYS + 10)
    recall_usage.record_recalls(root, [("gone0001", "topics/gone.md")], now=long_ago)
    classified = recall_usage.classify_usage(root)
    stale_ids = {item["memory_id"] for item in classified["stale_blocks"]}
    assert "oldblk01" in stale_ids
    assert "corerul1" not in stale_ids


def test_e2e_doctor_fix_cleans_legacy_lock_and_facts_db_preserves_slot_lock(
    isolated_env, capsys,
):
    """(d) openprogram memory doctor --fix cleans legacy writer-old.lock +
    leftover facts.db while leaving writer-slot-00.lock untouched."""
    tmp_path, root = isolated_env
    from openprogram.interfaces.cli.commands.maintenance import memory as cli_mem
    from openprogram.state.memory.management.transaction import session_write_lock
    from openprogram.state.memory.workspace_layout import runtime_dir

    rdir = runtime_dir(root)
    rdir.mkdir(parents=True, exist_ok=True)

    # Exercise real session_write_lock so a bounded slot lock exists alongside writer-slot-00.lock.
    with session_write_lock(root, "sess-slot-check"):
        pass
    slot_locks = list(rdir.glob("writer-slot-*.lock"))
    assert slot_locks
    slot_00 = rdir / "writer-slot-00.lock"
    slot_00.touch()
    if os.name != "nt":
        slot_00.chmod(0o600)

    legacy_lock = rdir / "writer-old.lock"
    legacy_lock.write_text("", encoding="utf-8")
    ws_facts = root / "facts.db"
    ws_facts.write_bytes(b"SQLite format 3\x00")
    legacy_facts = tmp_path / "memory" / "facts.db"
    legacy_facts.parent.mkdir(parents=True, exist_ok=True)
    legacy_facts.write_bytes(b"SQLite format 3\x00")

    rc = cli_mem.cmd_doctor(SimpleNamespace(project=None, all=False, fix=True, json=True))
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert not legacy_lock.exists()
    assert not ws_facts.exists()
    assert not legacy_facts.exists()
    assert slot_00.exists()
    assert all(p.exists() for p in slot_locks)
    assert any("writer-*.lock" in item for item in report["workspaces"][0]["fixed"])
    assert any("facts.db" in item for item in report["workspaces"][0]["fixed"])
    assert report["global_fixed"]


def test_e2e_search_sessions_and_memory_search(isolated_env, monkeypatch):
    """(e) search_sessions + memory_search work together."""
    tmp_path, root = isolated_env
    from openprogram.programs.tools.knowledge import search_sessions as search_mod
    from openprogram.programs.tools.knowledge.memory import memory as mem_tool
    from openprogram.state.store import SessionStore

    (root / "topics" / "infra.md").write_text(
        "# Infra\n\n"
        "Kubernetes ingress uses Envoy Gateway in us-east-1.[^e-1111111111] ^inf00001\n\n"
        "[^e-1111111111]: Time: `2026-03-05`; Sources: [infra](/s/s1#m1)\n",
        encoding="utf-8",
    )

    session_db = SessionStore(tmp_path / "sessions-git")
    session_db.create_session("sess-ingress", agent_id="a", title="Envoy ingress rollout")
    now = time.time()
    session_db.append_message("sess-ingress", {
        "id": "u1",
        "role": "user",
        "content": "Let's switch ingress traffic to Envoy Gateway next week.",
        "predecessor": None,
        "timestamp": now,
    })
    session_db.append_message("sess-ingress", {
        "id": "a1",
        "role": "assistant",
        "content": "Envoy Gateway migration plan is ready.",
        "predecessor": "u1",
        "timestamp": now + 1,
    })

    monkeypatch.setattr(search_mod, "_load_projects", lambda: [])
    monkeypatch.setattr(search_mod, "_caller_restricted_session", lambda: None)
    monkeypatch.setattr(mem_tool, "_turn", lambda: ("sess-ingress", "u1"))

    sess_out = search_mod._search_sessions_impl("Envoy Gateway", store=session_db)
    assert "sess-ingress" in sess_out
    assert "Envoy ingress rollout" in sess_out

    mem_out = mem_tool.memory_search("Envoy Gateway")
    assert "topics/infra.md#^inf00001" in mem_out
    assert "Envoy Gateway" in mem_out


def test_e2e_flush_and_cold_status_cross_stream_seams(
    isolated_env, monkeypatch, capsys,
):
    """(f) POST /api/memory/flush, CLI flush, and cold CLI status integrate
    cleanly with real writing.write() signature and writer_status wait_s."""
    tmp_path, root = isolated_env
    from openprogram.interfaces.cli.commands.maintenance import memory as cli_mem
    from openprogram.state.memory import project_layer
    from openprogram.state.memory.runtime import writer_status
    from openprogram.state.store.project import project_store

    # Verify POST /api/memory/flush?project=<id> resets active_root before writing.write().
    proj_root = (tmp_path / "projects" / "proj-z" / "memory").resolve()
    (proj_root / "topics").mkdir(parents=True)
    proj_obj = SimpleNamespace(id="proj-z", name="Proj Z", path="/tmp/z", is_default=False)
    monkeypatch.setattr(project_store, "get_project", lambda pid: proj_obj if pid == "proj-z" else None)

    observed: list[tuple[str, object, int, bool, Path | None]] = []

    def fake_write(session_id, messages=None, *, token_threshold, force=False, **_kw):
        observed.append((
            session_id,
            messages,
            token_threshold,
            force,
            project_layer.active_root(),
        ))
        return None

    monkeypatch.setattr("openprogram.state.memory.writing.write", fake_write)

    client = _make_client()
    res = client.post("/api/memory/flush?project=proj-z", json={"session_id": "sess-99"})
    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    assert observed == [("sess-99", None, 16_000, True, None)]

    # Verify cold CLI status forwards wait_s > 0 to writer_status.status().
    seen_wait: list[float | None] = []
    orig_status = writer_status.status

    def spy_status(memory_dir, *, topics=None, wait_s=None):
        seen_wait.append(wait_s)
        return orig_status(memory_dir, topics=topics, wait_s=wait_s)

    monkeypatch.setattr(writer_status, "status", spy_status)
    rc = cli_mem.cmd_status(SimpleNamespace(project=None, all=False, json=True))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["workspace_label"] == "personal"
    assert seen_wait == [5.0]
