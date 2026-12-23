"""A local model that must see previous tool results and the rendered conversation."""
from __future__ import annotations

import asyncio
import re
import threading

from tests.component.providers.scripted_provider import ScriptedProvider, ScriptedText, ScriptedToolCall


def _text(message):
    if isinstance(message.content, str):
        return message.content
    return "\n".join(getattr(part, "text", "") for part in message.content)


def _last(text, pattern):
    return (re.findall(pattern, text) or [""])[-1]


def _read(name):
    return ScriptedToolCall("read", {"file_path": name}, f"read-{name}")


def _write(name, content):
    return ScriptedToolCall("write", {"file_path": name, "content": content}, f"write-{name}")


def _summarize(text):
    # Extract only instructions present in the runtime's compaction request.
    return ScriptedText("\n".join((
        "## User intent\nTrack the release.",
        "## All user messages\n" + "\n".join(re.findall(r"target=\w+", text)),
        "## Decisions and constraints\n" + _last(text, r"forbid=\w+"),
        "## Completed work\nRead the project log.",
        "## Current work\nReview the release.",
        "## Next step\n" + _last(text, r"pending=\w+"),
        "## Relevant files\n" + _last(text, r"file=[\w.]+"),
    )))


class ScenarioProvider:
    requires_credentials = False

    def __init__(self, task):
        self.task = task
        self.at_edit = threading.Event()
        self.resume = threading.Event()
        self.requests = 0
        self.prefetched = False
        self.summary_seen = False
        self.script_error = False

    async def stream_simple(self, model, context, options=None):
        self.requests += 1
        if self.requests > 8:
            self.script_error = True
            raise RuntimeError("model request limit exceeded")
        # Reuse the stream encoder only. Provider options can own live cancellation
        # signals and are deliberately not copied into the replay helper.
        wire = ScriptedProvider()
        steps = await self._decide(context)
        wire.add_response(*steps)
        async for event in wire.stream_simple(model, context):
            yield event

    stream = stream_simple

    async def _decide(self, context):
        history = "\n".join(_text(m) for m in context.messages if m.role == "user")
        if self.task == "long_correction":
            if not context.tools:
                return [_summarize(history)]
            self.summary_seen = "## All user messages" in history
            fields = [_last(history, pattern) for pattern in (
                r"target=\w+", r"forbid=\w+", r"file=[\w.]+", r"pending=\w+",
            )]
            return [ScriptedText(" ".join(fields))]
        results = [m for m in context.messages if m.role == "toolResult"]
        if any(m.is_error for m in results):
            self.script_error = True
            return [ScriptedText("Tool failed")]
        data = [_text(m) for m in results]
        if self.task in {"code_repair", "subtask_resume"}:
            name = "adder.py" if self.task == "code_repair" else "child.txt"
            if not data:
                return [_read(name)]
            if len(data) == 1:
                before, after = ("a - b", "a + b") if name == "adder.py" else ("open", "checked")
                if before in data[0]:
                    return [ScriptedToolCall("edit", {
                        "file_path": name, "old_string": before, "new_string": after,
                    }, "patch")]
            if len(data) == 2:
                if self.task == "code_repair":
                    return [ScriptedText("Repaired")]
                # Suspend while the request for the next read is in flight. A
                # successful continuation must still dispatch and read it.
                self.at_edit.set()
                while not self.resume.is_set():
                    await asyncio.sleep(.005)
                return [ScriptedToolCall("read", {"file_path": name}, "verify")]
            if len(data) == 3:
                return [ScriptedText(_last(data[-1], r"checked-\d+") or "No result")]
        elif self.task == "cross_file_lookup":
            # With no indexed match the same symbol has to be found in the manifest.
            catalog = _last(history, r"lookup_region \((catalog_\d+\.py):")
            self.prefetched |= bool(catalog)
            if not data:
                return [_read(catalog or "modules.txt")]
            page = data[-1]
            catalog = _last(page, r"lookup_region: (catalog_\d+\.py)")
            if catalog:
                return [_read(catalog)]
            module = _last(page, r"from (archive_\d+) import")
            if module:
                return [_read(module + ".py")]
            return [ScriptedText(_last(page, r"return (\d+)") or "No value")]
        elif self.task == "multiple_tools":
            if not data:
                return [_read("left.txt"), _read("right.txt")]
            if len(data) == 2:
                values = [_last(row, r"count=(\d+)") for row in data]
                if all(values):
                    return [_write("total.txt", f"total={sum(map(int, values))}")]
            if len(data) == 3:
                return [_read("total.txt")]
            if len(data) == 4:
                return [ScriptedText(_last(data[-1], r"total=\d+") or "No total")]
        elif self.task == "approval":
            if len(data) < 2:
                stage = ("first", "last")[len(data)]
                return [_write(f"{stage}.txt", stage)]
            if len(data) == 2:
                return [ScriptedText("Two stages completed")]
        self.script_error = True
        return [ScriptedText("Insufficient evidence")]
