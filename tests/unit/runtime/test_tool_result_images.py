"""The images of a tool result are scaled once, where the result is stored
(``openprogram/runtime/agent/loop/tool_images.py``)."""
from __future__ import annotations

import asyncio
import base64
import io
import re
import threading
from pathlib import Path

import pytest
from PIL import Image

from openprogram.models.providers.shared import image_scaling
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    ImageContent,
    TextContent,
    ToolCall,
)
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.programs.tools.files.read import execute as read
from openprogram.runtime.agent.loop.tool_images import fit_images


@pytest.fixture(autouse=True)
def results(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "tool_results"
    monkeypatch.setattr("openprogram.runtime.agent.tool_execution._tool_results_dir", lambda: folder)
    return folder


def _png(size, color="white") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def _block(raw: bytes, mime="image/png") -> ImageContent:
    return ImageContent(data=base64.b64encode(raw).decode(), mime_type=mime)


def _size(block: ImageContent) -> tuple[int, int]:
    return Image.open(io.BytesIO(base64.b64decode(block.data))).size


def _fit(*blocks) -> list:
    return asyncio.run(fit_images(AgentToolResult(content=list(blocks)))).content


def test_an_mcp_image_is_scaled_and_its_original_can_be_read_in_parts(results):
    raw = _png((9000, 6000))
    text, image, note = _fit(TextContent(text="here"), _block(raw))
    assert text.text == "here" and max(_size(image)) <= 2576
    kept = Path(re.search(r'read\("([^"]+)"', note.text).group(1))
    assert kept.parent == results and kept.read_bytes() == raw
    part = read(str(kept), region=[8000, 5000, 9000, 6000])
    assert _size(part.content[1]) == (1000, 1000)
    assert "region [8000, 5000, 9000, 6000] of 9000x6000 px" in part.content[0].text


def test_an_image_that_fits_is_untouched_and_nothing_is_kept(results):
    result = AgentToolResult(content=[_block(_png((1200, 800)))])
    assert asyncio.run(fit_images(result)) is result
    assert not results.exists()


def test_the_type_is_what_the_bytes_are():
    """A provider refuses a JPEG sent as a PNG, and each turn after it."""
    out = io.BytesIO()
    Image.new("RGB", (100, 100)).save(out, "JPEG")
    (image,) = _fit(_block(out.getvalue(), "image/png"))
    assert image.mime_type == "image/jpeg" and base64.b64decode(image.data) == out.getvalue()


def test_an_image_no_provider_takes_becomes_a_line_that_names_its_file(results):
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
    (said,) = _fit(_block(svg, "image/svg+xml"))
    assert "not shown" in said.text
    (kept,) = results.iterdir()
    assert str(kept) in said.text and kept.read_bytes() == svg


def test_an_image_in_an_mcp_resource_is_shown_as_an_mcp_image_is():
    from mcp.types import CallToolResult

    from openprogram.extensions.mcp.adapter import convert_call_result
    out = io.BytesIO()
    Image.new("RGB", (40, 30)).save(out, "BMP")
    answer = CallToolResult.model_validate({"content": [{"type": "resource", "resource": {
        "uri": "file:///a.bmp", "mimeType": "image/bmp", "blob": base64.b64encode(out.getvalue()).decode()}}]})
    (image,) = _fit(*convert_call_result(answer, server="s", tool_name="t").content)
    assert image.mime_type == "image/png" and _size(image) == (40, 30)


def test_the_notes_of_several_images_say_which_they_are_about():
    content = _fit(_block(_png((100, 100))), _block(_png((5000, 100))))
    assert [type(block).__name__ for block in content] == ["ImageContent", "ImageContent", "TextContent"]
    assert content[2].text.startswith("[Image 2: The original is 5000x100 px")


def test_a_large_image_is_scaled_off_the_event_loop(monkeypatch):
    threads = []
    render = image_scaling._render
    monkeypatch.setattr(image_scaling, "_render",
                        lambda *a: threads.append(threading.current_thread()) or render(*a))
    _fit(_block(_png((5000, 100))))
    assert threads and threading.main_thread() not in threads


def test_a_9000_px_image_is_read_and_scaled_once_for_the_turn_and_its_history(tmp_path, monkeypatch):
    """``read`` through the tool dispatch: the stored result is what the next
    requests send, and it needs no further work."""
    from openprogram.runtime.agent.loop.tool_dispatch import _execute_tool_calls

    path = tmp_path / "shot.png"
    path.write_bytes(_png((9000, 9000)))
    renders = []
    render = image_scaling._render
    monkeypatch.setattr(image_scaling, "_render", lambda *a: renders.append(1) or render(*a))
    async def run(_id, args, *_):
        return await asyncio.to_thread(read, **args)

    tool = AgentTool(name="read", label="read", description="", execute=run,
                     parameters={"type": "object", "properties": {"file_path": {"type": "string"}}})
    asked = AssistantMessage(content=[ToolCall(id="c1", name="read", arguments={"file_path": str(path)})],
                             api="openai-completions", provider="openai", model="fake", stop_reason="toolUse", timestamp=0)
    (message,) = asyncio.run(_execute_tool_calls([tool], asked, None, EventStream(), None, {}))["tool_results"]
    image = next(block for block in message.content if isinstance(block, ImageContent))
    assert max(_size(image)) <= 2576 and image_scaling.fits(base64.b64decode(image.data))
    assert len(renders) == 1
    said = "".join(block.text for block in message.content if isinstance(block, TextContent))
    assert "9000x9000 px" in said and f'read("{path}", region=' in said


def test_an_image_on_an_ssh_machine_is_shown_whole_and_in_part(monkeypatch):
    from openprogram.host.machines import Connection, Machine
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    raw = _png((5152, 200))

    class _FS:
        machine = Machine("devbox", "devbox", Connection("ssh", {"target": "me@devbox"}))
        label = "devbox"

        def read_bytes(self, path):
            return raw if path.endswith(".png") else b"text"

    monkeypatch.setattr("openprogram.programs.tools.files._remote.remote_target", lambda: _FS())
    monkeypatch.setattr("openprogram.programs.tools.files._remote.mark_seen", lambda *a: None)
    token = set_worktree("/srv/app")
    try:
        said, image = read("shot.png").content
        assert _size(image) == (2576, 100)
        assert said.text.startswith("# devbox:/srv/app/shot.png") and 'read("/srv/app/shot.png", region=' in said.text
        _, part = read("shot.png", region=[5000, 0, 5152, 200]).content
        assert _size(part) == (152, 200)
        assert "not one that can be read" in read("a.txt", region=[0, 0, 10, 10])
    finally:
        reset_worktree(token)


def test_a_stop_while_an_image_is_scaled_leaves_the_call_on_record_as_stopped(monkeypatch):
    """The tool has run: its call must not stay without an answer."""
    from openprogram.runtime.agent.loop.tool_dispatch import AgentEventToolEnd, _execute_tool_calls

    async def main():
        scaling = asyncio.Event()

        async def never_done(_result):
            scaling.set()
            await asyncio.Event().wait()

        monkeypatch.setattr("openprogram.runtime.agent.loop.tool_dispatch.fit_images", never_done)

        async def run(*_):
            return AgentToolResult(content=[_block(_png((3000, 100)))])

        tool = AgentTool(name="shot", label="shot", description="", execute=run,
                         parameters={"type": "object", "properties": {}})
        asked = AssistantMessage(content=[ToolCall(id="c1", name="shot", arguments={})], api="openai-completions",
                                 provider="openai", model="fake", stop_reason="toolUse", timestamp=0)
        events: list = []
        stream = EventStream()
        push = stream.push
        monkeypatch.setattr(stream, "push", lambda event: (events.append(event), push(event)))
        running = asyncio.create_task(_execute_tool_calls([tool], asked, None, stream, None, {}))
        await asyncio.wait_for(scaling.wait(), 10)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        return [event for event in events if isinstance(event, AgentEventToolEnd)]

    (ended,) = asyncio.run(main())
    assert ended.outcome == "cancelled" and "stopped" in ended.result.details


def test_a_region_of_something_else_than_an_image_is_refused(tmp_path):
    text = tmp_path / "notes.txt"
    text.write_text("BMessage")
    assert "not one that can be read" in read(str(text), region=[0, 0, 10, 10])
    assert "[left, top, right, bottom]" in read(str(text), region=[0, 0, 10])


def test_an_image_that_cannot_be_read_says_why_and_stays_a_file(tmp_path):
    path = tmp_path / "cut.png"
    path.write_bytes(_png((3000, 3000))[:-2000])
    said = read(str(path))
    assert "image/png" in said and "damaged or incomplete" in said
