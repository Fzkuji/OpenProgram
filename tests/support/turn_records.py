"""Turns recorded in a conversation of a store of their own."""
from __future__ import annotations

import tempfile
from types import SimpleNamespace

SESSION = "local_turn"
TURN = {"user_message_id": "u1", "assistant_message_id": "a1", "base_history_head_id": "u1"}


def conversation(session_id: str = SESSION, turn: dict = TURN):
    """A store with one conversation: the message of ``turn`` and the reply it is about to get."""
    from openprogram.state.store import SessionStore

    folder = tempfile.TemporaryDirectory(prefix="turns-", ignore_cleanup_errors=True)
    store = SessionStore(folder.name)
    store._held_folder = folder     # it goes with the store
    store.create_session(session_id, "main")
    add_reply(store, session_id, turn)
    return store


def add_reply(store, session_id: str, turn: dict, *, after: str | None = None) -> None:
    user, reply = turn["user_message_id"], turn["assistant_message_id"]
    if not store.message_exists(session_id, user):
        store.append_message(session_id, {"id": user, "role": "user", "content": "do it", "predecessor": after or "ROOT"})
    if not store.message_exists(session_id, reply):
        store.append_message(session_id, {"id": reply, "role": "assistant", "content": "", "status": "running", "predecessor": user})


def add_steer(store, session_id: str, message_id: str, text: str, command_id: str, reply_id: str = "a1") -> None:
    """A message of the person that arrives while the reply is written."""
    before = store.get_node(session_id, reply_id).predecessor
    store.append_message(session_id, {"id": message_id, "role": "user", "content": text, "predecessor": before,
                                      "steering": True, "command_id": command_id}, advance_head=False)
    store.update_node(session_id, reply_id, predecessor=message_id)


def recorded_continuation(request, *, decision, snapshot, tool_results=(), earlier=(),
                          execution_id="exec-1", sessions=None, assistant_message_id=None):
    """A continuation resumed after ``decision`` and its finished ``tool_results``.

    ``earlier`` lists (decision, results) pairs that came before it.
    """
    from openprogram.runtime.conversation.checkpoint import AgentContinuation
    from openprogram.runtime.execution.turn_record import TURN_REF, TurnRecord

    turn = {
        "user_message_id": request.user_msg_id,
        "assistant_message_id": assistant_message_id or f"{request.user_msg_id}_reply",
        "base_history_head_id": request.user_msg_id,
    }
    sessions = sessions if sessions is not None else conversation(request.session_id, turn)
    add_reply(sessions, request.session_id, turn)
    record = TurnRecord(request.session_id, execution_id, sessions=sessions)
    record.record_snapshot(snapshot)
    for index, (message, results) in enumerate([*earlier, (decision, tool_results)]):
        record.record_decision(message.model_dump(mode="json"), action_id=f"action-{index}", turn=turn)
        for result in results:
            record.record_tool_started(result.tool_call_id, result.tool_name, {})
            record.record_tool_result(result.tool_call_id, result.model_dump(mode="json"),
                                      is_error=result.is_error, outcome="completed", repeat_failures={})
    checkpoint = SimpleNamespace(execution_id=execution_id, state_refs={TURN_REF: record.place()})
    return AgentContinuation.from_checkpoint(store=None, checkpoint=checkpoint, request=request, sessions=sessions)
