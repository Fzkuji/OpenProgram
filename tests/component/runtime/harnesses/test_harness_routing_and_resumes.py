"""Regression tests for harness provider preservation and external profile/cwd resolution."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation.session_settings.session_model import ensure_session_chat_model
from openprogram.runtime.conversation.turn_runtime.turn_context import TurnBindings
from openprogram.runtime.harnesses import turn_engine, turn_provider
from openprogram.runtime.harnesses.antigravity import agy
from openprogram.runtime.harnesses.antigravity.engine import AntigravityTurn
from openprogram.runtime.harnesses.claude_code.engine import ClaudeTurn
from openprogram.runtime.harnesses.hermes.engine import HermesTurn


@pytest.mark.parametrize(
    "provider_override",
    ["claude-code-harness", "codex-harness", "antigravity-harness"],
)
def test_harness_pin_without_model_is_never_hijacked_to_native_model(monkeypatch, tmp_path, provider_override):
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    sid = "sess_harness_no_model"
    db.create_session(sid, "assistant", title="Harness test", project_id="default")
    branch_id = db.get_session(sid).get("active_branch_id")
    db.update_branch_config(sid, None, {"provider_override": provider_override})

    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.session_model.new_session_chat_model",
        lambda *_a, **_kw: pytest.fail("new_session_chat_model must not override a harness-pinned session"),
    )

    req = SimpleNamespace(
        session_id=sid,
        branch_id=branch_id,
        agent_id="assistant",
        model_override=None,
        user_text="hi",
        profile_snapshot=None,
        user_msg_id="m1",
        cwd=str(tmp_path),
        permission_mode="auto",
        unattended=False,
        sandbox_enabled=None,
        allowed_roots=[],
        render_range=None,
        surface_context=None,
    )

    provider, model = ensure_session_chat_model(sid, "assistant")
    assert (provider, model) == (provider_override, None)
    assert req.model_override is None

    bindings = TurnBindings.bind(
        req=req,
        assistant_msg_id="m1_reply",
        db=db,
        snapshot_project_baseline=False,
    )
    try:
        assert req.model_override is None
        assert turn_provider(req) == provider_override
        assert turn_engine(req) is not None
    finally:
        bindings.release()


def test_claude_code_plan_recovers_origin_cwd_after_relocated_cd(tmp_path, monkeypatch):
    from openprogram.runtime.context.session_database import default_db

    origin_dir = tmp_path / "origin_repo"
    moved_dir = tmp_path / "moved_subdir"
    origin_dir.mkdir()
    moved_dir.mkdir()

    import re
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(origin_dir))
    cc_home = tmp_path / "claude_home"
    transcript = cc_home / "projects" / slug / "cc-relocated-1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        "\n".join([
            json.dumps({"type": "user", "uuid": "u1", "cwd": str(origin_dir), "message": {"content": "hello"}}),
            json.dumps({"type": "relocated", "relocatedCwd": str(moved_dir)}),
        ])
        + "\n",
        encoding="utf-8",
    )

    db = default_db()
    sid = "sess_cc_relocated"
    db.create_session(
        sid,
        "assistant",
        title="Claude CD test",
        project_id="default",
        imported_from={"agent": "claude-code", "source_id": "cc-relocated-1", "path": str(transcript), "cwd": str(moved_dir)},
    )
    branch_id = db.get_session(sid).get("active_branch_id")
    db.update_branch_config(sid, None, {"provider_override": "claude-code-harness"})
    db.update_session(
        sid,
        harness_threads={"claude-code-harness": {branch_id or "main": {"thread_id": "cc-relocated-1", "shared": True}}},
    )

    monkeypatch.setattr(
        "openprogram.state.store.session.external_import.claude_code.home_of",
        lambda _id: cc_home,
    )
    req = SimpleNamespace(
        session_id=sid,
        branch_id=branch_id,
        user_text="continue",
        model_override="claude-code-harness/default",
        user_msg_id="u2",
        cwd=str(moved_dir),
    )
    turn = ClaudeTurn(
        req=req,
        history=[],
        on_event=lambda _e: None,
        cancel_event=None,
        assistant_msg_id="u2_reply",
        ordered_blocks_out=None,
        execution_context={},
    )
    _, args, _ = turn._plan()
    assert args == ["--resume", "cc-relocated-1"]
    assert turn.cwd == str(origin_dir)


def test_hermes_and_antigravity_preserve_imported_profile_homes(tmp_path):
    from openprogram.runtime.context.session_database import default_db

    db = default_db()

    hermes_profile = tmp_path / ".hermes" / "profiles" / "work"
    hermes_profile.mkdir(parents=True)
    hermes_db = hermes_profile / "state.db"
    hermes_db.write_text("", encoding="utf-8")
    sid_h = "sess_hermes_profile"
    db.create_session(
        sid_h,
        "assistant",
        title="Hermes work",
        project_id="default",
        imported_from={"agent": "hermes", "source_id": "h1", "path": str(hermes_db)},
    )
    h_turn = HermesTurn(
        req=SimpleNamespace(session_id=sid_h, branch_id=None, user_text="hi", model_override="hermes-harness/default", user_msg_id="u1"),
        history=[],
        on_event=lambda _e: None,
        cancel_event=None,
        assistant_msg_id="u1_reply",
        ordered_blocks_out=None,
        execution_context={},
    )
    assert h_turn._launch() == ([], {"HERMES_HOME": str(hermes_profile)})

    ag_insiders = tmp_path / ".gemini" / "antigravity-insiders"
    ag_transcript = ag_insiders / "brain" / "conv-ins-1" / ".system_generated" / "logs" / "transcript_full.jsonl"
    ag_transcript.parent.mkdir(parents=True)
    ag_transcript.write_text("", encoding="utf-8")
    sid_a = "sess_ag_insiders"
    db.create_session(
        sid_a,
        "assistant",
        title="Antigravity Insiders",
        project_id="default",
        imported_from={"agent": "antigravity", "source_id": "conv-ins-1", "path": str(ag_transcript)},
    )
    a_turn = AntigravityTurn(
        req=SimpleNamespace(session_id=sid_a, branch_id=None, user_text="hi", model_override="antigravity-harness/default", user_msg_id="u1"),
        history=[],
        on_event=lambda _e: None,
        cancel_event=None,
        assistant_msg_id="u1_reply",
        ordered_blocks_out=None,
    )
    assert a_turn._imported_home() == ag_insiders
    assert a_turn._home() == ag_insiders
    # The headless agy keeps its conversations apart from the app this one came from.
    a_turn.via = "agy"
    assert a_turn._home() == agy.home()
