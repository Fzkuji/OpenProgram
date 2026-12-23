from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state.store.catalog import Catalog, Search, open_catalog, open_search
from openprogram.state.store.record import close_all, watch


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    """The folder of the conversations; the catalog and the index lie beside it."""
    folder = tmp_path / "state" / "conversations"
    yield folder
    watch(folder, None)
    close_all()


@pytest.fixture
def catalog(root: Path) -> Catalog:
    return open_catalog(root)


@pytest.fixture
def search(root: Path) -> Search:
    return open_search(root)
