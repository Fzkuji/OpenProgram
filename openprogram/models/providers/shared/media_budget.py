"""The last step of building a request: media the request cannot carry.

History keeps every image a turn sent (``store.session.media``), so a long
session of screenshots can grow past what a provider takes in one request.
Four rules, all pure functions of the messages, so a later request sends
what an earlier one did until the rule itself moves:

* **Size.** Inline images are replayed oldest first; whenever the kept
  bytes pass ``IMAGE_BYTES_TRIGGER`` (25 MiB) the oldest are replaced by a
  short note until they are under ``IMAGE_BYTES_TARGET`` (15 MiB). A new
  image moves the cut only once per 10 MiB, not on every request, so the
  prefix before the cut, and the provider's cache of it, stays put between
  cuts (OpenCode's ``boundImages``).
* **Count.** Anthropic refuses a request with more than 100 images for a
  model of 200,000 tokens (600 for a larger one), and a session of small
  screenshots reaches that long before the bytes do. One number for every
  model, so that changing the model does not move the cut. Past
  ``IMAGE_COUNT_TRIGGER`` the oldest go until ``IMAGE_COUNT_TARGET`` are left,
  so this cut too moves once per 50 images.
* **Dimensions.** Anthropic refuses a request of more than 20 images when
  one of them is wider or higher than 3,000 pixels, whichever it is, so one
  photograph would end a conversation of screenshots. While such an image is
  kept, ``LARGE_COUNT_TRIGGER`` and ``LARGE_COUNT_TARGET`` take the place of
  the two numbers above.
* **Modality.** A person's image sent to a model that does not take images
  is replaced by a note (Codex and OpenCode do the same). The newest
  message is checked before this and refused
  (``validate_modalities``); this covers the history of a conversation
  that moved to such a model.
"""
from __future__ import annotations

import base64
import struct
from typing import Any

from ..types import ImageContent, TextContent

IMAGE_BYTES_TRIGGER = 25 * 1024 * 1024
IMAGE_BYTES_TARGET = 15 * 1024 * 1024
IMAGE_COUNT_TRIGGER = 100
IMAGE_COUNT_TARGET = 50
#: The longest side an image may have in a request of many.
MANY_IMAGES_SIDE = 3000
LARGE_COUNT_TRIGGER = 20
LARGE_COUNT_TARGET = 10

IMAGE_REMOVED = ("[An image was here; it was removed to keep the request within its size "
                 "limit. Do not describe it from memory: read the file again or ask for it "
                 "if it is needed.]")
IMAGE_OMITTED = "[image omitted: model does not accept image input]"


def _image_blocks(message: Any) -> list[ImageContent]:
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, ImageContent)]


def _replace(message: Any, keep: Any) -> Any:
    """``message`` with each image ``keep(block)`` answers with a string
    replaced by that text."""
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return message
    changed = False
    out: list[Any] = []
    for block in content:
        note = keep(block) if isinstance(block, ImageContent) else None
        if note is None:
            out.append(block)
        else:
            out.append(TextContent(text=note))
            changed = True
    return message.model_copy(update={"content": out}) if changed else message


class ImageSize(int):
    """The bytes of an inline image; ``large`` when a side passes ``MANY_IMAGES_SIDE``."""

    large = False


def _sides(data: str) -> tuple[int, int]:
    """Width and height as the head of a base64 image says, or ``(0, 0)``."""
    head = _decoded(data, 32)
    if head.startswith(b"\x89PNG") and len(head) >= 24:
        return struct.unpack(">II", head[16:24])
    if head.startswith(b"GIF8") and len(head) >= 10:
        return struct.unpack("<HH", head[6:10])
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        if head[12:16] == b"VP8X":
            return int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1
        if head[12:16] == b"VP8L":
            bits = int.from_bytes(head[21:25], "little")
            return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
        width, height = struct.unpack("<HH", head[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if not head.startswith(b"\xff\xd8"):
        return 0, 0
    # A JPEG names its size after its metadata, of which a camera writes much.
    for read in (4 * 1024, 1024 * 1024):
        body, at = _decoded(data, read), 2
        while at + 9 <= len(body) and body[at] == 0xFF:
            marker = body[at + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", body[at + 5:at + 9])
                return width, height
            at += 1 if marker == 0xFF else 2 + int.from_bytes(body[at + 2:at + 4], "big")
    return 0, 0


def _decoded(data: str, size: int) -> bytes:
    part = data[:-(-size // 3) * 4]
    try:
        return base64.b64decode(part[:len(part) // 4 * 4])
    except ValueError:
        return b""


def _image_size(data: str) -> ImageSize:
    size = ImageSize(len(data))
    size.large = max(_sides(data)) > MANY_IMAGES_SIDE
    return size


def image_sizes(messages: list[Any]) -> list[ImageSize]:
    """The size of each inline image of ``messages``, in order."""
    return [_image_size(block.data or "") for message in messages for block in _image_blocks(message)]


def images_removed(sizes: list[ImageSize], start: int = 0, bound: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """``(kept bytes, images removed)`` once the images of ``sizes`` were
    replayed oldest first. ``bound`` is that answer for the first ``start``
    images, so a longer history goes on from where a shorter one stood."""
    kept, cut = bound
    for at in range(start, len(sizes)):
        kept += sizes[at]
        if kept > IMAGE_BYTES_TRIGGER:
            while kept > IMAGE_BYTES_TARGET:
                kept -= sizes[cut]
                cut += 1
        trigger, target = IMAGE_COUNT_TRIGGER, IMAGE_COUNT_TARGET
        if at + 1 - cut > LARGE_COUNT_TRIGGER and any(size.large for size in sizes[cut:at + 1]):
            trigger, target = LARGE_COUNT_TRIGGER, LARGE_COUNT_TARGET
        if at + 1 - cut > trigger:
            while at + 1 - cut > target:
                kept -= sizes[cut]
                cut += 1
    return kept, cut


def without_first_images(messages: list[Any], removed: int) -> list[Any]:
    """``messages`` with their first ``removed`` images replaced by a note."""
    if removed <= 0:
        return messages
    seen = 0

    def keep(_block: Any) -> str | None:
        nonlocal seen
        seen += 1
        return IMAGE_REMOVED if seen <= removed else None

    return [_replace(message, keep) for message in messages]


def bound_images(messages: list[Any]) -> list[Any]:
    """``messages`` with the oldest images replaced once the kept bytes or
    their number pass the trigger, down to the target."""
    return without_first_images(messages, images_removed(image_sizes(messages))[1])


def without_unsupported_images(messages: list[Any], model: Any) -> list[Any]:
    """``messages`` with a person's images replaced by a note when ``model``
    does not take images."""
    if "image" in (getattr(model, "input", None) or ["text"]):
        return messages
    return [_replace(message, lambda _block: IMAGE_OMITTED)
            if getattr(message, "role", None) == "user" else message
            for message in messages]


__all__ = ["IMAGE_BYTES_TARGET", "IMAGE_BYTES_TRIGGER", "IMAGE_COUNT_TARGET", "IMAGE_COUNT_TRIGGER",
           "LARGE_COUNT_TARGET", "LARGE_COUNT_TRIGGER", "MANY_IMAGES_SIDE", "IMAGE_OMITTED", "IMAGE_REMOVED", "ImageSize", "bound_images", "image_sizes",
           "images_removed", "without_first_images", "without_unsupported_images"]
