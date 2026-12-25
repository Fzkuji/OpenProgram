"""A refused file action keeps its code and says its reason in the reader's language."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.host._platform.language import speaking
from openprogram.interfaces.server.websocket_actions.files import mutations, websocket
from openprogram.interfaces.server.websocket_actions.files.query import _fs_query_failure, _query_error, _tree_query
from openprogram.interfaces.server.websocket_actions.files.reasons import Refusal, in_reader_language, reply
from openprogram.interfaces.server.websocket_actions.files.shared import _normalise_result
from openprogram.state.store.project import location, project_store


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """The folder of the project ``p``."""
    monkeypatch.setattr(project_store, "get_project", lambda project_id: SimpleNamespace(
        id=project_id, path=str(tmp_path), is_default=True, name="p") if project_id == "p" else None)
    return tmp_path


@pytest.mark.parametrize("name", ["notes.md", "required.md", "permissions.py", "invalid-cases.md", "not a file.md"])
def test_the_code_of_a_refusal_does_not_depend_on_the_name_of_the_file(folder, name):
    (folder / name).write_text("kept", encoding="utf-8")
    for answer, code, status, english, chinese in (
        (mutations._create_entry("p", name, "file"), "CONFLICT", "conflict", f"already exists: {name!r}", f"已存在：{name!r}"),
        (mutations._delete_entry("p", f"gone-{name}"), "NOT_FOUND", "error",
         f"does not exist: {'gone-' + name!r}", f"不存在：{'gone-' + name!r}"),
        (mutations._create_entry("p", f"gone/{name}", "file"), "NOT_FOUND", "error",
         f"parent directory does not exist for {'gone/' + name!r}", f"{'gone/' + name!r} 的上级文件夹不存在"),
        (mutations._read_file("p", f"../{name}"), "INVALID_REQUEST", "error",
         "path escapes project root", "路径超出了项目的根文件夹"),
    ):
        # A repeated request gets the kept result: the sentence without its code, and the code beside it.
        kept = json.loads(json.dumps(_normalise_result(answer)))
        for language, said in (("en", english), ("zh", chinese)):
            with speaking(language):
                assert reply(_normalise_result(answer)) == reply(_normalise_result(kept)) == {
                    "error": said, "error_code": code, "status": status}


def test_an_error_of_the_system_has_the_code_of_its_class():
    for error, code in ((PermissionError(13, "x"), "PERMISSION"), (FileNotFoundError(2, "x"), "NOT_FOUND"),
                        (ConnectionError("box is off"), "UNREACHABLE"), (OSError(28, "x"), "IO_ERROR")):
        assert mutations.failed(error).code == _fs_query_failure(error)[0] == code


def test_the_file_tree_learns_by_a_code_that_the_folder_was_moved(folder, monkeypatch):
    monkeypatch.setattr(project_store, "get_project", lambda project_id: SimpleNamespace(
        id=project_id, path=str(folder / "gone"), is_default=False, name="p"))
    monkeypatch.setattr(location, "refresh_project_location", lambda project_id: "missing")
    monkeypatch.setattr(location, "bound_execution_state", lambda project: "missing")
    answer = _tree_query("p", "", None, None, None, None)
    for language, said in (("en", "project location unavailable: missing"), ("zh", "无法访问项目的位置：missing")):
        with speaking(language):
            assert (reply(answer)["error_code"], reply(answer)["error"]) == ("PROJECT_LOCATION_UNAVAILABLE", said)


def test_a_read_a_listing_and_a_name_windows_changes():
    with speaking("zh"):
        assert reply(_normalise_result({"error": Refusal("unknown project 'p'", "NOT_FOUND")}))["error"] == "没有项目 'p'"
        listing = reply(_query_error("p", "", code="LIMIT_EXCEEDED", message="snapshot is too large"))
        assert (listing["error_code"], listing["error"]) == ("LIMIT_EXCEEDED", "文件和文件夹过多，无法列出")
        assert "冒号" in in_reader_language("invalid file name 'a:b': Windows does not allow a colon in a name")


class _Page:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text)["data"])


@pytest.mark.parametrize(("handle", "worker", "command"), [
    (websocket.handle_project_file_tree, "_tree_query", {"project_id": "p", "path": ""}),
    (websocket.handle_project_file_search, "_search_query", {"project_id": "p", "path": "", "query": "a"}),
    (websocket.handle_project_file_read, "_read_file", {"project_id": "p", "path": "a.txt"}),
])
def test_the_answer_of_a_command_whose_work_is_done_on_another_thread(monkeypatch, handle, worker, command):
    monkeypatch.setattr(websocket, worker, lambda *a: _query_error("p", "", code="NOT_FOUND", message="unknown project 'p'"))
    page = _Page()
    for language in ("zh", "en"):
        with speaking(language):
            asyncio.run(handle(page, dict(command)))
    assert [(data["error_code"], data["error"]) for data in page.sent] == [
        ("NOT_FOUND", "没有项目 'p'"), ("NOT_FOUND", "unknown project 'p'")]


def test_what_nobody_translated_and_a_success_stay_as_they_are():
    with speaking("zh"):
        assert in_reader_language("PermissionError: [Errno 13]") == "PermissionError: [Errno 13]"
        assert reply({"ok": True, "status": "ready"}) == {"ok": True, "status": "ready"}


def test_braces_in_a_name_are_kept():
    with speaking("zh"):
        assert in_reader_language("already exists: 'a{0}.txt'") == "已存在：'a{0}.txt'"
