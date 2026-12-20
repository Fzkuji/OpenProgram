"""Dry / mocked verification of the B2 Computer Use baseline harness and fixtures.

Runs completely offline without touching the real desktop, real browsers, or external
networks. Lives under ``tests/live/computer_use/`` so ``tests/live/conftest.py`` keeps it
under the ``live`` layer while verifying every task runner, cleanup path, failure-recovery
invariant, and JSON baseline calculation deterministically.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import pytest

from openprogram.runtime.agent.tool_execution import ToolReturn
from tests.live.computer_use.conftest import require_computer_use_live
from tests.live.computer_use.harness import (
    BaselineReport,
    LocalFixtureServer,
    PAGES_DIR,
    RoundOutcome,
    SESSION_PREFIX,
    VSCODE_EXPECTED_CHINESE_LINES,
    cu_session,
    percentile,
    run_builtin_browser_form_and_sleep_round,
    run_code_mode_form_round,
    run_concurrent_typing_foreground_round,
    run_electron_mini_app_round,
    run_failure_recovery_round,
    run_finder_rename_round,
    run_system_file_dialog_round,
    run_task_rounds,
    run_user_chrome_form_round,
    run_vscode_chinese_save_round,
    sanitize_error_code,
)


def _post_form(url: str, fields: dict[str, str]) -> int:
    body = urlencode(fields).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(req, timeout=5) as resp:
        return resp.status


def _post_json(url: str, payload: dict) -> int:
    body = json.dumps(payload).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=5) as resp:
        return resp.status


def test_local_html_fixtures_are_deterministic_and_offline() -> None:
    form_html = (PAGES_DIR / "form.html").read_text(encoding="utf-8")
    electron_html = (PAGES_DIR / "electron_app.html").read_text(encoding="utf-8")
    electron_main = (PAGES_DIR / "electron_main.cjs").read_text(encoding="utf-8")

    assert 'aria-label="Full Name"' in form_html
    assert 'aria-label="Email Address"' in form_html
    assert 'aria-label="Order Note"' in form_html
    assert 'aria-label="Submit Form"' in form_html
    assert 'aria-label="Wake Ping"' in form_html

    assert 'aria-label="Trigger Action"' in electron_html
    assert 'aria-label="Scroll Region"' in electron_html
    assert 'aria-label="Drag Source"' in electron_html
    assert 'aria-label="Drop Target"' in electron_html
    assert "BrowserWindow" in electron_main

    for content in (form_html, electron_html):
        assert "http://" not in content and "https://" not in content


def test_live_gate_skips_cleanly_without_both_env_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_TEST_LIVE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_TEST_COMPUTER_USE", raising=False)
    with pytest.raises(pytest.skip.Exception, match="OPENPROGRAM_TEST_LIVE=1"):
        require_computer_use_live()

    monkeypatch.setenv("OPENPROGRAM_TEST_LIVE", "1")
    with pytest.raises(pytest.skip.Exception, match="OPENPROGRAM_TEST_COMPUTER_USE=1"):
        require_computer_use_live()

    monkeypatch.setenv("OPENPROGRAM_TEST_COMPUTER_USE", "1")
    require_computer_use_live()


def test_fixture_server_serves_pages_and_records_round_scoped_events() -> None:
    with LocalFixtureServer() as server:
        with urlopen(server.url("/form?round=r1"), timeout=5) as resp:
            assert resp.status == 200
            assert "OpenProgram Computer Use Form Fixture" in resp.read().decode("utf-8")
        with urlopen(server.url("/electron_app?round=e1"), timeout=5) as resp:
            assert resp.status == 200
            assert "OpenProgram Electron Mini App" in resp.read().decode("utf-8")

        assert _post_form(
            server.url("/submit"),
            {"round_id": "r1", "name": "Alice", "email": "a@example.test", "note": "hello"},
        ) == 200
        assert _post_json(server.url("/wake-ping"), {"round_id": "r1", "count": 1}) == 200
        assert _post_json(server.url("/electron-event"), {"round_id": "e1", "type": "click", "count": 1}) == 200

        subs = server.submissions_for("r1")
        assert len(subs) == 1
        assert subs[0]["name"] == "Alice"
        assert server.submissions_for("r2") == []
        assert len(server.wake_pings_for("r1")) == 1
        assert len(server.electron_events_for("e1")) == 1


def test_cu_session_prefix_and_guaranteed_teardown_on_error() -> None:
    closed_sessions: list[str] = []
    cleaned: list[str] = []

    with pytest.raises(RuntimeError, match="boom"):
        with cu_session("finder", 3, close_fn=closed_sessions.append) as (session_id, cleanups):
            assert session_id.startswith(SESSION_PREFIX)
            cleanups.append(lambda: cleaned.append("first"))
            cleanups.append(lambda: cleaned.append("second"))
            raise RuntimeError("boom")

    assert cleaned == ["second", "first"]
    assert len(closed_sessions) == 1
    assert closed_sessions[0].startswith(SESSION_PREFIX)


def test_finder_rename_checks_actual_disk_state_not_tool_ok(tmp_path: Path) -> None:
    closed_folders: list[Path] = []
    work_holder: dict[str, Path] = {}

    def fake_opener(folder: Path) -> None:
        work_holder["dir"] = folder

    def runner_that_renames(call: dict, _session: str) -> ToolReturn:
        if call.get("action") == "get_state":
            orig = next(work_holder["dir"].glob("cu_orig_*.txt"))
            return ToolReturn(text=f'  4 text field "{orig.name}"')
        if call.get("actions"):
            orig = next(work_holder["dir"].glob("cu_orig_*.txt"))
            type_step = next(s for s in call["actions"] if s["action"] == "type_text")
            new_name = type_step["args"]["text"]
            orig.rename(work_holder["dir"] / new_name)
            return ToolReturn(text="Done")
        return ToolReturn(text="unexpected", is_error=True)

    outcome = run_finder_rename_round(
        runner_that_renames,
        "cu-live-finder-test",
        tmp_path,
        opener=fake_opener,
        closer=closed_folders.append,
    )
    assert outcome.ok is True
    assert outcome.first_try_ok is True
    assert len(closed_folders) == 1
    assert not closed_folders[0].exists()

    # Tool claims ok=True without actually renaming on disk -> MUST fail verification.
    def runner_that_lies(call: dict, _session: str) -> ToolReturn:
        if call.get("action") == "get_state":
            orig = next(work_holder["dir"].glob("cu_orig_*.txt"))
            return ToolReturn(text=f'  4 text field "{orig.name}"')
        return ToolReturn(text="Done")

    lied = run_finder_rename_round(
        runner_that_lies,
        "cu-live-finder-lie",
        tmp_path,
        opener=fake_opener,
        closer=closed_folders.append,
    )
    assert lied.ok is False
    assert lied.error_code == "VERIFICATION_FAILED"


def test_user_chrome_form_verifies_single_submit_and_closes_tab_on_failure() -> None:
    with LocalFixtureServer() as server:
        closed_tabs: list[str] = []
        round_urls: dict[str, str] = {}

        def make_runner(*, duplicate: bool = False, fail_submit: bool = False):
            def _run(call: dict, _session: str) -> ToolReturn:
                assert call["type"] == "browser"
                assert call["app"] == "chrome"
                if call.get("action") == "create_tab":
                    round_urls["tk101"] = call["args"]["url"]
                    return ToolReturn(text="tab tk101", json_data={"tab": "tk101"})
                if call.get("action") == "close_tab":
                    closed_tabs.append(call["title"])
                    return ToolReturn(text="closed")
                if call.get("actions"):
                    if fail_submit:
                        return ToolReturn(text="OUTCOME_UNKNOWN: lost connection", is_error=True)
                    qs = parse_qs(urlparse(round_urls[call["title"]]).query)
                    fields = {"round_id": qs["round"][0]}
                    for step in call["actions"]:
                        if step["action"] == "set_value":
                            key = {"Full Name": "name", "Email Address": "email", "Order Note": "note"}[
                                step["args"]["name"]
                            ]
                            fields[key] = step["args"]["value"]
                    _post_form(server.url("/submit"), fields)
                    if duplicate:
                        _post_form(server.url("/submit"), fields)
                    return ToolReturn(text="submitted")
                return ToolReturn(text="bad", is_error=True)

            return _run

        ok_res = run_user_chrome_form_round(make_runner(), "cu-live-chrome-1", server, round_index=1)
        assert ok_res.ok is True
        assert ok_res.duplicate_submission is False
        assert closed_tabs == ["tk101"]

        dup_res = run_user_chrome_form_round(make_runner(duplicate=True), "cu-live-chrome-2", server, round_index=2)
        assert dup_res.ok is False
        assert dup_res.duplicate_submission is True
        assert dup_res.error_code == "DUPLICATE_SUBMISSION"
        assert closed_tabs == ["tk101", "tk101"]

        fail_res = run_user_chrome_form_round(make_runner(fail_submit=True), "cu-live-chrome-3", server, round_index=3)
        assert fail_res.ok is False
        assert fail_res.error_code == "OUTCOME_UNKNOWN"
        assert closed_tabs == ["tk101", "tk101", "tk101"]


def test_vscode_chinese_save_verifies_verbatim_file_contents(tmp_path: Path) -> None:
    opened_file: dict[str, Path] = {}
    closed_titles: list[str] = []

    def launcher(path: Path) -> None:
        opened_file["path"] = path

    def runner(call: dict, _session: str) -> ToolReturn:
        if call.get("action") == "get_state":
            return ToolReturn(text='  7 text area "Editor"')
        if call.get("actions"):
            lines = [s["args"]["text"] for s in call["actions"] if s["action"] == "type_text"]
            opened_file["path"].write_text("\n".join(lines), encoding="utf-8")
            return ToolReturn(text="saved")
        return ToolReturn(text="err", is_error=True)

    res = run_vscode_chinese_save_round(
        runner,
        "cu-live-vscode-1",
        tmp_path,
        launcher=launcher,
        closer=closed_titles.append,
    )
    assert res.ok is True
    assert len(closed_titles) == 1
    assert VSCODE_EXPECTED_CHINESE_LINES[0] in "\n".join(VSCODE_EXPECTED_CHINESE_LINES)


def test_system_file_dialog_verifies_title_and_saved_file(tmp_path: Path) -> None:
    closed_docs: list[list[str]] = []
    state: dict[str, Path] = {}

    def runner(call: dict, _session: str) -> ToolReturn:
        if call.get("action") == "open_file":
            state["src"] = Path(call["args"]["path"])
            return ToolReturn(text="opened")
        if call.get("action") == "list_windows":
            return ToolReturn(text=f'1234 "{state["src"].name}"')
        if call.get("action") == "get_state":
            return ToolReturn(
                text=(
                    '  23 sheet "save"\n'
                    f'    25 text field value="{state["src"].stem}" [focused, settable]\n'
                    '    35 button "Save"\n'
                )
            )
        if call.get("actions"):
            actions = call["actions"]
            if actions[0]["action"] == "set_value":
                dst_name = actions[0]["args"]["value"]
                (state["src"].parent / dst_name).write_text(
                    state["src"].read_text(encoding="utf-8"), encoding="utf-8"
                )
            return ToolReturn(text="saved")
        return ToolReturn(text="err", is_error=True)

    res = run_system_file_dialog_round(
        runner,
        "cu-live-dialog-1",
        tmp_path,
        closer=closed_docs.append,
    )
    assert res.ok is True
    assert len(closed_docs) == 1
    assert len(closed_docs[0]) == 2


def test_electron_mini_app_verifies_page_events_and_terminates_process() -> None:
    with LocalFixtureServer() as server:
        terminated: list[int] = []
        round_holder: dict[str, str] = {}

        class FakeProc:
            pid = 42424

            def terminate(self) -> None:
                terminated.append(self.pid)

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def kill(self) -> None:
                terminated.append(-self.pid)

        def spawner(cmd: list[str]) -> FakeProc:
            url = cmd[cmd.index("--url") + 1]
            round_holder["round_id"] = parse_qs(urlparse(url).query)["round"][0]
            return FakeProc()

        def runner(call: dict, _session: str) -> ToolReturn:
            assert call["app"] == "pid:42424"
            if call.get("action") == "get_state":
                return ToolReturn(
                    text=(
                        '  1 button "Trigger Action"\n'
                        '  2 group "Scroll Region"\n'
                        '  3 button "Drag Source"\n'
                        '  4 group "Drop Target"\n'
                    )
                )
            if call.get("actions"):
                rid = round_holder["round_id"]
                _post_json(server.url("/electron-event"), {"round_id": rid, "type": "click", "count": 1})
                _post_json(server.url("/electron-event"), {"round_id": rid, "type": "scroll", "scrollTop": 180})
                _post_json(
                    server.url("/electron-event"),
                    {"round_id": rid, "type": "drag", "dropped": True, "distance": 210},
                )
                return ToolReturn(text="done")
            return ToolReturn(text="err", is_error=True)

        res = run_electron_mini_app_round(
            runner,
            "cu-live-electron-1",
            server,
            Path("/fake/electron"),
            spawner=spawner,
        )
        assert res.ok is True
        assert terminated == [42424]


def test_builtin_browser_form_and_sleep_recovery_tracks_wake_page() -> None:
    with LocalFixtureServer() as server:
        tab_counter = [0]
        tab_urls: dict[str, str] = {}
        slept_tabs: set[str] = set()
        closed_tabs: list[str] = []

        def runner(call: dict, _session: str) -> ToolReturn:
            assert call["type"] == "browser"
            assert "app" not in call
            action = call.get("action")
            if action == "create_tab":
                tab_counter[0] += 1
                tid = f"t{tab_counter[0]}"
                tab_urls[tid] = call["args"]["url"]
                if len(tab_urls) > 8:
                    slept_tabs.add("t1")
                return ToolReturn(text=f"tab {tid}", json_data={"tab": tid})
            if action == "navigate":
                tab_urls[call["title"]] = call["args"]["url"]
                return ToolReturn(text="navigated")
            if action == "list_tabs":
                lines = [
                    f"- {tid}{' (asleep)' if tid in slept_tabs else ''}: {url}"
                    for tid, url in tab_urls.items()
                ]
                return ToolReturn(text="\n".join(lines))
            if action == "get_state":
                tid = call["title"]
                recovered = []
                if tid in slept_tabs:
                    slept_tabs.remove(tid)
                    recovered.append("wake_page")
                return ToolReturn(
                    text="page reloaded after asleep",
                    json_data={"tab": tid, "recovered": recovered},
                )
            if action == "click" and call["args"].get("name") == "Wake Ping":
                qs = parse_qs(urlparse(tab_urls[call["title"]]).query)
                _post_json(server.url("/wake-ping"), {"round_id": qs["round"][0], "count": 1})
                return ToolReturn(text="clicked")
            if action == "close_tab":
                closed_tabs.append(call["title"])
                return ToolReturn(text="closed")
            if call.get("actions"):
                qs = parse_qs(urlparse(tab_urls[call["title"]]).query)
                fields = {"round_id": qs["round"][0]}
                for step in call["actions"]:
                    if step["action"] == "set_value":
                        key = {"Full Name": "name", "Email Address": "email", "Order Note": "note"}[
                            step["args"]["name"]
                        ]
                        fields[key] = step["args"]["value"]
                _post_form(server.url("/submit"), fields)
                return ToolReturn(text="submitted")
            return ToolReturn(text="err", is_error=True)

        outcome = run_builtin_browser_form_and_sleep_round(
            runner, "cu-live-builtin-1", server, round_index=1, filler_tabs=9
        )
        assert outcome.ok is True
        assert outcome.recovered == ["wake_page"]
        assert outcome.first_try_ok is False
        assert outcome.recovered_ok is True
        assert len(closed_tabs) == 10


def test_code_mode_and_failure_recovery_and_foreground_checks() -> None:
    with LocalFixtureServer() as server:
        # 1. Code mode round
        def code_runner(call: dict, _session: str) -> ToolReturn:
            assert "code" in call
            url_match = re.search(r"url='([^']+)'", call["code"])
            assert url_match is not None
            qs = parse_qs(urlparse(url_match.group(1)).query)
            name_m = re.search(r"name='Full Name', value='([^']+)'", call["code"])
            email_m = re.search(r"name='Email Address', value='([^']+)'", call["code"])
            note_m = re.search(r"name='Order Note', value='([^']+)'", call["code"])
            assert name_m and email_m and note_m
            _post_form(
                server.url("/submit"),
                {
                    "round_id": qs["round"][0],
                    "name": name_m.group(1),
                    "email": email_m.group(1),
                    "note": note_m.group(1),
                },
            )
            return ToolReturn(text="code ok")

        code_res = run_code_mode_form_round(code_runner, "cu-live-code-1", server, round_index=1)
        assert code_res.ok is True
        assert code_res.first_try_ok is True

        # 2. Failure recovery: read-only reconnect succeeds, single submit succeeds.
        urls: dict[str, str] = {}

        def recovery_runner(call: dict, _session: str) -> ToolReturn:
            if call.get("action") == "create_tab":
                urls["t_rec"] = call["args"]["url"]
                return ToolReturn(text="tab t_rec", json_data={"tab": "t_rec"})
            if call.get("action") == "get_state":
                return ToolReturn(text="state recovered=reconnect", json_data={"recovered": ["reconnect"]})
            if call.get("actions"):
                qs = parse_qs(urlparse(urls["t_rec"]).query)
                _post_form(
                    server.url("/submit"),
                    {"round_id": qs["round"][0], "name": "Recovery User", "email": "recovery@example.test", "note": ""},
                )
                return ToolReturn(text="submitted")
            if call.get("action") == "close_tab":
                return ToolReturn(text="closed")
            return ToolReturn(text="err", is_error=True)

        rec_res = run_failure_recovery_round(recovery_runner, "cu-live-rec-1", server, round_index=1)
        assert rec_res.ok is True
        assert rec_res.recovered == ["reconnect"]
        assert rec_res.first_try_ok is False
        assert rec_res.recovered_ok is True

        # 3. Foreground preservation: stolen foreground MUST fail.
        front_pids = iter([100, 999, 999])

        def stolen_probe() -> int:
            return next(front_pids, 999)

        fg_res = run_concurrent_typing_foreground_round(
            recovery_runner,
            "cu-live-fg-1",
            server,
            round_index=1,
            front_probe=stolen_probe,
            browser_app="chrome",
        )
        assert fg_res.ok is False
        assert fg_res.error_code == "FOREGROUND_STOLEN"


def test_baseline_report_metrics_skipped_apps_and_privacy(tmp_path: Path) -> None:
    report = BaselineReport(rounds_per_task=4)

    def make_round(idx: int, _session: str) -> RoundOutcome:
        if idx == 1:
            return RoundOutcome(round_index=1, ok=True, duration_ms=100.0)
        if idx == 2:
            return RoundOutcome(round_index=2, ok=True, duration_ms=200.0, recovered=["reconnect"])
        if idx == 3:
            return RoundOutcome(round_index=3, ok=True, duration_ms=300.0)
        return RoundOutcome(
            round_index=4,
            ok=False,
            duration_ms=400.0,
            error_code=sanitize_error_code(
                "TIMEOUT: https://secret.example.com/token=abc123 typed 'my password'"
            ),
        )

    summary = run_task_rounds("user_chrome_form", 4, make_round, report=report, close_fn=lambda _s: None)
    report.record_skipped("vscode_chinese_save", "Visual Studio Code is not installed", rounds=4)

    assert summary.first_try_success_rate == 0.5
    assert summary.recovered_success_rate == 0.75
    assert summary.p50_ms == percentile([100.0, 200.0, 300.0, 400.0], 50.0)
    assert summary.p95_ms == percentile([100.0, 200.0, 300.0, 400.0], 95.0)
    assert summary.recovery_counts == {"reconnect": 1}

    out_path = tmp_path / "baseline.json"
    report.write_json(out_path)
    raw_text = out_path.read_text(encoding="utf-8")
    parsed = json.loads(raw_text)

    # Privacy guarantee: no URL, token, or typed secret ever appears in the baseline JSON.
    assert "secret.example.com" not in raw_text
    assert "abc123" not in raw_text
    assert "my password" not in raw_text

    # Uninstalled app is marked skipped and never counted as passed.
    skipped_entry = parsed["tasks"]["vscode_chinese_save"]
    assert skipped_entry["status"] == "skipped"
    assert skipped_entry["first_try_success_rate"] is None
    assert skipped_entry["recovered_success_rate"] is None
    assert "vscode_chinese_save" in parsed["overall"]["skipped_tasks"]
    assert parsed["overall"]["tasks_completed"] == 1
    assert parsed["overall"]["tasks_skipped"] == 1


def test_live_helper_fixes_direct_electron_finder_target_and_ephemeral_turn(tmp_path: Path) -> None:
    import sys

    from tests.live.computer_use.harness import (
        _extract_finder_click_target,
        _resolve_direct_electron_binary,
        ephemeral_code_mode_turn,
    )

    # 1. Direct Electron binary resolution unwraps node_modules/electron/cli.js.
    pkg = tmp_path / "node_modules" / "electron"
    bin_dir = tmp_path / "node_modules" / ".bin"
    pkg.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    cli_js = pkg / "cli.js"
    cli_js.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    wrapper = bin_dir / "electron"
    wrapper.symlink_to(cli_js)
    if sys.platform == "darwin":
        direct = pkg / "dist" / "Electron.app" / "Contents" / "MacOS" / "Electron"
    elif sys.platform == "win32":
        direct = pkg / "dist" / "electron.exe"
    else:
        direct = pkg / "dist" / "electron"
    direct.parent.mkdir(parents=True)
    direct.write_text("bin", encoding="utf-8")
    assert _resolve_direct_electron_binary(wrapper) == direct

    # 2. Finder list-view click target prefers the sibling `image` element over `text field`.
    tree = (
        "  101 row (outline row)\n"
        "    102 cell [focused]\n"
        "      103 image\n"
        '      104 text field value="cu_orig_abc.txt" [settable]\n'
    )
    assert _extract_finder_click_target(tree, "cu_orig_abc.txt") == 103
    assert _extract_finder_click_target('  4 text field "cu_orig_abc.txt"', "cu_orig_abc.txt") == 4

    # 3. Ephemeral code-mode turn binds execution context and cleans up temp DB on exit.
    from openprogram.runtime.agent.scopes.state import current_tool_call_id
    from openprogram.runtime.execution.run_control import get_current_execution_id

    before_exec = get_current_execution_id()
    before_tc = current_tool_call_id()
    with ephemeral_code_mode_turn(tmp_path, "cu-live-ephemeral-test"):
        assert get_current_execution_id() is not None
        assert current_tool_call_id() is not None
    assert get_current_execution_id() == before_exec
    assert current_tool_call_id() == before_tc
    assert list(tmp_path.glob("cu_live_exec_*.db")) == []
