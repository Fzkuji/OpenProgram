"""The links of the permissions part to the parts beside it.

``events`` sits below ``permissions`` and never imports it. The condition of
a hook (``if``) is a permission rule of Claude Code, which the permissions
part reads. ``permissions`` in turn sits below ``tool_calls``, which records
the files of a tool that does not name them; an approved call runs inside
that record. ``execution`` and ``security`` sit below ``permissions`` too: the
words of an approval card are made of the facts a wait keeps, and the firewall
judges the files that a call names. The runtime's assembly (``openprogram.runtime.lower_layers``)
registers the providers when the runtime loads, and each imports its module
when it is called.
"""
from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from types import SimpleNamespace
from typing import Any

LINKS = frozenset({"rule_fits", "recorded_files", "card_fields", "written_targets", "skill_rules_allow"})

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


def recorded_files(tool: Any, args: Any) -> contextlib.AbstractAsyncContextManager[Any]:
    """A block that runs ``tool`` and records the files it changes without naming them.

    The block sets ``result`` of what it gets to the result of the tool.
    """
    provider = _providers.get("recorded_files")
    return contextlib.nullcontext(SimpleNamespace(result=None)) if provider is None else provider(tool, args)


def card_fields(request: Mapping[str, Any]) -> dict[str, Any]:
    """The words of the approval card of ``request``, in English and Chinese."""
    return _providers["card_fields"](request)


def written_targets(tool_name: str, args: Any) -> list[str]:
    """The files a call writes, as its arguments name them."""
    return _providers["written_targets"](tool_name, args)


def skill_rules_allow(allowed_entries: Any, tool_name: str, args: Mapping[str, Any] | None = None) -> bool:
    """Whether a tool call is covered by active skill ``allowed-tools`` rules."""
    provider = _providers.get("skill_rules_allow")
    if provider is None:
        return tool_name in set(allowed_entries or ())
    return bool(provider(allowed_entries, tool_name, args))


__all__ = [
    "LINKS",
    "card_fields",
    "recorded_files",
    "register",
    "rule_fits",
    "skill_rules_allow",
    "written_targets",
]
