"""Exact-match voice stop/pause/resume commands for Live Control.

Both cascaded and realtime voice transports check completed user utterances here
before forwarding them to a model. Matching is strict after stripping Unicode
punctuation, symbols and whitespace: partial substrings in longer sentences
(such as "停车场在哪" or "please stop") never trigger.
"""
from __future__ import annotations

from typing import Literal
import unicodedata

VoiceAction = Literal["pause", "resume", "stop"]

_COMMANDS: dict[str, VoiceAction] = {
    "停": "pause",
    "停下": "pause",
    "停止": "pause",
    "别动": "pause",
    "stop": "pause",
    "继续": "resume",
    "resume": "resume",
    "continue": "resume",
    "退出实时控制": "stop",
    "stoplivecontrol": "stop",
}


def normalize_voice_text(text: str) -> str:
    """Strip whitespace, punctuation, symbols and control characters, then casefold."""
    if not text:
        return ""
    chars: list[str] = []
    for ch in text:
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if cat.startswith(("P", "S", "C")):
            continue
        chars.append(ch)
    return "".join(chars).casefold()


def match_voice_command(text: str) -> VoiceAction | None:
    """Return the exact voice command action for ``text``, or ``None``."""
    key = normalize_voice_text(text)
    if not key:
        return None
    return _COMMANDS.get(key)


__all__ = ["VoiceAction", "match_voice_command", "normalize_voice_text"]
