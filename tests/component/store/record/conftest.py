from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state.store.record import Record, close_all, open_record


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    """A folder for conversations; whatever is open in it is closed before it goes."""
    yield tmp_path / "conversations"
    close_all()


@pytest.fixture
def record(root: Path) -> Record:
    return open_record("test", create=True, root=root)
