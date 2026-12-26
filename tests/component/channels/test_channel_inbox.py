"""Messages a chat app handed out are kept until their turn is admitted.

The platform hands a message out once. A worker that stops while a message
waits behind a running turn has to answer it after the restart, exactly once.
"""
from __future__ import annotations

import json
import stat
import sys
import threading
import time

import pytest

from openprogram.host._platform.language import speaking
from openprogram.interfaces.channels import accounts, base
from openprogram.interfaces.channels.delivery._transport import SendResult
from openprogram.interfaces.channels.implementations import wechat as wechat_module
from openprogram.interfaces.channels.implementations.slack import SlackChannel
from openprogram.interfaces.channels.implementations.wechat import WechatChannel
from openprogram.interfaces.channels.inbound import _access, _conversation, _journal, _room
from openprogram.interfaces.channels.inbound._message import Attachment, ChannelMessage


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "state"
    folder.mkdir(mode=0o700)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: folder)
    _forget_process(monkeypatch)
    accounts.save_credentials("wechat", "a1", {
        "bot_token": "T", "ilink_bot_id": "b", "ilink_user_id": "u1"})
    _access.approve_user("wechat", "a1", "u1")
    monkeypatch.setattr(_conversation, "_route", lambda *_a, **_k: ("main", "s1", None))
    monkeypatch.setattr(base._TypingIndicator, "start", lambda self: None)
    return folder


def _forget_process(monkeypatch) -> None:
    """What a worker process holds in memory is gone after a restart."""
    _journal.reset_state()
    _room.reset_state()
    monkeypatch.setattr(base, "_INBOUND_ORDER", base._InboundOrder())
    monkeypatch.setattr(_conversation, "_SESSION_LOCKS", {})


def _text(number: int, **extra) -> dict:
    return {"message_type": 1, "from_user_id": "u1", "message_id": number,
            "item_list": [{"type": 1, "text_item": {"text": f"MESSAGE-{number}"}}], **extra}


def _serve(monkeypatch, answers: list[dict], then=lambda: None) -> threading.Event:
    """iLink hands out ``answers`` one poll each; the adapter then stops."""
    stop = threading.Event()
    polls = iter(answers)

    class _Answer:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self.data

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, _url, **_kwargs):
            data = next(polls, None)
            if data is None:
                try:
                    then()
                finally:
                    stop.set()
                data = {}
            return _Answer(data)

    monkeypatch.setattr(wechat_module, "_wechat_client", lambda _base: _Client())
    return stop


def _inbox() -> list:
    return sorted((accounts.account_dir("wechat", "a1") / "inbox").glob("*.message"))


def _until(condition) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_message_waiting_behind_a_turn_is_answered_once_after_a_restart(state, monkeypatch):
    release, started = threading.Event(), []
    saved_before_confirmed: list[int] = []
    save_cursor = wechat_module._save_cursor_for_account
    monkeypatch.setattr(wechat_module, "_save_cursor_for_account", lambda account, cursor: (
        saved_before_confirmed.append(len(_inbox())), save_cursor(account, cursor)))

    def turn(**kwargs):
        started.append(kwargs["user_text"])
        kwargs["on_admitted"]()
        release.wait(20)

    monkeypatch.setattr(_conversation, "_run_session_turn", turn)
    stop = _serve(monkeypatch, [
        {"get_updates_buf": "c1", "msgs": [_text(1)]}, {"get_updates_buf": "c2", "msgs": [_text(2)]},
    ], then=lambda: _until(lambda: started and len(_inbox()) == 1))
    first = WechatChannel("a1")
    first.run_forever(stop)
    try:
        # The first message belongs to its admitted turn, the second to its file.
        assert started == ["MESSAGE-1"]
        [left] = _inbox()
        assert "MESSAGE-2" in left.read_text(encoding="utf-8")
        assert saved_before_confirmed[-1] >= 1
        if sys.platform != "win32":
            assert stat.S_IMODE(left.stat().st_mode) == 0o600

        # The worker ends here: what it held in memory never continues.
        _forget_process(monkeypatch)
        again: list[str] = []
        monkeypatch.setattr(_conversation, "_run_session_turn", lambda **kwargs: (
            again.append(kwargs["user_text"]), kwargs["on_admitted"]())[1])
        # iLink may hand out the last answer again: its cursor was not confirmed.
        stop = _serve(monkeypatch, [{"get_updates_buf": "c2", "msgs": [_text(2)]}],
                      then=lambda: _until(lambda: again and not _inbox()))
        WechatChannel("a1").run_forever(stop)
        assert again == ["MESSAGE-2"]
        assert _inbox() == []
    finally:
        monkeypatch.setattr(_conversation, "_run_session_turn", lambda **_kwargs: None)
        release.set()


def _left_by_the_last_worker(monkeypatch) -> None:
    _journal.record("wechat", "a1", ChannelMessage(text="MESSAGE-1", chat_id="u1", user_id="u1", message_id="1"))
    _forget_process(monkeypatch)


def test_a_message_the_stopping_worker_did_not_start_keeps_its_file(state, monkeypatch):
    from openprogram.runtime.conversation import run_control

    bodies: list[str] = []
    replies: list[str] = []
    monkeypatch.setattr(_conversation, "_already_admitted", lambda *_a: False)
    monkeypatch.setattr(_conversation, "_run_turn_body", lambda **kwargs: bodies.append(kwargs["user_text"]))
    monkeypatch.setattr(WechatChannel, "send_text_full",
                        lambda self, target, text, thread_id=None: replies.append(text) or SendResult.success(""))
    handled = threading.Event()
    dispatch = WechatChannel._dispatch_in_order
    monkeypatch.setattr(WechatChannel, "_dispatch_in_order", lambda self, *args: (
        dispatch(self, *args), handled.set()))
    run_control.set_worker_draining(True)
    try:
        for _restart in range(_journal.MAX_ATTEMPTS + 1):
            handled.clear()
            WechatChannel("a1").run_forever(_serve(
                monkeypatch, [] if _inbox() else [{"get_updates_buf": "c1", "msgs": [_text(1)]}],
                then=lambda: handled.wait(20)))
            _forget_process(monkeypatch)
            # Being left again is not an attempt that ended the worker.
            assert len(_inbox()) == 1
    finally:
        run_control.reset_worker_shutdown()
    assert bodies == [] and replies == []
    WechatChannel("a1").run_forever(_serve(monkeypatch, [], then=lambda: _until(lambda: not _inbox())))
    assert bodies == ["MESSAGE-1"]


def test_a_left_message_waits_for_the_turn_the_restart_continues(state, monkeypatch):
    """It waited behind that turn before the restart. Sent at once it would
    replace the turn, and a branch in use is no reason to give it back."""
    from openprogram.runtime.execution.branch_holder import RUNNING, BranchTaken, Claim, Holder
    from openprogram.runtime.execution.recovery import restart

    undecided, busy = [True, True, False], [False, False, True]
    order: list[str] = []

    def settling(_store, _session):
        order.append("undecided" if undecided[0] else "decided")
        return undecided.pop(0) if len(undecided) > 1 else undecided[0]

    def take(session_id, **_work):
        order.append("free" if busy[0] else "busy")
        if busy.pop(0) if len(busy) > 1 else busy[0]:
            return Claim(session_id)
        raise BranchTaken(session_id, Holder("", RUNNING, claim=Claim(session_id)))

    replies: list[str] = []
    monkeypatch.setattr(restart, "conversation_settling", settling)
    monkeypatch.setattr(_conversation, "RESTART_POLL_SECONDS", 0.01)
    monkeypatch.setattr(_conversation, "take", take)
    monkeypatch.setattr(_conversation, "_already_admitted", lambda *_a: False)
    monkeypatch.setattr(_conversation, "_run_turn_body", lambda **kwargs: order.append(kwargs["user_text"]))
    monkeypatch.setattr(WechatChannel, "send_text_full",
                        lambda self, target, text, thread_id=None: replies.append(text) or SendResult.success(""))
    _left_by_the_last_worker(monkeypatch)
    WechatChannel("a1").run_forever(_serve(monkeypatch, [], then=lambda: _until(lambda: not _inbox())))
    assert replies == []
    assert [step for step in order if step != "decided"] == [
        "undecided", "undecided", "busy", "busy", "free", "MESSAGE-1"]


def test_a_message_that_starts_no_turn_leaves_no_file(state, monkeypatch):
    monkeypatch.setattr(_conversation, "_run_session_turn", lambda **_k: _conversation.fixed_reply("busy"))
    replies: list[str] = []
    monkeypatch.setattr(WechatChannel, "send_text_full",
                        lambda self, target, text, thread_id=None: replies.append(text) or SendResult.success(""))
    stop = _serve(monkeypatch, [{"get_updates_buf": "c1", "msgs": [
        _text(1), _text(2, from_user_id="a stranger"), {"message_type": 1, "from_user_id": "u1", "message_id": 3,
                                                       "item_list": [{"type": 1, "text_item": {"text": "/stop"}}]},
    ]}], then=lambda: _until(lambda: len(replies) == 3 and not _inbox()))
    WechatChannel("a1").run_forever(stop)
    # The message is in English, so its answer is.
    with speaking("en"):
        assert _conversation.fixed_reply("busy") in replies


def test_messages_too_old_to_answer_get_one_notice(state, monkeypatch):
    for number in (1, 2):
        entry = _journal.record("wechat", "a1", ChannelMessage(
            text=f"old {number}", chat_id="u1", user_id="u1", message_id=str(number)))
        data = json.loads(entry.path.read_text(encoding="utf-8"))
        data["received_at"] -= _journal.MAX_AGE_SECONDS + 1
        entry.path.write_text(json.dumps(data), encoding="utf-8")
    _forget_process(monkeypatch)
    ran, notices = [], []
    monkeypatch.setattr(_conversation, "_run_session_turn", lambda **kwargs: ran.append(kwargs))
    monkeypatch.setattr(WechatChannel, "send_text_full",
                        lambda self, target, text, thread_id=None: notices.append((target, text)) or SendResult.success(""))
    WechatChannel("a1").run_forever(_serve(monkeypatch, []))
    with speaking("en"):
        assert notices == [("u1", base.unanswered_notice())]
    assert ran == [] and _inbox() == []


def test_a_message_that_keeps_ending_the_worker_is_given_up(state, monkeypatch):
    _journal.record("wechat", "a1", ChannelMessage(text="x", chat_id="u1", user_id="u1", message_id="1"))
    for _attempt in range(_journal.MAX_ATTEMPTS):
        _journal.reset_state()
        again, given_up = _journal.take_left("wechat", "a1")
        assert len(again) == 1 and not given_up
    _journal.reset_state()
    again, given_up = _journal.take_left("wechat", "a1")
    assert not again and len(given_up) == 1


def test_a_second_adapter_does_not_take_what_the_first_still_handles(state):
    entry = _journal.record("wechat", "a1", ChannelMessage(text="x", chat_id="u1", user_id="u1", message_id="1"))
    assert _journal.take_left("wechat", "a1") == ([], [])
    entry.remove()


def test_a_chat_is_answered_when_its_message_cannot_be_saved(state, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("openprogram.state.files.private._atomic_write", full)
    ran = []
    monkeypatch.setattr(_conversation, "_run_session_turn", lambda **kwargs: ran.append(kwargs["user_text"]))
    WechatChannel("a1").run_forever(_serve(
        monkeypatch, [{"msgs": [_text(1)]}], then=lambda: _until(lambda: ran)))
    assert ran == ["MESSAGE-1"]


def test_group_messages_nobody_addressed_to_the_bot_are_not_saved(state):
    adapter = WechatChannel("a1")

    def said(**extra):
        return adapter._must_answer(ChannelMessage(text="hi", chat_id="g1", chat_type="group", **extra))

    _room.set_activation("wechat", "a1", "g1", "mention")
    assert not said() and said(mentioned=True)
    _room.set_activation("wechat", "a1", "g1", "always")
    assert said() and not said(from_bot=True)


def test_a_saved_slack_file_is_fetched_with_the_token_that_is_not_saved(state):
    adapter = SlackChannel.__new__(SlackChannel)
    adapter.account_id, adapter.bot_token = "s1", "xoxb-secret"
    message = ChannelMessage(text="see", chat_id="D1", user_id="U1", message_id="1", attachments=(
        Attachment(name="a.txt", url="https://files.slack.com/a", headers=adapter._file_headers()),))
    entry = _journal.record("slack", "s1", message)
    assert "xoxb-secret" not in entry.path.read_text(encoding="utf-8")
    _journal.reset_state()
    [left], _ = _journal.take_left("slack", "s1")
    assert adapter.restored(left.message) == message
