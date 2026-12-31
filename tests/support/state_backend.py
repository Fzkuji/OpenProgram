"""Keep a test's state adapter in its own temporary profile."""
from contextlib import contextmanager

import pytest

from openprogram.state.backend_adapter import reset_state_backend_adapter


@contextmanager
def isolated_state_backend():
    # The adapter is process-wide. Earlier tests may have left it pointing at
    # an expired tmp_path. Allocate lazily once the test has chosen its home.
    reset_state_backend_adapter()
    try:
        yield
    finally:
        reset_state_backend_adapter()


@pytest.fixture
def own_state_backend():
    with isolated_state_backend():
        yield
