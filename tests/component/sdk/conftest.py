"""A real Worker per test, with only the model scripted (``tests.support.live_worker``)."""
from __future__ import annotations

import pytest

from tests.support.live_worker import live_worker


@pytest.fixture
def worker(tmp_path):
    with live_worker(tmp_path) as running:
        yield running
