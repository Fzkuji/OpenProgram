"""Which kind a model is: chat, image, video, embedding, rerank or sound.

Read from the model's row in a provider's list, else from its id. After
yetone/magpie ``internal/catalog/catalog.go`` (``ServesOf``, ``DrawsID``,
``FilmsID``, ``draws``) (MIT License, Copyright (c) yetone). The model list,
the choice of a model for a message and the gateway use the same answer.
"""
from __future__ import annotations

import re
from typing import Any


def serves_of(model_id: str) -> str:
    """The API a model's id says it is made for, other than chat, images or
    video (magpie ``catalog.ServesOf``): ``rerank``, ``embedding``,
    ``transcription``, ``speech``, else ``""``. Voyage AI names its embedding
    models ``voyage-*``, with no "embed" in the id."""
    name = model_id.lower().rsplit("/", 1)[-1]
    if "rerank" in name:
        return "rerank"
    if "embed" in name or name.startswith("bge-") or name.startswith("voyage-"):
        return "embedding"
    if "whisper" in name or "transcribe" in name:
        return "transcription"
    if name.startswith("tts-") or "-tts" in name:
        return "speech"
    return ""


def films_id(model_id: str) -> bool:
    """An id that names a video model (magpie ``FilmsID``)."""
    return "sora" in model_id.lower()


def _names_video(model_id: str) -> bool:
    words = re.split(r"[^a-z0-9]+", model_id.lower())
    return any(word in ("video", "t2v", "i2v") for word in words)


def draws_id(model_id: str) -> bool:
    """An id that names an image model (magpie ``DrawsID``): never one that
    names a video."""
    name = model_id.lower()
    if films_id(name) or _names_video(name):
        return False
    return any(word in name for word in ("image", "imagen", "imagine", "dall-e", "flux", "seedream", "cogview",
                                         "stable-diffusion", "sdxl", "wanx", "kolors", "hidream", "banana",
                                         "sensenova-u1"))


def _outputs(row: dict[str, Any]) -> list[str]:
    return [str(kind) for kind in row.get("output_modalities") or [] if kind]


def _draws(row: dict[str, Any]) -> bool:
    """A model that makes images (magpie ``draws``): one whose only output is
    images, or that answers in text and images and is named for them, never
    a text model that can put a chart in its answer; by its id alone when
    nothing says what it gives."""
    model_id = str(row.get("id") or "")
    outputs = _outputs(row)
    if not outputs:
        return draws_id(model_id)
    if "image" not in outputs:
        return False
    name = model_id.lower()
    if "deep-research" in name or name.endswith("/auto"):
        return False
    return "text" not in outputs or draws_id(model_id)


def kind_of(row: dict[str, Any]) -> str:
    """The kind of model a provider's model list row is, other than chat:
    ``embedding``, ``rerank``, ``video``, ``image``, or ``""``."""
    model_id = str(row.get("id") or "")
    serves = serves_of(model_id)
    if serves in ("embedding", "rerank"):
        return serves
    if serves:
        return ""
    if "video" in _outputs(row) or films_id(model_id):
        return "video"
    if _draws(row):
        return "image"
    return ""
