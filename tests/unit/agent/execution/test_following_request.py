"""What a turn that continues another has from it, and what stays with that one."""
from __future__ import annotations

import dataclasses

from openprogram.runtime.agent.turns.request import INHERITED_FIELDS, TurnRequest, following_request

#: What one turn is asked, told, marked with and gives back.
OF_ONE_TURN = {
    "user_text", "user_msg_id", "user_already_persisted", "attachments", "branch_from", "history_override",
    "spawn_caller", "surface_context", "run_note", "application_note", "guide_note", "recall_query",
    "slash_action", "asks_through", "notice", "starts_goal", "quiet_finish", "compare",
    "goal_context", "goal_trigger", "goal_previous_execution", "goal_verification",
    "restart_resume", "resumes_message_id", "limit_continuation", "auto_choice", "model_switch",
    "last_round_text", "structured_output", "structured_output_mode", "structured_output_attempt",
    "memory_degraded_reason",
}


def test_every_field_is_inherited_or_belongs_to_one_turn():
    """A new field goes in ``INHERITED_FIELDS`` or in the list above."""
    fields = {field.name for field in dataclasses.fields(TurnRequest)}
    assert INHERITED_FIELDS | OF_ONE_TURN == fields and not INHERITED_FIELDS & OF_ONE_TURN


def test_a_following_turn_has_its_own_fields_and_the_inherited_ones():
    before = {name: f"old {name}" for name in INHERITED_FIELDS | OF_ONE_TURN}
    before["turn_settings"] = {"model": "openai/m", "model_changed_from": "openai/old"}
    after = following_request(before, user_text="go on", source="process_exit")
    assert after == {**{name: before[name] for name in INHERITED_FIELDS}, "user_text": "go on",
                     "source": "process_exit", "turn_settings": {"model": "openai/m"}}
    assert before["turn_settings"]["model_changed_from"] == "openai/old"
