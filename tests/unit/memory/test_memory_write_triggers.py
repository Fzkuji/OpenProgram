"""When memory writes, what its file tools do in one step, and how little its writer reasons."""
from __future__ import annotations

import pytest

from openprogram.state.memory.management.config import (
    COMPACTION_BATCH_TOKENS, MemoryConfig, load_memory_config,
)


def test_the_defaults_capture_promptly_and_leave_imports_unwritten():
    config = load_memory_config({})
    assert config.writer_trigger == "auto"
    assert config.writer_idle_minutes == 20
    assert config.writer_trigger_turns == 12
    assert config.writer_imported_sessions is False
    assert config.organize_daily_tokens == 300_000
    assert config.write_batch_tokens == 16_000
    assert config.retrieval_method == "auto"
    assert config.retrieval_embedding_model == ""
    # Backwards-compatible explicit compaction mode keeps its larger batch size.
    compaction = load_memory_config({"memory": {"writer": {"trigger": "compaction"}}})
    assert compaction.writer_trigger == "compaction"
    assert compaction.write_batch_tokens == COMPACTION_BATCH_TOKENS


def test_the_tokens_trigger_keeps_its_own_batch_size_and_bad_values_fall_back():
    config = load_memory_config({"memory": {"writer": {
        "trigger": "tokens", "trigger_tokens": 8_000, "idle_minutes": 45,
        "imported_sessions": True,
    }}})
    assert (config.writer_trigger, config.write_batch_tokens) == ("tokens", 8_000)
    assert config.writer_idle_minutes == 45 and config.writer_imported_sessions
    odd = load_memory_config({"memory": {"writer": {
        "trigger": "often", "idle_minutes": 1, "trigger_turns": 2,
    }}})
    assert (odd.writer_trigger, odd.writer_idle_minutes, odd.writer_trigger_turns) == ("auto", 20, 12)
    with pytest.raises(ValueError):
        MemoryConfig(writer_trigger="often")
    with pytest.raises(ValueError):
        MemoryConfig(writer_trigger_turns=2)


def test_compaction_mode_waits_for_compaction_and_auto_flushes_promptly(monkeypatch):
    from openprogram.state.memory import local_backend, writing

    calls = []

    def write(session_id, messages=None, **kwargs):
        calls.append((session_id, kwargs))
        return None

    monkeypatch.setattr(writing, "write", write)
    monkeypatch.setattr(
        local_backend, "load_memory_config",
        lambda: MemoryConfig(writer_trigger="compaction"),
    )
    backend = local_backend.LocalMemoryBackend()
    writing._compacted.discard("live")
    assert backend.write(session_id="live") is None and calls == []
    writing.note_compacted("live")
    try:
        backend.write(session_id="live")
        assert calls == [("live", {
            "token_threshold": COMPACTION_BATCH_TOKENS, "force": False, "due": True})]
        # The idle watcher's forced write does not wait for a compaction.
        backend.write([], session_id="idle", force=True)
        assert calls[-1] == ("idle", {
            "token_threshold": COMPACTION_BATCH_TOKENS, "force": True, "due": False})
    finally:
        writing._compacted.discard("live")
    # Default auto mode flushes on compaction, on turn cadence, and on idle.
    monkeypatch.setattr(local_backend, "load_memory_config", lambda: MemoryConfig())
    writing._live_turns.reset("auto-live")
    for _ in range(5):
        assert backend.write(session_id="auto-live") is None
    assert all(sid != "auto-live" for sid, _ in calls)
    backend.write(session_id="auto-live")
    assert calls[-1] == ("auto-live", {
        "token_threshold": 16_000, "force": False, "due": False, "turn_threshold": 12,
    })
    backend.write([], session_id="auto-idle", force=True)
    assert calls[-1] == ("auto-idle", {
        "token_threshold": 16_000, "force": True, "due": False,
    })
    # With the tokens trigger every turn is offered, as before.
    monkeypatch.setattr(
        local_backend, "load_memory_config",
        lambda: MemoryConfig(writer_trigger="tokens", writer_trigger_tokens=8_000))
    backend.write(session_id="other")
    assert calls[-1] == ("other", {"token_threshold": 8_000, "force": False, "due": False})


class _Space:
    """The part of a memory workspace the file tools use."""

    def __init__(self, root):
        self.stage_dir = root
        self.outside = set()

    def check_edits(self, baseline):
        return None

    def is_outside(self, inner):
        return False


def _handlers(root):
    from openprogram.state.memory.management.tools import management_tools

    audit: list[dict] = []
    return {tool.name: tool.handler for tool in management_tools(_Space(root), audit)}, audit


def test_one_read_returns_several_files_and_one_edit_changes_several(tmp_path, monkeypatch):
    import asyncio

    from openprogram.state.memory.management import filing

    monkeypatch.setattr(filing, "advice", lambda *a, **k: "")
    (tmp_path / "topics/people").mkdir(parents=True)
    (tmp_path / "topics/people/a.md").write_text("alpha one\n", encoding="utf-8")
    (tmp_path / "topics/people/b.md").write_text("beta one\n", encoding="utf-8")
    handlers, audit = _handlers(tmp_path)

    read = asyncio.run(handlers["Read"]({"file_paths": [
        "topics/people/a.md", "topics/people/b.md", "topics/people/none.md"]}))
    text = read["content"][0]["text"]
    assert not read["is_error"]
    assert "===== topics/people/a.md =====\nalpha one" in text and "beta one" in text
    assert "===== topics/people/none.md =====\n[not read:" in text
    assert asyncio.run(handlers["Read"]({"file_path": "topics/people/a.md"}))["content"][0]["text"] == "alpha one\n"

    done = asyncio.run(handlers["Edit"]({"edits": [
        {"file_path": "topics/people/a.md", "old_string": "alpha one", "new_string": "alpha two"},
        {"file_path": "topics/people/b.md", "old_string": "beta one", "new_string": "beta two"},
        {"file_path": "topics/people/a.md", "old_string": "alpha two", "new_string": "alpha three"},
    ]}))
    assert not done["is_error"], done["content"][0]["text"]
    assert (tmp_path / "topics/people/a.md").read_text(encoding="utf-8") == "alpha three\n"
    assert (tmp_path / "topics/people/b.md").read_text(encoding="utf-8") == "beta two\n"

    # One edit that does not apply leaves every file as it was.
    failed = asyncio.run(handlers["Edit"]({"edits": [
        {"file_path": "topics/people/a.md", "old_string": "alpha three", "new_string": "alpha four"},
        {"file_path": "topics/people/b.md", "old_string": "not there", "new_string": "x"},
    ]}))
    assert failed["is_error"] and "edit 2 (topics/people/b.md)" in failed["content"][0]["text"]
    assert (tmp_path / "topics/people/a.md").read_text(encoding="utf-8") == "alpha three\n"
    # The single form still works.
    asyncio.run(handlers["Edit"]({
        "file_path": "topics/people/b.md", "old_string": "beta two", "new_string": "beta"}))
    assert (tmp_path / "topics/people/b.md").read_text(encoding="utf-8") == "beta\n"


def test_the_writer_asks_for_off_where_a_model_can_and_its_lowest_level_elsewhere():
    from types import SimpleNamespace as Model

    from openprogram.runtime.conversation.memory_agent import _least_reasoning

    def level(provider, model_id, api, reasoning=True):
        return _least_reasoning(Model(provider=provider, id=model_id, api=api, reasoning=reasoning))

    assert level("openai", "gpt-6-sol", "openai-responses") == "off"
    assert level("openai", "gpt-6.2-sol", "openai-responses") == "minimal"
    assert level("anthropic", "claude-opus-4-8", "anthropic-messages") == "off"
    assert level("xai-subscription", "grok-4.7-build-fast", "openai-completions") == "minimal"
    assert level("minimax-cn-coding-plan", "MiniMax-M4", "anthropic-messages") == "minimal"
    assert level("any", "plain", "openai-completions", reasoning=False) == "off"
