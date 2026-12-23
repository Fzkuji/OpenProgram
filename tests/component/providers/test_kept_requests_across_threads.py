"""What requests keep is shared by the threads that send them.

Two branches of one conversation, or a turn and a side call on its history,
read and extend the same kept lists at once (``shared.list_values``,
``shared.wire_history``).
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from openprogram.models.providers.shared import wire_history
from openprogram.models.providers.shared.list_values import CHECK_ENV, KeptLists
from openprogram.models.providers.shared.message_history import MESSAGES, message_bytes
from openprogram.models.providers.types import Context, UserMessage
from tests.support.histories import Story
from tests.support.request_bytes import wire_model


@pytest.fixture(autouse=True)
def _nothing_kept(monkeypatch):
    monkeypatch.delenv(CHECK_ENV, raising=False)
    wire_history.forget()
    MESSAGES.clear()
    yield
    wire_history.forget()
    MESSAGES.clear()


@pytest.mark.parametrize("read", ["each", "running", "where"])
def test_a_branch_taken_while_another_thread_reads_has_each_value_once(read):
    """A copy of the shared start is made from columns that are being filled."""
    lists = KeptLists(message_bytes)
    messages = Story(9, images=False).grow(100).messages
    branch = [*messages[:60], UserMessage(content="instead", timestamp=1)]
    reached, copied = threading.Event(), threading.Event()

    def asks(message):
        if message is messages[80]:
            reached.set()
            assert copied.wait(10)
        return 1 if message.role == "assistant" else 0

    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(lambda: getattr(lists.view(messages), read)(asks))
        assert reached.wait(10)
        view = lists.view(branch)
        copied.set()
        reading.result(10)
    assert getattr(view, read)(asks) == getattr(KeptLists(message_bytes).view(branch), read)(asks)


def _body(model, messages) -> str:
    from openprogram.models.providers.adapters.anthropic import anthropic

    made, _tools = anthropic._request_messages(
        model, Context(messages=messages), is_oauth=False, cache_control={"type": "ephemeral"},
        references=False, compact=False)
    return json.dumps(made)


def test_branches_converted_at_once_do_not_mix():
    model = wire_model("anthropic")
    start = Story(12, provider=model.provider, model=model.id).grow(60).messages

    def follow(seed):
        story = Story(seed, provider=model.provider, model=model.id)
        story.messages, story.at = start, 1000 * (seed + 1)
        made = []
        for _ in range(12):
            story.change()
            made.append((story.messages, _body(model, story.messages)))
        return made

    with ThreadPoolExecutor(6) as pool:
        made = [pair for branch in pool.map(follow, range(18)) for pair in branch]
    for messages, body in made:
        wire_history.forget()
        assert body == _body(model, messages)
