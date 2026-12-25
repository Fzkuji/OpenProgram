"""A refused file action keeps its code and says its reason in the reader's language."""
from __future__ import annotations

import asyncio
import json

import pytest

from openprogram.host._platform.language import speaking
from openprogram.interfaces.server.websocket_actions.files import websocket
from openprogram.interfaces.server.websocket_actions.files.query import _query_error
from openprogram.interfaces.server.websocket_actions.files.reasons import in_reader_language, reply
from openprogram.interfaces.server.websocket_actions.files.shared import (
    _normalise_file_result, _normalise_mutation_result,
)


@pytest.mark.parametrize(("error", "code", "status", "chinese"), [
    ("already exists: 'a.txt'", "CONFLICT", "conflict", "已存在：'a.txt'"),
    ("does not exist: 'a.txt'", "NOT_FOUND", "error", "不存在：'a.txt'"),
    ("parent directory does not exist for 'b/a.txt'", "NOT_FOUND", "error", "'b/a.txt' 的上级文件夹不存在"),
    ("path escapes project root", "INVALID_REQUEST", "error", "路径超出了项目的根文件夹"),
    ("invalid destination: a folder cannot be copied into itself", "INVALID_REQUEST", "error",
     "目标无效：不能把文件夹复制到它自身之中"),
])
def test_the_code_is_the_same_in_both_languages(error, code, status, chinese):
    for language, said in (("en", error), ("zh", chinese)):
        with speaking(language):
            answer = reply(_normalise_mutation_result({"error": error}))
            # A repeated request gets the kept result, classified once more.
            again = reply(_normalise_mutation_result(_normalise_mutation_result({"error": error})))
        assert (answer["error_code"], answer["status"], answer["error"]) == (code, status, said)
        assert again == answer


def test_a_read_a_listing_and_a_name_windows_changes():
    with speaking("zh"):
        assert reply(_normalise_file_result({"error": "unknown project 'p'"}))["error"] == "没有项目 'p'"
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
