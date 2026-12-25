"""A text that is saved keeps the form of the file: its encoding, byte order mark and line ends, here and on a machine."""
from __future__ import annotations

import asyncio
import codecs
import hashlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openprogram.host._platform.language import speaking
from openprogram.host.machines.remote import ABSENT, ChangedThere, RemoteStat
from openprogram.interfaces.server.websocket_actions.files import remote
from openprogram.interfaces.server.websocket_actions.turn_files import hunk as review
from openprogram.programs._host.runtime import get as get_tool
from openprogram.programs.tools.files import _remote as machine_tools
from openprogram.programs.tools.files._edit_match import plan_edit
from openprogram.state.files import text_encoding
from openprogram.state.store.project import project_store
from openprogram.state.store.project.identity import capture_directory_identity

BODY = "first line\r\nvalue = 1\r\nlast line {}\r\n"
KINDS = {
    "utf-8 lf": BODY.format("é").replace("\r\n", "\n").encode(),
    "utf-8 crlf": BODY.format("é").encode(),
    "crlf script": b"#!/bin/sh\r\n" + BODY.format("é").encode(),
    "no final line end": BODY.format("é").encode().removesuffix(b"\r\n"),
    "utf-8 mark": codecs.BOM_UTF8 + BODY.format("é").encode(),
    "mixed": "one\r\nvalue = 1\ntwo é\r\nthree\n".encode(),
    "utf-16": codecs.BOM_UTF16_LE + BODY.format("é").encode("utf-16-le"),
    "gbk": BODY.format("中文注释说明文字").encode("gbk"),
    "cp1252": BODY.format("café à").encode("cp1252"),
}


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def changed(raw: bytes) -> bytes:
    for encoding in ("utf-8", "utf-16-le"):
        old, new = (f"value = {number}".encode(encoding) for number in (1, 2))
        if old in raw:
            return raw.replace(old, new)
    raise AssertionError(raw)


class Machine:
    """A machine that keeps its files in memory, with the operations of ``RemoteFS``."""

    label = "box"
    machine = SimpleNamespace(id="box", raw={}, shell="ssh", method="ssh", label="box")

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def stat(self, path):
        return RemoteStat(path in self.files, size=len(self.files.get(path, b"")))

    def read_bytes(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write_bytes(self, path, data, mode="", *, expected=None):
        if expected not in (None, digest(self.files[path]) if path in self.files else ABSENT):
            raise ChangedThere(path)
        self.files[path] = data

    def shell(self, _command, timeout=60.0):
        return 0, "1\n", ""


@pytest.fixture(params=["here", "there"])
def place(request, tmp_path, monkeypatch, web_app, as_owner):
    """The file ``f.txt`` of the project ``p1``, on this computer or on a machine."""
    root = tmp_path / "project"
    root.mkdir()
    project = SimpleNamespace(id="p1", path=str(root), location_state="available", is_default=False,
                              **capture_directory_identity(root))
    monkeypatch.setattr(project_store, "get_project", lambda key: project if key == "p1" else None)
    monkeypatch.setattr(project_store, "project_for_session", lambda _session: project)
    monkeypatch.setattr(text_encoding, "reads_simplified_chinese", lambda: False)
    client = TestClient(web_app, raise_server_exceptions=False, **as_owner)
    machine = Machine() if request.param == "there" else None
    file, there = root / "f.txt", remote.Remote(SimpleNamespace(id="p1", path="/p"), machine)
    if machine is not None:
        monkeypatch.setattr(remote, "target", lambda _project: there)

    def put(raw: bytes) -> None:
        file.write_bytes(raw) if machine is None else machine.files.update({"/p/f.txt": raw})

    monkeypatch.setattr(machine_tools, "remote_target", lambda: machine)
    path = str(file) if machine is None else "/p/f.txt"

    def tool(name: str, **arguments) -> str:
        if machine is not None:
            machine_tools.mark_seen(machine.machine, path, machine.files[path])  # As ``read`` does.
        if name == "apply_patch":
            arguments["patch"] = f"*** Begin Patch\n*** Update File: {path}\n{arguments['patch']}\n*** End Patch"
        else:
            arguments["file_path"] = path
        result = asyncio.run(get_tool(name).execute("call", arguments, None, None))
        return "".join(part.text for part in result.content)

    def write(text: str) -> str:
        return tool("write", content=text)

    def document(text: str, revision: str, key: str = "", language: str = "en", form: str = "true"):
        return client.put("/api/documents/content", params={"project_id": "p1", "path": "f.txt"}, content=text.encode(),
                          headers={"X-Baseline-Revision": revision, "Idempotency-Key": key or uuid.uuid4().hex, "X-Document-Text": form, "Accept-Language": language})

    def revert(hunk: dict) -> dict:
        if machine is None:
            return review.revert_review_hunk("s1", str(file), hunk, None)
        return review._reverted(
            lambda: machine.read_bytes("/p/f.txt"),
            lambda raw, revision: remote.replace(there, "f.txt", raw, revision),
            lambda text: (found, {}) if (found := review.reverse_hunk(
                text, hunk["old_lines"], hunk["new_lines"], hunk["new_start"])) is not None else None)

    yield SimpleNamespace(put=put, get=lambda: file.read_bytes() if machine is None else machine.files["/p/f.txt"],
                          write=write, tool=tool, document=document, revert=revert, client=client)
    client.close()


@pytest.mark.parametrize("kind", KINDS)
def test_a_new_text_changes_nothing_but_its_lines(place, monkeypatch, kind):
    monkeypatch.setattr(text_encoding, "_FALLBACK", {"gbk": "cp936", "cp1252": "cp1252"}.get(kind, "utf-8"))
    raw = KINDS[kind]
    place.put(raw)
    shown = place.client.get("/api/documents/content", params={"project_id": "p1", "path": "f.txt", "text": "true"})
    assert shown.headers["X-Document-Encoding"] and shown.headers["X-Document-Revision"] == digest(raw)
    text = shown.content.decode("utf-8").replace("\r\n", "\n").replace("value = 1", "value = 2")

    key = uuid.uuid4().hex
    for _ in range(2):  # An answer that was lost: the same save comes again.
        saved = place.document(text, digest(raw), key)
        assert saved.status_code == 200, saved.text
        assert saved.json()["revision"] == digest(changed(raw)) and place.get() == changed(raw)
    place.put(raw)
    answer = place.write(text)
    assert answer.startswith("Wrote") and ("CRLF" in answer) == (b"\r" in raw), answer
    assert place.get() == changed(raw)


@pytest.mark.parametrize("kind", KINDS)
def test_an_edit_and_a_patch_change_nothing_but_their_line(place, monkeypatch, kind):
    monkeypatch.setattr(text_encoding, "_FALLBACK", {"gbk": "cp936", "cp1252": "cp1252"}.get(kind, "utf-8"))
    for name, arguments, answered in (("edit", {"old_string": "value = 1", "new_string": "value = 2"}, "Edited"),
                                      ("apply_patch", {"patch": "@@\n-value = 1\n+value = 2"}, "Updated")):
        place.put(KINDS[kind])
        answer = place.tool(name, **arguments)
        assert answer.startswith(answered), answer
        assert place.get() == changed(KINDS[kind])


def test_the_canvas_writes_an_svg_without_its_declaration(place):
    svg, declared = "<svg>{}</svg>", '<?xml version="1.0" encoding="{}"?>\n<svg>é</svg>'
    for raw, saved in ((codecs.BOM_UTF16_LE + declared.format("utf-16").encode("utf-16-le"), codecs.BOM_UTF16_LE + svg.format("à").encode("utf-16-le")),
                       (declared.format("iso-8859-1").encode("latin-1"), svg.format("à").encode())):
        place.put(raw)
        assert place.document(svg.format("à"), digest(raw)).status_code == 200
        assert place.get() == saved


def test_a_file_in_an_unknown_encoding(place, monkeypatch):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "utf-8")
    raw = b"caf\xe9 \xff\xfe\n"
    place.put(raw)
    refused = place.document("x\n", digest(raw))
    assert refused.status_code == 422 and refused.json()["error"] == "NOT_IN_ENCODING"
    assert refused.json()["message"] == "The encoding of this file is not known, so the change cannot be saved in it."
    # Another program changed it: that is what the answer says, not the encoding.
    assert place.document("x\n", digest(b"earlier")).status_code == 409
    assert place.get() == raw
    assert "in UTF-8" in place.write("é\n")


@pytest.mark.parametrize("old, new, english, chinese", [
    ("中文", "😀", "The encoding big5 has no code for: 😀 (U+1F600).", "编码 big5 中没有这些字符：😀 (U+1F600)。"),
    # In code page 936 the bytes of these two characters are valid UTF-8.
    ("中文", "学习", "Stored in cp936 (GBK), this text would be read as another one the next time.",
     "以 cp936 (GBK) 存储后，此文本下次会被读成另一段文本。"),
], ids=["a character it lacks", "another text"])
def test_a_refusal_is_in_the_persons_language_in_the_window_and_in_review(place, monkeypatch, old, new, english, chinese):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "cp936")
    start = "# coding: big5\n" if "big5" in english else ""
    raw = f"{start}{old}\n".encode("big5" if start else "cp936")
    place.put(raw)
    hunk = {"old_lines": [new], "new_lines": [old], "new_start": 2 if start else 1}
    for language, said in (("en", english), ("zh", chinese)):
        refused = place.document(f"{start}{new}\n", digest(raw), language=language)
        assert refused.status_code == 422 and refused.json()["message"] == said
        with speaking(language):
            answer = place.revert(hunk)
        assert answer["error_code"] == "NOT_IN_ENCODING" and answer["error"] == said
    assert place.get() == raw


PAGE = '<html>\r\n<meta charset="{}">\n<p>{}</p>\r\n'


@pytest.mark.parametrize("raw, text, saved", [
    (PAGE.format("gb2312", "中文").encode("gbk"), PAGE.format("gb2312", "中文" * 700 + "😀"), PAGE.format("utf-8", "中文" * 700 + "😀")),
    (codecs.BOM_UTF16_LE + '<?xml version="1.0" encoding="utf-16"?>\r\n<a/>\r\n'.encode("utf-16-le"),
     '<?xml version="1.0" encoding="utf-16"?>\n<a>é</a>\n', '<?xml version="1.0" encoding="utf-8"?>\r\n<a>é</a>\r\n'),
    (b"# coding: ascii\rx = 1\r", "# coding: ascii\nx = 'é'\n", "# coding: utf-8\rx = 'é'\r"),
    # A name no codec has, and a character cut off: the encoding is not known.
    (b"# coding: none\r\ncaf\xe9\r\n", "# coding: none\ncafé\n", "# coding: utf-8\r\ncafé\r\n"),
    (codecs.BOM_UTF16_LE + "a\r\nb\r\n".encode("utf-16-le") + b"c", "a\nb\n\ufffd", "a\r\nb\r\n\ufffd"),
], ids=["a page", "utf-16", "lone CR", "unknown", "damaged utf-16"])
def test_a_text_saved_as_utf_8_keeps_the_line_ends_and_declares_utf_8(place, monkeypatch, raw, text, saved):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "utf-8")
    place.put(raw)
    assert place.document(text, digest(b"earlier"), form="utf-8").status_code == 409 and place.get() == raw
    key = uuid.uuid4().hex
    for _ in range(2):  # An answer that was lost: the same save comes again.
        answer = place.document(text, digest(raw), key, form="utf-8")
        assert answer.status_code == 200 and answer.json()["revision"] == digest(saved.encode()), answer.text
        assert place.get() == saved.encode()
    shown = place.client.get("/api/documents/content", params={"project_id": "p1", "path": "f.txt", "text": "true"})
    assert (shown.headers["X-Document-Encoding"], shown.content) == ("utf-8", saved.encode())
    assert "X-Document-Fits" not in shown.headers


def test_a_file_of_unknown_encoding_is_read_in_the_one_a_person_names(place, monkeypatch):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "utf-8")
    text = "第一行 说明\r\n第二行\r\n"
    place.put(text.encode("gbk"))

    def read(**how):
        return place.client.get("/api/documents/content", params={"project_id": "p1", "path": "f.txt", "text": "true", **how})

    shown = read()
    assert shown.headers["X-Document-Encoding"] == "unknown" and "\ufffd" in shown.content.decode()
    fits = shown.headers["X-Document-Fits"].split(",")
    assert "gb18030" in fits and set(fits) <= {"gb18030", "cp950", "cp949", "cp932", "cp1252", "cp1251"}
    read_as = read(encoding="gb18030")
    assert (read_as.content.decode(), read_as.headers["X-Document-Encoding"]) == (text, "unknown")
    assert read(encoding="utf-7").content == shown.content
    assert place.document(read_as.content.decode(), read_as.headers["X-Document-Revision"], form="utf-8").status_code == 200
    assert place.get() == text.encode() and read(encoding="gb18030").headers["X-Document-Encoding"] == "utf-8"


@pytest.mark.parametrize("raw, hunk, after", [    (b"a\nb\r\nc\n", {"old_lines": ["b"], "new_lines": ["b\r"], "new_start": 2}, b"a\nb\nc\n"),
    (b"a\r\nb\r\n", {"old_lines": ["a", "b"], "new_lines": ["a\r", "b\r"], "new_start": 1}, b"a\nb\n"),
    (codecs.BOM_UTF8 + b"a\n", {"old_lines": ["a"], "new_lines": ["\ufeffa"], "new_start": 1}, b"a\n"),
    ("café\nnew\n".encode("cp1252"), {"old_lines": ["café", "à"], "new_lines": ["café", "new"], "new_start": 1},
     "café\nà\n".encode("cp1252")),
], ids=["one line end", "all line ends", "the mark", "cp1252"])
def test_a_reverted_block_is_an_edit_of_the_text_itself(place, monkeypatch, raw, hunk, after):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "cp1252")
    place.put(raw)
    answer = place.revert(hunk)
    assert answer["status"] == "ready", answer
    assert place.get() == after


def test_an_edit_of_two_lines_in_a_file_with_several_line_ends():
    match = plan_edit("a\r\nb\nc\r\n", "a\nb", "A\nnew\nb")
    assert match.new_text == "A\r\nnew\nb\nc\r\n"
