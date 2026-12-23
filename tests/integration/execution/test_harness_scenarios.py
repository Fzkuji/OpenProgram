"""Exercise the task CLI in isolated interpreters, including failed trials."""
import json
import subprocess
import sys

from scripts.testing.harness_scenarios import __main__ as scenarios


def _run(*args, status=0):
    command = subprocess.run(
        [sys.executable, "-m", "scripts.testing.harness_scenarios", *args],
        cwd=scenarios.ROOT, capture_output=True, text=True, timeout=180,
    )
    assert command.returncode == status, command.stderr or command.stdout
    assert "file_path" not in command.stdout
    assert "adder.py" not in command.stdout
    return json.loads(command.stdout)


def test_real_tasks_and_retrieval_control():
    report = _run("--disable", "retrieval")
    assert report["passed"]
    reference = report["baseline"]["categories"]
    trial = report["candidate"]["categories"]
    assert set(reference) == set(trial) == {
        "code_repair", "cross_file_lookup", "long_correction",
        "multiple_tools", "approval", "subtask_resume",
    }
    for row in [*reference.values(), *trial.values()]:
        assert row["scheduled"] == row["successes"] == row["duration_samples"] == 1
        assert row["cost_status"] == "unknown"
        assert row["recorded_cost_per_success_usd"] is None
        assert row["timing_status"] == "insufficient_samples"
    assert reference["cross_file_lookup"]["observations"]["prefetch_seen"] == 1
    assert trial["cross_file_lookup"]["observations"]["prefetch_seen"] == 0
    assert trial["cross_file_lookup"]["observations"]["tool_calls"] == 3
    assert reference["long_correction"]["observations"]["summary_seen"] == 1
    assert reference["multiple_tools"]["observations"]["tool_calls"] == 4
    assert reference["approval"]["observations"]["approvals"] == 2
    assert reference["subtask_resume"]["observations"]["attempts"] == 2
    assert report["comparison"]["cross_file_lookup"]["policy"] == "observed"


def test_timeout_counts_every_scheduled_trial_even_before_admission():
    report = _run("--repeat", "2", "--timeout", "0.001", status=1)
    assert not report["passed"]
    for row in report["candidate"]["categories"].values():
        assert row["scheduled"] == 2 and row["successes"] == 0
        assert row["failure_reasons"] == {"timeout": 2}
        assert row["cost_samples"] == row["duration_samples"] == 0


def _worker(home, task, mode):
    subprocess.run(
        [sys.executable, "-I", "-B", str(scenarios.WORKER), mode, str(scenarios.ROOT), task, "0", ""],
        cwd=home, env=scenarios.worker_environment(home.resolve()), timeout=30, check=True,
    )
    if mode == "score":
        return json.loads((home / "result.json").read_text())


def test_approval_only_allows_the_two_requested_writes(tmp_path):
    _worker(tmp_path, "approval", "run")
    project = tmp_path / "project"
    assert (project / ".openprogram" / "project.json").is_file()
    assert _worker(tmp_path, "approval", "score")["passed"]

    for path in ("extra.txt", ".openprogram/extra.txt"):
        extra = project / path
        extra.write_text("unapproved")
        result = _worker(tmp_path, "approval", "score")
        assert result["approvals"] == 2
        assert not result["passed"]
        assert result["failures"] == ["unexpected_project_changes"]
        extra.unlink()


def test_scorer_requires_actual_file_even_after_successful_turn(tmp_path):
    _worker(tmp_path, "code_repair", "run")
    actual = tmp_path / "project" / "adder.py"
    assert "return a + b" in actual.read_text()
    actual.write_text("raise RuntimeError('untrusted file')\n")
    result = _worker(tmp_path, "code_repair", "score")
    assert not result["passed"]
    assert result["failures"] == ["incorrect_repair"]


def test_alternate_checkout_failure_counts_without_leaking_its_error(tmp_path):
    foreign = tmp_path / "openprogram"
    foreign.mkdir()
    (foreign / "__init__.py").write_text("raise RuntimeError('private-fixture-text')\n")
    report = _run("--source-root", str(tmp_path), "--disable", "routing", status=1)
    assert report["policy_status"] == "not_applicable"
    assert "private-fixture-text" not in str(report)
    assert "comparison" not in report
    for row in report["candidate"]["categories"].values():
        assert row["failure_reasons"] == {"run_error": 1}
        assert row["successes"] == 0 and row["scheduled"] == 1
