"""Builtin image_generate providers (OpenAI, Gemini, FAL, and any connected provider)."""

from __future__ import annotations

from ..registry import registry
from .connected import ConnectedProvider
from .fal import FalProvider
from .gemini import GeminiImagenProvider
from .openai import OpenAIImageProvider


def _register_builtins() -> None:
    # Priority order: OpenAI (reliable, widely-known quality) → Gemini
    # (Imagen-3 is strong on photorealism) → FAL (cheapest, widest
    # model menu but slower to cold-start) → the image models of the other
    # providers connected in Settings, which also edit.
    registry.register(OpenAIImageProvider())
    registry.register(GeminiImagenProvider())
    registry.register(FalProvider())
    registry.register(ConnectedProvider())


_register_builtins()


__all__ = ["ConnectedProvider", "FalProvider", "GeminiImagenProvider", "OpenAIImageProvider"]
