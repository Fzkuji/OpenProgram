"""What the evals part does with a finished run, as ``execution`` reaches it.

``execution`` sits below ``evals`` and never imports it. A speculative search
that asked for a playbook gets it distilled through here; the runtime's
assembly (``openprogram.runtime.lower_layers``) registers the provider when
the runtime loads, and it imports its evals module when it is called.

Without a registered provider no playbook is written.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

LINKS = frozenset({"distill_speculative_run"})

_providers: dict[str, Callable[..., Any]] = {}


def register(**providers: Callable[..., Any]) -> None:
    """Install the evals provider for each named link."""
    unknown = set(providers) - LINKS
    if unknown:
        raise ValueError(f"unknown evals links: {sorted(unknown)}")
    _providers.update(providers)


def speculative_distiller() -> Callable[..., Any] | None:
    """``(search_id, workspace_id, org_id, store)`` -> the playbook distilled from that search."""
    return _providers.get("distill_speculative_run")


__all__ = ["LINKS", "register", "speculative_distiller"]
