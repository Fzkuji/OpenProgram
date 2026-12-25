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
    re.compile(r"input token count.*exceeds the maximum", re.IGNORECASE),     # Google (Gemini)
    re.compile(r"maximum prompt length is \d+", re.IGNORECASE),               # xAI (Grok)
    re.compile(r"reduce the length of the messages", re.IGNORECASE),          # Groq
    re.compile(r"token count of \d+ exceeds the limit of \d+", re.IGNORECASE),  # GitHub Copilot
    re.compile(r"exceeds the available context size", re.IGNORECASE),         # llama.cpp server
    re.compile(r"exceeded model token limit", re.IGNORECASE),                 # Kimi For Coding
    # OpenAI, OpenRouter, LM Studio, Mistral
    re.compile(r"(?:exceed\w*|maximum|too long for|greater than)[^.\n]{0,30}\bcontext[ _](?:length|window)", re.IGNORECASE),
    re.compile(r"context[ _](?:length|window)[ _](?:is )?(?:exceed\w*|full)", re.IGNORECASE),  # MiniMax, z.ai, OpenAI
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


def is_overflow_text(text: str) -> bool:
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
    # Case 1: Error-based overflow, as the failure was read; its words only where nobody read it
    if message.stop_reason == "error":
        if message.error_reason:
            return message.error_reason == "context"
        return is_overflow_text(message.error_message or "")

    # Case 2: Silent overflow (z.ai style) — successful but usage exceeds context window
    if context_window and message.stop_reason == "stop":
        input_tokens = message.usage.input + message.usage.cache_read + message.usage.cache_write
        if input_tokens > context_window:
            return True

    return False


def is_overflow_error(exc: BaseException) -> bool:
    """Whether an exception says the request did not fit the context window."""
    from openprogram.models.providers.failures.errors import ErrorReason, classify_error
    return classify_error(exc)[0] is ErrorReason.CONTEXT_LENGTH


def get_overflow_patterns() -> list[re.Pattern[str]]:
    """Return the overflow patterns (for testing purposes)."""
    return list(OVERFLOW_PATTERNS)
