"""``/stop`` and ``/help`` routing and access: in a group they need full
access. ``tests/component/channels/test_channel_stop.py`` runs ``/stop``
against a live turn.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openprogram.interfaces.channels.inbound import _active_turns, _conversation, _room
from openprogram.interfaces.channels.inbound._message import ChannelMessage
from openprogram.interfaces.channels.delivery._transport import SendResult
from openprogram.interfaces.channels.base import Channel
from openprogram.runtime.execution.model import ExecutionStatus

SESSION = "faketg_session"


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(
        "openprogram.interfaces.channels.inbound._conversation._route",
        lambda channel, account_id, peer, *, rotate=True: ("main", SESSION, "base"),
    )
    _room.reset_state()
    from openprogram.interfaces.channels.inbound import _access
    _access.approve_user("faketg", "acct1", "701")
    yield
    _room.reset_state()


class _FakeChannel(Channel):
    platform_id = "faketg"

    def __init__(self) -> None:
        super().__init__(account_id="acct1")
        self.sent: list[tuple[str, str]] = []

    def run(self, stop: threading.Event) -> None:  # pragma: no cover
        pass

    def send_text_full(self, target: str, text: str) -> SendResult:
        self.sent.append((target, text))
        return SendResult.success("mid")


def _direct(text: str) -> ChannelMessage:
    return ChannelMessage(
        text=text, chat_id="701", user_id="701", user_display="Ada",
        chat_type="direct",
    )


def _group(text: str, user: str = "701") -> ChannelMessage:
    return ChannelMessage(
        text=text, chat_id="room-1", user_id=user, user_display="Ada",
        chat_type="group",
    )


def _set_group_level(monkeypatch: pytest.MonkeyPatch, level: str) -> None:
    monkeypatch.setattr(
        "openprogram.interfaces.channels.inbound._access.group_sender_access",
        lambda *args, **kwargs: level,
    )


def _no_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(**_kwargs):
        raise AssertionError("a command must not start a turn")

    monkeypatch.setattr(_conversation, "dispatch_inbound", refuse)


def test_stop_finds_a_turn_on_an_older_session_key(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "openprogram.runtime.execution.run_control.cancel_session_executions",
        lambda session_id: calls.append(session_id) or [],
    )
    _active_turns.begin("yesterday", _active_turns.ActiveTurn(
        channel="faketg", account_id="acct1", peer_id="701",
        peer_kind="direct", speaker_id="701",
    ))
    try:
        reply = _conversation.stop_current_work(
            channel="faketg", account_id="acct1", peer_kind="direct", peer_id="701",
        )
    finally:
        _active_turns.end("yesterday")

    assert sorted(calls) == sorted([SESSION, "yesterday"])
    assert reply == "现在没有正在进行的任务。"


def test_stop_never_starts_a_new_generation(monkeypatch) -> None:
    routed: list[bool] = []
    monkeypatch.setattr(
        "openprogram.interfaces.channels.inbound._conversation._route",
        lambda channel, account_id, peer, *, rotate=True: routed.append(rotate) or ("main", SESSION, "base"),
    )
    monkeypatch.setattr(
        "openprogram.runtime.execution.run_control.cancel_session_executions",
        lambda session_id: [],
    )
    _conversation.stop_current_work(
        channel="faketg", account_id="acct1", peer_kind="direct", peer_id="701",
    )
    assert routed == [False]


@pytest.mark.parametrize(("status", "text"), [
    (ExecutionStatus.CANCELLING, "已停止。"),
    (ExecutionStatus.CANCELLED, "已停止。"),
    (ExecutionStatus.COMPLETED, "(empty reply)"),
])
def test_a_stopped_turn_with_no_text_says_it_stopped(status, text) -> None:
    store = SimpleNamespace(get_execution=lambda _id: SimpleNamespace(status=status))
    assert _conversation._empty_reply_text(store, "e1") == text


def test_a_limited_conversation_says_when_it_goes_on_and_takes_continue(monkeypatch) -> None:
    from openprogram.interfaces.channels.inbound import _limits
    from openprogram.runtime.conversation import limit_continuation

    _no_dispatch(monkeypatch)
    view = {"reply_id": "r", "state": "waiting", "continues_at": 9_000.0, "resets_at": 8_990.0, "max_in_a_row": 3}
    monkeypatch.setattr(limit_continuation, "of_conversation", lambda session_id: {"e1": view} if session_id == SESSION else {})
    assert "自动继续" in _limits.after_failure(SESSION, "e1") and _limits.after_failure(SESSION, "other") == ""
    assert "/continue cancel" in _limits.limit_line(view, now=1_000.0)
    for state in ("cancelled", "off", "stopped", "expired", "failed"):
        assert _limits.limit_line({**view, "state": state}, now=1_000.0).endswith("可以让它到时继续。")
        assert _limits.limit_line({**view, "state": state}, now=10_000.0).endswith("发送 /continue 可以现在继续。")
    assert _limits.limit_line({"state": "not_continued", "why": "helper"}) == ""

    asked: list[tuple] = []
    monkeypatch.setattr(limit_continuation, "latest", lambda _session: view)
    monkeypatch.setattr(limit_continuation, "ask", lambda *args: asked.append(("ask", *args)) or view)
    monkeypatch.setattr(limit_continuation, "cancel",
                        lambda *args: asked.append(("cancel", *args)) or {**view, "state": "cancelled"})
    channel = _FakeChannel()
    for text in ("/continue", "/continue cancel", "/continue later"):
        channel._dispatch_and_reply(_direct(text))
    assert asked == [("ask", SESSION, "r"), ("cancel", SESSION, "r")]
    assert "已取消自动继续" in channel.sent[1][1] and channel.sent[2][1] == _limits.USAGE
    monkeypatch.setattr(limit_continuation, "latest", lambda _session: None)
    channel._dispatch_and_reply(_direct("/continue"))
    assert channel.sent[-1][1] == _limits.NOTHING_TO_CONTINUE


def test_pull_requests_answers_for_the_conversation_of_the_chat(monkeypatch) -> None:
    from openprogram.operations import pull_request_command

    _no_dispatch(monkeypatch)
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(pull_request_command, "run",
                        lambda args, *, session_id: asked.append((args, session_id)) or "#7 is closed.")
    channel = _FakeChannel()
    channel._dispatch_and_reply(_direct("/pull-requests 7 close"))
    assert asked == [("7 close", SESSION)] and channel.sent[0][1] == "#7 is closed."
    channel._dispatch_and_reply(_direct("/help"))
    assert "/pull-requests" in channel.sent[1][1]


def test_routine_is_answered_at_once_and_a_run_becomes_a_turn(monkeypatch) -> None:
    from openprogram.extensions.skills import routines

    turns: list[str] = []
    monkeypatch.setattr(_conversation, "dispatch_inbound", lambda **options: turns.append(options["user_text"]))
    monkeypatch.setattr(_room, "activation", lambda *args: "mention")
    _set_group_level(monkeypatch, "full")
    routines.save(routines.Routine("Invoice", "Bills a client.", [routines.Input("client")], ["Bill {client}."]))
    channel = _FakeChannel()
    channel._dispatch_and_reply(_direct("/routine"))
    assert "invoice (client=…)" in channel.sent[0][1] and turns == []
    channel._dispatch_and_reply(_group("/routine run invoice client=Ada"))
    assert len(channel.sent) == 1 and turns[0].endswith("Inputs:\n- client: Ada")


def test_research_begins_a_turn_and_its_report_comes_as_a_file(monkeypatch) -> None:
    from openprogram.programs.tools.knowledge.research import command, control, export

    turns, sent, created = [], [], []
    monkeypatch.setattr(_conversation, "dispatch_inbound", lambda **options: turns.append(options["user_text"]))
    monkeypatch.setattr(_conversation, "_load_or_init_session", lambda **options: created.append(options["session_key"]) or ({}, []))
    monkeypatch.setattr(command, "research_command", lambda context, raw: (
        {"send_text": f"Research: {raw}"} if command.begins_question(raw) else {"text": f"{context['scoped']} status"}))
    channel = _FakeChannel()
    channel._dispatch_and_reply(_direct("/research How many trams?"))
    assert turns == ["Research: How many trams?"] and created == [SESSION] and channel.sent == []
    channel._dispatch_and_reply(_direct("/deep-research"))
    assert channel.sent == [("701", "True status")] and created == [SESSION]

    monkeypatch.setattr(control, "current", lambda _session: {"id": "r"})
    monkeypatch.setattr(control, "read_report", lambda _session, _id: {"title": "Trams", "language": "en"})
    monkeypatch.setattr(export, "export", lambda _report, form, _language: form.encode())
    channel.send_file = lambda target, path, thread_id=None: sent.append((target, path[-10:], open(path, "rb").read())) or SendResult.success()
    channel._dispatch_and_reply(_direct("/research report docx"))
    assert sent == [("701", "Trams.docx", b"docx")] and len(channel.sent) == 1
    monkeypatch.setattr(control, "read_report", lambda _session, _id: None)
    channel._dispatch_and_reply(_direct("/research report pdf"))
    assert "还没有报告" in channel.sent[1][1]


@pytest.mark.parametrize("command", ["/stop", "/continue", "/pull-requests 7 close", "/routine", "/research trams", "/help"])
def test_group_member_without_full_access_is_refused(command, monkeypatch) -> None:
    _no_dispatch(monkeypatch)
    _set_group_level(monkeypatch, "chat")
    monkeypatch.setattr(
        "openprogram.runtime.execution.run_control.cancel_session_executions",
        lambda session_id: pytest.fail("must not cancel"),
    )
    channel = _FakeChannel()
    channel._dispatch_and_reply(_group(command, user="702"))
    assert len(channel.sent) == 1
    assert "只能聊天" in channel.sent[0][1]


def test_group_member_with_full_access_stops_without_a_mention(monkeypatch) -> None:
    _no_dispatch(monkeypatch)
    _set_group_level(monkeypatch, "full")
    calls: list[str] = []
    monkeypatch.setattr(
        "openprogram.runtime.execution.run_control.cancel_session_executions",
        lambda session_id: calls.append(session_id) or [],
    )
    monkeypatch.setattr(_room, "activation", lambda *args: "mention")
    channel = _FakeChannel()
    channel._dispatch_and_reply(_group("/stop"))
    assert calls == [SESSION]
    assert channel.sent == [("room-1", "现在没有正在进行的任务。")]


def test_help_lists_every_command(monkeypatch) -> None:
    _no_dispatch(monkeypatch)
    channel = _FakeChannel()
    channel._dispatch_and_reply(_direct("/help"))
    assert len(channel.sent) == 1
    for command in _room.COMMANDS:
        assert command in channel.sent[0][1]
