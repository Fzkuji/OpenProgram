"""The development check cannot pass if an entire test file silently disappeared."""
from __future__ import annotations

from xml.etree import ElementTree

import pytest

from scripts.testing import harness
from tests.support.needs import node


@pytest.mark.parametrize("event", ["skipped", "failure", "error"])
def test_one_skipped_or_failed_case_blocks_the_group(event):
    root = ElementTree.fromstring(
        f'<testsuite><testcase file="a.py"/><testcase file="a.py"><{event}/></testcase></testsuite>')
    result = harness.summarize(root, {"a.py": "tools"})
    assert not result["passed"]
    assert result["groups"]["tools"]["passed"] == 1


def test_empty_file_in_a_nonempty_group_cannot_pass():
    root = ElementTree.fromstring('<testsuite><testcase file="a.py"/></testsuite>')
    required = {"a.py": "jobs", "b.py": "jobs"}
    assert harness.summarize(root, required)["missing"] == ["b.py"]
    assert not harness.summarize(root, required)["passed"]
    assert harness.summarize(root, {"a.py": "jobs"})["passed"]
    assert not harness.summarize(root, {})["passed"]


def test_no_required_check_is_for_one_system_only():
    """A skipped case stops a deployment, so a test for Windows alone has a file of its own."""
    for path in harness.required_files():
        if path.endswith(".py") and not path.endswith("test_harness_checks.py"):
            assert "skipif(sys.platform" not in (harness.ROOT / path).read_text(encoding="utf-8"), path


def test_required_checks_cover_startup_and_provider_placement():
    files = harness.required_files()
    assert files["tests/component/runtime/test_standalone_embed.py"] == "clients"
    assert files["tests/unit/providers/auth/test_company_keys.py"] == "providers"


def test_contracts_cover_all_three_clients_and_late_admission():
    required = {
        "tests/contracts/core/test_wire_definition.py",
        "tests/component/sdk/test_wire_frames.py",
        "tests/component/webui/chat/test_repeated_and_deleted_sends.py",
        "tests/component/providers/test_stream_reported_errors.py",
        "tests/unit/providers/auth/test_credential_selection.py",
        "tests/component/providers/test_stream_truncated.py",
        "tests/unit/agent/behavior/test_tool_groups.py",
        "tests/component/agent/test_goal_request_usage.py",
        "tests/component/agent/execution/test_stop_stream_cleanup.py",
        "tests/unit/programs/live_control/test_stop_confirm_steer_regressions.py",
        "apps/cli/tests/repl/workerRestart.test.tsx",
        "apps/cli/tests/repl/resumeHydration.test.tsx",
        "apps/web/tests/chat/send/returned-sends.test.mjs",
        "apps/web/tests/live-control/composer-menu-row.test.mjs",
        "tests/integration/execution/test_chat_client_parity.py",
        "tests/component/cli/test_print_admission.py",
        "tests/component/cli/test_goal_commands.py",
        "tests/component/cli/test_session_delivery.py",
        "tests/component/webui/runtime/test_session_delete_receipts.py",
        "tests/component/webui/chat/test_session_control_receipts.py",
        "tests/component/webui/chat/test_branch_run_slots.py",
        "tests/component/execution/control/test_stop_by_request.py",
        "tests/component/resources/test_native_window_resources.py",
        "tests/component/sdk/test_turn_admission.py",
        "tests/component/webui/chat/test_turn_admission_reliability.py",
        "tests/component/runtime/harnesses/test_external_job_usage.py",
        "tests/component/memory/test_memory_source_isolation.py",
        "tests/component/memory/test_memory_history_commits.py",
        "tests/unit/memory/test_memory_project_layer.py",
        "tests/integration/execution/test_harness_scenarios.py",
        "apps/web/tests/chat/send/provisional-send.test.mjs",
        "apps/web/tests/chat/send/send-queue.test.mjs",
        "apps/web/tests/chat/transcript/client-path.test.mjs",
        "apps/web/tests/browser/pip/web-tab-pip-dock.test.mjs",
        "apps/web/tests/chat/session/session-delete.test.mjs",
        "apps/web/tests/chat/session/session-open.test.mjs",
        "apps/web/tests/chat/branch-settings-follow.test.mjs",
        "apps/web/tests/chat/send/session-draft-projection.test.mjs",
        "apps/web/tests/chat/composer/submit/queued-attachments-persist.test.mjs",
        "apps/web/tests/tabs/web-split/detached-recovery.test.mjs",
        "apps/web/tests/chat/context/context-breakdown-cache.test.mjs",
        "apps/web/tests/browser/web-tab/web-surface-chip.test.mjs",
        "apps/web/tests/ui/rails/sessions-list-window.test.mjs",
        "apps/cli/tests/repl/turnLifecycle.test.tsx",
        "apps/cli/tests/repl/turnTransport.test.ts",
        "apps/cli/tests/commands/domainCommands.test.ts",
        "apps/cli/tests/commands/domainReads.test.ts",
    }
    files = harness.required_files()
    assert required <= files.keys()
    assert all((harness.ROOT / path).is_file() for path in files)
    assert len(files) == sum(len(v) for v in harness.GROUPS.values())


def test_reports_use_the_suite_source_and_reject_empty_node_files(tmp_path):
    web = tmp_path / "apps/web"
    cli = tmp_path / "apps/cli"
    web_file = web / "tests/a.test.mjs"
    required = {"apps/web/tests/a.test.mjs": "web", "apps/cli/tests/b.test.ts": "terminal"}
    reports = ElementTree.Element("testsuites")
    case = ElementTree.Element("testcase", file=str(web_file), name="tests/a.test.mjs")
    harness.add_client_cases(reports, case, web)
    assert not harness.summarize(reports, {"apps/web/tests/a.test.mjs": "web"})["passed"]
    case.set("name", "dispatch after a receipt")
    harness.add_client_cases(reports, case, web)
    assert not harness.summarize(reports, required)["passed"]
    nested = ElementTree.fromstring(
        '<testsuites><testsuite><testcase classname="tests/b.test.ts" name="stop"/></testsuite></testsuites>')
    harness.add_client_cases(reports, nested, cli)
    result = harness.summarize(reports, required)
    assert result["passed"]
    assert result["groups"]["web"]["passed"] == 1
    assert result["groups"]["terminal"]["passed"] == 1


@pytest.mark.parametrize("bad", ["other/test.ts", "../web/tests/a.test.mjs", ""])
def test_a_foreign_or_unattributed_terminal_case_is_not_evidence(tmp_path, bad):
    reports = ElementTree.Element("testsuites")
    case = ElementTree.Element("testcase", classname=bad, name="stop")
    harness.add_client_cases(reports, case, tmp_path / "apps/cli")
    result = harness.summarize(reports, {"apps/cli/tests/b.test.ts": "terminal"})
    assert result["unexpected"] == 1
    assert result["missing"] == ["apps/cli/tests/b.test.ts"]
    assert not result["passed"]


def test_client_checks_run_after_dependency_staging_and_before_the_runtime_install():
    source = (harness.ROOT / "scripts/local-instances/refresh-dev-instance.sh").read_text(encoding="utf-8")
    stage = source.index('OPENPROGRAM_INCREMENTAL_ASSETS=1 "$repo_root/scripts/release/stage-release-assets.sh"')
    contracts = source.index("-m scripts.testing.harness")
    switch = source.index('"$uv_bin" pip install')
    assert stage < contracts < switch


def test_the_files_that_are_handed_out_first_are_among_the_checked_ones():
    assert set(harness.LONGEST) <= harness.required_files().keys()


@pytest.mark.parametrize("outcome", ["pass", "nonzero", "missing", "malformed", "skipped", "failure", "error"])
def test_real_command_contract_includes_both_clients_and_cannot_ignore_a_runner(
    tmp_path, outcome, monkeypatch, capsys,
):
    from pathlib import Path
    import json
    import subprocess

    for client, path in (("web", "tests/a.test.mjs"), ("cli", "tests/b.test.ts")):
        test = tmp_path / "apps" / client / path
        test.parent.mkdir(parents=True)
        test.touch()
    monkeypatch.setattr(harness, "ROOT", tmp_path)
    monkeypatch.setattr(harness, "GROUPS", {
        "worker": ("tests/main.py",),
        "web": ("apps/web/tests/a.test.mjs",),
        "terminal": ("apps/cli/tests/b.test.ts",),
    })
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", "do-not-use")
    monkeypatch.setenv("XDG_CONFIG_HOME", "do-not-use")
    monkeypatch.setenv("NODE_OPTIONS", "--test-only")
    monkeypatch.setenv("VITEST_POOL_ID", "parent")
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "revision\n")
    launched = []

    def run(command, *, cwd, env, **kwargs):
        python = "pytest" in command
        suite = "worker" if python else cwd.name
        launched.append(suite)
        if python:
            assert "PYTEST_ADDOPTS" not in env
            assert env["OPENPROGRAM_REQUIRE_CLIENT_PARITY"] == "1"
            assert "tests/main.py" in command
            assert not any(path.startswith("apps/") for path in command)
            report = Path(command[command.index("--junitxml") + 1])
            body = '<testcase file="tests/main.py"/>'
        else:
            assert Path(env["HOME"]).is_dir() and env["HOME"] == env["USERPROFILE"]
            assert Path(env["OPENPROGRAM_STATE_DIR"]).parent == Path(env["HOME"])
            assert not {"OPENPROGRAM_DATA_DIR", "XDG_CONFIG_HOME", "NODE_OPTIONS", "VITEST_POOL_ID"} & env.keys()
            option = "--test-reporter-destination=" if suite == "web" else "--outputFile="
            report = Path(next(arg.removeprefix(option) for arg in command if arg.startswith(option)))
            if suite == "cli":
                assert command[-1] == "tests/b.test.ts"
                body = '<testcase name="terminal" classname="tests/b.test.ts"/>'
            else:
                assert command[-1] == "tests/a.test.mjs"
                assert Path(env["OPENPROGRAM_TEST_CANCEL_FRAME"]).parent == Path(env["HOME"])
                if outcome == "missing":
                    return subprocess.CompletedProcess(command, 0)
                status = f"<{outcome}/>" if outcome in {"skipped", "error", "failure"} else ""
                body = f'<testcase name="browser" file="tests/a.test.mjs">{status}</testcase>'
                if outcome == "malformed":
                    body = "<testcase"
        report.write_text(f"<testsuites>{body}</testsuites>", encoding="utf-8")
        return subprocess.CompletedProcess(command, int(outcome == "nonzero" and suite == "web"))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(harness, "_workers", lambda: 3)
    monkeypatch.setenv(harness.memory_disk.SWITCH, "off")
    assert harness.main() == int(outcome != "pass")
    assert sorted(launched) == ["cli", "web", "worker"]
    summary = json.loads(capsys.readouterr().out)
    assert summary["passed"] == (outcome == "pass")
    assert summary["revision"] == "revision"


@node
@pytest.mark.parametrize("second", [
    "// no cases",
    "describe('named empty suite', () => {});",
    "describe('parent', () => describe('empty nested suite', () => {}));",
    "test.todo('still pending');",
    "test.skip('not run', () => {});",
    "test('empty skip reason', t => t.skip(''));",
    "test('empty todo reason', t => t.todo(''));",
])
def test_an_empty_or_pending_node_file_beside_real_cases_must_block_the_group(tmp_path, monkeypatch, second):
    workspace = tmp_path / "apps/web/tests"
    workspace.mkdir(parents=True)
    header = 'import { describe, test } from "node:test";\n'
    (workspace / "a.test.mjs").write_text(
        header + "describe('suite', () => test('real case', () => {}));", encoding="utf-8")
    (workspace / "b.test.mjs").write_text(header + second, encoding="utf-8")
    monkeypatch.setattr(harness, "ROOT", tmp_path)
    cases = ElementTree.Element("testsuites")
    files = {"apps/web/tests/a.test.mjs": "web", "apps/web/tests/b.test.mjs": "web"}
    # Node exits successfully for an empty suite, a file with no tests
    # and a pending test. Only actual completed test cases count.
    assert harness._client_suite("web", files, tmp_path, cases)
    result = harness.summarize(cases, files)
    assert result["groups"]["web"]["passed"] == 1
    assert not result["passed"]
    if not second.startswith("test"):
        assert result["missing"] == ["apps/web/tests/b.test.mjs"]
    else:
        assert result["groups"]["web"]["skipped"] == 1


@node
@pytest.mark.parametrize("body,name,reason", [
    # A stub without a name its module imports fails the file before any case runs.
    ('import { absent } from "node:fs";\ntest("case", () => absent());', "b.test.mjs",
     "SyntaxError: The requested module 'node:fs' does not provide an export named 'absent'"),
    ('test("queue & receipt", () => { throw new TypeError("no <row>\\nsecond line"); });', "queue & receipt",
     "TypeError: no <row>"),
    ('test("url", () => { throw new Error(`no ${import.meta.url}`); });', "url",
     "Error: no ./apps/web/tests/b.test.mjs"),
    ('test("key", () => { throw new Error("api_key=abcdefghijklmnop"); });', "key", "Error: api_key="),
])
def test_a_failed_client_case_is_named_with_the_reason(tmp_path, monkeypatch, body, name, reason):
    # A checkout's folder may hold a space, which a module URL writes as %20.
    tmp_path = tmp_path / "a checkout"
    workspace = tmp_path / "apps/web/tests"
    workspace.mkdir(parents=True)
    path = "apps/web/tests/b.test.mjs"
    (tmp_path / path).write_text('import { test } from "node:test";\n' + body, encoding="utf-8")
    monkeypatch.setattr(harness, "ROOT", tmp_path)
    cases = ElementTree.Element("testsuites")
    assert not harness._client_suite("web", {path: "web"}, tmp_path, cases)
    [line] = harness.blocked_cases(cases, {path: "web"})
    assert line.startswith(f"{path}: ") and name in line and reason in line
    assert "second line" not in line and "abcdefghijklmnop" not in line
    assert str(tmp_path) not in line and tmp_path.as_uri() not in line
