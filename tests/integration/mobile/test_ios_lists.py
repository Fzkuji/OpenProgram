"""The lists of the iOS App: what is unread, on top and muted, the line under a row, and the search over them.

The app's own Swift files run against a loopback Worker, as in ``test_ios_send.py``, whose client this uses.
"""
from __future__ import annotations

import pytest

from tests.support.waiting import wait_until
from tests.integration.mobile.test_ios_send import (  # noqa: F401  (fixtures)
    NOWHERE, Phone, Worker, again, ack, client_binary, kept, lists, offline, pushed, reply, rows, tabs)
from tests.integration.mobile.test_ios_send import pytestmark  # noqa: F401


class SearchingWorker(Worker):
    """A Worker that answers a search with ``found``, or not at all while it is None."""

    def __init__(self, **options) -> None:
        super().__init__(lambda cmd, number: [ack(cmd)], **options)
        self.found: list[dict] | None = []
        self.searches: list[dict] = []
        self.agents = [{"id": "main", "name": "Agent"}]

    def _reply(self, cmd: dict):
        if cmd.get("action") != "search_messages":
            return super()._reply(cmd)
        self.searches.append(cmd)
        return [] if self.found is None else [self.results(cmd)]

    def results(self, cmd: dict, **fields) -> dict:
        return {"type": "search_results", "data": {"results": self.found, "request_id": cmd["request_id"], **fields}}


@pytest.fixture
def worker():
    server = SearchingWorker()
    yield server
    server.close()


def shown(phone: Phone) -> dict:
    """The lists as Telegram is given them."""
    phone.do("lists")
    return phone.until("lists")


def call(phone: Phone, name: str, **fields) -> dict:
    phone.do("call", name=name, **fields)
    return phone.until("answer", to=name)


def connected(phone: Phone) -> Phone:
    """The phone, once it has the Worker's lists. After a start it has those it kept before it has the Worker."""
    def reached() -> bool:
        phone.do("reached")
        return phone.until("reached")["open"]

    assert wait_until(lambda: "gone" not in phone.shown("c") and shown(phone)["agents"] and reached())
    return phone


def numbers(phone: Phone, chat: str) -> dict:
    return next(item for row in rows(phone) for item in row["chats"] if item["id"] == chat)


def update(chat: str, **fields) -> dict:
    return {"type": "session_updated", "data": {"id": chat, **fields}}


class Read:
    """What Telegram was told of what is read, as it comes."""

    def __init__(self, phone: Phone) -> None:
        self.phone, self.all = phone, []

    def marks(self) -> list[dict]:
        self.all += pushed(self.phone)["read"]
        return self.all

    def number(self, side: str) -> int | None:
        """The last number put on the row."""
        return next((mark["unread"] for mark in reversed(self.marks()) if mark["side"] == side and not mark["topic"]), None)

    def is_read(self, side: str, topic: int) -> bool:
        return any((mark["side"], mark["topic"]) == (side, topic) for mark in self.marks())


# -- What is unread ---------------------------------------------------------


def test_the_number_on_a_row_follows_what_becomes_unread_and_read_at_the_computer(again, worker):  # noqa: F811
    phone = connected(again(worker.origin))
    chat, told = numbers(phone, "c"), Read(phone)
    assert shown(phone)["projects"][0]["unread"] == 0
    pushed(phone)

    worker.push(update("c", unread=True, updated_at=20.0, last={"role": "assistant", "text": "It is done."}))
    assert wait_until(lambda: told.number("forum") == 1 and told.number("agent") == 1)
    assert not told.is_read("forum", chat["topic"])
    # Another reply in the same chat: it is one unread chat.
    worker.push(update("c", unread=True, updated_at=30.0, last={"role": "assistant", "text": "And tested."}))
    assert wait_until(lambda: "And tested." in [message["text"] for message in pushed(phone)["messages"]])
    assert shown(phone)["projects"][0]["unread"] == 1

    told.all.clear()
    worker.push(update("c", unread=False))
    assert wait_until(lambda: told.number("forum") == 0 and told.number("agent") == 0)
    # The chat itself is read in both the rows it is in.
    assert told.is_read("forum", chat["topic"]) and told.is_read("agent", chat["direct"])


def test_a_chat_read_on_the_phone_is_read_in_its_other_row_and_at_the_computer(again, worker):  # noqa: F811
    worker.rows = {"c": {"unread": True, "updated_at": 9.0}}
    phone = connected(again(worker.origin))
    chat, told = numbers(phone, "c"), Read(phone)
    assert shown(phone)["projects"][0]["unread"] == 1
    pushed(phone)
    call(phone, "messages.readDiscussion", chat="c")
    assert wait_until(lambda: told.number("forum") == 0 and told.number("agent") == 0)
    assert told.is_read("agent", chat["direct"])
    assert wait_until(lambda: worker.marked)
    assert not phone.shown("c")["unread"]


@pytest.mark.parametrize("side", ["forum", "agent"])
def test_a_row_read_from_the_list_has_all_its_chats_read(again, worker, side):  # noqa: F811
    worker.rows = {"c": {"unread": True, "updated_at": 9.0}}
    phone = connected(again(worker.origin))
    chat, told = numbers(phone, "c"), Read(phone)
    pushed(phone)
    assert call(phone, "messages.markDialogUnread", chat="c", side=side, **{"with": {"flags": 1}})["error"]
    assert "error" not in call(phone, "messages.markDialogUnread", chat="c", side=side, **{"with": {"flags": 0}})
    assert wait_until(lambda: told.number("forum") == 0 and told.number("agent") == 0)
    assert told.is_read("forum", chat["topic"]) and told.is_read("agent", chat["direct"])
    assert wait_until(lambda: worker.marked)


@pytest.mark.parametrize(("side", "name"), [("forum", "channels.readHistory"), ("agent", "messages.readHistory")])
def test_a_row_scrolled_to_its_end_keeps_the_number_of_its_unread_chats(again, worker, side, name):  # noqa: F811
    """Telegram takes all of a row for read where the chats of it are shown together."""
    worker.rows = {"c": {"unread": True, "updated_at": 9.0}}
    phone = connected(again(worker.origin))
    told = Read(phone)
    pushed(phone)
    told.all.clear()
    assert "error" not in call(phone, name, chat="c", side=side)
    assert wait_until(lambda: told.number(side) == 1)
    assert phone.shown("c")["unread"] and not worker.marked

    # Its newest message went after Telegram read it: a lower mark would be corrected without end.
    told.all.clear()
    assert "error" not in call(phone, name, chat="c", side=side, **{"with": {"max_id": 2_000_000_000}})
    assert wait_until(lambda: told.number(side) == 1)
    assert [mark["upTo"] for mark in told.all if mark["side"] == side and not mark["topic"]][-1] == 2_000_000_000


def test_a_chat_unread_at_the_computer_alone_is_read_as_it_is_opened(again, worker):  # noqa: F811
    """Telegram has it as read, so it does not say that the person read it."""
    worker.turns = [reply(0, "answer")]
    phone = again(worker.origin)
    phone.do("read", chat="c")
    phone.until("read", found=True)
    worker.push(update("c", unread=True))
    assert wait_until(lambda: phone.shown("c")["unread"])
    phone.do("open", chat="c")
    assert wait_until(lambda: worker.marked)
    assert not phone.shown("c")["unread"]


# -- The line under a row ---------------------------------------------------


def test_a_row_shows_what_was_said_last_and_by_whom(again, worker):  # noqa: F811
    worker.rows = {"c": {"preview": "Fix the build", "updated_at": 9.0, "last": {"role": "assistant", "text": "It is fixed."}}}
    phone = again(worker.origin)
    assert wait_until(lambda: shown(phone)["projects"][0].get("text") == "It is fixed.")
    assert shown(phone)["projects"][0]["out"] is False
    # A Worker from before says only what the person wrote.
    worker.push(update("c", preview="And the tests", updated_at=10.0, last=None))
    assert wait_until(lambda: shown(phone)["projects"][0].get("text") == "And the tests")
    assert shown(phone)["projects"][0]["out"] is True


# -- What is on top, and what makes no sound --------------------------------


def test_a_chat_pinned_in_telegram_is_pinned_at_the_computer(again, worker):  # noqa: F811
    phone = connected(again(worker.origin))
    chat = numbers(phone, "c")
    pushed(phone)
    assert "error" not in call(phone, "messages.reorderPinnedForumTopics", row=f"p{rows(phone)[0]['channel']}", topics=[chat["topic"]])
    assert wait_until(lambda: [(cmd["session_id"], cmd["pinned"]) for cmd in worker.changes] == [("c", True)])
    # Its other row shows it so too.
    assert {"topic": chat["direct"], "pinned": True} in pushed(phone)["pinned"]
    call(phone, "messages.reorderPinnedForumTopics", row=f"p{rows(phone)[0]['channel']}", topics=[])
    assert wait_until(lambda: [cmd["pinned"] for cmd in worker.changes] == [True, False])


def test_a_name_is_kept_by_the_computer_and_an_icon_is_refused(again, worker):  # noqa: F811
    phone = connected(again(worker.origin))
    assert call(phone, "messages.editForumTopic", chat="c", topic="topic_id", **{"with": {"icon_emoji_id": 5}})["error"]
    assert worker.changes == []
    assert "error" not in call(phone, "messages.editForumTopic", chat="c", topic="topic_id", **{"with": {"title": "Mine"}})
    assert wait_until(lambda: [cmd["title"] for cmd in worker.changes] == ["Mine"])


def test_pinned_projects_and_agents_stay_on_top_in_their_order(again, tmp_path):  # noqa: F811
    lists(tmp_path, "one", "git:host/a/b", "c")
    lists(tmp_path, "two", None, "e")
    phone = again([NOWHERE, NOWHERE])
    first, second = (row["channel"] for row in rows(phone))
    [agent, *_] = [row["name"] for row in shown(phone)["agents"]]
    before = tabs(phone)
    assert "error" not in call(phone, "messages.reorderPinnedDialogs", rows=[f"p{second}", f"p{first}"])
    call(phone, "messages.reorderPinnedDialogs", rows=[agent], **{"with": {"folder_id": 1}})
    # Each tab has those of its projects on top, and Telegram reads the tabs again.
    after = tabs(phone)
    assert [tab["pinned"] for tab in after["tabs"]] == [[first], [second]]
    assert after["again"] == before["again"] + 1
    names = {row["channel"]: row["name"] for row in rows(phone)}
    phone.close()

    phone = again([NOWHERE, NOWHERE])
    found = shown(phone)
    assert found["pinned projects"] == [names[second], names[first]]
    assert found["pinned agents"] == [agent]
    assert all(row["pinned"] for row in found["projects"])
    assert [row["name"] for row in found["agents"] if row["pinned"]] == [agent]
    call(phone, "messages.reorderPinnedDialogs", rows=[])
    assert shown(phone)["pinned projects"] == [] and shown(phone)["pinned agents"] == [agent]


def test_what_is_muted_stays_muted(again, tmp_path):  # noqa: F811
    lists(tmp_path, "one", None, "c")
    phone = again(NOWHERE)
    forever = 2 ** 31 - 1
    row = f"p{rows(phone)[0]['channel']}"
    assert "error" not in call(phone, "account.updateNotifySettings", row=row, silent=True, **{"mute until": forever})
    call(phone, "account.updateNotifySettings", chat="c", **{"mute until": forever})
    phone.close()
    phone = again(NOWHERE)
    [project] = shown(phone)["projects"]
    assert (project["muted"], project["silent"]) == (forever, True)
    call(phone, "account.updateNotifySettings", row=row, **{"mute until": 0})
    [project] = shown(phone)["projects"]
    assert project["muted"] == 0 and "silent" not in project


# -- Search -----------------------------------------------------------------


# Numbers of messages follow the second they are written at, from 2020 on.
NEW = 1_700_000_000


def hit(chat: str, message: str | None = None, text: str = "", **fields) -> dict:
    kind = {"match_kind": "message", "message_id": message, "preview": text, "role": "assistant", "timestamp": 6.0}
    return {"session_id": chat, "session_title": "Chat", **(kind if message else {"match_kind": "title", "message_id": None}), **fields}


def test_a_search_finds_what_the_phone_has_not_read(again, worker):  # noqa: F811
    worker.rows = {"c": {"title": "Builds", "preview": "Fix the build", "updated_at": NEW + 600.0}}
    worker.turns = [reply(number, f"answer {number}") for number in range(4)]
    for number, turn in enumerate(worker.turns):
        for row in turn["rows"]:
            row["timestamp"] += NEW + 60 * number
    phone = connected(again(worker.origin))
    pushed(phone)
    worker.found = [hit("c", "a1", "the answer 1 it gave", timestamp=NEW + 66.0), hit("elsewhere", "a2", "answer"),
                    hit("c", "a3", "of a linked computer", machine_id="m2")]
    [found] = call(phone, "messages.searchGlobal", **{"with": {"q": " answer 1 "}})["found"]
    assert (found["text"], found["out"]) == ("the answer 1 it gave", False)
    [asked] = worker.searches
    assert (asked["query"], asked["include_archived"], asked["include_titles"]) == ("answer 1", False, True)
    # Telegram keeps nothing of a search: a chat's messages are still told as they come.
    assert pushed(phone)["messages"] == []

    # The app was ended and started since, twice: once with the number in the line written for it, once with it put together.
    for _ in range(2):
        phone.close()
        phone = connected(again(worker.origin))
        assert call(phone, "messages.searchGlobal", **{"with": {"q": "answer 1"}})["found"][0]["id"] == found["id"]

    # Opened from there, the chat is read back to the message, which has that number.
    phone.do("reach", chat="c", id=found["id"])
    reached = phone.until("reached message")
    assert reached["text"] == "answer 1"
    assert reached["id"] == found["id"]
    assert call(phone, "messages.searchGlobal", **{"with": {"q": "answer 1"}})["found"][0]["text"] == "answer 1"


def test_a_title_a_search_finds_is_its_chat(again, worker):  # noqa: F811
    worker.rows = {"c": {"title": "Builds", "preview": "Fix them", "updated_at": 9.0}}
    phone = connected(again(worker.origin))
    worker.found = [hit("c")]
    assert [found["text"] for found in call(phone, "messages.searchGlobal", **{"with": {"q": "builds"}})["found"]] == ["Fix them"]


def test_a_search_that_was_typed_on_gives_way_to_the_next(again, worker):  # noqa: F811
    phone = connected(again(worker.origin))
    worker.found = None
    phone.do("call", name="messages.searchGlobal", **{"with": {"q": "bu"}})
    assert wait_until(lambda: worker.searches)
    worker.found = [hit("c")]
    phone.do("call", name="messages.searchGlobal", **{"with": {"q": "build"}})
    assert phone.until("answer")["error"] == "SEARCH_REPLACED"
    assert len(phone.until("answer")["found"]) == 1
    # The answer to the one before comes late and changes nothing.
    worker.push(worker.results(worker.searches[0]))
    assert len(call(phone, "messages.searchGlobal", **{"with": {"q": "build"}})["found"]) == 1


def test_a_search_with_no_computer_looks_through_what_the_phone_has(again, tmp_path):  # noqa: F811
    lists(tmp_path, "one", None, "c", "d")
    phone = again(NOWHERE)
    assert len(call(phone, "messages.searchGlobal", **{"with": {"q": "D on"}})["found"]) == 1
    assert call(phone, "messages.searchGlobal", **{"with": {"q": "nothing"}})["found"] == []
