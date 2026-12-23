"""A restarted Worker answers the Programs page from what an earlier one analysed.

The call logic of an application takes one to two seconds of processor time.
An answer is taken from the state's cache folder only while everything it was
made from is unchanged: the sources, the registered tools and the code that
analyses them.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.routes.catalog import programs, programs_cache
from openprogram.interfaces.server.routes.catalog.programs_cache import CatalogCache, StoredAnswers


@pytest.fixture
def catalogue(tmp_path):
    """``worker(identity)`` is a new process's cache; ``built`` what it had to analyse."""
    source = tmp_path / "program.py"
    source.write_text("one = 1\n", encoding="utf-8")
    missing = tmp_path / "absent.py"
    built: list[str] = []

    def build(path: str) -> dict:
        built.append(path)
        programs_cache.watch(missing)
        programs_cache.parsed_source(source)
        return {"path": path, "text": source.read_text(encoding="utf-8")}

    def worker(identity=("tools",)):
        cache = CatalogCache(StoredAnswers(lambda: tmp_path / "answers", lambda _kind, _path: identity))
        return lambda path="applications/x": cache.get("logic", path, "", lambda: ("this process",), build)

    return SimpleNamespace(source=source, missing=missing, built=built, worker=worker, folder=tmp_path / "answers")


def test_a_restarted_worker_analyses_nothing_again(catalogue):
    first = catalogue.worker()()
    assert catalogue.worker()() == first
    assert catalogue.built == ["applications/x"]


def test_a_changed_source_is_analysed_again(catalogue):
    catalogue.worker()()
    catalogue.source.write_text("two = 2\n", encoding="utf-8")
    assert catalogue.worker()()["text"] == "two = 2\n"
    catalogue.missing.write_text("", encoding="utf-8")
    catalogue.worker()()
    assert len(catalogue.built) == 3, "a file that was not there counts too"


def test_other_tools_or_other_code_are_analysed_again(catalogue):
    catalogue.worker()()
    catalogue.worker(("other tools",))()
    assert len(catalogue.built) == 2
    catalogue.worker(None)()
    assert len(catalogue.built) == 3, "an answer without an identity is never taken from the folder"


def test_a_damaged_answer_is_built_again(catalogue):
    first = catalogue.worker()()
    [stored] = catalogue.folder.iterdir()
    whole = stored.read_text(encoding="utf-8")
    for damage in (whole[:-20], json.dumps({**json.loads(whole), "result": {}}), "[]"):
        stored.write_text(damage, encoding="utf-8")
        assert catalogue.worker()() == first
    assert len(catalogue.built) == 4


def test_the_folder_keeps_a_bounded_number_of_answers(catalogue, monkeypatch):
    monkeypatch.setattr(StoredAnswers, "KEPT", 3)
    ask = catalogue.worker()
    for number in range(6):
        ask(f"applications/{number}")
        newest = max(catalogue.folder.iterdir(), key=os.path.getmtime)
        os.utime(newest, ns=(number * 10**9, number * 10**9))
    assert len(list(catalogue.folder.iterdir())) == 3


def test_what_decides_an_answer_holds_in_another_process(monkeypatch):
    """No object identities, the application settings and the analysing code; the
    tool listings are left out, since a tool may describe itself anew."""
    from openprogram.programs._host import registry

    before = programs._stored_identity("logic", "applications/browser")
    assert before == programs._stored_identity("explorer", "applications")
    assert " at 0x" not in repr(before)
    assert programs._stored_identity("explorer", "tools") is None
    assert programs._stored_identity("explorer", "tools/web") is None
    enabled = registry.builtin_application_enabled
    name = next(iter(registry.builtin_application_names()))
    monkeypatch.setattr(registry, "builtin_application_enabled", lambda n: not enabled(n) if n == name else enabled(n))
    assert programs._stored_identity("logic", "applications/browser") != before
    monkeypatch.undo()
    monkeypatch.setattr(programs, "stamp", lambda path: ("another version", str(path)))
    assert programs._stored_identity("logic", "applications/browser") != before


def test_a_setting_changed_during_the_analysis_is_not_stored_as_its_result(catalogue, tmp_path):
    """The answer was built with the setting of before; kept under the one of
    after, every later Worker would show it until a source changes."""
    identity = ["before"]

    def build(path):
        found = {"built with": identity[0]}
        identity[0] = "after"
        return found

    def ask():
        cache = CatalogCache(StoredAnswers(lambda: tmp_path / "answers", lambda _kind, _path: identity[0]))
        return cache.get("logic", "applications/x", "", lambda: ("this process",), build)

    assert ask()["built with"] == "before"
    assert ask()["built with"] == "after"


def test_a_manifest_edited_in_place_is_read_after_a_restart(tmp_path, monkeypatch):
    """Writing into a file leaves its directory as it was, so the files a title
    and the Agent operations come from are named themselves."""
    folder = tmp_path / "notes"
    folder.mkdir()
    manifest = folder / "application.json"
    manifest.write_text('{"id": "local.notes", "title": "Before"}', encoding="utf-8")
    app = programs._Application(name="notes", source=folder, origin="installed", form="application",
                                manifest_source=folder)

    def build(_path):
        return {"title": programs._identity(folder)["title"], "agents": programs._manifest_agent_entries(app)}

    def restarted_worker():
        cache = CatalogCache(StoredAnswers(lambda: tmp_path / "answers", lambda _kind, _path: "same"))
        return cache.get("explorer", "applications", "", lambda: ("this process",), build)

    assert restarted_worker()["title"] == "Before"
    with open(manifest, "w", encoding="utf-8") as handle:
        handle.write('{"id": "local.notes", "title": "After",'
                     ' "operations": {"add": {"agent": true, "description": "Adds a note."}}}')
    answer = restarted_worker()
    assert answer["title"] == "After"
    assert [row["name"] for row in answer["agents"]] == ["add"]
