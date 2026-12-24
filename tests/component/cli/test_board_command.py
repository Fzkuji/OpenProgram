"""``openprogram board`` without a running OpenProgram: the board is read and changed, work is not started."""
from __future__ import annotations

import json

import pytest

from openprogram.interfaces.cli.commands.conversations import board as command
from openprogram.state.store.project import project_store
from openprogram.state.store.project.work_board import close_work_boards


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    state, folder = tmp_path / "state", tmp_path / "shop"
    state.mkdir()
    folder.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(command, "_endpoint", lambda: None)
    monkeypatch.chdir(folder)
    close_work_boards()

    def call(*argv: str) -> tuple[int, str]:
        from openprogram.interfaces.cli.application import main

        monkeypatch.setattr("sys.argv", ["openprogram", "board", *argv])
        code = 0
        try:
            code = main() or 0
        except SystemExit as done:
            code = int(done.code or 0)
        said = capsys.readouterr()
        return code, said.out + said.err

    yield call
    close_work_boards()


def test_a_folder_becomes_a_project_with_its_first_task(run):
    code, said = run("show")
    assert code == 1 and "not a project yet" in said
    assert run("add", "Cart total", "--details", "Round to cents")[0] == 0
    assert any(project.name == "shop" for project in project_store.list_projects())
    _, listed = run("--json", "show")
    first = json.loads(listed)["items"][0]
    assert (first["title"], first["state"]) == ("Cart total", "ready")
    short = first["id"].removeprefix("wi_")[:8]
    assert run("add", "Checkout", "--after", short)[0] == 0
    code, said = run("show")
    assert code == 0 and "Checkout" in said and "waits" in said
    assert run("done", short)[0] == 0
    assert [row["state"] for row in json.loads(run("--json", "show")[1])["items"]] == ["done", "ready"]


def test_work_needs_a_running_openprogram_and_a_wrong_id_is_said(run):
    run("add", "Cart")
    task = json.loads(run("--json", "show")[1])["items"][0]["id"]
    code, said = run("start", task)
    assert code == 1 and "not running" in said
    code, said = run("done", "zzzz")
    assert code == 1 and "zzzz" in said
    assert run("settings", "--parallel", "2", "--budget", "10", "--auto-start", "on")[0] == 0
    limits = json.loads(run("--json", "settings")[1])
    assert "2" in json.dumps(limits) and "10" in json.dumps(limits)
    for wrong in ("0", "abc", "-1", "nan"):
        code, said = run("settings", f"--budget={wrong}")
        assert code == 1 and "such as 5 or 2.50" in said, wrong
    assert run("settings", "--budget", "none")[0] == 0
    assert json.loads(run("--json", "settings")[1])["budget_usd"] is None


def test_text_of_an_agent_cannot_rewrite_the_terminal(run):
    run("add", "Cart\x1b]0;x\x07 total", "--details", "one\x1b[2J\ntwo")
    task = json.loads(run("--json", "show")[1])["items"][0]["id"]
    for said in (run("show")[1], run("show", task)[1], run("remove", task)[1]):
        assert "\x1b]" not in said and "\x1b[2J" not in said and "\x07" not in said and "total" in said
    assert "openprogram board restore" in run("remove", task)[1]


def test_a_change_that_got_no_answer_is_not_made_twice(run, monkeypatch):
    run("add", "First")
    monkeypatch.setattr(command, "_endpoint", lambda: object())
    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request",
                        lambda _endpoint, method, *_args, **_named: (0, None) if method == "POST" else (200, {}))
    code, said = run("add", "Second")
    assert code == 1 and "did not answer in time" in said
    monkeypatch.setattr(command, "_endpoint", lambda: None)
    assert [row["title"] for row in json.loads(run("--json", "show")[1])["items"]] == ["First"]
