"""The images of a request that its provider refuses, put right before it is sent.

An image that comes in by one of the doors of a conversation is made the size
a model sees there (``image_scaling.fit``). Others reach a provider as they
came: what another agent sends through the gateway, a picture kept in history
before that rule, an application's own request. Every request to a provider
passes :func:`without_refused_images` (``streaming.stream``), which changes an
image only when the provider would refuse it: over 8,000 pixels a side, over
5 MiB of base64 where that is the limit, or in a format it does not take. Any
other image goes as it came, because the one who sent it chose its size.

Looking at an image costs its first bytes. Converting one takes up to a second
or two, is done on a thread, and is done once, because the result is kept twice:

* **By message.** The next request over the same message object is given the
  same converted message object, by which its counts and its wire form are
  found again (``list_values``, ``wire_history``). It is kept as long as the
  original message is, which nobody alters once it was sent.
* **By content.** A gateway client sends its whole conversation anew with each
  request, so there the message is another object and its images are known by
  their bytes. A request for an image that another one is converting waits for
  that result.
"""
from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import weakref
from collections import OrderedDict
from concurrent.futures import Future
from typing import Any

from ..types import Context, ImageContent, Model, TextContent
from . import image_scaling
from .google import requires_tool_call_id
from .list_values import MAX_AGE_S, MAX_BYTES
from .media_budget import head_of

#: The longest side any provider takes in a request of one image.
REFUSED_SIDE = 8000
#: The APIs Claude is reached by. They take a GIF, which Gemini does not and
#: OpenAI only when it is not animated; and some that offer them, Bedrock
#: first, take at most 5 MiB of base64 for one image.
_CLAUDE_APIS = frozenset({"anthropic-messages", "bedrock-converse-stream"})
_LIMITED_BYTES = 5 * 1024 * 1024
#: The APIs of Gemini, which alone takes HEIC (ai.google.dev, "Image understanding").
_GEMINI_APIS = frozenset({"google-generative-ai", "gemini-subscription"})


class _Converted:
    """An image as it is sent, ``(base64, media type)``, or why there is none."""

    __slots__ = ("result", "used")

    def __init__(self) -> None:
        self.result: Future[tuple[str, str] | str] = Future()
        self.used = time.monotonic()

    @property
    def size(self) -> int:
        return len(self.result.result()[0]) if self.result.done() else 0


#: By the digest of the base64 that came, least recently used first.
_images: OrderedDict[bytes, _Converted] = OrderedDict()
#: By the identity of the message that came: that message, and what is sent
#: for it by the positions of the images that are refused.
_messages: dict[int, tuple[weakref.ref[Any], dict[tuple[int, ...], Any]]] = {}
_lock = threading.Lock()


def _refused(block: Any, model: Model) -> bool:
    if not isinstance(block, ImageContent) or not block.data:
        return False
    mime = image_scaling.mime_of(head_of(block.data, 32))
    if mime is None:
        # Not a format known here; the provider says what it thinks of it.
        return False
    claude = model.api in _CLAUDE_APIS
    # Google's sign-in serves models of other makers through the same API.
    gemini = model.api in _GEMINI_APIS and not requires_tool_call_id(model.id)
    return (not (mime in image_scaling.SENT or claude and mime == "image/gif" or gemini and mime == "image/heic")
            or (claude and len(block.data) > _LIMITED_BYTES)
            or max(image_scaling.sides(lambda count: head_of(block.data, count))) > REFUSED_SIDE)


def _converted(data: str, key: bytes) -> tuple[str, str] | str:
    """The image ``data`` as it is sent, converted by the first request that asks for it."""
    with _lock:
        kept = _images.get(key)
        mine = kept is None
        if mine:
            kept = _images[key] = _Converted()
    if mine:
        try:
            image, _ = image_scaling.fit_attachment({"data": data})
            kept.result.set_result((image["data"], image["media_type"]))
        except image_scaling.Unreadable as exc:
            kept.result.set_result(str(exc))
        except BaseException as exc:
            with _lock:
                _images.pop(key, None)
            kept.result.set_exception(exc)
            raise
    return kept.result.result()


def _sendable(block: ImageContent, key: bytes) -> ImageContent | TextContent:
    image = _converted(block.data, key)
    if isinstance(image, str):
        return TextContent(text=f"[An image of type {block.mime_type} is not shown: {image}.]")
    return block.model_copy(update={"data": image[0], "mime_type": image[1]})


def _with_sendable(messages: list[Any], found: dict[int, tuple[int, ...]]) -> dict[int, Any]:
    """What is sent for the messages at the positions of ``found``."""
    out, keys = {}, set()
    for at, blocks in found.items():
        content = list(messages[at].content)
        for index in blocks:
            key = hashlib.sha256(content[index].data.encode("utf-8", "replace")).digest()
            keys.add(key)
            content[index] = _sendable(content[index], key)
        out[at] = _remember(messages[at], blocks, messages[at].model_copy(update={"content": content}))
    _bound(keys)
    return out


def _bound(using: set[bytes]) -> None:
    """Drop the oldest images past ``MAX_BYTES``, but none of the request that
    is sent: it reads them in the same order each time, so with one of them
    dropped it would find none."""
    now = time.monotonic()
    with _lock:
        for key in using & _images.keys():
            _images[key].used = now
            _images.move_to_end(key)
        held = sum(image.size for image in _images.values())
        for key, image in list(_images.items()):
            if held <= MAX_BYTES:
                return
            if key not in using and image.result.done():
                held -= image.size
                del _images[key]


def _known(message: Any, blocks: tuple[int, ...]) -> Any:
    kept = _messages.get(id(message))
    return kept[1].get(blocks) if kept is not None and kept[0]() is message else None


def _remember(message: Any, blocks: tuple[int, ...], sent: Any) -> Any:
    """``sent``, or what another request was given for ``message`` meanwhile."""
    at = id(message)
    with _lock:
        kept = _messages.get(at)
        if kept is None or kept[0]() is not message:
            # The callback takes no lock: it may run wherever memory is freed.
            kept = _messages[at] = (weakref.ref(message, lambda _gone: _messages.pop(at, None)), {})
        return kept[1].setdefault(blocks, sent)


async def without_refused_images(context: Context, model: Model) -> Context:
    """``context`` itself, or a copy in which each image ``model`` would refuse is one it takes,
    or a line that says why there is none."""
    if "image" not in (model.input or ()):
        return context        # its adapter leaves the images out
    messages, found = list(context.messages), {}
    changed = False
    for at, message in enumerate(messages):
        content = message.content
        if isinstance(content, list) and (
                blocks := tuple(i for i, block in enumerate(content) if _refused(block, model))):
            changed = True
            if (sent := _known(message, blocks)) is not None:
                messages[at] = sent
            else:
                found[at] = blocks
    if not changed:
        return context
    if found:
        for at, sent in (await asyncio.to_thread(_with_sendable, messages, found)).items():
            messages[at] = sent
    return context.model_copy(update={"messages": messages})


def sent_for(message: Any) -> list[Any]:
    """The converted messages that were sent in place of ``message``."""
    kept = _messages.get(id(message))
    return list(kept[1].values()) if kept is not None and kept[0]() is message else []


def drop_unused() -> int:
    """Drop the images no request used for ``MAX_AGE_S``; how many were dropped."""
    oldest = time.monotonic() - MAX_AGE_S
    with _lock:
        stale = [key for key, image in _images.items() if image.used < oldest and image.result.done()]
        for key in stale:
            del _images[key]
    return len(stale)


def forget() -> None:
    """Drop everything kept."""
    with _lock:
        _images.clear()
        _messages.clear()


__all__ = ["REFUSED_SIDE", "drop_unused", "forget", "sent_for", "without_refused_images"]
