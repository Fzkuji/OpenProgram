"""The memory writer uses OpenProgram's configured chat-agent runtime."""

from __future__ import annotations

from types import SimpleNamespace

from openprogram.models.providers.types import Model


def _model(model_id: str) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="scripted-memory-api",
        provider="scripted-memory-provider",
        base_url="http://scripted.invalid",
    )


def _patch_model_resolution(
    monkeypatch, seen: list[str | None], last_used: tuple[str, str] | None = None,
) -> None:
    from openprogram.runtime.conversation import model_tools as _model_tools
    from openprogram.runtime.agent_registry import manager
    from openprogram.models.providers.streaming import background_llm

    monkeypatch.setattr(background_llm, "background_model", lambda: last_used)

    monkeypatch.setattr(
        manager, "get_default", lambda: SimpleNamespace(id="main")
    )
    monkeypatch.setattr(
        _model_tools,
        "load_agent_profile",
        lambda agent_id: {
            "id": agent_id,
            "model": {"provider": "chat", "id": "default-model"},
        },
    )

    def _resolve(_profile, override=None):
        seen.append(override)
        return _model("override-model" if override else "default-model")

    monkeypatch.setattr(_model_tools, "resolve_model", _resolve)


def test_writer_defaults_to_the_chat_agents_model(monkeypatch):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})

    from openprogram.state.memory import writing

    writer = writing._agent()
    assert writer.model.id == "default-model"
    assert seen == [None]


def test_an_organize_pass_writes_on_the_last_used_model(monkeypatch):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen, last_used=("chat", "last-model"))
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})

    from openprogram.state.memory import writing

    assert writing._agent().model.id == "override-model"
    assert seen == ["chat/last-model"]


def test_a_conversation_is_written_on_its_own_model(monkeypatch):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen, last_used=("chat", "last-model"))
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})

    from openprogram.state.memory import writing

    rows = [
        {"role": "assistant", "provider": "old", "model": "first"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "provider": "anthropic", "model": "claude-x"},
        {"role": "user", "content": "more"},
    ]
    assert writing.chat_model(rows) == "anthropic/claude-x"
    assert writing.chat_model([{"role": "user"}]) is None
    writing._agent(session_model=writing.chat_model(rows))
    assert seen == ["anthropic/claude-x"]


def test_the_writer_setting_wins_over_the_conversations_model(monkeypatch):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)
    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"memory": {"writer": {"model": "other/model"}}},
    )

    from openprogram.state.memory import writing

    writing._agent(session_model="anthropic/claude-x")
    assert seen == ["other/model"]


def test_no_model_at_all_pauses_every_conversation(monkeypatch):
    """Not a failure of any one conversation: the watcher pauses writing
    for all of them until the configuration or a sign-in changes."""
    import pytest

    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    from openprogram.runtime.conversation import memory_agent
    from openprogram.state.memory import session_watcher
    from openprogram.state.memory.backend import (
        MemoryWriteFailureCode,
        classify_memory_write_failure,
    )
    from openprogram.state.memory.writer_agent import WriterModelUnavailable

    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)

    def unconfigured(_profile, override=None):
        raise LLMError("No model is configured", reason=ErrorReason.INVALID_REQUEST)

    monkeypatch.setattr(
        "openprogram.runtime.conversation.model_tools.resolve_model", unconfigured,
    )
    with pytest.raises(WriterModelUnavailable) as caught:
        memory_agent.OpenProgramAgent()
    found = classify_memory_write_failure(caught.value)
    assert (found.reason_code, found.retryable) == (
        MemoryWriteFailureCode.MEMORY_PROVIDER_RESOLUTION_FAILED, False,
    )
    assert session_watcher._scope(found.reason_code) == "credential"
    # A conversation's model that no longer resolves, with nothing to fall
    # back on, is the same cause.
    with pytest.raises(WriterModelUnavailable):
        memory_agent.OpenProgramAgent("retired/model")


def test_every_model_refused_as_not_offered_is_no_model(monkeypatch, tmp_path):
    import pytest

    from openprogram.runtime.conversation import memory_agent
    from openprogram.state.memory.writer_agent import (
        AgentExecutionError,
        WriterModelUnavailable,
    )

    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)
    monkeypatch.setattr(memory_agent, "_fallback_models", lambda: [])
    writer = memory_agent.OpenProgramAgent()

    def refused(**_kwargs):
        raise AgentExecutionError("model not offered", reason="invalid")

    monkeypatch.setattr(writer, "_run_once", refused)
    with pytest.raises(WriterModelUnavailable):
        writer.run(prompt="p", system_prompt="s", cwd=tmp_path)

    def denied(**_kwargs):
        raise AgentExecutionError("credential rejected", reason="authentication")

    monkeypatch.setattr(writer, "_run_once", denied)
    with pytest.raises(AgentExecutionError) as caught:
        writer.run(prompt="p", system_prompt="s", cwd=tmp_path)
    assert not isinstance(caught.value, WriterModelUnavailable)


def test_writer_setting_overrides_only_the_model(monkeypatch):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)
    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"memory": {"writer": {"model": "other/model"}}},
    )

    from openprogram.state.memory import writing

    writer = writing._agent()
    assert writer.model.id == "override-model"
    assert seen == ["other/model"]


def test_openprogram_writer_preserves_structured_permanent_errors(
    monkeypatch, tmp_path,
):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)

    from openprogram.models.providers.types import (
        AssistantMessage,
        EventError,
    )

    async def denied(model, context, options=None):
        yield EventError(
            reason="error",
            error=AssistantMessage(
                content=[], api=model.api, provider=model.provider,
                model=model.id, stop_reason="error",
                error_message="credential rejected",
                error_reason="authentication", error_retryable=False,
                timestamp=0,
            ),
        )

    from openprogram.runtime.conversation.memory_agent import OpenProgramAgent
    from openprogram.state.memory.writer_agent import AgentExecutionError

    writer = OpenProgramAgent(stream_fn=denied)
    try:
        writer.run(
            prompt="organize", system_prompt="manage memory", cwd=tmp_path,
        )
    except AgentExecutionError as exc:
        assert exc.retryable is False
        assert exc.reason == "authentication"
    else:  # pragma: no cover - the assertion documents the public contract
        raise AssertionError("permanent provider failure was reported as success")


def test_openprogram_writer_executes_the_existing_managed_tools(
    monkeypatch, tmp_path,
):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)

    from tests.component.providers.scripted_provider import (
        ScriptedProvider,
        ScriptedText,
        ScriptedToolCall,
    )
    from openprogram.runtime.conversation.memory_agent import OpenProgramAgent
    from openprogram.state.memory.management.tools import management_tools
    from openprogram.state.memory.management.workspace import MemoryWorkspace

    scripted = ScriptedProvider()
    scripted.add_response(ScriptedToolCall(
        "Write",
        {"file_path": "topics/note.md", "content": "# Note\n"},
        "call-1",
    ))
    scripted.add_response(ScriptedText("done"))
    space = MemoryWorkspace(tmp_path / "memory")
    audit: list[dict] = []
    try:
        result = OpenProgramAgent(stream_fn=scripted.stream_simple).run(
            prompt="write a topic",
            system_prompt="manage memory",
            cwd=space.stage_dir,
            tools=management_tools(space, audit),
        )
        assert (space.stage_dir / "topics/note.md").read_text() == "# Note\n"
        assert result.text == "done"
        assert result.turns[0]["tool"] == "Write"
        assert result.turns[1] == {
            "result": "Wrote 7 bytes to topics/note.md",
            "is_error": False,
        }
    finally:
        space.close()


def test_openprogram_writer_rejects_an_unenforceable_budget(monkeypatch, tmp_path):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)

    from openprogram.runtime.conversation.memory_agent import OpenProgramAgent

    writer = OpenProgramAgent()
    try:
        writer.run(
            prompt="organize", system_prompt="manage memory", cwd=tmp_path,
            max_budget_usd=1.0,
        )
    except ValueError as exc:
        assert str(exc) == (
            "max_budget_usd is not supported by the OpenProgram writer"
        )
    else:  # pragma: no cover
        raise AssertionError("an ignored cost limit was accepted")


def test_the_runtime_registers_the_openprogram_writer(monkeypatch):
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)

    import openprogram.runtime  # noqa: F401 - registers the writer
    from openprogram.runtime.conversation.memory_agent import OpenProgramAgent
    from openprogram.state.memory.writer_agent import writer_agent

    assert isinstance(writer_agent("other/model"), OpenProgramAgent)
    assert seen == ["other/model"]


def test_a_writer_stopped_at_its_step_cap_keeps_its_edits(monkeypatch, tmp_path):
    """A model that needs more steps than the cap still keeps what it wrote."""
    seen: list[str | None] = []
    _patch_model_resolution(monkeypatch, seen)

    from tests.component.providers.scripted_provider import (
        ScriptedProvider,
        ScriptedToolCall,
    )
    from openprogram.runtime.conversation.memory_agent import OpenProgramAgent
    from openprogram.state.memory.management.tools import management_tools
    from openprogram.state.memory.management.workspace import MemoryWorkspace

    scripted = ScriptedProvider()
    scripted.add_response(ScriptedToolCall(
        "Write", {"file_path": "topics/note.md", "content": "# Note\n"}, "call-1"))
    for index in range(3):
        scripted.add_response(ScriptedToolCall(
            "Read", {"file_path": "topics/note.md"}, f"call-r{index}"))
    space = MemoryWorkspace(tmp_path / "memory")
    try:
        result = OpenProgramAgent(stream_fn=scripted.stream_simple).run(
            prompt="write a topic", system_prompt="manage memory",
            cwd=space.stage_dir, tools=management_tools(space, []), max_turns=2,
        )
        assert result.stop_reason == "max_turns"
        assert (space.stage_dir / "topics/note.md").read_text() == "# Note\n"
    finally:
        space.close()


def test_an_exhausted_quota_is_retried_later_not_given_up():
    from openprogram.state.memory.backend import (
        MemoryWriteFailureCode,
        classify_memory_write_failure,
    )

    class Exhausted(Exception):
        reason = "rate_limit"
        retryable = False

    found = classify_memory_write_failure(Exhausted("No key can be used now: out of quota"))
    assert (found.reason_code, found.retryable) == (MemoryWriteFailureCode.MODEL_RATE_LIMIT, True)
