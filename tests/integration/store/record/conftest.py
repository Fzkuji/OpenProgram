from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Path]:
    """A folder for records and for the ``HOME`` of the processes that use them."""
    (tmp_path / "home").mkdir()
    yield tmp_path
    close_all()
