"""A turn a surface starts can bring the guide its call requires (``guide_note``)."""
from __future__ import annotations

import uuid

import pytest

from tests.component.runtime import test_always_on_end_to_end as _chat
from tests.support.waiting import wait_until

# Shared pytest fixture, bound at module level so pytest collects it here.
world = _chat.world


@pytest.mark.parametrize("brought", [True, False])
def test_a_brought_guide_lets_the_first_call_run(world, monkeypatch, brought):
    from openprogram.interfaces.server.routes.settings.versions import _undo_guide
    from openprogram.programs.tools.system import self_update
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn
    from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall

    undone = []
    monkeypatch.setattr(self_update, "_undo_update",
                        lambda *, target, **_kwargs: undone.append(target) or {"status": "queued"})
    sid = "versions_" + uuid.uuid4().hex[:8]
    default_db().create_session(sid, world.agent_id, permission_mode="bypass")
    world.provider.add_response(ScriptedToolCall("self_update", {"action": "undo", "target": "v1"}, "call-1"))
    world.provider.add_response(ScriptedText("Going back."))

    start_owner_turn(sid, world.agent_id, "Go back to v1.", tools=["self_update"],
                     guide_note=_undo_guide() if brought else None)
    wait_until(lambda: world.provider.call_count >= 2 and _chat._idle(sid), timeout=20)

    asked, reply = default_db().get_branch(sid)[-2:]
    assert asked["content"] == "Go back to v1."  # The guide is beside the message, not in it.
    assert reply["content"] == "Going back."
    assert undone == (["v1"] if brought else [])
