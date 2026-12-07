"""Offline fake-model injection and workspace loading helpers for task graders."""
from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import time
from types import ModuleType
from typing import Any, Callable, Iterator, Sequence

from openprogram import Agent, Runtime, script_roles
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    EventToolCallEnd,
    EventToolCallStart,
    Model,
    TextContent,
    ToolCall,
)


def fake_model() -> Model:
    """Return a minimal ``Model`` descriptor for offline ``stream_fn`` execution."""
    return Model(
        id="fake-offline",
        name="fake-offline",
        api="completion",
        provider="callable",
        base_url="",
    )


def make_fake_runtime(
    *,
    call: Callable[..., Any] | None = None,
    stream_fn: Callable[..., Any] | None = None,
    max_retries: int = 1,
) -> Runtime:
    """Construct an offline ``Runtime`` backed by ``call`` or ``stream_fn``."""
    if call is not None:
        return Runtime(call=call, model="default", max_retries=max_retries)
    rt = Runtime(model="default", max_retries=max_retries)
    rt.api_model = fake_model()
    rt._stream_fn = stream_fn
    return rt


def make_text_message(text: str, *, tool_calls: Sequence[ToolCall] = (), stop_reason: str = "stop") -> AssistantMessage:
    content: list[Any] = []
    if text:
        content.append(TextContent(text=text))
    if tool_calls:
        content.extend(tool_calls)
    return AssistantMessage(
        content=content,
        api="completion",
        provider="callable",
        model="fake-offline",
        stop_reason=stop_reason,
        timestamp=int(time.time() * 1000),
    )


def make_streaming_text_fn(
    chunks: Sequence[str],
    *,
    on_delta_emitted: Callable[[str], None] | None = None,
    on_request: Callable[[Any, Any, Any], None] | None = None,
):
    """Build an async ``stream_fn`` emitting ``EventTextDelta`` chunks."""
    full_text = "".join(chunks)

    async def _stream_fn(model, context, options=None):
        if on_request is not None:
            on_request(model, context, options)
        acc = ""
        partial0 = make_text_message("")
        yield EventStart(partial=partial0)
        yield EventTextStart(content_index=0, partial=partial0)
        for chunk in chunks:
            acc += chunk
            if on_delta_emitted is not None:
                on_delta_emitted(chunk)
            yield EventTextDelta(content_index=0, delta=chunk, partial=make_text_message(acc))
        final = make_text_message(full_text)
        yield EventTextEnd(content_index=0, content=full_text, partial=final)
        yield EventDone(reason="stop", message=final)

    return _stream_fn


def make_tool_call_message(tool_calls: Sequence[ToolCall]) -> AssistantMessage:
    return make_text_message("", tool_calls=tool_calls, stop_reason="toolUse")


def make_tool_events(tool_calls: Sequence[ToolCall]):
    """Yield valid pi-ai events for one round of tool calls."""
    partial = make_tool_call_message(tool_calls)
    events: list[Any] = [EventStart(partial=partial)]
    for idx, tc in enumerate(tool_calls):
        events.append(EventToolCallStart(content_index=idx, partial=partial))
        events.append(EventToolCallEnd(content_index=idx, tool_call=tc, partial=partial))
    events.append(EventDone(reason="toolUse", message=partial))
    return events


@contextmanager
def isolated_home(tmp_home: Path) -> Iterator[None]:
    """Temporarily point ``HOME`` to ``tmp_home`` so real user profiles are untouched."""
    prev = os.environ.get("HOME")
    os.environ["HOME"] = str(tmp_home)
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = prev


@contextmanager
def fake_runtime_context(
    *,
    call: Callable[..., Any] | None = None,
    stream_fn: Callable[..., Any] | None = None,
) -> Iterator[list[Runtime]]:
    """Intercept ``create_runtime()`` and ``Runtime._call`` resolution with an offline fake runtime.

    Using this around importing and running a candidate solution guarantees $0,
    network-free deterministic grading whether the author creates ``Agent`` at
    module scope, inside a function, or calls ``create_runtime()`` explicitly.
    """
    import openprogram
    import openprogram.runtime.agent.runtime.factory as rt_factory

    created: list[Runtime] = []
    orig_top_create = openprogram.create_runtime
    orig_factory_create = rt_factory.create_runtime
    orig_lazy_cached = openprogram._LAZY.get("create_runtime")

    def _fake_create_runtime(*args, **kwargs):
        rt = make_fake_runtime(call=call, stream_fn=stream_fn)
        created.append(rt)
        return rt

    openprogram.create_runtime = _fake_create_runtime
    rt_factory.create_runtime = _fake_create_runtime
    try:
        yield created
    finally:
        openprogram.create_runtime = orig_top_create
        rt_factory.create_runtime = orig_factory_create
        if orig_lazy_cached is not None:
            openprogram._LAZY["create_runtime"] = orig_lazy_cached
        for rt in created:
            try:
                rt.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass


def find_module_agents(module: ModuleType) -> list[Agent]:
    """Return all top-level ``Agent`` instances exported by ``module``."""
    return [value for value in vars(module).values() if isinstance(value, Agent)]


@contextmanager
def script_module_agents(module: ModuleType, replies: Sequence[Any]) -> Iterator[Any]:
    """Bind ``script_roles`` to every module-level ``Agent`` found in ``module``."""
    agents = find_module_agents(module)
    if not agents:
        yield None
        return
    mapping = {ag: list(replies) for ag in agents}
    with script_roles(mapping) as calls:
        yield calls


def load_workspace_module(workspace: Path, filename: str, module_name: str) -> ModuleType:
    """Import ``workspace / filename`` cleanly without leaking across tasks."""
    target = workspace / filename
    if not target.is_file():
        raise FileNotFoundError(f"Missing target file: {filename}")

    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, str(target))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec for {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod

    ws_str = str(workspace.resolve())
    inserted = False
    if ws_str not in sys.path:
        sys.path.insert(0, ws_str)
        inserted = True
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    finally:
        if inserted and ws_str in sys.path:
            sys.path.remove(ws_str)
    return mod


class RecordingTextIO(io.StringIO):
    """StringIO that records each individual ``write()`` chunk and optional timestamps."""

    def __init__(self, on_write: Callable[[str], None] | None = None) -> None:
        super().__init__()
        self.chunks: list[str] = []
        self._on_write = on_write

    def write(self, s: str) -> int:
        if s:
            self.chunks.append(s)
            if self._on_write is not None:
                self._on_write(s)
        return super().write(s)


def parse_json_output(raw: str) -> Any:
    """Parse stdout text as JSON, giving a clear error if invalid."""
    text = raw.strip()
    if not text:
        raise json.JSONDecodeError("Empty JSON output", raw, 0)
    return json.loads(text)
