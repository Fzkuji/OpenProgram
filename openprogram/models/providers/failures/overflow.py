"""
Context overflow detection utilities.

Detects context window overflow errors from various LLM providers using
regex patterns and usage-based checks.

Mirrors overflow.ts
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openprogram.models.providers.types import AssistantMessage

# Regex patterns to detect context overflow errors from different providers.
OVERFLOW_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"prompt is too long", re.IGNORECASE),                         # Anthropic
    re.compile(r"input is too long for requested model", re.IGNORECASE),      # Amazon Bedrock
    re.compile(r"exceeds the context window", re.IGNORECASE),                  # OpenAI (Completions & Responses)
    re.compile(r"input token count.*exceeds the maximum", re.IGNORECASE),     # Google (Gemini)
    re.compile(r"maximum prompt length is \d+", re.IGNORECASE),               # xAI (Grok)
    re.compile(r"reduce the length of the messages", re.IGNORECASE),          # Groq
    re.compile(r"maximum context length is \d+ tokens", re.IGNORECASE),       # OpenRouter
    re.compile(r"exceeds the limit of \d+", re.IGNORECASE),                   # GitHub Copilot
    re.compile(r"exceeds the available context size", re.IGNORECASE),         # llama.cpp server
    re.compile(r"greater than the context length", re.IGNORECASE),            # LM Studio
    re.compile(r"context window exceeds limit", re.IGNORECASE),               # MiniMax
    re.compile(r"exceeded model token limit", re.IGNORECASE),                 # Kimi For Coding
    re.compile(r"too large for model with \d+ maximum context length", re.IGNORECASE),  # Mistral
    re.compile(r"model_context_window_exceeded", re.IGNORECASE),              # z.ai
    re.compile(r"context[_ ]length[_ ]exceeded", re.IGNORECASE),              # Generic fallback
    re.compile(r"too many tokens", re.IGNORECASE),                            # Generic fallback
    re.compile(r"token limit exceeded", re.IGNORECASE),                       # Generic fallback
]

_STATUS_CODE_RE = re.compile(
    r"^4(00|13)\s*(?:status code)?\s*\(no body\)"
    r"|(?:^|\b)(?:HTTP/?[\d.]*\s+|status(?:\s+code)?[:\s]+|error(?:\s+code)?[:\s]+)413\b"
    r"|\b413\s+(?:payload|request\s+entity|entity)\s+too\s+large\b"
    r"|^413\b",
    re.IGNORECASE,
)


def _matches_overflow_text(text: str) -> bool:
    """Return whether error text matches a provider context-overflow signal."""
    if any(p.search(text) for p in OVERFLOW_PATTERNS):
        return True
    return bool(_STATUS_CODE_RE.search(text))


def is_context_overflow(message: "AssistantMessage", context_window: int | None = None) -> bool:
    """Check if an assistant message represents a context overflow error.

    Args:
        message: The assistant message to check.
        context_window: Optional context window size for detecting silent overflow (z.ai style).

    Returns:
        True if the message indicates a context overflow.
    """
    # Case 1: Error-based overflow
    if message.stop_reason == "error" and message.error_message:
        if _matches_overflow_text(message.error_message):
            return True

    # Case 2: Silent overflow (z.ai style) — successful but usage exceeds context window
    if context_window and message.stop_reason == "stop":
        input_tokens = message.usage.input + message.usage.cache_read + message.usage.cache_write
        if input_tokens > context_window:
            return True

    return False


def is_overflow_error(exc: Exception) -> bool:
    """Whether an exception says the request did not fit the context window."""
    error_text = getattr(exc, "error_text", "")
    if isinstance(error_text, str) and error_text and _matches_overflow_text(error_text):
        return True
    return _matches_overflow_text(str(exc))


def get_overflow_patterns() -> list[re.Pattern[str]]:
    """Return the overflow patterns (for testing purposes)."""
    return list(OVERFLOW_PATTERNS)
