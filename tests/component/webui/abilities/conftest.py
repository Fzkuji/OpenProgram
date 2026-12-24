from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture
def one_request() -> Iterator[None]:
    """What a request finds out about the Program folders is kept for the rest of it, as ``CatalogCache.get`` does."""
    from openprogram.interfaces.server.routes.catalog import programs_cache

    token = programs_cache._context.set(({}, {}))
    yield
    programs_cache._context.reset(token)
