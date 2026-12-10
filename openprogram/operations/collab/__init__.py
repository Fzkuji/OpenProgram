"""Distributed collaborative workspace multiplexer & approval quorum package."""
from __future__ import annotations

from .hub import (
    DistributedCollabHub,
    get_collab_hub,
    reset_collab_hub,
)

__all__ = [
    "DistributedCollabHub",
    "get_collab_hub",
    "reset_collab_hub",
]
