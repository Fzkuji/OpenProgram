"""Pytest fixtures and gating for the fixed Computer Use baseline suite (Work Order B2)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest

from openprogram.host._platform import front as _front_mod
from tests.live.computer_use.harness import (
    BaselineReport,
    DEFAULT_ROUNDS,
    LocalFixtureServer,
)

# Captured at import time before root tests/conftest.py autouse fixtures patch it.
_REAL_FRONT_DESKTOP = _front_mod.desktop


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("computer-use", "Computer Use fixed task baseline options")
    group.addoption(
        "--cu-rounds",
        action="store",
        type=int,
        default=None,
        help="Number of rounds per fixed Computer Use task (default: 20, or OPENPROGRAM_CU_ROUNDS).",
    )
    group.addoption(
        "--cu-report",
        action="store",
        default="",
        help="Path to write the JSON baseline report (or set OPENPROGRAM_CU_REPORT).",
    )


def require_computer_use_live() -> None:
    """Require both OPENPROGRAM_TEST_LIVE=1 and OPENPROGRAM_TEST_COMPUTER_USE=1.

    Real desktop automation never runs in CI or accidental live runs without explicit opt-in.
    """
    if os.environ.get("OPENPROGRAM_TEST_LIVE") != "1":
        pytest.skip(
            "Computer Use live baseline requires OPENPROGRAM_TEST_LIVE=1 and "
            "OPENPROGRAM_TEST_COMPUTER_USE=1"
        )
    if os.environ.get("OPENPROGRAM_TEST_COMPUTER_USE") != "1":
        pytest.skip(
            "Computer Use live baseline operates the real desktop; set "
            "OPENPROGRAM_TEST_COMPUTER_USE=1 alongside OPENPROGRAM_TEST_LIVE=1 to run"
        )


@pytest.fixture(scope="session")
def cu_rounds(request: pytest.FixtureRequest) -> int:
    cli_value = request.config.getoption("--cu-rounds", default=None)
    if cli_value is not None:
        return max(1, int(cli_value))
    env_value = (os.environ.get("OPENPROGRAM_CU_ROUNDS") or "").strip()
    if env_value:
        try:
            return max(1, int(env_value))
        except ValueError:
            pass
    return DEFAULT_ROUNDS


@pytest.fixture(scope="session")
def cu_report_path(request: pytest.FixtureRequest) -> str:
    cli_value = str(request.config.getoption("--cu-report", default="") or "").strip()
    if cli_value:
        return cli_value
    return (os.environ.get("OPENPROGRAM_CU_REPORT") or "").strip()


@pytest.fixture(scope="session")
def cu_baseline_report(cu_rounds: int, cu_report_path: str) -> Iterator[BaselineReport]:
    """Session-wide collector that writes the baseline JSON report when a path is specified."""
    report = BaselineReport(rounds_per_task=cu_rounds)
    yield report
    if cu_report_path and report.tasks:
        report.write_json(Path(cu_report_path))


@pytest.fixture(scope="session")
def cu_fixture_server() -> Iterator[LocalFixtureServer]:
    """Local deterministic HTTP fixture server (zero external network traffic)."""
    with LocalFixtureServer() as server:
        yield server


@pytest.fixture
def computer_use_live_gate(
    monkeypatch: pytest.MonkeyPatch,
    _no_browser_of_its_own,
    _no_host_tcc_screen_recording_leak,
) -> None:
    """Gate real desktop tasks and restore real host desktop/browser/TCC hooks when opted in."""
    require_computer_use_live()
    from openprogram.host import system_access
    from openprogram.host.resources import background_browser

    monkeypatch.setattr(_front_mod, "desktop", _REAL_FRONT_DESKTOP)
    monkeypatch.setattr(background_browser, "available", _no_browser_of_its_own)
    monkeypatch.setattr(
        system_access,
        "_in_process_screen_recording_granted",
        _no_host_tcc_screen_recording_leak,
    )
