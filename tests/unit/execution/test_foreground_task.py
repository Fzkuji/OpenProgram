"""Which chat turns keep a conversation running."""
from __future__ import annotations

import types

from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.projections.foreground import another_turn_runs


def _turn(execution_id, status, *, parent=None):
    return types.SimpleNamespace(
        execution_id=execution_id, session_id="s1", status=status, status_version=1,
        reason_code=None, current_attempt_id=None, created_at=1.0, parent_execution_id=parent,
    )


class _Turns:
    """Executions with their own request and user message."""

    def __init__(self, turns):
        self._turns = turns

    def list_nonterminal(self, *, session_id):
        return [execution for execution, _request, _kind in self._turns.values()]

    def get_agent_turn_input(self, execution_id):
        _execution, request, kind = self._turns[execution_id]
        return {"kind": kind, "request": request}

    def get_execution_input(self, execution_id):
        return types.SimpleNamespace(user_message_id=execution_id + "_user")


def test_another_turn_runs_counts_only_other_live_chat_turns_of_the_conversation():
    """The turn that is ending, a paused turn, a Job, a sub-agent and a
    background check-in do not keep the conversation running; a Goal's
    queued next turn and a turn on another branch do."""
    own = {"notice": (_turn("notice", ExecutionStatus.RUNNING), {"source": "process_exit"}, "chat")}
    assert not another_turn_runs(_Turns(own), "s1", own_msg_id="notice_user")

    idle = {
        **own,
        "paused": (_turn("paused", ExecutionStatus.PAUSED), {"source": "web"}, "chat"),
        "job": (_turn("job", ExecutionStatus.RUNNING), {"source": "web"}, "job"),
        "child": (_turn("child", ExecutionStatus.RUNNING, parent="notice"), {"source": "web"}, "chat"),
        "check_in": (_turn("check_in", ExecutionStatus.RUNNING),
                     {"source": "always_on", "owns_conversation_effects": False}, "chat"),
    }
    assert not another_turn_runs(_Turns(idle), "s1", own_msg_id="notice_user")

    for status in (ExecutionStatus.QUEUED, ExecutionStatus.RUNNING):
        busy = {**idle, "goal": (_turn("goal", status), {"source": "web", "branch_id": "b"}, "chat")}
        assert another_turn_runs(_Turns(busy), "s1", own_msg_id="notice_user")
