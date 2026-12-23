from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all
from tests.support.old_conversations import unpack


@pytest.fixture
def state(tmp_path: Path) -> Iterator[Path]:
    """A state directory with the kept conversations of the old form."""
    yield unpack(tmp_path / "state")
    close_all()
