"""What an artifact page's speech needs of OpenProgram's voice settings.

A page that declares ``tts`` or ``dictation`` (yetone/magpie
``internal/gateway/artifacts_tts.go``, ``artifacts_dictation.go``, MIT
License, Copyright (c) yetone) speaks and hears through the engines chosen
in Settings → Voice. Those live in ``interfaces/speech``, above the models
layer, which registers them here when it loads
(``interfaces/speech/link_registration.py``).

Without it loaded, a page's speech is unavailable and says so.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, Optional

_behaviours: dict[str, Callable[..., Any]] = {}

BEHAVIOURS = frozenset({"speak", "transcribe"})


class Unavailable(Exception):
    """No engine is set up for it."""


def register(**behaviours: Callable[..., Any]) -> None:
    """Install the speech interface's answer for each named behaviour."""
    unknown = set(behaviours) - BEHAVIOURS
    if unknown:
        raise ValueError(f"unknown speech behaviours: {sorted(unknown)}")
    _behaviours.update(behaviours)


def speak(text: str, voice: str = "") -> bytes:
    """``text`` as MP3, else :class:`Unavailable`."""
    found = _behaviours.get("speak")
    said: Optional[bytes] = found(text, voice) if found else None
    if not said:
        raise Unavailable("no text-to-speech engine is set up: choose one in OpenProgram's Settings → Voice")
    return said


def transcribe(audio: bytes, mime: str, language: str = "") -> str:
    """What ``audio`` (``mime``: webm, ogg, mp4 or wav) says, else :class:`Unavailable`."""
    found = _behaviours.get("transcribe")
    if found is None:
        raise Unavailable("no speech-to-text engine is set up: choose one in OpenProgram's Settings → Voice")
    return found(audio, mime, language)


__all__ = ["BEHAVIOURS", "Unavailable", "register", "speak", "transcribe"]
