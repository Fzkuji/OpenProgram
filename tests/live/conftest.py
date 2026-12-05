"""Shared collection hook and fixtures for local live functional tests."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

LIVE = Path(__file__).parent


def pytest_collection_modifyitems(items):
    for item in items:
        if item.path.is_relative_to(LIVE):
            item.add_marker(pytest.mark.live)


def _require_live_enabled() -> None:
    if os.environ.get("OPENPROGRAM_TEST_LIVE") != "1":
        pytest.skip(
            "live tests require real local provider credentials; run "
            "`python -m scripts.testing.live_tests` locally"
        )


@pytest.fixture
def live_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated runtime state staged read-only from the local profile."""
    _require_live_enabled()
    from tests.support.live_harness import stage_live_state

    env = stage_live_state(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def live_model(live_env):
    """Resolve a real configured model inside the isolated live environment."""
    from tests.support.live_harness import resolve_live_model

    try:
        return resolve_live_model(require_cache=False)
    except LookupError as exc:
        pytest.skip(str(exc))


@pytest.fixture
def live_cache_model(live_env):
    """Resolve a real cache-capable configured model inside the isolated live environment."""
    from tests.support.live_harness import resolve_live_model

    try:
        return resolve_live_model(require_cache=True)
    except LookupError as exc:
        pytest.skip(str(exc))
