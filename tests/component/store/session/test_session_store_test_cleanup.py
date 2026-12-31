"""Test teardown releases the canonical SessionStore after package extraction."""
import pytest

from openprogram.state.store.session import session_store
from tests import conftest as _conftest

# Shared pytest fixtures, bound at module level so pytest collects them here.
_drop_tmp_rooted_session_store = _conftest._drop_tmp_rooted_session_store


def test_test_cleanup_releases_canonical_session_store(tmp_path, monkeypatch):
    store = session_store.SessionStore(tmp_path / "sessions")
    monkeypatch.setattr(session_store.shared, "_default_store", store)
    try:
        for _ in range(2):
            cleanup = _drop_tmp_rooted_session_store.__wrapped__()
            next(cleanup)
            with pytest.raises(StopIteration):
                next(cleanup)
            assert session_store.shared._default_store is None
    finally:
        store.close()
