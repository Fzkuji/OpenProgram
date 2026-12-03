"""A scoped, local-only view of the catalogue while a profile opens.

This scope can be entered before importing the provider package: its model
registry can itself read the catalogue during import. The catalogue loader
fills the view on first use with cached data or an empty catalogue.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

local_view: ContextVar[list[dict] | None] = ContextVar("local_catalogue_view", default=None)


@contextmanager
def local_catalogue():
    token = local_view.set([])
    try:
        yield
    finally:
        local_view.reset(token)
