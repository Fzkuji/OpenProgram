"""What a Worker keeps to save work is limited in what it costs: characters, a number of indexes, a life or a time."""
from __future__ import annotations

from collections import OrderedDict
import sys
from types import SimpleNamespace

from openprogram.models.providers.request_hygiene import redaction
from openprogram.models.providers.types import AgentToolResult, TextContent, UserMessage
from openprogram.programs.tools.code.semble import shared as semble
from openprogram.runtime.agent import tool_execution
from openprogram.runtime.agent.loop import tool_cache


def _result(text: str) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=text)])


def test_tool_results_are_kept_up_to_a_number_of_characters(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(tool_cache, "MOST_CHARACTERS", 10_000)
    cache = tool_cache.SessionToolResultCache()
    files = [{"file_path": str(tmp_path / name)} for name in "abcd"]
    for args in files[:3]:
        cache.put("s", "read", args, _result("x" * 3_000))
    assert cache.get("s", "read", files[0]) is not None     # now the one used last
    cache.put("s", "read", files[3], _result("x" * 3_000))
    assert [cache.get("s", "read", args) is not None for args in files] == [True, False, True, True]

    cache.put("s", "read", files[1], _result("x" * 11_000))
    assert cache.stats()["entries"] == 0     # larger than the limit by itself


def test_a_redacted_copy_goes_with_its_message(monkeypatch) -> None:
    monkeypatch.setattr(redaction, "_messages", OrderedDict())
    held = frozenset({("the-password", "[[SECRET_1]]")})
    message = UserMessage(content="it is the-password", timestamp=0)
    copy = redaction._replaced(message, held)
    assert copy.content == "it is [[SECRET_1]]" and redaction._replaced(message, held) is copy
    del message
    assert not redaction._messages


def test_an_expired_result_goes_at_the_next_write(monkeypatch) -> None:
    monkeypatch.setattr(tool_execution, "_cache", {})
    tool_execution._cache_set("old", _result("old"), -1.0)
    tool_execution._cache_set("new", _result("new"), 60.0)
    assert list(tool_execution._cache) == ["new"]


def test_the_two_search_indexes_used_last_are_kept(monkeypatch) -> None:
    built = []
    index = SimpleNamespace(from_path=lambda path, model_path=None: built.append(path) or object())
    monkeypatch.setitem(sys.modules, "semble", SimpleNamespace(SembleIndex=index))
    monkeypatch.setattr(semble, "install", lambda: None)
    monkeypatch.setattr(semble, "_index_cache", OrderedDict())
    monkeypatch.setattr(semble, "_up_to_date", lambda index, path: index)
    for path in ("a", "b", "a", "c", "a", "b"):
        with semble.current_index(path):
            pass
    assert built == ["a", "b", "c", "b"] and list(semble._index_cache) == ["a", "b"]
