"""A Program role selects from the invoking chat, even in a child session."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from openprogram import Agent, Context, Runtime
from openprogram.models.providers.types import AssistantMessage, EventDone, EventStart, Model, TextContent
from openprogram.programs._host.registry import dispose_program, program_context
from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_LLM, ROLE_USER


@pytest.fixture
def program(tmp_path):
    store = SessionStore(tmp_path / "store")
    store.create_session("chat", "main")
    writer = SessionNodeWriter(store, "chat")
    writer.append(Call(id="u", role=ROLE_USER, output="question", predecessor="ROOT"))
    writer.append(Call(id="m", role=ROLE_LLM, output="answer", predecessor="u",
                       metadata={"tool_calls": [{"id": "t", "name": "read", "arguments": {}}]}))
    writer.append(Call(id="c", role=ROLE_CODE, name="read", caller="m", output="details",
                       metadata={"tool_call_id": "t"}))
    writer.append(Call(id="other", role=ROLE_LLM, predecessor="u", output="other branch"))
    runtime = Runtime(model="default", max_retries=1)
    runtime.api_model = Model(id="fake", name="fake", api="completion", provider="callable", base_url="")
    seen = []

    async def stream(model, context, options=None):
        seen.append(list(context.messages))
        reply = AssistantMessage(content=[TextContent(text="ok")], api="completion",
                                 model="fake", provider="callable", stop_reason="stop", timestamp=1)
        yield EventStart(partial=reply)
        yield EventDone(reason="stop", message=reply)

    owner = "test-program-history"

    def run(context, *, excluded=(), entry_options=None, nested=False, defaults=None):
        reader = Agent(tools=[], runtime=runtime, context=defaults)

        def read_program_history() -> str:
            """Read selected messages from the chat."""
            with Context().bind() if nested else nullcontext():
                return reader("summarise", context=context, stream_fn=stream)

        module = SimpleNamespace(PROGRAM_ENTRIES=[read_program_history],
                                 ENTRY_OPTIONS={"read_program_history": entry_options or {}})
        program_context(owner, owner).tools_from(module)
        with Context(store=writer, head_id="m", excluded_call_ids=excluded).bind():
            module.PROGRAM_ENTRIES[0]()

    try:
        yield run, seen
    finally:
        dispose_program(owner)
        runtime.close()
        store.close()


@pytest.mark.parametrize("outer", [True, False])
def test_excluded_call_and_result_are_absent(program, outer):
    run, seen = program
    run(Context(history="chat", excluded_call_ids=[] if outer else ["m"]), excluded=["m"] if outer else [])
    assert [message.role for message in seen[0]] == ["user", "user"]


def test_nested_role_cannot_restore_parent_or_agent_exclusions(program):
    run, seen = program
    visited = []

    def select(node, context):
        visited.append(node.id)
        return True

    run(Context(history=select), excluded=["m"], defaults=Context(excluded_call_ids=["u"]), nested=True)
    assert not visited
    assert [message.role for message in seen[0]] == ["user"]


def test_select_result_preserves_the_original_call(program):
    run, seen = program
    visited = []

    def result(node, context):
        visited.append(node.id)
        return node.id == "c"

    run(Context(history=result))
    assert [message.role for message in seen[0]] == ["assistant", "toolResult", "assistant", "user"]
    assert seen[0][2].content[0].text == "answer"
    assert visited == ["u", "m", "c"]


@pytest.mark.parametrize("always_async", [True, False])
def test_async_selector_is_rejected_before_model_request(program, always_async):
    run, seen = program

    async def reject(node, context):
        return False

    def select(node, context):
        return reject(node, context) if node.id == "u" else False

    with pytest.raises(TypeError, match="synchronous"):
        run(Context(history=reject if always_async else select))
    assert not seen


@pytest.mark.parametrize("context", [Context(), Context(history=None), Context(history="thread")])
def test_no_chat_unless_requested(program, context):
    run, seen = program
    run(context)
    assert [message.role for message in seen[0]] == ["user"]


def test_entry_range_applies_before_selector(program):
    run, seen = program
    visited = []

    def select(node, context):
        visited.append(node.id)
        return True

    run(Context(history=select), entry_options={"render_range": {"callers": 0}})
    assert not visited
    assert [message.role for message in seen[0]] == ["user"]


@pytest.mark.parametrize("kind", ["generator", "wrapped", "coroutine", "callable", "generator_callable"])
def test_reject_async_history_even_when_no_nodes_match(program, kind):
    run, seen = program

    async def generate(node, context):
        yield False

    async def reject(node, context):
        return False

    class Selector:
        __call__ = staticmethod(generate if kind == "generator_callable" else reject)

    selectors = {
        "generator": generate,
        "wrapped": lambda node, ctx: generate(node, ctx),
        "coroutine": reject,
    }
    empty = kind in {"coroutine", "callable", "generator_callable"}
    options = {"render_range": {"callers": 0}} if empty else {}
    with pytest.raises(TypeError, match="synchronous"):
        run(Context(history=selectors.get(kind, Selector())), entry_options=options)
    assert not seen


def test_history_selector_does_not_resolve_parent_ids_in_the_role_session(program, monkeypatch):
    run, seen = program
    original = SessionNodeWriter.open_child
    inspected = []

    def child(self, *args, **kwargs):
        writer = original(self, *args, **kwargs)
        writer.append(Call(id="u", role=ROLE_USER, output="CHILD", predecessor="ROOT"))
        return writer

    monkeypatch.setattr(SessionNodeWriter, "open_child", child)

    def select(node, context):
        if node.id != "u":
            return []
        role = Context.current()
        inspected.append((node.output, context.store, context.call_id, context.head_id,
                          role.store.load().nodes[node.id].output, role.session_id != "chat"))
        return context["wanted"] if context.store is None else []

    run(Context({"wanted": "question"}, history=select))
    assert inspected == [("question", None, None, None, "CHILD", True)]
    assert [message.role for message in seen[0]] == ["user", "user"]
