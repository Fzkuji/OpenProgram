"""What the permissions part knows of a tool call, as ``events`` reaches it.

``events`` sits below ``permissions`` and never imports it. The condition of
a hook (``if``) is a permission rule of Claude Code, which the permissions
part reads; the runtime's assembly (``openprogram.runtime.lower_layers``)
registers the provider when the runtime loads, and it imports its module when
it is called.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

LINKS = frozenset({"rule_fits"})

_providers: dict[str, Callable[..., Any]] = {}


def register(**providers: Callable[..., Any]) -> None:
    """Install the permissions provider for each named link."""
    unknown = set(providers) - LINKS
    if unknown:
        raise ValueError(f"unknown permission links: {sorted(unknown)}")
    _providers.update(providers)


def rule_fits(rule: str, tool: str, arguments: Any, folder: str) -> bool | None:
    """Whether a call is one ``rule`` names; ``None`` for a rule that has no meaning here."""
    provider = _providers.get("rule_fits")
    return None if provider is None else provider(rule, tool, arguments, folder)


__all__ = ["LINKS", "register", "rule_fits"]
