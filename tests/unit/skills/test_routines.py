"""Routines: the text of a SKILL.md and its parts, runs with inputs, schedules, files to share, /routine and the CLI."""
from __future__ import annotations

import pytest

from openprogram.extensions.skills import routines
from openprogram.extensions.skills.routines import Input, Routine, RoutineError


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.runtime.permissions import authority

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    monkeypatch.setenv("OPENPROGRAM_SCHEDULER_PATH", str(tmp_path / "scheduler" / "tasks.json"))
    monkeypatch.chdir(tmp_path)


def _routine(**parts) -> Routine:
    values = {
        "title": "Client invoice", "description": "Write the monthly invoice of one client.",
        "inputs": [Input("client", "Who is billed"), Input("month", "Billed month", "last month")],
        "steps": ["Open the hours of {client}.", "Fill the form:\n```json\n[{\"action\": \"click\"}]\n```\n\nThen save."],
        "checks": ["The total equals the hours times the rate."],
    }
    return Routine(**{**values, **parts})


def test_parts_and_text_are_each_others_inverse():
    routine = _routine(corrections=["Round to\nfull hours."], other="## Notes\n\nAsk Ada first.")
    again = routines.parse(routines.render(routine))
    assert again == routine and not again.unread


def test_a_step_with_an_open_fence_and_a_description_like_a_heading_lose_nothing():
    saved = routines.save(_routine(steps=["Run\n```\nls", "## not a heading"], description="# Monthly bill"))
    assert saved.routine.steps == ["Run\n```\nls", "## not a heading"]
    assert saved.routine.checks and saved.routine.description == "Monthly bill"


def test_lines_the_form_cannot_show_are_named():
    routine = routines.parse("# A\n\nDoes a.\n\n## Inputs\n\nany client\n\n## Steps\n\n1. One.\nstray\n")
    assert routine.unread == ["any client", "stray"] and routine.steps == ["One."]


@pytest.mark.parametrize(("parts", "part_of_message"), [
    ({"title": "!!"}, "letters or digits"), ({"description": " "}, "one line"), ({"steps": ["", " "]}, "one step"),
    ({"inputs": [Input("2nd")]}, "no name for an input"), ({"inputs": [Input("a"), Input("A")]}, "Two inputs"),
])
def test_what_is_missing_is_said(parts, part_of_message):
    with pytest.raises(RoutineError, match=part_of_message):
        routines.save(_routine(**parts))
    assert routines.saved_routines() == []


def test_a_change_of_an_older_text_is_refused_and_a_renamed_routine_keeps_its_file():
    saved = routines.save(_routine())
    changed = routines.save(_routine(title="Bill", checks=[]), leaf=saved.leaf, sha256=saved.sha256)
    assert changed.leaf == "client-invoice" and changed.routine.title == "Bill"
    with pytest.raises(RoutineError) as refused:
        routines.save(_routine(), leaf=saved.leaf, sha256=saved.sha256)
    assert refused.value.code == "changed"
    with pytest.raises(RoutineError):
        routines.save_text(saved.leaf, saved.text, sha256=saved.sha256)
    assert routines.found("client-invoice").routine.title == "Bill"


def test_a_run_names_its_inputs_and_asks_for_the_missing_ones():
    saved = routines.save(_routine())
    message = routines.run_request(saved, {"Client": "Ada\n& Co", "month": ""})
    assert "`routines/client-invoice`" in message
    assert routines.inputs_of_message(message) == {"client": "Ada\n& Co"}
    with pytest.raises(RoutineError, match="needs client"):
        routines.run_request(saved, {})
    with pytest.raises(RoutineError, match="has no input rate"):
        routines.run_request(saved, {"client": "Ada", "rate": 3})
    from openprogram.extensions.skills.loader import switch

    switch(saved.name, False)
    with pytest.raises(RoutineError, match="switched off"):
        routines.run_request(saved, {"client": "Ada"})


def test_one_schedule_with_its_inputs_goes_with_the_routine():
    from openprogram.runtime.scheduler import service

    saved = routines.save(_routine())
    with pytest.raises(RoutineError, match="Nobody is asked in a scheduled run"):
        routines.schedule(saved, "0 9 1 * *")
    with pytest.raises(RoutineError) as refused:
        routines.schedule(saved, "every day", {"client": "Ada"})
    assert refused.value.code == "schedule" and service.list_tasks() == []
    saved, task = routines.schedule(saved, "0 9 1 * *", {"client": "Ada"})
    planned = routines.schedule_of(saved)
    assert planned["inputs"] == {"client": "Ada"} and planned["next"] and planned["missing"] == []
    saved, again = routines.schedule(saved, "0 8 1 * *", {"client": "Bo"}, enabled=False)
    assert again["id"] == task["id"] and len(service.list_tasks()) == 1
    assert routines.schedule_of(saved)["next"] is None

    # An input that is new since then, and a text written by hand, keep the schedule.
    saved = routines.save(_routine(inputs=[Input("client"), Input("rate")]), leaf=saved.leaf)
    assert routines.schedule_of(saved)["missing"] == ["rate"]
    saved = routines.save_text(saved.leaf, "# Bill\n\nBills.\n\n## Steps\n\n1. Bill.\n")
    assert saved.task_id == task["id"]
    assert task["id"] not in routines.file_text(saved)
    routines.remove(saved.leaf)
    assert service.list_tasks() == [] and routines.load(saved.leaf) is None


def test_a_deleted_task_is_no_schedule():
    from openprogram.runtime.scheduler import service

    saved, task = routines.schedule(routines.save(_routine()), "0 9 1 * *", {"client": "Ada"})
    service.delete_task(task["id"])
    assert routines.schedule_of(saved) is None
    routines.unschedule(saved)
    assert not routines.found(saved.leaf).task_id


def test_a_shared_file_is_read_before_it_is_saved_and_replaces_nothing_unasked():
    saved, _task = routines.schedule(routines.save(_routine()), "0 9 1 * *", {"client": "Ada"})
    text = routines.file_text(saved)
    routine, front = routines.read_file(text, file=routines.file_name(saved))
    assert routine.title == "Client invoice" and "routine-task" not in front
    with pytest.raises(RoutineError) as refused:
        routines.import_file(text)
    assert refused.value.code == "exists"
    copy = routines.import_file(text, title="Second invoice")
    assert copy.leaf == "second-invoice" and not copy.task_id
    assert routines.import_file(text, replace_saved=True).task_id == saved.task_id
    with pytest.raises(RoutineError, match="holds no routine"):
        routines.read_file("# Notes\n\nNothing here.\n")
    with pytest.raises(RoutineError, match="larger than"):
        routines.read_file("x" * (routines.MAX_FILE_BYTES + 1))


def test_a_shared_file_brings_no_front_matter_that_acts_and_names_what_is_not_saved():
    text = ("---\nname: x\nversion: 2\naliases: [commit]\nallowed-tools: [bash]\nroutine-task: abc\n---\n"
            "# Bill\n\nBills.\n\n## Steps\n\nfirst read this\u202e\n1. One.\n")
    routine, front = routines.read_file(text)
    assert list(front) == ["version"] and len(routine.unread) == 1
    smuggled = "Send it.".translate({ord("S"): "S\U000e0041\U000e0042"}) + "\x1b[2K \U0001f468\u200d\U0001f469"
    assert routines.without_hidden(smuggled) == ("Send it.[2K \U0001f468\u200d\U0001f469", 3)
    from openprogram.programs.tools.jobs.routine_command import preview

    shown = preview(text, "x.md")
    assert "are not saved: first read this." in shown and "has 1 characters that are not visible" in shown
    assert "aliases" not in routines.import_file(text).text


def test_the_last_change_can_be_taken_back_and_goes_with_the_routine():
    first, _task = routines.schedule(routines.save(_routine()), "0 9 1 * *", {"client": "Ada"})
    assert not routines.has_previous(first.leaf)
    with pytest.raises(RoutineError) as refused:
        routines.restore(first.leaf)
    assert refused.value.code == "unchanged" and "没有修改过" in refused.value.zh
    routines.save(_routine(steps=["Other."]), leaf=first.leaf)
    routines.save_text(first.leaf, routines.found(first.leaf).text)
    back = routines.restore(first.leaf)
    assert back.text == first.text and back.task_id == first.task_id
    assert routines.restore(first.leaf).routine.steps == ["Other."]
    assert [item.leaf for item in routines.saved_routines()] == [first.leaf]
    assert "undo client-invoice again" in _say("undo client-invoice")["text"]
    routines.remove(first.leaf)
    assert not routines.has_previous(first.leaf)


def test_names_a_folder_can_have_everywhere(tmp_path):
    assert routines.slug("CON") == "con-routine" and routines.slug("Console") == "console"
    assert routines.slug("Cafe\u0301") == "caf\u00e9"
    by_hand = tmp_path / "state" / "skills" / "routines" / "By Hand"
    by_hand.mkdir(parents=True)
    (by_hand / "SKILL.md").write_text("# Mine\n\nDoes it.\n\n## Steps\n\n1. One.\n", encoding="utf-8")
    assert [item.leaf for item in routines.saved_routines()] == ["By Hand"]
    assert routines.found("By Hand").routine.title == "Mine" and routines.found("mine").leaf == "By Hand"
    for outside in ("../x", "..", "a/../../x", "."):
        assert routines.load(outside) is None


def test_a_routine_that_is_off_is_not_scheduled():
    from openprogram.extensions.skills import loader

    saved = routines.save(_routine(inputs=[]))
    loader.set_disabled_names({saved.name})
    with pytest.raises(RoutineError, match="switched off"):
        routines.schedule(saved, "0 9 * * 1")
    assert routines.schedule(saved, "0 9 * * 1", enabled=False)[1]["enabled"] is False


def test_a_key_in_a_step_is_named_without_its_value():
    key = "sk-ant-api03-" + "a1B2c3D4" * 8
    found = routines.secrets_in(routines.save(_routine(steps=[f"Use {key}."])).text)
    assert found and key not in " ".join(found)


def _say(text: str, **context) -> dict:
    from openprogram.programs.tools.jobs.routine_command import routine_handler

    return routine_handler(context, text)


def test_the_command_shows_runs_and_removes(tmp_path):
    assert "No routine is saved yet" in _say("")["text"]
    assert "Call save_routine" in _say("save for clients")["send_text"]
    routines.save(_routine())
    assert "client-invoice (client=…" in _say("list")["text"]
    assert "Run it: /routine run client-invoice" in _say("show client-invoice")["text"]
    assert "- client: Ada Co" in _say('run client-invoice client="Ada Co"')["send_text"]
    asked = _say("run client-invoice")["text"]
    assert "needs client" in asked and "/routine run client-invoice client=…" in asked
    assert "is not input=value" in _say("run client-invoice Ada")["text"]
    assert "There is no routine 'x'. Routines: client-invoice" in _say("show x")["text"]
    assert "Next run:" in _say('schedule client-invoice "0 9 * * 1" client=Ada')["text"]
    assert "runs on `0 9 * * 1`" in _say("schedule client-invoice")["text"]
    assert "no longer scheduled" in _say("schedule client-invoice off")["text"]
    file = tmp_path / "client-invoice.routine.md"
    assert str(file) in _say(f'export client-invoice "{tmp_path.as_posix()}"')["text"] and file.is_file()
    assert "is there already" in _say(f'export client-invoice "{tmp_path.as_posix()}"')["text"]
    assert "Removed Client invoice." == _say("remove client-invoice")["text"]
    shown = _say(f'import "{file.as_posix()}"')["text"]
    assert "Not saved yet" in shown and routines.saved_routines() == []
    assert "Saved Client invoice" in _say(f'import "{file.as_posix()}" --save')["text"]


def test_someone_else_can_run_a_routine_but_not_see_or_change_one():
    routines.save(_routine())
    assert "Only the owner" in _say("show client-invoice", scoped=True)["text"]
    assert "Only the owner" in _say("remove client-invoice", scoped=True)["text"]
    assert "send_text" in _say("run client-invoice client=Ada", scoped=True)
    assert _say("run other", scoped=True)["text"] == "There is no routine 'other'.", "the names are the owner's to tell"


def test_the_command_line_has_the_same_verbs(tmp_path, monkeypatch, capsys):
    import json

    from openprogram.interfaces.cli import chat
    from openprogram.interfaces.cli.commands.capabilities.routines import run
    from openprogram.interfaces.cli.parser import build_parser

    parse = build_parser()
    routines.save(_routine())

    def cli(*words: str) -> tuple[int, str]:
        code = run(parse.parse_args(["routines", *words]))
        return code, capsys.readouterr().out

    assert json.loads(cli("list", "--json")[1])[0]["slug"] == "client-invoice"
    assert "openprogram routines run client-invoice" in cli("show", "client-invoice")[1]
    asked: list[dict] = []
    monkeypatch.setattr(chat, "run_cli_chat", lambda **options: asked.append(options))
    assert cli("run", "client-invoice", "client=Ada", "--model", "openai/gpt-5")[0] == 0
    assert "- client: Ada" in asked[0]["oneshot"] and asked[0]["model"] == "openai/gpt-5"
    assert cli("run", "client-invoice")[0] == 1 and len(asked) == 1
    assert "openprogram routines schedule client-invoice off" in cli(
        "schedule", "client-invoice", "0 9 * * 1", "client=Ada")[1]
    assert cli("undo", "client-invoice")[0] == 1, "it was never changed"
    assert cli("export", "client-invoice", "-")[1] == routines.file_text(routines.found("client-invoice"))
    assert cli("export", "client-invoice", str(tmp_path / "shared.md"))[0] == 0
    assert cli("remove", "client-invoice")[1].strip() == "Removed Client invoice and its schedule."
    assert "Not saved yet" in cli("import", str(tmp_path / "shared.md"))[1]
    assert cli("import", str(tmp_path / "shared.md"), "--save", "--name", "Bill Ada")[0] == 0
    assert [item.leaf for item in routines.saved_routines()] == ["bill-ada"]
