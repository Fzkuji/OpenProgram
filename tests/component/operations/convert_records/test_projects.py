"""The one list of projects becomes a file for each project, and each conversation gets the project it had there."""
from __future__ import annotations

import json

import pytest

from openprogram.operations.convert_records import convert_projects, convert_some
from openprogram.operations.convert_records import projects as converter
from openprogram.state.store.record import Record
from tests.support.old_conversations import unpack


@pytest.fixture
def old(tmp_path):
    folder = tmp_path / "projects"
    folder.mkdir()
    (folder / "projects.json").write_text(json.dumps({
        "p1": {"id": "p1", "name": "Notes", "path": "/x", "session_ids": ["a", "b"], "location_state": "migrating",
               "migration_error": "half way", "colour": "green"},
        "p2": {"id": "p2", "name": "Paper", "path": "/y", "session_ids": ["c"], "location_state": "missing"},
        "../out": {"id": "../out", "name": "no id"},
    }), encoding="utf-8")
    (folder / "p1").mkdir()
    (folder / "p1" / "settings.json").write_text("{}")
    return tmp_path


def _made(state, id):
    return json.loads((state / "projects" / id / "project.json").read_text(encoding="utf-8"))


def test_each_project_gets_its_file_and_the_list_goes(old):
    assert convert_projects(old) == 2
    assert _made(old, "p1") == {"id": "p1", "name": "Notes", "path": "/x", "location_state": "available",
                                "colour": "green"}
    assert _made(old, "p2")["location_state"] == "missing"
    assert not (old / "projects" / "projects.json").exists() and not (old / "out").exists()
    assert (old / "projects" / "p1" / "settings.json").exists()
    assert converter.named(old) == {"a": "p1", "b": "p1", "c": "p2"}
    assert convert_projects(old) == 0


def test_after_a_kill_the_rest_is_made_and_nothing_done_is_undone(old, monkeypatch):
    real, made = converter.write_json_atomic, []

    def killed(path, *args, **kwargs):
        if made:
            raise KeyboardInterrupt
        made.append(path)
        real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(converter, "write_json_atomic", killed)
        with pytest.raises(KeyboardInterrupt):
            convert_projects(old)
    assert (old / "projects" / "projects.json").exists()
    path = old / "projects" / "p1" / "project.json"
    path.write_text(json.dumps({**_made(old, "p1"), "name": "Changed since"}), encoding="utf-8")
    assert convert_projects(old) == 1
    assert (_made(old, "p1")["name"], _made(old, "p2")["name"]) == ("Changed since", "Paper")


def test_a_conversation_gets_the_project_of_the_list(tmp_path):
    """The list counted, and not what the conversation itself said last. One the list does not name keeps that."""
    unpack(tmp_path, "helpers", "rewound")
    (tmp_path / "projects" / "projects.json").write_text(json.dumps({"p1": {"id": "p1", "session_ids": ["helpers"]}}))
    assert {done.state for done in convert_some(tmp_path).results} == {"converted"}
    found = {}
    for id in ("helpers", "rewound"):
        record = Record(tmp_path / "conversations" / id)
        found[id] = record.item("field", "project")
        record.close()
    assert found == {"helpers": "p1", "rewound": "default"}
    assert (tmp_path / "conversations-before" / "projects.json").is_file()
