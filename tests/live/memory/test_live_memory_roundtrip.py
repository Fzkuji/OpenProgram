"""Real local functional test for memory extraction, persistence, and recall."""
from __future__ import annotations

import uuid

import pytest

from openprogram.runtime.agent_registry import manager
from openprogram.runtime.permissions import authority
from openprogram.state.memory import get_backend, session_watcher, set_backend, store as memory_store

pytestmark = [pytest.mark.live, pytest.mark.slow]


def test_live_memory_write_and_recall_in_isolated_store(live_env, live_model) -> None:
    if manager.get("main") is not None:
        manager.update(
            "main",
            {"model": {"provider": live_model.provider, "id": live_model.id}},
        )
        manager.set_default("main")
    else:
        manager.create(
            "main",
            provider=live_model.provider,
            model_id=live_model.id,
            make_default=True,
        )
    set_backend(None)

    session_id = f"mem-{uuid.uuid4().hex[:8]}"
    live_env.store.create_session(session_id, "main")
    paired = authority.paired_channel_authority("telegram", "main", "live-user-1", "Lin")
    live_env.store.append_message(session_id, {
        "id": "u1",
        "role": "user",
        "content": (
            "Remember this project preference permanently: our deployment codename is "
            "QUARTZ-408 and all release verification artifacts use port 18200."
        ),
        **paired,
    })
    live_env.store.append_message(session_id, {
        "id": "a1",
        "role": "assistant",
        "content": "Noted: deployment codename QUARTZ-408 and verification port 18200.",
        "predecessor": "u1",
        "model": f"{live_model.provider}/{live_model.id}",
    })
    live_env.store.set_head(session_id, "a1")

    written_sessions = session_watcher._scan(idle_minutes=0)
    assert written_sessions == 1

    root = memory_store.root()
    assert root.is_relative_to(live_env.root), f"memory root escaped isolated dir: {root}"

    written_md = "\n".join(
        p.read_text(encoding="utf-8")
        for p in root.rglob("*.md")
        if p.is_file()
    )
    assert "QUARTZ-408" in written_md, f"expected QUARTZ-408 in written memory:\n{written_md}"

    recalled = get_backend().search("What is our deployment codename QUARTZ-408?", session_id=session_id)
    assert "QUARTZ-408" in recalled, f"expected memory search recall, got: {recalled!r}"
