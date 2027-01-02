"""What the iOS client's messages of approvals and questions show, and what their buttons and a typed answer send.

The client is the one ``test_ios_send`` builds, with ``TelegramWaits.swift`` and
``TelegramWaitItem.swift`` as the app has them; the Worker pushes each wait as its own frame.
"""
from __future__ import annotations

import time

import pytest

from openprogram.runtime.permissions.approvals.card_text import card_fields
from tests.integration.mobile.test_ios_send import (  # noqa: F401
    Phone,
    Worker,
    again,
    client_binary,
    connect,
    lists,
    offline,
    pytestmark,
)
from tests.support.waiting import wait_until
from tests.support.wire_frames import check_frame


class Asked:
    """A wait of the chat ``c`` as its message on the phone shows it."""

    def __init__(self, connect, **fields) -> None:  # noqa: F811
        self.phone, self.server = connect(lambda cmd, number: [])
        frame = {"type": "question.asked", "data": {
            "id": "w", "session_id": "c", "kind": "ask", "execution_id": "e", "wait_generation": 1,
            "expected_version": 1, "prompt": "", "options": [], "multi": False, "allow_custom": True, "detail": "",
            "schema": {}, "questions": [], "allowed_scopes": ["once"], "created_at": 5.0, "expires_at": 0, **fields}}
        # Two fields of a request for system access the definition does not name, and one a computer from before sends.
        named = {name: value for name, value in frame["data"].items() if name not in ("required_capabilities", "target_app", "write_root")}
        assert check_frame({**frame, "data": named})
        self.server.push(frame)
        assert wait_until(lambda: self.message)

    @property
    def message(self) -> dict | None:
        self.phone.do("messages", chat="c")
        return next(iter(self.phone.until("messages")["messages"]), None)

    @property
    def text(self) -> str:
        return self.message["message"]

    @property
    def buttons(self) -> list[str]:
        return self.message["buttons"]

    def press(self, *titles: str) -> str:
        for title in titles:
            self.phone.do("press", chat="c", button=title)
            said = self.phone.until("pressed")["message"]
        return said

    def type(self, text: str) -> None:
        self.phone.do("write", chat="c", text=text)
        self.phone.until("written", error="")

    def sent(self) -> dict:
        """The answer that went to the computer, and the only one."""
        assert wait_until(lambda: self.server.commands)
        [command] = self.server.commands
        assert check_frame(command)
        assert wait_until(lambda: self.buttons == [])
        return command["payload"]

    def asks_for_a_note(self) -> None:
        """The alert comes from the screen's queue, before or after Telegram has its answer to the press."""
        assert wait_until(lambda: (self.phone.do("messages", chat="c"), self.phone.until("messages"),
                                   any(event["event"] == "asks for a note" for event in self.phone.events))[-1])

    def nothing_sent(self) -> None:
        self.phone.shown()
        assert not self.server.commands and not self.server.chats


def test_an_approval_shows_what_it_allows_as_it_is(connect):  # noqa: F811
    command = "echo '**kept**' `id` <b>" + "x" * 20000
    wait = Asked(connect, kind="approval", tool="bash", detail="Runs `rm` *here*", args={"command": command},
                 allowed_scopes=["once", "always"])
    assert "Runs `rm` *here*" in wait.text and "echo '**kept**' `id` <b>" in wait.text
    assert wait.buttons == ["Show more", "Allow Once", "Always Allow", "Decline", "Decline with a Note"]
    assert "x" * 15000 in wait.text and command not in wait.text and "more characters are not shown" in wait.text

    assert wait.press("Show more") == ""
    assert command in wait.text and "Show more" not in wait.buttons and "are not shown" not in wait.text
    wait.nothing_sent()

    assert wait.press("Always Allow") == ""
    assert wait.sent()["answer"] == {"answer": "approve", "scope": "always"}
    assert "✓ Always Allow" in wait.text


@pytest.mark.parametrize(("button", "reason"), [("Decline", None), ("Decline with a Note", "Use trash instead.")])
def test_an_approval_is_declined_with_what_the_person_says_or_without_words(connect, button, reason):  # noqa: F811
    """The agent reads the reason as the person's words, so there is none unless they said something."""
    wait = Asked(connect, kind="approval", tool="bash", args={"command": "rm -r build"})
    wait.press(button)
    if reason:
        wait.asks_for_a_note()
        wait.nothing_sent()
        wait.phone.do("note", text=reason)
    assert wait.sent().get("reason") == reason
    assert ("Declined: Use trash instead." if reason else "✓ Declined") in wait.text


def test_a_note_does_not_decline_a_request_that_has_ended(connect):  # noqa: F811
    wait = Asked(connect, kind="approval", tool="bash", args={"command": "rm -r build"})
    wait.press("Decline with a Note")
    wait.asks_for_a_note()
    wait.server.push({"type": "question.replied", "data": {"id": "w", "session_id": "c", "answers": []}})
    assert wait_until(lambda: wait.message is None or wait.buttons == [])
    wait.phone.do("note", text="Use trash instead.")
    wait.nothing_sent()


def test_the_arguments_of_an_approval_are_shown_once(connect):  # noqa: F811
    """The computer's detail ends with the tool and its arguments."""
    wait = Asked(connect, kind="approval", tool="deploy", args={"target": "prod"},
                 detail='It runs with all your permissions.\n\ndeploy\n{\n  "target": "prod"\n}')
    assert "It runs with all your permissions." in wait.text
    assert wait.text.count("prod") == 1


@pytest.mark.parametrize(("fields", "said"), [
    ({"tool": "edit", "args": {"new_string": "b = 2\nc = 3", "file_path": "/w/src/auth.py", "old_string": "a = 1", "replace_all": False}},
     ["Editing auth.py", "Path: /w/src/auth.py", "Replace all: No", "Before:", "a = 1", "After:", "b = 2\nc = 3"]),
    ({"tool": "write", "args": {"file_path": "notes.md", "content": ""}},
     ["Editing notes.md", "Content:", "(empty)"]),
    ({"tool": "bash", "args": {"command": "rm -r build", "workdir": "/w", "timeout": 30}},
     ["Running a command", "Folder: /w", "Timeout: 30", "rm -r build"]),
    # The reason stands in the detail, in the call and in what the computer adds to it.
    ({"tool": "bash:sandbox-escalation", "detail": 'Needs the network\n\nbash\n{\n  "command": "curl x"\n}',
      "args": {"command": "curl x", "sandbox_permissions": "require_escalated", "justification": "Needs the network",
               "_sandbox_escalation": {"from": "seatbelt", "to": "hard-constraints-only", "justification": "Needs the network"}}},
     ["Running a command outside the sandbox", "Needs the network", "curl x"]),
    # A reason the computer gives twice, and the folder it names by itself.
    ({"tool": "apply_patch", "reason": "To fix it", "detail": "To fix it\nWrite access to /w", "write_root": "/w",
      "args": {"path": "/w/a.py", "input": "*** Begin Patch\n*** Update File: /w/a.py\n-a\n+b\n*** Delete File: /w/b.py\n*** End Patch"}},
     ["Editing a.py +1", "To fix it", "Write directory: /w", "Path: /w/a.py", "Changes:",
      "*** Begin Patch\n*** Update File: /w/a.py\n-a\n+b\n*** Delete File: /w/b.py\n*** End Patch"]),
    ({"tool": "permissions", "args": {"network": {"enabled": True}, "file_system": {"write": ["/w", "/x"]}}},
     ["More Access", "Network:", "On: Yes", "Files:", "Write:\n  • /w\n  • /x"]),
    ({"tool": "my_tool", "args": {"some_option": "one", "steps": [{"name": "a", "extra": None}, {"name": "b"}]}},
     ["my tool", "Some option: one", "Steps:", "1:\n  Name: a\n2:\n  Name: b"]),
    ({"tool": "my_tool", "args": "not an object"}, ["my tool", "not an object"]),
])
def test_an_approval_reads_as_lines_and_not_as_json(connect, fields, said):  # noqa: F811
    wait = Asked(connect, kind="approval", **fields)
    assert wait.text == "\n".join(said)


def _card(**facts) -> dict:
    """What a frame carries of an approval that keeps ``facts``."""
    fields = {**facts, **card_fields(facts)}
    return {"kind": "approval", "allowed_scopes": ["once", "session", "always"], "tool": fields["tool"],
            "args": fields.pop("shown_args", fields.get("args")),
            **{name: fields[name] for name in ("prompt", "prompt_zh", "options", "options_zh", "detail", "reason", "reason_zh") if fields[name]}}


@pytest.mark.parametrize(("facts", "said", "chinese"), [
    # Why, once, and what a longer yes covers; then the call, whole and once.
    ({"tool": "bash:sandbox-escalation", "kept_rules": ["bash(curl *)"], "asked_sites": [["pay.example", "ask"]],
      "args": {"command": "curl x", "sandbox_permissions": "require_escalated", "justification": "Needs the network"}},
     ["Run this command outside the sandbox?", "Needs the network", "",
      "Your website rules ask first: pay.example (set to ask).", "",
      "Allowed for this conversation or always, this is what is no longer asked about:", "bash(curl *)", "curl x"],
     ["\u5141\u8bb8\u5728\u6c99\u7bb1\u5916\u6267\u884c\u8fd9\u6761\u547d\u4ee4\uff1f", "Needs the network", "",
      "\u7f51\u7ad9\u89c4\u5219\u8981\u6c42\u5148\u8be2\u95ee\uff1apay.example\uff08\u8bbe\u4e3a\u8be2\u95ee\uff09\u3002", "",
      "\u9009\u62e9\u201c\u5141\u8bb8\u6b64\u5bf9\u8bdd\u201d\u6216\u201c\u59cb\u7ec8\u5141\u8bb8\u201d\u540e\uff0c\u4e0d\u518d\u8be2\u95ee\u7684\u662f\uff1a", "bash(curl *)", "curl x"]),
    # A long call, whose middle the computer's detail leaves out.
    ({"tool": "write", "args": {"file_path": "/w/a.txt", "content": "z" * 3000}},
     ["Run write?", "Path: /w/a.txt", "Content:", "z" * 3000],
     ["\u5141\u8bb8\u6267\u884c write\uff1f", "\u8def\u5f84\uff1a/w/a.txt", "\u5185\u5bb9\uff1a", "z" * 3000]),
    # A plan is its text and not an argument.
    ({"tool": "exit_plan_mode", "args": {"plan": "1. Read\n2. Write"}},
     ["Approve this plan?", "1. Read\n2. Write"], ["\u6279\u51c6\u8fd9\u4e2a\u8ba1\u5212\uff1f", "1. Read\n2. Write"]),
])
def test_an_approval_the_computer_words_is_read_in_the_language_of_the_phone(connect, facts, said, chinese):  # noqa: F811
    assert Asked(connect, **_card(**facts)).text == "\n".join(said)
    assert Asked(lambda answer: connect(answer, language="zh-Hans"), **_card(**facts)).text == "\n".join(chinese)


def test_an_approval_in_chinese(connect):  # noqa: F811
    wait = Asked(lambda answer: connect(answer, language="zh-Hans"), kind="approval", tool="edit_file", risk_level="medium",
                 args={"path": "src/auth.py", "old_string": "a", "new_string": "b"})
    assert wait.text == "\u4fee\u6539 auth.py\n\u98ce\u9669\uff1a\u4e2d\n\u8def\u5f84\uff1asrc/auth.py\n\u4fee\u6539\u524d\uff1a\na\n\u4fee\u6539\u540e\uff1a\nb"


def test_a_question_takes_an_option_or_what_is_typed(connect):  # noqa: F811
    wait = Asked(connect, prompt="Which one?", options=["left", "right"])
    assert wait.buttons == ["left", "right", "Decline"]
    wait.type("neither")
    assert wait.sent()["answer"] == "neither"
    assert not wait.server.chats


def test_several_options_go_as_a_list_with_what_is_typed(connect):  # noqa: F811
    wait = Asked(connect, prompt="Which ones?", options=["a", "b", "c"], multi=True)
    assert wait.press("Submit") == "Select at least one option"
    wait.press("○ a", "○ c", "✓ a")
    assert wait.buttons[:3] == ["○ a", "○ b", "✓ c"]
    wait.type("d")
    assert wait.sent()["answer"] == ["c", "d"]


def test_a_confirmation_takes_no_other_words(connect):  # noqa: F811
    wait = Asked(connect, kind="confirm", prompt="Go on?", options=["yes", "no"], allow_custom=False)
    assert "Send a message" not in wait.text
    wait.press("yes")
    assert wait.sent()["answer"] == "yes"


def test_several_questions_are_asked_one_after_another_and_answered_together(connect):  # noqa: F811
    wait = Asked(connect, kind="ask_many", questions=[
        {"prompt": "Colour?", "options": ["red", "blue"], "multi": False, "allow_custom": True},
        {"prompt": "Sizes?", "options": ["s", "m"], "multi": True, "allow_custom": True},
        {"prompt": "Name?", "options": [], "multi": False, "allow_custom": True}])
    assert "Question 1 of 3" in wait.text and "Colour?" in wait.text and "Sizes?" not in wait.text
    wait.press("red", "○ m", "Next")
    assert "✓ Colour? red" in wait.text and "✓ Sizes? m" in wait.text and "Name?" in wait.text
    wait.press("Back", "Back", "blue", "○ s", "Next")
    wait.nothing_sent()
    wait.type("Ada")
    assert wait.sent()["answer"] == ["blue", ["s"], "Ada"]


def test_a_form_is_answered_field_by_field_in_the_types_it_names(connect):  # noqa: F811
    wait = Asked(connect, kind="form", prompt="Settings", schema={
        "count": {"type": "integer", "title": "How many", "minimum": 1, "maximum": 9, "required": True},
        "mode": {"type": "string", "enum": ["fast", "slow"], "default": "slow", "required": True},
        "loud": {"type": "boolean"},
        "note": {"type": "string", "description": "Anything else"}})
    assert "How many" in wait.text and "Leave Out" not in wait.buttons
    wait.type("many")
    assert "“many” is not a whole number." in wait.text
    wait.type("10")
    assert "It must be at most 9." in wait.text
    wait.nothing_sent()
    wait.type("3")
    assert wait.buttons == ["fast", "slow (default)", "Back", "Decline"]
    wait.press("slow (default)", "Yes")
    assert "Anything else" in wait.text
    wait.press("Leave Out")
    assert wait.sent()["answer"] == {"count": 3, "mode": "slow", "loud": True}


@pytest.mark.parametrize(("fields", "said"), [
    ({"kind": "system_access", "required_capabilities": ["screen_recording"], "target_app": "Notes"}, "Screen Recording"),
    ({"kind": "human_takeover", "prompt": "Sign in"}, "hand back there"),
])
def test_what_only_the_computer_can_do_has_no_buttons_and_takes_no_words(connect, fields, said):  # noqa: F811
    wait = Asked(connect, **fields)
    assert said in wait.text and wait.buttons == []
    wait.phone.do("write", chat="c", text="done")
    assert wait_until(lambda: wait.server.chats)
    assert not wait.server.commands


def test_a_declined_question_is_told_to_the_computer(connect):  # noqa: F811
    wait = Asked(connect, prompt="Which one?")
    assert wait.buttons == ["Decline"]
    wait.press("Decline")
    assert "answer" not in wait.sent()


@pytest.mark.parametrize(("address", "plain"), [
    ("http://192.168.1.20:18109", True), ("http://studio.local:18109", True), ("http://127.0.0.1:18109", False),
    ("http://100.101.102.103:18109", False), ("https://studio.example.ts.net", False)])
def test_a_protected_form_knows_when_others_can_read_the_way_to_the_computer(connect, address, plain):  # noqa: F811
    phone, _server = connect(lambda cmd, number: [])
    phone.do("plain", address=address)
    assert phone.until("plain")["plain"] is plain


def test_a_request_after_a_new_start_does_not_take_the_place_of_an_earlier_one(connect, again):  # noqa: F811
    def place(phone: Phone, request: str, at: float) -> int:
        def asked() -> dict | None:
            # A phone that is not connected yet hears nothing: the Worker says it again.
            server.push({"type": "question.asked", "data": {
                "id": request, "session_id": "c", "kind": "ask", "execution_id": "e", "wait_generation": 1,
                "expected_version": 1, "prompt": request, "options": [], "multi": False, "allow_custom": True, "detail": "",
                "schema": {}, "questions": [], "allowed_scopes": ["once"], "created_at": at, "expires_at": 0}})
            phone.do("messages", chat="c")
            return next((message for message in phone.until("messages")["messages"] if message["buttons"]), None)
        assert wait_until(asked)
        return asked()["id"]

    phone, server = connect(lambda cmd, number: [])
    first = place(phone, "first", 2_000_000_000.0)
    time.sleep(0.3)  # The numbers are on the disk.
    phone.close()
    phone = again(server.origin)
    phone.do("read", chat="c")
    phone.until("read", found=True)
    assert place(phone, "second", 2_000_000_100.0) > first


def _cards(offline, tmp_path, *, shared=True, expires=0):
    for computer in ("one", "two"):
        lists(tmp_path, computer, "git:host/a/b", "c")
    phone = offline("repeat_send")
    phone.do("add", id="two")
    for computer in ("one", "two"):
        phone.do("offline connection", open=True, on=computer)
        phone.do("read", chat="c", on=computer)
        phone.do("wait frames", on=computer)
        request = phone.until("wait frames")["load"]
        phone.do("frame", on=computer, frame={"type": "session_loaded", "data": {
            "id": "c", "action": "load_session", "request_id": request, "active_branch_id": computer,
            "turns": [], "window": {"start": 0, "total": 0, "revision": 1}}})
        assert phone.until("read")["found"]
        data = {"id": "w" if shared or computer == "two" else "other", "session_id": "c",
                "kind": "approval", "execution_id": "e-" + computer, "wait_generation": 2,
                "expected_version": 5, "allowed_scopes": ["once"], "created_at": 5.0, "expires_at": expires}
        phone.do("frame", on=computer, frame={"type": "question.asked", "data": data})
    return phone, data


def _sent(phone, computer):
    phone.do("wait frames", on=computer)
    return phone.until("wait frames")["frames"]


def _save(phone, button="Allow Once", direct=False):
    phone.do("press", on="two", chat="c", button=button, save=True, direct=direct)
    phone.until("saved button", timeout=3)


def _tap(phone, **options):
    phone.do("press saved", on="two", chat="c", **options)
    phone.until("pressed")


@pytest.mark.parametrize("button,action", [("Allow Once", "answer"), ("Decline", "decline")])
@pytest.mark.parametrize("shared,legacy", [(True, False), (False, False), (True, True)])
def test_offline_wait_button_follows_its_message(offline, tmp_path, button, action, shared, legacy):  # noqa: F811
    phone, _ = _cards(offline, tmp_path, shared=shared)
    _save(phone, button)
    phone.do("readBranch", chat="c", branch="another", on="two")
    payload = "opw:w:approve:once" if action == "answer" else "opw:w:decline"
    for _ in range(2):
        _tap(phone, **({"payload": payload} if legacy else {}))
    assert not _sent(phone, "one")
    [frame] = _sent(phone, "two")
    assert frame["action"] == "execution.wait." + action
    assert (frame["execution_id"], frame["expected_version"]) == ("e-two", 5)
    assert (frame["payload"]["wait_id"], frame["payload"]["generation"]) == ("w", 2)


@pytest.mark.parametrize("change", ["ended", "wrong", "missing", "action", "version", "execution"])
def test_offline_wait_stale_button_cannot_answer_another_request(offline, tmp_path, change):  # noqa: F811
    phone, data = _cards(offline, tmp_path)
    _save(phone)
    if change == "ended":
        phone.do("frame", on="two", frame={"type": "question.replied", "data": {"id": "w"}})
    if change == "missing":
        phone.do("frame", on="two", frame={"type": "session_deleted", "session_id": "c"})
    if change in ("version", "execution"):
        next_data = {"execution_id": "new"} if change == "execution" else {"expected_version": 6, "wait_generation": 3}
        phone.do("frame", on="two", frame={"type": "question.asked", "data": {**data, **next_data}})
    phone.do("press saved", on="one", chat="c", wrong=change == "wrong",
             **({"payload": "opw:w:approve:session"} if change == "action" else {}))
    phone.until("pressed")
    assert not _sent(phone, "one")
    if change != "missing":
        assert not _sent(phone, "two")


def test_offline_wait_direct_new_execution_rejects_previous_keyboard(offline, tmp_path):  # noqa: F811
    phone, data = _cards(offline, tmp_path)
    phone.do("read", chat="c", on="two", direct=True)
    assert phone.until("read")["found"]
    _save(phone, direct=True)
    phone.do("frame", on="two", frame={"type": "question.asked", "data": {
        **data, "execution_id": "new", "created_at": 6.0}})
    phone.do("frame", on="two", frame={"type": "question.replied", "data": {
        "id": "w", "session_id": "c", "execution_id": "e-two"}})
    _tap(phone)
    _tap(phone, payload="opw:w:approve:once")
    assert not _sent(phone, "two")
    _save(phone, direct=True)
    _tap(phone)
    assert not _sent(phone, "one")
    [frame] = _sent(phone, "two")
    assert frame["execution_id"] == "new"


def test_offline_wait_no_actions_for_expired_request(offline, tmp_path):  # noqa: F811
    phone, _ = _cards(offline, tmp_path, expires=time.time() - 60)
    phone.do("messages", on="two", chat="c")
    [card] = phone.until("messages")["messages"]
    assert card["buttons"] == []
    assert not _sent(phone, "one") and not _sent(phone, "two")
