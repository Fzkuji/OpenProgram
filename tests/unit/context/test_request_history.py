"""What is kept of a request's history equals what a fresh reading gives.

Conversations change the way they do in use (``tests.support.histories``):
steps, compactions, removed media, shortened results, retries, branches.
After each change every total is compared with one counted from nothing, and
the cut of a history that is too large with the one found by trying each.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.shared import wire_history
from openprogram.models.providers.shared.list_values import CHECK_ENV, KeptLists, shared_start
from openprogram.models.providers.shared.message_history import MESSAGES, message_bytes
from openprogram.models.providers.shared.tool_attachments import attached_paths
from openprogram.models.providers.shared.tool_loads import loaded_records, loaded_tools
from openprogram.models.providers.types import (
    AssistantMessage, Context, Model, SimpleStreamOptions, TextContent, ThinkingContent, ToolCall,
    ToolResultMessage, UserMessage,
)
from openprogram.programs._authoring import guides
from openprogram.runtime.context import request_history
from openprogram.runtime.context.compaction import fork, request
from openprogram.runtime.context.compaction.request import RequestCompactor
from openprogram.runtime.context.token_accounting import measure, tokens
from tests.support.histories import Story

STEPS = 9


@pytest.fixture(autouse=True)
def _nothing_kept(monkeypatch):
    # The comparison is made here.
    monkeypatch.delenv(CHECK_ENV, raising=False)
    request_history.forget()
    yield
    request_history.forget()


def _model(window=1_000_000, **fields):
    return Model(**{"id": "m", "name": "m", "api": "openai-completions", "provider": "openai",
                    "base_url": "https://x.test", "context_window": window, "max_tokens": 256, **fields})


def test_every_total_is_the_one_counted_from_nothing():
    for seed in range(300):
        story = Story(seed)
        changes = []
        for _ in range(STEPS):
            changes.append(story.change())
            messages = story.messages
            kept = (request_history.history_tokens(messages), request_history.running_tokens(messages)[-1],
                    request_history.history_bytes(messages), request_history.user_positions(messages),
                    loaded_tools(messages), loaded_records(messages), attached_paths(messages),
                    measure.holds_compaction(messages))
            request_history.forget()
            total = sum(map(tokens.estimate_message_tokens, messages))
            assert kept == (total, total, sum(map(message_bytes, messages)),
                            [at for at, message in enumerate(messages) if message.role == "user"],
                            loaded_tools(messages), loaded_records(messages), attached_paths(messages),
                            False), (seed, changes)
            request_history.history_tokens(messages)


def test_a_guide_is_known_while_a_message_of_the_request_carries_it():
    token = guides.begin_loop()
    try:
        carrying = UserMessage(content=f"{guides.marker('forms')} text", timestamp=1)
        wrapped = UserMessage(content=[TextContent(text='{"prompt": "<guide name=\\"menus\\"> text"}')], timestamp=1)
        story = Story(1, images=False).grow(30)
        guides.observe_request([*story.messages, carrying, wrapped])
        assert guides.known("forms") and guides.known("menus") and not guides.known("form")
        guides.observe_request(story.messages)
        assert not guides.known("forms")
    finally:
        guides.end_loop(token)


# A history that is too large ---------------------------------------------------

def _count(messages):
    return sum(map(tokens.estimate_message_tokens, messages))


def _fitted_by_trying(messages, capacity):
    """What the first four steps of ``RequestCompactor.prepare`` send without a
    summary, each candidate built and counted whole; None when none fits. The
    last one takes the first cut that leaves the reserve, or the longest."""
    def fits(candidate):
        return _count(candidate) <= capacity

    turn = request._turn_start(messages)
    for candidate in (lambda m: m, lambda m: request._without_media(m, turn)[0],
                      lambda m: request._shorten_results(m, 0, turn)[0]):
        messages = candidate(messages)
        if fits(messages):
            return messages
    for _, stop in request._steps(messages, 0, turn):
        candidate = [request._left_out_note(messages[:stop]), *messages[stop:]]
        if _count(candidate) <= capacity - int(capacity * request.CUT_RESERVE):
            return candidate
    return candidate if turn and fits(candidate) else None


@pytest.fixture
def _no_summary(monkeypatch):
    async def none(*_args):
        return None

    monkeypatch.setattr(RequestCompactor, "_summarized", none)
    monkeypatch.setattr(request, "_expect_break", lambda: None)


def _capacity(window, output=256):
    return window - output - max(256, window // 20)


def test_the_cut_is_the_first_whole_step_that_leaves_the_reserve(_no_summary):
    cut = 0
    for seed in range(500):
        story = Story(seed, images=seed % 5 == 0).grow(60)
        story._ask()
        size = _count(story.messages)
        capacity = int(size * story.random.uniform(0.2, 1.1))
        window = next(w for w in range(capacity, capacity + 3000) if _capacity(w) >= capacity)
        expected = _fitted_by_trying(story.messages, _capacity(window))
        if expected is None:
            continue
        sent = asyncio.run(RequestCompactor().prepare(
            Context(messages=story.messages), _model(window), SimpleStreamOptions(max_tokens=256)))
        assert [m.model_dump() for m in sent.messages] == [m.model_dump() for m in expected], seed
        cut += len(expected) < len(story.messages)
    assert cut > 200


def _requests_of_a_growing_history(steps, window, *, one_turn=False):
    """Of each step of one long execution whose history has outgrown its
    window: the messages sent, how many the history held, and how many the
    request shares with the one before. With ``one_turn`` all of it is the
    work on one message."""
    story = Story(8, images=False)
    if one_turn:
        story.messages = [UserMessage(content="the task", timestamp=1)]
        while len(story.messages) < 400:
            story._step()
    else:
        story.grow(400)._ask()
    compactor, model = RequestCompactor(), _model(window)
    sent, held, before, shared = [], [], [], []
    for _ in range(steps):
        messages = asyncio.run(compactor.prepare(
            Context(messages=story.messages), model, SimpleStreamOptions(max_tokens=256))).messages
        sent.append(messages)
        held.append(len(story.messages))
        shared.append(shared_start(before, messages))
        before = messages
        if one_turn:
            story._step()
        else:
            story._answer()
            story._ask()
    return sent, held, shared


def test_the_requests_after_a_cut_add_to_it(_no_summary):
    sent, _held, shared = _requests_of_a_growing_history(200, 4_000)
    capacity = _capacity(4_000)
    assert all(_count(messages) <= capacity for messages in sent)
    changed = sum(same == 0 for same in shared[1:])
    step = _count(sent[-1][-2:])
    # One cut frees a fifth of the room: the next is due when steps have filled it.
    assert 1 <= changed <= 199 * step / (capacity * request.CUT_RESERVE) * 2 + 2, changed


def test_a_turn_too_large_by_itself_keeps_its_message_and_latest_steps(_no_summary):
    sent, held, shared = _requests_of_a_growing_history(200, 4_000, one_turn=True)
    capacity = _capacity(4_000)
    for messages, count in zip(sent, held):
        assert messages[0].content == "the task" and messages[1].left_out == count - (len(messages) - 1)
        # The steps left out are the oldest: what the reserve allows is kept.
        assert capacity * 0.6 < _count(messages) <= capacity
    changed = sum(same <= 2 for same in shared[1:])
    assert 1 <= changed <= 25, changed


def test_the_message_of_a_turn_outlives_a_checkpoint_of_its_own_steps(monkeypatch):
    async def summarize(*_args, **_options):
        return "what was done"

    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summarize_text", summarize)
    monkeypatch.setattr(request, "_expect_break", lambda: None)
    task = UserMessage(content="the task", timestamp=1)
    compactor, model, messages = RequestCompactor(), _model(4_000), [task]
    for number in range(120):
        # Signed reasoning keeps later steps out of a summary, so they are left out.
        said = [ThinkingContent(thinking="t", thinking_signature="s")] if number > 60 else []
        messages = [*messages, AssistantMessage(
            content=[*said, ToolCall(id=f"c{number}", name="read", arguments={"path": "word " * 60})],
            api="completion", provider="openai", model="m", timestamp=number + 2), ToolResultMessage(
            tool_call_id=f"c{number}", tool_name="read", content=[TextContent(text="ok")], timestamp=number + 2)]
        sent = asyncio.run(compactor.prepare(
            Context(messages=messages), model, SimpleStreamOptions(max_tokens=256))).messages
        assert sent[0] == task and sent[-2:] == messages[-2:]
        # An earlier summary is part of the next one, not beside it.
        assert sum("what was done" in str(m.content) for m in sent) == (sent != messages)
    assert any(isinstance(message, request.LeftOutNote) for message in sent)


def test_a_note_counts_the_messages_an_earlier_one_stood_for(_no_summary):
    sent, held, _shared = _requests_of_a_growing_history(200, 4_000)
    for messages, count in zip(sent, held):
        note = messages[0]
        assert note.left_out == count - (len(messages) - 1)
        assert f"[{note.left_out} earlier messages" in note.content[0].text
        assert "left_out" not in note.model_dump()


def _counted(monkeypatch):
    counts = []
    estimate = tokens.estimate_message_tokens
    monkeypatch.setattr(tokens, "estimate_message_tokens", lambda message: (
        counts.append(message) if not isinstance(message, dict) else None, estimate(message))[1])
    return counts


def test_a_history_a_fifth_too_large_is_counted_at_most_three_times(_no_summary, monkeypatch):
    story = Story(2, images=False).grow(1800)
    story._ask()
    window = int(_count(story.messages) / 1.2)
    counts = _counted(monkeypatch)
    sent = asyncio.run(RequestCompactor().prepare(
        Context(messages=story.messages), _model(window), SimpleStreamOptions(max_tokens=256)))
    assert len(sent.messages) < len(story.messages)
    assert len(counts) <= 3 * len(story.messages)


def test_a_checkpoint_stands_for_the_same_messages_and_for_equal_ones(_no_summary):
    story = Story(4, images=False).grow(200)
    story._ask()
    model = _model(int(_count(story.messages) * 0.8))
    compactor = RequestCompactor()
    options = SimpleStreamOptions(max_tokens=256)
    first = asyncio.run(compactor.prepare(Context(messages=story.messages), model, options)).messages
    # The same messages, and the same messages read again from the store.
    for messages in (story.messages, [m.model_copy(deep=True) for m in story.messages]):
        again = asyncio.run(compactor.prepare(Context(messages=messages), model, options)).messages
        assert again[0] is first[0] and [m.model_dump() for m in again] == [m.model_dump() for m in first]
    # Another history is not answered with it.
    changed = [story.messages[0].model_copy(update={"content": "another start"}), *story.messages[1:]]
    other = asyncio.run(compactor.prepare(Context(messages=changed), model, options)).messages
    assert other[0] is not first[0]


# Bounds -----------------------------------------------------------------------

def test_a_hundred_open_conversations_stay_within_the_memory_bound(monkeypatch):
    lists = KeptLists(message_bytes, max_bytes=3_000_000)
    monkeypatch.setattr("openprogram.models.providers.shared.message_history.MESSAGES", lists)
    stories = [Story(seed, images=False).grow(120) for seed in range(100)]
    for story in stories:
        story.messages[0] = UserMessage(content="x" * 50_000, timestamp=1)
    assert sum(sum(map(message_bytes, story.messages)) for story in stories) > 3_000_000
    for _ in range(3):
        for story in stories:
            story._step()
            assert request_history.history_tokens(story.messages) == _count(story.messages)
            assert lists.held <= 3_000_000
    assert len(lists) >= 40


def test_what_is_kept_of_a_deleted_conversation_is_dropped_with_it():
    model = _model()
    contexts = {name: Context(messages=Story(seed, images=False).grow(20).messages)
                for seed, name in enumerate(("kept", "deleted"))}
    for name, context in contexts.items():
        request_history.history_tokens(context.messages)
        fork.remember_request(name, "anchor", model, context)
    fork.forget("deleted")
    starts = [lists[0].items[0] for lists in MESSAGES._starts.values()]
    assert starts == [contexts["kept"].messages[0]]
    fork.forget()


def test_idle_histories_are_dropped_by_age(monkeypatch):
    story = Story(3, images=False).grow(20)
    request_history.history_tokens(story.messages)
    monkeypatch.setattr("openprogram.models.providers.shared.list_values.MAX_AGE_S", -1.0)
    assert request_history.drop_unused() == 1
    assert not len(MESSAGES) and not wire_history.held_bytes()


def test_a_result_shortened_in_the_middle_counts_only_what_follows_it(monkeypatch):
    story = Story(6, images=False).grow(400)
    request_history.history_tokens(story.messages)
    at = max(i for i, m in enumerate(story.messages[:350]) if isinstance(m, ToolResultMessage))
    shorter = story.messages[at].model_copy(update={"content": [TextContent(text="[shortened]")]})
    messages = [*story.messages[:at], shorter, *story.messages[at + 1:]]
    counts = _counted(monkeypatch)
    assert request_history.history_tokens(messages) == _count(messages)
    assert counts[:len(messages) - at] == messages[at:]


def test_a_history_read_again_is_made_of_the_messages_known_of_it():
    from openprogram.models.providers.shared.message_history import known_messages

    sent = Story(3, images=True).grow(120).messages
    request_history.history_tokens(sent)
    again = [message.model_copy(deep=True) for message in sent]
    assert all(mine is its for mine, its in zip(known_messages(again), sent, strict=True))
    # One that changed is the new one, and those after it are still known.
    changed = next(i for i, message in enumerate(sent) if message.role == "assistant" and any(
        block.type == "toolCall" for block in message.content))
    again[changed] = again[changed].model_copy(deep=True)
    block = next(block for block in again[changed].content if block.type == "toolCall")
    held = next(block for block in sent[changed].content if block.type == "toolCall")
    held.arguments, block.arguments = {"count": 1}, {"count": True}
    assert again[changed] == sent[changed]
    read = known_messages(again)
    assert read[changed] is again[changed]
    assert all(mine is its for i, (mine, its) in enumerate(zip(read, sent)) if i != changed)
    # A longer or a shorter history, and one that is not known.
    assert known_messages(again[:5]) == again[:5] and len(known_messages([*again, *again[:3]])) == len(again) + 3
    other = [UserMessage(content="another conversation", timestamp=9), *sent[1:]]
    assert known_messages(other)[0] is other[0]
