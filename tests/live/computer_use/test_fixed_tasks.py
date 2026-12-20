"""Fixed Computer Use task suite for reproducible baseline measurements (Work Order B2).

Directly invokes ``computer_use.tool.run(call, session)`` without an LLM in the loop across
all six target families plus code-mode and foreground-preservation checks.

Usage (local machine only, never in CI):
    OPENPROGRAM_TEST_LIVE=1 OPENPROGRAM_TEST_COMPUTER_USE=1 \\
      .venv/bin/pytest -v -rs -m live tests/live/computer_use/test_fixed_tasks.py \\
      --cu-rounds=20 --cu-report=/tmp/cu-baseline.json
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.live.computer_use.harness import (
    BaselineReport,
    LocalFixtureServer,
    default_tool_runner,
    ephemeral_code_mode_turn,
    find_repo_electron_binary,
    is_builtin_browser_available,
    is_electron_available,
    is_finder_available,
    is_textedit_available,
    is_user_chrome_available,
    is_vscode_available,
    run_builtin_browser_form_and_sleep_round,
    run_code_mode_form_round,
    run_concurrent_typing_foreground_round,
    run_electron_mini_app_round,
    run_finder_rename_round,
    run_system_file_dialog_round,
    run_task_rounds,
    run_user_chrome_form_round,
    run_vscode_chinese_save_round,
)

pytestmark = [pytest.mark.live, pytest.mark.slow, pytest.mark.timeout(1800)]


def _skip_unavailable(
    task_name: str,
    available: bool,
    reason: str,
    *,
    rounds: int,
    report: BaselineReport,
) -> None:
    if not available:
        report.record_skipped(task_name, reason, rounds=rounds)
        pytest.skip(reason)


def test_fixed_task_finder_rename(
    computer_use_live_gate,
    tmp_path: Path,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Task 1: Finder — select file in temporary folder and rename; verify on disk."""
    available, reason = is_finder_available()
    _skip_unavailable("finder_rename", available, reason, rounds=cu_rounds, report=cu_baseline_report)

    summary = run_task_rounds(
        "finder_rename",
        cu_rounds,
        lambda idx, session: run_finder_rename_round(
            default_tool_runner, session, tmp_path, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds
    assert summary.duplicate_submissions == 0


def test_fixed_task_user_chrome_form(
    computer_use_live_gate,
    cu_fixture_server: LocalFixtureServer,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Task 2: User's Chrome — open local form, submit once, close only our tab."""
    available, reason = is_user_chrome_available()
    _skip_unavailable("user_chrome_form", available, reason, rounds=cu_rounds, report=cu_baseline_report)

    summary = run_task_rounds(
        "user_chrome_form",
        cu_rounds,
        lambda idx, session: run_user_chrome_form_round(
            default_tool_runner, session, cu_fixture_server, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds
    assert summary.duplicate_submissions == 0


def test_fixed_task_vscode_chinese_save(
    computer_use_live_gate,
    tmp_path: Path,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Task 3: VS Code — open temp file, type two Chinese lines, save, verify verbatim."""
    available, reason = is_vscode_available()
    _skip_unavailable("vscode_chinese_save", available, reason, rounds=cu_rounds, report=cu_baseline_report)

    summary = run_task_rounds(
        "vscode_chinese_save",
        cu_rounds,
        lambda idx, session: run_vscode_chinese_save_round(
            default_tool_runner, session, tmp_path, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds


def test_fixed_task_system_file_dialog(
    computer_use_live_gate,
    tmp_path: Path,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Task 4: System file dialog — open_file in TextEdit, Save As, verify title and new file."""
    available, reason = is_textedit_available()
    _skip_unavailable("system_file_dialog", available, reason, rounds=cu_rounds, report=cu_baseline_report)

    summary = run_task_rounds(
        "system_file_dialog",
        cu_rounds,
        lambda idx, session: run_system_file_dialog_round(
            default_tool_runner, session, tmp_path, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds


def test_fixed_task_electron_mini_app(
    computer_use_live_gate,
    cu_fixture_server: LocalFixtureServer,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Task 5: Electron mini app — click, scroll, drag; verify page-recorded events."""
    available, reason = is_electron_available()
    _skip_unavailable("electron_mini_app", available, reason, rounds=cu_rounds, report=cu_baseline_report)
    electron_bin = find_repo_electron_binary()
    assert electron_bin is not None

    summary = run_task_rounds(
        "electron_mini_app",
        cu_rounds,
        lambda idx, session: run_electron_mini_app_round(
            default_tool_runner, session, cu_fixture_server, electron_bin, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds


def test_fixed_task_builtin_browser_form_and_sleep(
    computer_use_live_gate,
    cu_fixture_server: LocalFixtureServer,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Task 6: Built-in browser — submit local form once, then wake & operate slept tab."""
    available, reason = is_builtin_browser_available()
    _skip_unavailable(
        "builtin_browser_form_and_sleep", available, reason, rounds=cu_rounds, report=cu_baseline_report
    )

    summary = run_task_rounds(
        "builtin_browser_form_and_sleep",
        cu_rounds,
        lambda idx, session: run_builtin_browser_form_and_sleep_round(
            default_tool_runner, session, cu_fixture_server, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds
    assert summary.duplicate_submissions == 0


def test_fixed_task_code_mode_form(
    computer_use_live_gate,
    tmp_path: Path,
    cu_fixture_server: LocalFixtureServer,
    cu_rounds: int,
    cu_baseline_report: BaselineReport,
) -> None:
    """Code mode path — drive the local form fixture via ``code`` and verify exact 1 submit."""
    available, reason = is_builtin_browser_available()
    _skip_unavailable("code_mode_form", available, reason, rounds=cu_rounds, report=cu_baseline_report)

    def _run_round(idx: int, session: str):
        with ephemeral_code_mode_turn(tmp_path, session):
            return run_code_mode_form_round(
                default_tool_runner, session, cu_fixture_server, round_index=idx
            )

    summary = run_task_rounds(
        "code_mode_form",
        cu_rounds,
        _run_round,
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == cu_rounds
    assert summary.duplicate_submissions == 0


def test_fixed_task_concurrent_user_typing_keeps_foreground(
    computer_use_live_gate,
    cu_fixture_server: LocalFixtureServer,
    cu_baseline_report: BaselineReport,
) -> None:
    """Foreground guard — single concurrent-typing round must not steal frontmost application."""
    available, reason = is_builtin_browser_available()
    _skip_unavailable(
        "concurrent_typing_foreground", available, reason, rounds=1, report=cu_baseline_report
    )

    summary = run_task_rounds(
        "concurrent_typing_foreground",
        1,
        lambda idx, session: run_concurrent_typing_foreground_round(
            default_tool_runner, session, cu_fixture_server, round_index=idx
        ),
        report=cu_baseline_report,
    )
    assert summary.status == "ok"
    assert summary.completed_rounds == 1
    assert summary.recovered_success_rate == 1.0
