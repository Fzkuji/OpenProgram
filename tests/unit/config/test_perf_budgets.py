from __future__ import annotations

import json
from pathlib import Path
import types

from scripts.testing.perf import __main__ as perf, budgets, coverage, sanitize
from scripts.testing.perf.replay import Backend
from scripts.testing.perf.scenarios import declared, forced_counts, metrics
from scripts.testing.perf.world import SCALES, World

BUDGETS = {
    "limits": {"wall_ms": 1000},
    "scenario_limits": {"slow_step": {"wall_ms": 5000}},
    "flat": ["renders.*", "api"],
    "grows": {"open": {"api": "one read per page of the list"}},
    "scenarios": {
        "open": {"N": {"renders.Sidebar": 1, "api": 2, "dom_nodes": 100},
                 "10N": {"renders.Sidebar": 1, "api": 4, "dom_nodes": 900}},
    },
}


def _results(small: dict, large: dict, name: str = "open") -> dict:
    return {"N": {name: small}, "10N": {name: large}}


def test_counts_within_budget_pass_and_a_count_above_fails() -> None:
    ok = budgets.compare(BUDGETS, _results(
        {"renders.Sidebar": 1, "api": 2, "dom_nodes": 90, "wall_ms": 300},
        {"renders.Sidebar": 1, "api": 4, "dom_nodes": 900, "wall_ms": 900}))
    assert ok.ok, ok.failures
    assert "open [N] dom_nodes = 90, below its budget 100" in ok.notes

    over = budgets.compare(BUDGETS, _results(
        {"renders.Sidebar": 2, "api": 2, "dom_nodes": 100},
        {"renders.Sidebar": 2, "api": 4, "dom_nodes": 900}))
    assert "open [N] renders.Sidebar = 2, budget 1" in over.failures
    assert "open [10N] renders.Sidebar = 2, budget 1" in over.failures


def test_a_flat_count_that_grows_with_the_data_fails_even_within_budget() -> None:
    budget = json.loads(json.dumps(BUDGETS))
    budget["scenarios"]["open"]["10N"]["renders.Sidebar"] = 5
    report = budgets.compare(budget, _results(
        {"renders.Sidebar": 1, "api": 2, "dom_nodes": 100},
        {"renders.Sidebar": 3, "api": 4, "dom_nodes": 900}))
    assert report.failures == ["open renders.Sidebar grows with the data: 1 at N, 3 at 10N"]


def test_grows_names_the_exceptions_and_unlisted_metrics_may_grow() -> None:
    # api is flat but listed under grows for this scenario; dom_nodes is not flat.
    report = budgets.compare(BUDGETS, _results(
        {"renders.Sidebar": 1, "api": 2, "dom_nodes": 100},
        {"renders.Sidebar": 1, "api": 4, "dom_nodes": 900}))
    assert report.ok, report.failures


def test_the_tolerance_absorbs_the_measured_spread_and_no_more() -> None:
    budget = dict(BUDGETS, tolerance={"default": {"ratio": 0.1, "min": 2}, "dom_nodes": {"ratio": 0.01, "min": 5}})
    near = budgets.compare(budget, _results(
        {"renders.Sidebar": 3, "api": 2, "dom_nodes": 105},
        {"renders.Sidebar": 3, "api": 4, "dom_nodes": 909}))
    assert near.ok, near.failures
    far = budgets.compare(budget, _results(
        {"renders.Sidebar": 4, "api": 2, "dom_nodes": 106},
        {"renders.Sidebar": 1, "api": 4, "dom_nodes": 900}))
    assert far.failures == ["open [N] dom_nodes = 106, budget 100", "open [N] renders.Sidebar = 4, budget 1"]
    assert budgets.allowance(budget, "commits", 100) == 110
    assert budgets.allowance(BUDGETS, "commits", 100) == 100


def test_grows_takes_patterns_and_a_rule_for_every_scenario() -> None:
    budget = dict(BUDGETS, grows={"*": {"renders.*": "the list is not virtualized"}})
    report = budgets.compare(budget, _results(
        {"renders.Sidebar": 1, "api": 2, "dom_nodes": 100},
        {"renders.Sidebar": 1, "api": 4, "dom_nodes": 900}))
    assert report.failures == ["open api grows with the data: 2 at N, 4 at 10N"]
    assert not budgets.is_flat(budget, "any", "renders.Sidebar")


def test_times_are_held_only_against_their_limits() -> None:
    report = budgets.compare(BUDGETS, {
        "N": {"open": {"renders.Sidebar": 1, "api": 2, "dom_nodes": 100, "wall_ms": 1500},
              "slow_step": {"wall_ms": 4000}},
        "10N": {"open": {"renders.Sidebar": 1, "api": 4, "dom_nodes": 900, "wall_ms": 999}},
    })
    assert "open [N] wall_ms = 1500, limit 1000" in report.failures
    assert not any("slow_step" in line and "wall_ms" in line for line in report.failures)
    assert "slow_step [N]: no budget for this scenario" in report.failures


def test_missing_results_new_metrics_and_new_scenarios_fail() -> None:
    report = budgets.compare(BUDGETS, {
        "N": {"open": {"renders.Sidebar": 1, "api": 2, "dom_nodes": 100, "renders.NewPart": 3}},
    })
    assert "open [10N]: no result (the scenario did not run)" in report.failures
    assert "open [N] renders.NewPart = 3: no budget for it (a new part or metric)" in report.failures


def test_updated_budgets_take_the_largest_count_of_several_runs_and_drop_times() -> None:
    runs = [
        _results({"api": 2, "wall_ms": 10}, {"api": 3, "wall_ms": 20}),
        _results({"api": 3, "wall_ms": 30}, {"api": 3, "wall_ms": 40}),
    ]
    merged = budgets.merge_runs(runs)
    written = budgets.updated(BUDGETS, merged)
    assert written["scenarios"] == {"open": {"N": {"api": 3}, "10N": {"api": 3}}}
    assert written["flat"] == BUDGETS["flat"]
    assert budgets.spread(runs) == ["open [N] api: 2..3"]


def test_an_estimated_budget_is_named_until_it_is_measured() -> None:
    estimated = dict(BUDGETS, unmeasured={"open": "no browser"})
    results = {scale: {"open": dict(BUDGETS["scenarios"]["open"][scale])} for scale in budgets.SCALES}
    assert "open: its budget is an estimate (no browser)" in budgets.compare(estimated, results).notes
    assert "unmeasured" not in budgets.updated(estimated, results)
    assert budgets.updated(estimated, {})["unmeasured"] == {"open": "no browser"}
    assert set(budgets.load().get("unmeasured", {})) <= {scenario.name for scenario in declared()}


def test_the_budget_file_covers_every_declared_scenario_at_both_scales() -> None:
    written = budgets.load()
    names = {scenario.name for scenario in declared()}
    assert set(written["scenarios"]) == names
    for name in names:
        assert set(written["scenarios"][name]) == set(budgets.SCALES), name


def test_every_shell_route_has_a_scenario_and_a_new_page_is_reported(tmp_path: Path) -> None:
    assert coverage.missing() == []
    shell = tmp_path / "(shell)"
    for route in ("agents", "settings/general", "brand-new"):
        (shell / route).mkdir(parents=True)
        (shell / route / "page.tsx").write_text("export default function Page() { return null; }\n", encoding="utf-8")
    assert coverage.shell_routes(shell) == ["/agents", "/brand-new", "/settings/general"]
    assert coverage.missing(shell) == ["/brand-new"]


def test_forced_layouts_are_layouts_inside_script() -> None:
    events = [
        {"name": "FunctionCall", "ph": "X", "ts": 100, "dur": 50, "pid": 1, "tid": 1},
        {"name": "Layout", "ph": "X", "ts": 120, "dur": 5, "pid": 1, "tid": 1},
        {"name": "UpdateLayoutTree", "ph": "X", "ts": 110, "dur": 5, "pid": 1, "tid": 1},
        {"name": "Layout", "ph": "X", "ts": 400, "dur": 5, "pid": 1, "tid": 1},
        {"name": "Layout", "ph": "X", "ts": 120, "dur": 5, "pid": 1, "tid": 2},
        {"name": "EventDispatch", "ph": "B", "ts": 500, "pid": 1, "tid": 1},
        {"name": "Layout", "ph": "X", "ts": 510, "dur": 2, "pid": 1, "tid": 1},
        {"name": "EventDispatch", "ph": "E", "ts": 520, "pid": 1, "tid": 1},
    ]
    assert forced_counts(events) == {"forced_layouts": 2, "forced_styles": 1}


def test_metrics_are_the_difference_around_the_step() -> None:
    before = {"parts": {"Sidebar": {"commits": 2, "components": 40}}, "commits": 5,
              "storage": {"writes": 1, "bytes": 10}, "longTasks": 1}
    after = {"parts": {"Sidebar": {"commits": 3, "components": 70}, "FileTree": {"commits": 1, "components": 4}},
             "commits": 9, "storage": {"writes": 3, "bytes": 50}, "longTasks": 1}
    record = metrics(before, after, {"api": 2, "ws": 1, "external": 0})
    assert record == {"renders.FileTree": 1, "components.FileTree": 4, "renders.Sidebar": 1,
                      "components.Sidebar": 30, "commits": 4, "api": 2, "ws": 1, "external": 0,
                      "storage_writes": 2, "storage_bytes": 40, "long_tasks": 0}


def test_the_generated_data_scales_by_ten_and_pages_like_the_worker() -> None:
    small, large = World(SCALES["N"]), World(SCALES["10N"])
    assert len(large.sessions_list()["data"]) == 10 * len(small.sessions_list()["data"])
    assert len(large.center_tabs()["tabs"]) == 10 * len(small.center_tabs()["tabs"])
    session = large.long_session
    loaded = large.session_loaded(session, "r1")["data"]
    assert loaded["window"]["end"] == loaded["window"]["total"] == SCALES["10N"].turns
    older = large.history_page(session, {"history_before": loaded["window"]["before"]}, "r2")["data"]
    assert older["window"]["end"] == loaded["window"]["start"]
    assert older["request_id"] == "r2"
    tree = large.file_tree({"path": "", "request_id": "r3", "project_id": "default"})["data"]
    assert tree["total"] == SCALES["10N"].tree_entries and tree["next_cursor"] == "100"
    assert large.sessions_list() == World(SCALES["10N"]).sessions_list()


def test_the_sanitizer_keeps_shapes_and_drops_personal_text() -> None:
    reply = {"title": "Meeting notes with Alice", "path": "/Users/alice/Documents/plan.md",
             "status": "ready", "api_key": "sk-abcdef", "email": "alice@example.com",
             "model": "claude-opus-5-5", "items": list(range(100))}
    clean = sanitize.scrub(reply)
    assert clean["status"] == "ready" and clean["model"] == "claude-opus-5-5"
    assert "Alice" not in json.dumps(clean) and "alice" not in json.dumps(clean)
    assert len(clean["title"]) == len(reply["title"])
    assert clean["api_key"] != reply["api_key"]
    assert len(clean["items"]) == sanitize.LIST_CAP
    strict = sanitize.scrub({"type": "career", "status": "ok"}, strict=True)
    assert strict["type"] != "career" and strict["status"] == "ok"


def test_the_stored_fixture_holds_no_words_of_this_computer() -> None:
    text = sanitize.FIXTURE.read_text(encoding="utf-8")
    assert sanitize.leaks(text) == []


def test_project_replay_correlates_only_identified_requests(tmp_path: Path) -> None:
    world = World(SCALES["N"])
    backend = Backend(tmp_path, world)
    session = world.session_ids()[0]
    command = {"action": "list_projects", "session_id": session}
    plain = backend.reply(command)[0]["data"]
    assert "request_id" not in plain and "action" not in plain
    reply = backend.reply({**command, "request_id": "the-request"})[0]["data"]
    assert reply == {**plain, "request_id": "the-request", "action": "list_projects"}
    assert backend.reply({**command, "request_id": "bad\nvalue"})[0]["data"] == plain


def test_the_profiling_build_runs_the_locked_next_with_node(monkeypatch, tmp_path) -> None:
    """subprocess finds no npx on Windows, where it is a .cmd file."""
    started = []
    monkeypatch.setattr(perf.subprocess, "run", lambda command, **options: (
        started.append((command, options["cwd"])) or types.SimpleNamespace(returncode=0, stdout="")))
    perf.build_profiling(tmp_path)
    assert [command[0] for command, _cwd in started] == ["node", "node"]
    command, folder = started[-1]
    assert folder == tmp_path and command[2:] == ["build", "--turbopack"]
    lock = json.loads((perf.ROOT / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    assert command[1] == "../../node_modules/next/" + lock["node_modules/next"]["bin"]["next"]
