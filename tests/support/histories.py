"""Generated conversations and the changes a conversation goes through.

:class:`Story` starts a conversation and changes it one step at a time the
way the loop and the store do: a step of calls and results, a reply cut off,
a result that arrives late or twice, a shortened result, removed media, a
compaction, a retry, another branch. Messages are never altered in place; a
changed one is another object, as in the runtime.
"""
from __future__ import annotations

import random
from typing import Any

from openprogram.models.providers.types import (
    AssistantMessage,
    ImageContent,
    Message,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

WORDS = ("read the file", "the test fails", "第二行 is wrong", "done", "see notes.md", "a" * 90, "再试一次")
DEFINITION = {"description": "d", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}


class Story:
    def __init__(self, seed: int, *, api: str = "anthropic-messages", provider: str = "anthropic",
                 model: str = "claude-sonnet-4-5", images: bool = True) -> None:
        self.random = random.Random(seed)
        self.api, self.provider, self.model = api, provider, model
        self.images = images
        self.at = 0
        self.messages: list[Message] = [self.user()]
        #: Calls of an earlier reply whose result has not arrived.
        self.waiting: list[ToolCall] = []

    # Pieces ---------------------------------------------------------------

    def _now(self) -> int:
        self.at += 1
        return self.at

    def _text(self) -> str:
        return f"{self.random.choice(WORDS)} {self.random.randrange(1000)}"

    def _image(self) -> ImageContent:
        return ImageContent(data="iVBORw0KGgoA" * self.random.randrange(1, 6), mime_type="image/png")

    def user(self) -> UserMessage:
        choice = self.random.random()
        if choice < 0.2:
            return UserMessage(content=self._text(), timestamp=self._now())
        content: list[Any] = [TextContent(text=self._text() if choice > 0.25 else " ")]
        if self.images and self.random.random() < 0.2:
            content.append(self._image())
        carried = None
        if self.random.random() < 0.05:
            carried = [{"name": "alpha", "definition": {"name": "alpha", **DEFINITION}}, {"name": "gone"}]
        return UserMessage(content=content, carried_tools=carried, timestamp=self._now())

    def result(self, call: ToolCall) -> ToolResultMessage:
        details: dict[str, Any] = {}
        if call.name == "tool_search" and self.random.random() < 0.8:
            name = self.random.choice(("alpha", "beta", "gamma"))
            details["loads"] = [{"name": name, "definition": {"name": name, **DEFINITION}}]
            if self.random.random() < 0.5:
                details["note"] = "delta is unknown"
        if self.random.random() < 0.1:
            details["attachment"] = {"text": f"rules {self._text()}", "paths": ["/a/AGENTS.md"], "guides": []}
        content: list[Any] = [TextContent(text=self._text())]
        if self.images and self.random.random() < 0.15:
            content.append(self._image())
        return ToolResultMessage(tool_call_id=call.id, tool_name=call.name, content=content,
                                 details=details or None, is_error=self.random.random() < 0.1,
                                 timestamp=self._now())

    def reply(self, calls: int, *, empty: bool = False) -> AssistantMessage:
        content: list[Any] = []
        if not empty and self.random.random() < 0.3:
            content.append(ThinkingContent(thinking="hm", thinking_signature="c2ln"))
        if not empty and (not calls or self.random.random() < 0.5):
            content.append(TextContent(text=self._text()))
        for index in range(calls):
            # Some servers number the calls of every reply from zero.
            number = index if self.random.random() < 0.15 else self._now()
            name = "tool_search" if self.random.random() < 0.15 else "read"
            content.append(ToolCall(id=f"call_{number}|fc_{number}" if self.random.random() < 0.3 else f"c{number}",
                                    name=name, arguments={"path": self._text(), "n": index}))
        own = self.random.random() < 0.9
        return AssistantMessage(
            content=content, api=self.api if own else "messages", provider=self.provider if own else "other",
            model=self.model if own else "m0", stop_reason="aborted" if self.random.random() < 0.05 else "stop",
            timestamp=self._now())

    # Changes --------------------------------------------------------------

    def change(self) -> str:
        """Do one thing to the conversation; its name."""
        name = self.random.choices(
            ("step", "ask", "answer", "empty", "late", "twice", "shorten", "media", "compact", "retry",
             "branch", "note"),
            weights=(40, 10, 10, 4, 6, 3, 4, 3, 2, 4, 3, 4))[0]
        getattr(self, f"_{name}")()
        if not self.messages:
            self.messages = [self.user()]
        return name

    def grow(self, count: int) -> "Story":
        while len(self.messages) < count:
            self._ask() if self.random.random() < 0.1 else self._step()
        return self

    def _step(self) -> None:
        reply = self.reply(self.random.randrange(1, 4))
        calls = [block for block in reply.content if isinstance(block, ToolCall)]
        if len({call.id for call in calls}) != len(calls):
            return
        self.messages = [*self.messages, reply]
        for call in calls:
            if self.random.random() < 0.08:
                self.waiting.append(call)
            else:
                self.messages = [*self.messages, self.result(call)]

    def _ask(self) -> None:
        self.messages = [*self.messages, self.user()]

    def _answer(self) -> None:
        self.messages = [*self.messages, self.reply(0)]

    def _empty(self) -> None:
        self.messages = [*self.messages, self.reply(0, empty=True), self.user()]

    def _late(self) -> None:
        if self.waiting:
            call = self.waiting.pop(self.random.randrange(len(self.waiting)))
            self.messages = [*self.messages, self.result(call)]

    def _twice(self) -> None:
        results = [m for m in self.messages if isinstance(m, ToolResultMessage)]
        if results:
            old = self.random.choice(results)
            self.messages = [*self.messages, old.model_copy(update={
                "content": [TextContent(text="again")], "timestamp": self._now()})]

    def _replace(self, wanted: Any, changed: Any) -> None:
        places = [at for at, message in enumerate(self.messages) if wanted(message)]
        if places:
            at = self.random.choice(places)
            self.messages = [*self.messages[:at], changed(self.messages[at]), *self.messages[at + 1:]]

    def _shorten(self) -> None:
        self._replace(lambda m: isinstance(m, ToolResultMessage), lambda m: m.model_copy(update={
            "content": [TextContent(text="[shortened]")]}))

    def _media(self) -> None:
        def without(message: Any) -> Any:
            return message.model_copy(update={"content": [
                TextContent(text="[left out]") if isinstance(block, ImageContent) else block
                for block in message.content]})

        self.messages = [
            without(m) if not isinstance(m.content, str) and any(isinstance(b, ImageContent) for b in m.content)
            else m for m in self.messages]

    def _compact(self) -> None:
        cut = self.random.randrange(len(self.messages))
        summary = UserMessage(content=[TextContent(text=f"summary {self._text()}")], timestamp=self._now(),
                              carried_tools=[{"name": "beta", "definition": {"name": "beta", **DEFINITION}}])
        self.messages = [summary, *self.messages[cut:]]

    def _retry(self) -> None:
        self.messages = self.messages[:-self.random.randrange(1, 4)]

    def _branch(self) -> None:
        self.messages = [*self.messages[:self.random.randrange(1, len(self.messages) + 1)], self.user()]

    def _note(self) -> None:
        self.messages = [*self.messages, UserMessage(content=[TextContent(text="[note]")], timestamp=self._now())]
