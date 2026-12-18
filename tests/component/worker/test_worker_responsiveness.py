"""The responsiveness check reads a start the way the design states it, and seeds a real load."""
from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from scripts.testing import worker_responsiveness as check
from scripts.testing import worker_responsiveness_seed as seeding


def test_healthz_counts_from_the_bind_and_a_failure_as_the_timeout():
    rows = [(0.0, 1.0, "refused"), (1.0, 2.0, 200), (1.1, 900.0, 200), (40.0, 3.0, "timeout")]
    summary = check.healthz_summary(rows, bound=1.0)
    assert summary["probes"] == 3
    assert summary["failed"] == 1
    assert summary["max_ms"] == check.PROBE_TIMEOUT * 1000
    assert summary["over_200ms"] == 2
    assert set(summary["p99_ms_by_30s_after_bind"]) == {"0", "30"}


def test_no_bind_means_nothing_measured():
    assert check.healthz_summary([(0.0, 1.0, "refused")], bound=None)["p99_ms"] is None


def test_stalls_are_counted_with_the_longest():
    log = "\n".join([
        "10:00:05 WARNING openprogram.interfaces.server.server_runtime.loop_stall: "
        "the Worker has not answered for 1.2s; it is in: x; other threads: y",
        "10:00:09 WARNING openprogram.interfaces.server.server_runtime.loop_stall: the Worker answers again",
        "10:01:00 WARNING openprogram.interfaces.server.server_runtime.loop_stall: "
        "the Worker has not answered for 1.0s; it is in: x; other threads: y",
        "10:01:01 WARNING openprogram.interfaces.server.server_runtime.loop_stall: the Worker answers again",
    ])
    assert check.stalls(log) == {"count": 2, "longest_s": 5.2}


def test_budgets_name_what_was_exceeded_and_what_was_never_measured():
    result = {"healthz": {"p99_ms": 250.0}, "first_page": {"after_bind_s": None}, "bind_s": 3.0}
    exceeded = check.over_budget(result, check.parse_budgets(
        ["healthz_p99_ms=200", "first_page_after_bind_s=1", "bind_s=10"]))
    assert exceeded == ["healthz_p99_ms=250.0 > 200.0", "first_page_after_bind_s=None > 1.0"]
    with pytest.raises(SystemExit):
        check.parse_budgets(["no_such_budget=1"])


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    home = tmp_path_factory.mktemp("responsiveness-home")
    return home, seeding.seed(home, "responsiveness", scale="small", seed=1, now=1_765_000_000.0)


def test_the_seed_writes_every_kind_of_load(seeded):
    home, summary = seeded
    state = seeding.state_dir(home, "responsiveness")
    assert summary["largest_session_id"]
    assert list(state.glob("projects/*/chats/*/main.jsonl"))
    assert list((state / "programs").rglob("*.py"))
    databases = list((home / ".gemini" / "antigravity" / "conversations").glob("*.db"))
    assert databases
    with sqlite3.connect(databases[0]) as connection:
        assert connection.execute("SELECT count(*) FROM steps").fetchone()[0] > 0
    assert (home / ".gemini" / "antigravity" / "conversation_summaries.db").is_file()
    assert list((home / ".claude" / "projects").glob("*/*.jsonl"))
    assert list((home / ".codex" / "sessions").rglob("rollout-*.jsonl"))


def test_the_worker_environment_reads_only_the_seeded_home(seeded):
    home, _summary = seeded
    environment = seeding.worker_environment(home, "responsiveness", base={
        "CLAUDE_CONFIG_DIR": "/elsewhere", "CODEX_HOME": "/elsewhere", "PATH": "/usr/bin"})
    assert environment["HOME"] == str(home)
    assert environment["OPENPROGRAM_PROFILE"] == "responsiveness"
    assert "CLAUDE_CONFIG_DIR" not in environment and "CODEX_HOME" not in environment


def test_a_home_inside_a_working_tree_is_refused():
    with pytest.raises(ValueError):
        seeding.seed(Path(__file__).resolve().parent / "not-a-home", "responsiveness", scale="small")
