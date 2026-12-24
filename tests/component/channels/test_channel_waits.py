"""A chat app's turn that stops at an approval or a question.

The turn frees its thread at the wait and is resumed by the answer in a new
attempt, so the chat has to be told what is asked, take the answer, and get
the rest of the reply from that attempt. The execution store, the driver, the
question bridge and the inbound dispatcher are real; the platform is not.
"""
from __future__ import annotations

import pytest

from openprogram.interfaces.channels.delivery import _transport
from openprogram.interfaces.channels.delivery._transport import SendResult
from openprogram.interfaces.channels.inbound import _conversation, _question_bridge
from openprogram.runtime.agent_registry.manager import AgentModelRef
from openprogram.runtime.conversation import bound_reply
from openprogram.runtime.events import get_event_bus
from openprogram.runtime.execution.model import ExecutionStatus
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401 - fixture
    _wait,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall


class _Agent:
    id = "main"
    session_scope = "per-account-channel-peer"
    session_daily_reset = ""
    session_idle_minutes = 0
    model = AgentModelRef()
    thinking_effort = None
    tools = None
    always_on: dict = {}


class _Chat:
    def __init__(self, harness) -> None:
        self.harness = harness
        self.posted: list[tuple[str, str, str | None]] = []
        self.edited: list[str] = []
        self.execution_id = ""

    def says(self, text: str, *, user: str = "701", peer_kind: str = "direct", peer: str = "701", **extra):
        extra.setdefault("progress_stream", True)
        return _conversation.dispatch_inbound(
            channel="telegram", account_id="a", peer_kind=peer_kind, peer_id=peer,
            user_text=text, user_display=user, speaker_id=user, room_full_access=True, **extra)

    def question(self):
        assert bound_reply.wait_for_deliveries(10)
        [pending] = self.harness.registry.list_pending()
        self.execution_id = pending.execution_id
        return pending

    def last_post(self, text: str) -> tuple[str, str, str | None]:
        """The reply is sent after the end of the turn is saved."""
        return _wait(lambda: next((post for post in self.posted if post[1] == text), None))

    def ended(self) -> ExecutionStatus:
        _wait(lambda: not self.harness.store.list_nonterminal() or None)
        return self.harness.store.get_execution(self.execution_id).status


@pytest.fixture
def chat(real_agent_chat, monkeypatch, tmp_path):  # noqa: F811 - fixture
    monkeypatch.setattr("openprogram.interfaces.channels.bindings.route", lambda *_a: "main")
    registry = "openprogram.runtime.agent_registry"
    monkeypatch.setattr(f"{registry}.manager.get", lambda _agent: _Agent())
    monkeypatch.setattr(f"{registry}.manager.sessions_dir", lambda agent: tmp_path / "agents" / agent)
    monkeypatch.setattr(f"{registry}.session_aliases.lookup", lambda *_a: None)
    world = _Chat(real_agent_chat)

    def post(_channel, _account, target, text, thread_id=None):
        world.posted.append((target, text, thread_id))
        return SendResult.success(str(9000 + len(world.posted)))

    def edit(_channel, _account, _target, _message, text):
        world.edited.append(text)
        return SendResult.success("9001")

    monkeypatch.setattr(_transport, "post_message", post)
    monkeypatch.setattr(_transport, "patch_message", edit)
    unsubscribe = get_event_bus().subscribe(
        _question_bridge._on_question_asked, types={"question.asked"})
    yield world
    unsubscribe()


def _script(chat: _Chat, kind: str, *, before: str = "") -> None:
    chat.harness.tools.wait_kind = kind
    chat.harness.tools.decline_policy = "continue"
    call = ScriptedToolCall("first", {}, "call-wait")
    chat.harness.provider.add_response(*([ScriptedText(before)] if before else []), call)
    chat.harness.provider.add_response(ScriptedText("final answer"))


@pytest.mark.parametrize("kind", ["approval", "ask"])
def test_a_wait_is_shown_answered_and_followed_by_the_reply(chat, kind):
    _script(chat, kind, before="Let me run it.")
    assert chat.says("do it", thread_id="55") is None

    question = chat.question()
    asked = [text for _, text, _ in chat.posted if f"/answer {question.id}" in text]
    assert len(asked) == 1
    # The working message says what was written and that the turn waits.
    assert chat.edited[-1] == f"Let me run it.\n\n{_conversation.fixed_reply('waiting')}"

    chat.posted.clear()
    assert chat.says(f"/answer {question.id} 1", thread_id="55") == "✓ 已记录你的回答。"
    assert chat.ended() is ExecutionStatus.COMPLETED
    # The resumed attempt answers in the same topic, without what was sent.
    chat.last_post("final answer")
    assert chat.posted == [("701", "final answer", "55")]
    assert not any("（回复为空）" in text for text in chat.edited)


def test_the_second_option_of_an_approval_refuses_it(chat):
    _script(chat, "approval")
    chat.says("do it")
    question = chat.question()
    assert chat.says(f"/answer {question.id} 2") == "✓ 已拒绝该问题。"
    chat.ended()
    assert chat.harness.tools.calls == ["first"]
    assert chat.last_post("final answer") == ("701", "final answer", None)


def test_an_answer_that_does_not_fit_leaves_the_approval_open(chat):
    _script(chat, "approval")
    chat.says("do it")
    question = chat.question()
    receipt = chat.says(f"/answer {question.id} maybe later")
    assert "问题还在等待" in receipt and f"/answer {question.id} 1" in receipt
    assert [pending.id for pending in chat.harness.registry.list_pending()] == [question.id]


def test_a_chat_without_message_edits_gets_the_text_and_then_only_the_question(chat):
    _script(chat, "ask", before="Let me check.")
    assert chat.says("do it", progress_stream=False, block_stream=True) is None
    question = chat.question()
    texts = [text for _, text, _ in chat.posted]
    assert len(texts) == 2 and "Let me check." in texts
    assert any(f"/answer {question.id}" in text for text in texts)


def test_only_the_person_who_started_a_paused_group_turn_may_answer(chat):
    _script(chat, "approval")
    chat.says("do it", peer_kind="group", peer="-100", user="7", thread_id="42")
    question = chat.question()
    assert [target for target, _, _ in chat.posted] == ["-100", "-100"]
    refused = chat.says(f"/answer {question.id} 1", peer_kind="group", peer="-100", user="8")
    assert refused == "只有发起这个问题的人可以回答它。"
    assert chat.harness.registry.list_pending()
    accepted = chat.says(f"/answer {question.id} 1", peer_kind="group", peer="-100", user="7")
    assert accepted == "✓ 已记录你的回答。"
    assert chat.ended() is ExecutionStatus.COMPLETED
    assert chat.last_post("final answer") == ("-100", "final answer", "42")


def test_the_reply_to_a_room_event_stays_out_of_the_room_after_a_pause(chat, monkeypatch):
    attached = []
    attach = bound_reply.attach
    monkeypatch.setattr(bound_reply, "attach", lambda *args, **options: attached.append(
        (options.get("resumed", False), attach(*args, **options))) or attached[-1][1])
    _script(chat, "ask")
    assert chat.says("just talking", peer_kind="group", peer="-100", user="7", ambient=True) is None
    question = chat.question()
    chat.says(f"/answer {question.id} 1", peer_kind="group", peer="-100", user="7")
    assert chat.ended() is ExecutionStatus.COMPLETED
    assert attached == [(False, None), (True, None)]


def test_a_pause_nobody_in_the_chat_can_end_says_so(chat, monkeypatch):
    """A wait for a system permission has no question the chat could answer."""
    from types import SimpleNamespace

    def paused(reason):
        return SimpleNamespace(get_execution=lambda _id: SimpleNamespace(
            status=ExecutionStatus.PAUSED, reason_code=reason))

    assert _conversation._pause_note(paused("system_access_required"), "e") == _conversation.fixed_reply("system_access")
    assert _conversation._pause_note(paused("wait_open"), "e") == _conversation.fixed_reply("waiting")
    assert _conversation._pause_note(paused("user_pause"), "e") == _conversation.fixed_reply("paused")


def test_a_saved_message_is_left_for_the_next_start_while_the_worker_stops(chat, monkeypatch):
    """A turn is refused by then, so an admission would only lose the message."""
    from openprogram.interfaces.channels.inbound._journal import LeftForNextStart
    from openprogram.runtime.conversation.run_control import reset_worker_shutdown, set_worker_draining

    chat.harness.provider.add_response(ScriptedText("final answer"))
    admitted: list[str] = []
    saved = {"request_id": "channel-1", "on_admitted": lambda: admitted.append("channel-1")}
    set_worker_draining(True)
    try:
        with pytest.raises(LeftForNextStart):
            chat.says("do it", **saved)
        assert admitted == [] and chat.posted == [] and chat.edited == []
        # The stop comes while the working message is being sent.
        reset_worker_shutdown()
        post = _transport.post_message
        monkeypatch.setattr(_transport, "post_message", lambda *args, **options: (
            set_worker_draining(True), post(*args, **options))[1])
        with pytest.raises(LeftForNextStart):
            chat.says("do it", **saved)
        assert admitted == [] and chat.edited == [_conversation.fixed_reply("restarting")]
        monkeypatch.setattr(_transport, "post_message", post)
    finally:
        reset_worker_shutdown()
    # The next Worker runs it, under the same id.
    chat.says("do it", **saved)
    assert admitted == ["channel-1"]
    assert chat.edited[-1] == "final answer"
