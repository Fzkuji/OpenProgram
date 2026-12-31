"""Component tests for `openprogram memory` CLI diagnostics and workspace flags."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform import locking
from openprogram.interfaces.cli.commands.maintenance import memory as cli_mem
from openprogram.interfaces.cli.parser import build_parser
from openprogram.state.memory import store
from openprogram.state.memory.workspace_layout import runtime_dir

NOTE_EN = (
    "# Deploy\n\n"
    "Production API runs in Frankfurt on Postgres 17.[^e-1f4c7a2b90] ^dep00001\n\n"
    "[^e-1f4c7a2b90]: Time: `2026-03-01`; Sources: [deploy](/s/s1#m1)\n"
)

NOTE_ZH = (
    "# 偏好\n\n"
    "用户偏好使用中文回复并保持简洁。[^e-2f4c7a2b91] ^pref0001\n\n"
    "[^e-2f4c7a2b91]: Time: `2026-03-02`; Sources: [pref](/s/s1#m1)\n"
)

CORE_TWO = (
    "# Core\n\n"
    "Always reply concisely.[^e-3f4c7a2b92] ^core0001\n\n"
    "Keep code changes minimal and well tested.[^e-3f4c7a2b92] ^core0002\n\n"
    "[^e-3f4c7a2b92]: Time: `2026-03-01`; Sources: [core](/s/s1#m1)\n"
)


@pytest.fixture
def env(tmp_path: Path, monkeypatch, chats):
    import openprogram.state.paths as paths
    from openprogram.state.store.project import project_store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    personal = store.ensure()
    chats.say("s1", "m1", "initial fact")
    (personal / "topics" / "deploy.md").write_text(NOTE_EN, encoding="utf-8")
    (personal / "topics" / "core.md").write_text(CORE_TWO, encoding="utf-8")
    from openprogram.state.memory.runtime.derived_views import render_core_block
    render_core_block(personal, budget_tokens=2000)

    proj_root = tmp_path / "projects" / "proj-a" / "memory"
    (proj_root / "topics").mkdir(parents=True)
    (proj_root / "topics" / "zh.md").write_text(NOTE_ZH, encoding="utf-8")

    proj_obj = SimpleNamespace(id="proj-a", name="Project Alpha", path="/tmp/a", is_default=False)
    monkeypatch.setattr(project_store, "list_projects", lambda: [proj_obj])
    monkeypatch.setattr(
        project_store, "get_project",
        lambda pid: proj_obj if pid == "proj-a" else None,
    )
    return tmp_path, personal, proj_root


def test_parser_accepts_new_memory_subcommands_and_flags():
    parser = build_parser()

    ns = parser.parse_args(["memory", "doctor", "--fix", "--all", "--json"])
    assert ns.memory_verb == "doctor" and ns.fix is True and ns.all is True and ns.json is True

    ns = parser.parse_args(["memory", "core", "--project", "proj-a", "--json"])
    assert ns.memory_verb == "core" and ns.project == "proj-a" and ns.json is True

    ns = parser.parse_args(["memory", "recall", "postgres", "frankfurt", "--explain", "--method", "bm25", "--top-k", "4", "--json"])
    assert ns.memory_verb == "recall" and ns.explain is True and ns.method == "bm25" and ns.top_k == 4

    ns = parser.parse_args(["memory", "flush", "--session", "sess-1", "--json"])
    assert ns.memory_verb == "flush" and ns.session == "sess-1"

    ns = parser.parse_args(["memory", "reindex", "--all", "--embeddings", "--json"])
    assert ns.memory_verb == "reindex" and ns.all is True and ns.embeddings is True


def test_doctor_detects_and_fixes_stale_locks_and_facts_db_while_preserving_active_lock(
    env, capsys,
):
    tmp_path, personal, _proj_root = env
    rdir = runtime_dir(personal)
    rdir.mkdir(parents=True, exist_ok=True)

    inactive_lock = rdir / "writer-stale-1.lock"
    inactive_lock.write_text("", encoding="utf-8")
    active_lock = rdir / "writer-live-2.lock"
    active_lock.write_text("", encoding="utf-8")
    # Permanent 64-slot pool lock must never be flagged or unlinked.
    slot_lock = rdir / "writer-slot-00.lock"
    slot_lock.write_text("", encoding="utf-8")

    # Stale facts.db both in workspace and legacy <state>/memory/facts.db
    ws_facts = personal / "facts.db"
    ws_facts.write_bytes(b"SQLite format 3\x00")
    legacy_facts = tmp_path / "memory" / "facts.db"
    legacy_facts.parent.mkdir(parents=True, exist_ok=True)
    legacy_facts.write_bytes(b"SQLite format 3\x00")

    # Hold a REAL OS-level exclusive flock on active_lock across both doctor calls.
    with active_lock.open("r+b") as held_fh:
        locking.flock(held_fh.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        try:
            # Dry run (without --fix): flags only inactive legacy lock, ignores slot & held lock.
            rc = cli_mem.cmd_doctor(SimpleNamespace(project=None, all=False, fix=False, json=True))
            assert rc == 0
            report = json.loads(capsys.readouterr().out)
            ws_issues = report["workspaces"][0]["issues"]
            lock_issue = next((i for i in ws_issues if i["code"] == "LEAKED_WRITER_LOCKS"), None)
            assert lock_issue is not None and lock_issue["count"] == 1
            assert any(i["code"] == "STALE_FACTS_DB" for i in ws_issues)
            assert any(i["code"] == "STALE_LEGACY_FACTS_DB" for i in report["global_issues"])
            assert inactive_lock.exists() and active_lock.exists() and slot_lock.exists()
            assert ws_facts.exists() and legacy_facts.exists()

            # With --fix: removes inactive legacy lock & both facts.db; preserves held lock and slot lock.
            rc = cli_mem.cmd_doctor(SimpleNamespace(project=None, all=False, fix=True, json=True))
            assert rc == 0
            fixed_report = json.loads(capsys.readouterr().out)
            assert not inactive_lock.exists()
            assert active_lock.exists()
            assert slot_lock.exists()
            assert not ws_facts.exists()
            assert not legacy_facts.exists()
            assert fixed_report["workspaces"][0]["fixed"]
            assert fixed_report["global_fixed"]
        finally:
            locking.flock(held_fh.fileno(), locking.LOCK_UN)

    # Once active_lock is released, --fix cleans it while still keeping writer-slot-00.lock.
    rc = cli_mem.cmd_doctor(SimpleNamespace(project=None, all=False, fix=True, json=True))
    assert rc == 0
    _ = capsys.readouterr()
    assert not active_lock.exists()
    assert slot_lock.exists()

    # With only the permanent writer-slot-00.lock remaining, doctor reports zero lock warnings.
    rc = cli_mem.cmd_doctor(SimpleNamespace(project=None, all=False, fix=False, json=True))
    assert rc == 0
    clean_report = json.loads(capsys.readouterr().out)
    assert not any(i["code"] == "LEAKED_WRITER_LOCKS" for i in clean_report["workspaces"][0]["issues"])
    assert slot_lock.exists()


def test_doctor_warns_on_english_only_embedding_with_cjk(env, capsys, monkeypatch):
    from openprogram.state.memory.retrieval import embedding_model

    en_spec = embedding_model.resolve_model_spec("all-minilm")
    monkeypatch.setattr(embedding_model, "semantic_available", lambda: True)
    monkeypatch.setattr(embedding_model, "resolve_model_spec", lambda configured=None: en_spec)
    monkeypatch.setattr(embedding_model, "model_is_cached", lambda configured=None: True)

    rc = cli_mem.cmd_doctor(SimpleNamespace(project="proj-a", all=False, fix=False, json=True))
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    codes = {i["code"] for i in data["workspaces"][0]["issues"]}
    assert "ENGLISH_ONLY_EMBEDDING_WITH_CJK" in codes


def test_cmd_core_reports_tokens_kept_dropped_and_pins(env, capsys):
    _tmp_path, personal, _proj_root = env
    # Force a tight budget so at least one block is dropped.
    from openprogram.state.memory.runtime.derived_views import render_core_block
    render_core_block(personal, budget_tokens=10)

    rc = cli_mem.cmd_core(SimpleNamespace(project=None, all=False, json=True))
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["workspace"] == "personal"
    assert rep["total_blocks"] == 2
    assert rep["master_stripped_tokens"] < rep["master_raw_tokens"]
    assert rep["dropped_count"] >= 1
    assert isinstance(rep["map"]["map_bytes"], int)


def test_cmd_recall_explain_and_project_scoping(env, capsys):
    rc = cli_mem.cmd_recall(SimpleNamespace(
        query=["Frankfurt", "Postgres"],
        method="bm25",
        top_k=5,
        explain=True,
        project=None,
        all=False,
        json=True,
    ))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["resolved_method"] == "bm25"
    assert len(payload["results"]) >= 1
    assert "passed_recall" in payload["results"][0]

    # Recall across --all finds the Chinese note in proj-a too.
    rc = cli_mem.cmd_recall(SimpleNamespace(
        query=["中文回复"],
        method="bm25",
        top_k=5,
        explain=False,
        project=None,
        all=True,
        json=True,
    ))
    assert rc == 0
    all_payload = json.loads(capsys.readouterr().out)
    by_ws = {row["workspace"]: row for row in all_payload}
    assert "project:proj-a" in by_ws
    assert len(by_ws["project:proj-a"]["results"]) >= 1


def test_cmd_status_all_reindex_and_export(env, tmp_path: Path, capsys):
    rc = cli_mem.cmd_status(SimpleNamespace(project=None, all=True, json=True))
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    labels = {r["workspace_label"] for r in rows}
    assert {"personal", "project:proj-a"}.issubset(labels)

    rc = cli_mem.cmd_reindex(SimpleNamespace(project="Project Alpha", all=False, embeddings=False, json=True))
    assert rc == 0
    reidx = json.loads(capsys.readouterr().out)
    assert reidx["workspace"] == "project:proj-a"
    assert reidx["bm25_rebuilt"] is True

    out_tar = tmp_path / "export.tar.gz"
    rc = cli_mem.cmd_export(SimpleNamespace(project=None, all=True, out=str(out_tar)))
    assert rc == 0
    assert out_tar.is_file()
    with tarfile.open(out_tar, "r:gz") as tar:
        names = tar.getnames()
    assert any("memory/personal" in n for n in names)
    assert any("memory/project/proj-a" in n for n in names)


def test_cmd_flush_explicit_session(env, capsys, monkeypatch):
    seen = []
    monkeypatch.setattr(
        "openprogram.state.memory.writing.write",
        lambda sid, messages=None, *, token_threshold, force=False, **_kw: (
            seen.append((sid, messages, token_threshold, force)) or None
        ),
    )
    rc = cli_mem.cmd_flush(SimpleNamespace(session="sess-42", project=None, all=False, json=True))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["flushed_sessions"] == ["sess-42"]
    assert len(seen) == 1
    assert seen[0][0] == "sess-42"
    assert seen[0][1] is None
    assert seen[0][2] > 0
    assert seen[0][3] is True


def test_cmd_status_populates_pending_turns_with_agent_scoped_session_without_preimported_runtime(
    tmp_path: Path, monkeypatch,
):
    """Standalone CLI `openprogram memory status` must register runtime ports
    lazily so agent-scoped sessions do not cause `pending_turns` to degrade to
    `None` when `openprogram.runtime` has not been pre-imported."""
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.memory import store as memory_store
    from openprogram.state.store.session.session_store import SessionStore

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)

    # Seed memory workspace and an isolated SessionStore containing both:
    # 1) an agent-scoped session (agent_id set -> checks agent_registry()),
    # 2) a policy-stamped agent session (memory_policy snapshot -> checks _live() -> agent_registry()).
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    memory_store.ensure()
    db = SessionStore(state_dir / "projects")
    try:
        auth = local_owner_authority()
        db.append_message("agent-sess", {
            "id": "u1",
            "role": "user",
            "content": "Remember our staging deploy checklist.",
            "agent_id": "researcher",
            **auth,
        })
        db.append_message("agent-sess", {
            "id": "a1",
            "predecessor": "u1",
            "role": "assistant",
            "content": "Noted the staging deploy checklist.",
            "agent_id": "researcher",
            **auth,
        })
        db.append_message("stamped-sess", {
            "id": "u2",
            "role": "user",
            "content": "Private agent note.",
            "memory_policy": {
                "version": 1,
                "agent_id": "researcher",
                "mode": "read_write",
                "read_spaces": ["global"],
                "write_space": "global",
                "required": False,
                "epoch": 0,
                "created_at": 0.0,
                "eligible": True,
            },
            **auth,
        })
    finally:
        db.close()

    repo_root = Path(__file__).resolve().parents[3]
    probe = (
        "import sys\n"
        "from types import SimpleNamespace\n"
        "from openprogram.interfaces.cli.commands.maintenance import memory as cli_mem\n"
        "assert 'openprogram.runtime' not in sys.modules, 'runtime must not be pre-imported'\n"
        "rc = cli_mem.cmd_status(SimpleNamespace(project=None, all=False, json=True))\n"
        "assert rc == 0, f'expected rc=0, got {rc}'\n"
    )
    sub_env = {k: v for k, v in os.environ.items() if not k.startswith("OPENPROGRAM_")}
    sub_env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        OPENPROGRAM_DATA_DIR=str(state_dir),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=str(repo_root) + os.pathsep + sub_env.get("PYTHONPATH", ""),
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
        env=sub_env,
        cwd=str(tmp_path),
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    payload = json.loads(res.stdout)
    assert payload["writer"]["pending_turns"] == 2

    # Also verify cmd_doctor registers runtime ports lazily in a fresh process.
    doctor_probe = (
        "import sys\n"
        "from types import SimpleNamespace\n"
        "from openprogram.interfaces.cli.commands.maintenance import memory as cli_mem\n"
        "assert 'openprogram.runtime' not in sys.modules, 'runtime must not be pre-imported'\n"
        "rc = cli_mem.cmd_doctor(SimpleNamespace(project=None, all=False, fix=False, json=True))\n"
        "assert rc == 0, f'expected rc=0, got {rc}'\n"
        "from openprogram.state.facts import execution as execution_facts\n"
        "assert execution_facts._provider('agent_registry') is not None\n"
    )
    doc_res = subprocess.run(
        [sys.executable, "-c", doctor_probe],
        capture_output=True,
        text=True,
        timeout=60,
        env=sub_env,
        cwd=str(tmp_path),
    )
    assert doc_res.returncode == 0, f"stdout:\n{doc_res.stdout}\nstderr:\n{doc_res.stderr}"
    doc_payload = json.loads(doc_res.stdout)
    assert doc_payload["workspaces"][0]["ok"] is True

