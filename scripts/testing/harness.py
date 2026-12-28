"""Run the offline Harness checks used by development deployments.

Run after installing the locked Python and Node dependencies. Clients run
with temporary home directories. Reports contain test counts and paths, and
for a failed case its name and the first line of its error, without
credentials or the checkout's location.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree

from scripts.testing import memory_disk, processors

ROOT = Path(__file__).resolve().parents[2]
#: Each client's test processes, which run beside the Python tests.
CLIENT_PROCESSES = 3

#: These take longest and are handed out first: begun last, one of them keeps
#: the whole run waiting for a single process.
LONGEST = (
    "tests/integration/execution/test_harness_scenarios.py",
    "tests/unit/context/render/test_turn_prefix_cache.py",
    "tests/component/webui/transcript/test_transcript_reads.py",
    "tests/component/store/session/test_search_recovery.py",
)

# Explicit files make removing the last test of an adapter visible.
GROUPS = {
    "admission": (
        "tests/component/webui/chat/test_send_refusal_frames.py",
        "tests/component/webui/chat/test_turn_admission_reliability.py",
        "tests/component/webui/chat/test_keyed_operation_repeat.py",
        "tests/component/webui/chat/test_chat_admission_frames.py",
        "tests/component/webui/execution/test_steer_command_outcome.py",
        "tests/component/scheduler/test_reminder_admission.py",
        "tests/contracts/agent/test_core_boundary.py",
        "tests/contracts/agent/test_loop_behaviour.py",
        "tests/contracts/sdk/test_public_surface.py",
        "tests/component/runtime/test_owner_turn_run_slot.py",
        "tests/component/execution/test_driver_registry.py",
        "tests/contracts/core/test_wire_definition.py",
        "tests/component/sdk/test_wire_frames.py",
        "tests/component/webui/chat/test_repeated_and_deleted_sends.py",
    ),
    "context": (
        "tests/component/context/test_context_record.py",
        "tests/component/context/test_code_prefetch.py",
        "tests/component/context/test_compaction_effectiveness.py",
        "tests/unit/context/compaction/test_compaction_restore.py",
        "tests/unit/context/render/test_reasoning_replay.py",
        "tests/unit/context/render/test_turn_prefix_cache.py",
        "tests/unit/context/statistics/test_breakdown.py",
        "tests/component/context/test_compaction_chain_and_stop.py",
        "tests/component/context/test_intra_turn_compaction.py",
        "tests/unit/context/test_wave3_prompt_cache_and_compaction.py",
    ),
    "providers": (
        "tests/unit/providers/auth/test_company_keys.py",
        "tests/component/providers/gateway/test_gateway_protocols.py",
        "tests/component/providers/test_stream_idle_bound.py",
        "tests/component/providers/test_stream_resend.py",
        "tests/component/providers/adapters/test_bedrock_stream_reader.py",
        "tests/unit/providers/utils/test_recovery_state.py",
        "tests/unit/providers/registry/test_provider_budget_enforcement.py",
        "tests/unit/providers/utils/test_cancelable_stream.py",
        "tests/unit/providers/utils/test_failover_stream.py",
        "tests/unit/providers/utils/test_retry_after_cap.py",
        "tests/contracts/providers/test_request_bytes.py",
        "tests/component/providers/test_stream_reported_errors.py",
        "tests/unit/providers/auth/test_credential_selection.py",
        "tests/component/providers/test_stream_truncated.py",
    ),
    "tools": (
        "tests/component/agent/execution/test_turn_record.py",
        "tests/component/runtime/test_tool_resource_scheduling.py",
        "tests/unit/security/test_open_permissions_gates.py",
        "tests/unit/execution/test_wave8_workflow_engine_and_dlq.py",
        "tests/unit/agent/behavior/test_tool_loop_guard.py",
        "tests/unit/runtime/test_tool_calls.py",
        "tests/unit/permissions/test_epoch_refusal.py",
        "tests/unit/runtime/test_harness_live_permission.py",
        "tests/unit/runtime/test_ptc_tool_calls.py",
        "tests/unit/agent/behavior/test_tool_groups.py",
    ),
    "resources": (
        "tests/component/runtime/test_resource_governance/test_shared_budgets.py",
        "tests/component/runtime/harnesses/test_external_job_usage.py",
        "tests/component/runtime/test_resource_governance/test_activity.py",
        "tests/component/runtime/test_resource_governance/test_admission.py",
        "tests/component/runtime/test_resource_governance/test_diagnostics.py",
        "tests/component/runtime/test_resource_governance/test_dispatch.py",
        "tests/component/runtime/test_resource_governance/test_finalization.py",
        "tests/component/runtime/test_resource_governance/test_limits.py",
        "tests/component/runtime/test_resource_governance/test_reservations.py",
        "tests/component/runtime/test_resource_governance/test_run_table_storage.py",
        "tests/unit/runtime/test_resource_metering_truth.py",
        "tests/unit/runtime/test_usage_stream_chokepoint.py",
        "tests/component/agent/test_goal_request_usage.py",
    ),
    "cancellation": (
        "tests/unit/execution/test_cancel_wakeup.py",
        "tests/component/webui/execution/test_execution_cancellation.py",
        "tests/component/agent/jobs/test_async_job_limits.py",
        "tests/component/agent/jobs/test_job_cancel_projection_race.py",
        "tests/component/runtime/test_cascade_cancel.py",
        "tests/component/runtime/test_execution_cancellation_service.py",
        "tests/unit/webui/test_execution_cancellation_surfaces.py",
        "tests/component/execution/control/test_stop_by_request.py",
        "tests/component/agent/execution/test_stop_stream_cleanup.py",
        "tests/unit/programs/live_control/test_stop_confirm_steer_regressions.py",
    ),
    "recovery": (
        "tests/component/store/session/test_search_recovery.py",
        "tests/component/agent/test_chat_restart_recovery.py",
        "tests/component/agent/jobs/test_subagent_handoff_crash.py",
        "tests/unit/runtime/test_recovery_tool_receipts.py",
        "tests/component/agent/jobs/test_async_job_recovery.py",
        "tests/component/runtime/test_execution_cancellation_restart.py",
    ),
    "memory": (
        "tests/component/memory/test_memory_source_isolation.py",
        "tests/component/memory/test_memory_organize_pass.py",
        "tests/unit/memory/test_memory_write_timing.py",
        "tests/unit/memory/test_memory_write_verification.py",
        "tests/component/memory/test_memory_writer_status.py",
        "tests/component/memory/test_memory_history_commits.py",
        "tests/unit/memory/test_memory_project_layer.py",
    ),
    "engines": (
        "tests/component/runtime/harnesses/test_antigravity_usage.py",
        "tests/component/runtime/harnesses/test_harness_capabilities.py",
        "tests/component/runtime/harnesses/test_antigravity_engine.py",
        "tests/component/runtime/harnesses/test_claude_code_engine.py",
        "tests/component/runtime/harnesses/test_codex_engine.py",
        "tests/component/runtime/harnesses/test_cursor_engine.py",
        "tests/component/runtime/harnesses/test_deepseek_engine.py",
        "tests/component/runtime/harnesses/test_acp_engine.py",
        "tests/component/runtime/harnesses/test_gemini_cli_engine.py",
        "tests/component/runtime/harnesses/test_hermes_engine.py",
        "tests/component/runtime/harnesses/test_harness_routing_and_resumes.py",
    ),
    "evaluation": (
        "tests/integration/execution/test_harness_scenarios.py",
        "tests/unit/execution/test_harness_scenario_report.py",
        "tests/unit/execution/test_wave8_verification_gate_and_evals.py",
        "tests/component/runtime/test_wave20c_evals_simulator_arena_optimizer.py",
        "tests/component/execution/test_harness_evaluation.py",
        "tests/component/repository/test_harness_checks.py",
    ),
    "history": (
        "tests/component/webui/runtime/test_interaction_responsiveness.py",
        "tests/component/webui/runtime/test_websocket_delivery.py",
        "tests/unit/webui/transcript/test_ws_delivery_transcript.py",
        "tests/component/webui/chat/test_chat_load_performance.py",
        "tests/component/webui/transcript/test_transcript_reads.py",
        "tests/component/resources/test_native_window_resources.py",
    ),
    "diagnostics": (
        "tests/component/operations/test_turn_performance.py",
        "tests/unit/webui/test_performance_report.py",
    ),
    "clients": (
        "tests/component/runtime/test_standalone_embed.py",
        "tests/component/cli/test_print_admission.py",
        "tests/component/cli/test_oneshot_via_worker.py",
        "tests/component/sdk/test_turn_admission.py",
        "tests/unit/sdk/test_turn_ownership.py",
        "tests/integration/execution/test_chat_client_parity.py",
        "tests/component/cli/test_goal_commands.py",
        "tests/component/cli/test_session_delivery.py",
        "tests/component/config/test_dev_instance.py",
        "tests/unit/core/test_backend_endpoint.py",
        "tests/component/webui/runtime/test_session_delete_receipts.py",
        "tests/component/webui/chat/test_session_control_receipts.py",
        "tests/component/webui/chat/test_branch_run_slots.py",
        "tests/unit/agent/workflows/test_chat_goal.py",
        "tests/component/webui/execution/test_goal_command_workflow.py",
        "tests/component/webui/execution/test_goal_execution_resume.py",
    ),
    "terminal": (
        "apps/cli/tests/repl/turnLifecycle.test.tsx",
        "apps/cli/tests/repl/turnTransport.test.ts",
        "apps/cli/tests/repl/chatResponse.test.ts",
        "apps/cli/tests/repl/cancelExecution.test.ts",
        "apps/cli/tests/input/queuedMessages.test.tsx",
        "apps/cli/tests/commands/domainCommands.test.ts",
        "apps/cli/tests/commands/domainReads.test.ts",
        "apps/cli/tests/repl/workerRestart.test.tsx",
        "apps/cli/tests/repl/resumeHydration.test.tsx",
    ),
    "web_delivery": (
        "apps/web/tests/chat/send/provisional-send.test.mjs",
        "apps/web/tests/chat/send/send-queue.test.mjs",
        "apps/web/tests/chat/send/multi-draft.test.mjs",
        "apps/web/tests/chat/send/queued-messages.test.mjs",
        "apps/web/tests/chat/send/unread-conversation-queue.test.mjs",
        "apps/web/tests/chat/composer/submit/queue-storage.test.mjs",
        "apps/web/tests/chat/composer/submit/send-preparation.test.mjs",
        "apps/web/tests/chat/composer/submit/submit-reliability.test.mjs",
        "apps/web/tests/chat/transcript/client-path.test.mjs",
        "apps/web/tests/chat/session/running-task-stand-in.test.mjs",
        "apps/web/tests/chat/run/running-sessions.test.mjs",
        "apps/web/tests/chat/history/session-history.test.mjs",
        "apps/web/tests/chat/session/session-load.test.mjs",
        "apps/web/tests/chat/session/branch-switch.test.mjs",
        "apps/web/tests/chat/session/session-delete.test.mjs",
        "apps/web/tests/chat/session/session-open.test.mjs",
        "apps/web/tests/chat/branch-settings-follow.test.mjs",
        "apps/web/tests/chat/send/session-draft-projection.test.mjs",
        "apps/web/tests/chat/composer/submit/queued-attachments-persist.test.mjs",
        "apps/web/tests/tabs/web-split/detached-recovery.test.mjs",
        "apps/web/tests/chat/composer/working-dir-updates.test.mjs",
        "apps/web/tests/projects/project-list-routing.test.mjs",
        "apps/web/tests/chat/transcript/transcript-updates-live.test.mjs",
        "apps/web/tests/chat/send/returned-sends.test.mjs",
        "apps/web/tests/live-control/composer-menu-row.test.mjs",
    ),
    "web_rendering": (
        "apps/web/tests/browser/pip/web-tab-pip-dock.test.mjs",
        "apps/web/tests/chat/resources/session-resources.test.mjs",
        "apps/web/tests/chat/messages/list/conversation-reads.test.mjs",
        "apps/web/tests/chat/messages/list/message-window.test.mjs",
        "apps/web/tests/chat/messages/cards/sub-agent-frames.test.mjs",
        "apps/web/tests/session/row-views.test.mjs",
        "apps/web/tests/session/sub-agent-read.test.mjs",
        "apps/web/tests/execution/activity/running-panel-lifecycle.test.mjs",
        "apps/web/tests/tabs/canvas/canvas-sidebar-focus.test.mjs",
        "apps/web/tests/chat/context/context-breakdown-panel.test.mjs",
        "apps/web/tests/chat/context/context-breakdown-cache.test.mjs",
        "apps/web/tests/browser/web-tab/web-surface-chip.test.mjs",
        "apps/web/tests/ui/rails/sidebar-navigation-cost.test.mjs",
        "apps/web/tests/ui/rails/sessions-list-window.test.mjs",
        "apps/web/tests/ui/rails/sessions-list-remount.test.mjs",
        "apps/web/tests/chat/messages/execution/shimmer-text.test.mjs",
        "apps/web/tests/applications/applications-page.test.mjs",
        "apps/web/tests/chat/composer/input/composer-measure-hold.test.mjs",
        "apps/web/tests/ui/overlay-scrollbars.test.mjs",
    ),
}


def summarize(root: ElementTree.Element, files: dict[str, str]) -> dict:
    groups = {group: dict(passed=0, failed=0, skipped=0) for group in files.values()}
    seen = set()
    unexpected = 0
    for case in root.iter("testcase"):
        path = case.get("file", "").replace("\\", "/")
        if path not in files:
            unexpected += 1
            continue
        seen.add(path)
        status = "passed"
        if case.find("error") is not None or case.find("failure") is not None:
            status = "failed"
        elif case.find("skipped") is not None:
            status = "skipped"
        groups[files[path]][status] += 1
    missing = sorted(files.keys() - seen)
    return {
        "groups": groups,
        "missing": missing,
        "unexpected": unexpected,
        "passed": bool(groups) and not missing and not unexpected and all(
            row["passed"] and not row["failed"] and not row["skipped"] for row in groups.values()
        ),
    }


def required_files() -> dict[str, str]:
    files = {path: group for group, paths in GROUPS.items() for path in paths}
    if not files or not all(GROUPS.values()) or len(files) != sum(map(len, GROUPS.values())):
        raise ValueError("empty or overlapping Harness test groups")
    return files


def add_client_cases(cases: ElementTree.Element, report: ElementTree.Element, workspace: Path) -> None:
    """Normalize Node's file attribute and Vitest's suite classname to checkout paths."""
    for case in report.iter("testcase"):
        raw = case.get("classname" if workspace.name == "cli" else "file") or ""
        path = (workspace / raw).resolve()
        item = ElementTree.Element("testcase")
        if path.is_relative_to(workspace.resolve()):
            relative = path.relative_to(workspace.resolve()).as_posix()
            # A file-level success cannot satisfy the per-case requirement. A
            # file-level failure is a file that did not load: it must be named.
            if (workspace.name == "web" and case.get("name") in {raw, relative, str(path)}
                    and case.find("failure") is None):
                continue
            if raw:
                item.set("file", f"apps/{workspace.name}/{relative}")
        item.set("name", case.get("name") or "")
        for outcome in ("failure", "error", "skipped"):
            if (found := case.find(outcome)) is not None:
                ElementTree.SubElement(item, outcome, message=found.get("message") or "")
        cases.append(item)


def blocked_cases(cases: ElementTree.Element, files: dict[str, str]) -> list[str]:
    """One line for each failed or skipped case: its file, name and the error's first line."""
    from openprogram.models.auth.redaction import redact_text

    lines = []
    for item in cases.iter("testcase"):
        path = item.get("file")
        found = next((found for tag in ("failure", "error", "skipped")
                      if (found := item.find(tag)) is not None), None)
        if path not in files or found is None:
            continue
        reason = ((found.get("message") or "").splitlines() or [""])[0]
        detail = f"{item.get('name', '')}: {reason or found.tag}"
        # Node also names modules by URL, where a space in the path is %20.
        for place in (ROOT.as_uri(), str(ROOT)):
            detail = detail.replace(place, ".")
        detail = redact_text(detail)
        lines.append(f"{path}: {detail[:400]}")
    return sorted(lines)


def _client_suite(
    name: str, files: dict[str, str], directory: Path, cases: ElementTree.Element,
) -> bool:
    workspace = ROOT / "apps" / name
    paths = [path.removeprefix(f"apps/{name}/") for path in files if path.startswith(f"apps/{name}/")]
    if not paths or not all((workspace / path).is_file() for path in paths):
        return False
    home = directory / name
    home.mkdir()
    report = directory / f"{name}.xml"
    keep = ("PATH", "SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT", "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL", "SHELL")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update({key: value for key, value in memory_disk.environment().items() if key in keep})
    env.update(HOME=str(home), USERPROFILE=str(home), CI="1", OPENPROGRAM_STATE_DIR=str(home / "state"))
    if name == "web":
        # The cross-language Stop test writes an envelope only for this
        # fixture. The Python cancellation suite also applies it to a Worker.
        env["OPENPROGRAM_TEST_CANCEL_FRAME"] = str(home / "cancel.json")
        env["OPENPROGRAM_TEST_CANCEL_TARGET"] = json.dumps({
            "session_id": "harness-stop", "msg_id": "user-canonical",
            "execution_id": "frontend-cancel", "status_version": 3,
        })
        command = [
            "node", "--no-warnings", "--experimental-strip-types", "--test", f"--test-concurrency={CLIENT_PROCESSES}",
            f"--test-reporter={Path(__file__).with_name('harness_node.mjs').resolve().as_uri()}",
            f"--test-reporter-destination={report}", *paths,
        ]
    else:
        runner = Path("node_modules/vitest/vitest.mjs")
        binary = workspace / runner
        if not binary.is_file():
            binary = ROOT / runner
        command = [
            "node", str(binary), "run", f"--maxWorkers={CLIENT_PROCESSES}", "--no-cache",
            "--reporter=junit", f"--outputFile={report}", *paths,
        ]
    completed = subprocess.run(command, cwd=workspace, env=env, timeout=300)
    add_client_cases(cases, ElementTree.parse(report).getroot(), workspace)
    return completed.returncode == 0


def _client(name: str, files: dict[str, str], directory: Path) -> tuple[bool, ElementTree.Element]:
    """Whether a client's tests passed, and their cases."""
    cases = ElementTree.Element("testsuites")
    try:
        passed = _client_suite(name, files, directory, cases)
        if not passed:
            print(f"Harness {name} checks failed", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired, ElementTree.ParseError) as exc:
        print(f"Harness {name} check could not finish ({type(exc).__name__})", file=sys.stderr)
        passed = False
    return passed, cases


def _workers() -> int:
    """The Python test processes the computer has room for beside its owner's work."""
    before = processors.ticks()
    time.sleep(processors.FIRST)
    idle = processors.idle_between(before, processors.ticks())
    return processors.fitting(0, idle, (processors.LEAST, processors.MOST))


def main() -> int:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    files = required_files()
    python_files = sorted((path for path in files if path.startswith("tests/")), key=lambda path: path not in LONGEST)
    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith(("PYTEST_", "OPENPROGRAM_", "NODE_", "VITEST_")):
            del env[key]
    env["OPENPROGRAM_REQUIRE_CLIENT_PARITY"] = "1"
    # On the computer's own disk the test processes mostly wait for each other's flushes.
    with memory_disk.attached(), tempfile.TemporaryDirectory(
        prefix="harness-check-", dir=memory_disk.environment().get("TMPDIR"),
    ) as temp, ThreadPoolExecutor(2) as beside:
        env.update(memory_disk.environment())
        directory = Path(temp)
        report = directory / "cases.xml"
        # The managed build checkout can live inside the Dev profile, so no test
        # caches are left in the tree. The bytecode is kept outside it for this
        # run: without any, every process a test starts compiles the program again.
        env["PYTHONPYCACHEPREFIX"] = str(directory / "bytecode")
        workers = _workers()
        clients = {name: beside.submit(_client, name, files, directory) for name in ("cli", "web")}
        run = subprocess.run(
            [
                sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider",
                # Clients which consume the same trace stay in one process.
                "-n", str(workers), "--dist=loadfile", "--no-loadscope-reorder", "--max-worker-restart=0", "--timeout=300",
                "-o", "junit_family=legacy", "--junitxml", str(report), *python_files,
            ],
            cwd=ROOT, env=env,
        )
        try:
            cases = ElementTree.parse(report).getroot()
        except (OSError, ElementTree.ParseError) as exc:
            print(f"Harness Python report unavailable ({type(exc).__name__})", file=sys.stderr)
            return run.returncode or 1
        passed = run.returncode == 0
        for client in clients.values():
            client_passed, found = client.result()
            cases.extend(found)
            passed = passed and client_passed
        results = summarize(cases, files)
        if not results["passed"]:
            for line in blocked_cases(cases, files):
                print(f"Harness failed or skipped case in {line}", file=sys.stderr)
    results["revision"] = revision
    results["passed"] = results["passed"] and passed
    print(json.dumps(results, sort_keys=True))
    return run.returncode or int(not results["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
