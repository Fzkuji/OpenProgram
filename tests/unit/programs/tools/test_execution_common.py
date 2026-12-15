"""Shared invoke/timeout helper used by @function and Agent method."""
from __future__ import annotations

import asyncio
import threading

import pytest

from openprogram.runtime.agent.tool_execution import (
    invoke_callable,
    timeout_tool_result,
)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_invoke_async_and_sync() -> None:
    async def add(x, y):
        return x + y

    assert _run(invoke_callable(add, {"x": 1, "y": 2}, is_async=True)) == 3
    assert _run(invoke_callable(lambda x: x * 2, {"x": 4}, is_async=False)) == 8


def test_invoke_timeout_raises() -> None:
    async def hang():
        await asyncio.Event().wait()

    with pytest.raises(asyncio.TimeoutError):
        _run(invoke_callable(hang, {}, timeout=0.01, is_async=True))


def test_agentic_no_timeout_sync_stays_on_loop_thread() -> None:
    here = threading.get_ident()

    def body():
        return threading.get_ident()

    assert _run(invoke_callable(
        body, {}, is_async=False, run_sync_in_executor=False,
    )) == here


def test_timeout_tool_result_text() -> None:
    result = timeout_tool_result("probe", 1.5, details={"timeout": True})
    assert result.is_error is True
    assert result.content[0].text == "[error] function probe timed out after 1.5s"
    assert result.details == {"timeout": True}


def test_full_result_paths_are_exclusive_safe_and_keep_legacy_files(tmp_path):
    from openprogram.runtime.agent.tool_execution import _persist_full_result

    legacy = tmp_path / "old-call.txt"
    legacy.write_text("legacy", encoding="utf-8")
    paths = [_persist_full_result(call_id, str(index), results_dir=tmp_path)
             for index, call_id in enumerate(["../same", ".._same", "../same"])]
    assert len(set(paths)) == 3
    assert all(path.parent == tmp_path for path in paths)
    assert [path.read_text() for path in paths] == ["0", "1", "2"]
    assert legacy.read_text() == "legacy"


def test_function_tool_returns_bad_argument_on_unknown_parameters() -> None:
    from openprogram.programs._host.runtime import function

    @function(name="_test_unknown_param_guard", register_globally=False)
    def sample_tool(path: str, limit: int = 10) -> str:
        """Read sample path."""
        return f"{path}:{limit}"

    result = _run(sample_tool.execute("c1", {"pach": "a.txt", "timeout": 5}, None, None))
    assert result.is_error is True
    text = result.content[0].text
    assert 'BAD_ARGUMENT: tool "_test_unknown_param_guard" does not take' in text
    assert "Unknown parameter 'pach' — did you mean 'path'?" in text
    assert "Unknown parameter 'timeout'." in text
    assert "Allowed parameters: path, limit" in text

    @function(name="_test_varkw_passthrough", register_globally=False)
    def varkw_tool(path: str, **extra) -> str:
        """Accept extra kwargs."""
        return f"{path}:{sorted(extra)}"

    ok = _run(varkw_tool.execute("c2", {"path": "a.txt", "custom": 1}, None, None))
    assert ok.is_error is False
    assert ok.content[0].text == "a.txt:['custom']"
