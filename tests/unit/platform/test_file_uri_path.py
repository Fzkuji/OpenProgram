"""The path a ``file://`` URI names, and the callers that take one."""
from __future__ import annotations

import os

import pytest

from openprogram.host._platform.filesystem import file_uri_path


@pytest.mark.parametrize("uri, windows, posix", [
    ("file:///C:/Users/me/my%20report.html", "C:\\Users\\me\\my report.html", "/C:/Users/me/my report.html"),
    ("file:///c%3A/Users/me/proj", "C:\\Users\\me\\proj", "/c:/Users/me/proj"),
    ("file://localhost/C:/p", "C:\\p", "/C:/p"),
    ("file://C:/p", "C:\\p", ""),
    ("file://C:\\Users\\me\\proj", "C:\\Users\\me\\proj", ""),
    ("file://C:\\Users\\me/pic.png", "C:\\Users\\me\\pic.png", ""),
    ("file://server/share/p", "\\\\server\\share\\p", ""),
    ("file:///work/caf%C3%A9", "\\work\\café", "/work/café"),
    ("file:///work/page.html?q=1#part", "\\work\\page.html", "/work/page.html"),
    ("https://example.com/p", "", ""),
    ("file://", "", ""),
])
def test_the_path_of_a_file_uri(uri, windows, posix) -> None:
    assert file_uri_path(uri, True) == windows
    assert file_uri_path(uri, False) == posix


def test_a_page_on_this_computer_opens_by_its_uri(tmp_path, monkeypatch) -> None:
    from openprogram.host import sandbox
    from openprogram.runtime.conversation.surface_context import _local_file_url
    read = []
    monkeypatch.setattr(sandbox, "validate_read_path", lambda path: read.append(path))
    page = tmp_path.resolve() / "page é a.html"
    page.write_text("x", encoding="utf-8")
    assert _local_file_url(page.as_uri() + "#part") == {"ok": True, "url": page.as_uri() + "#part"}
    assert read == [str(page)]


def test_a_workspace_uri_with_escapes_is_a_folder(tmp_path) -> None:
    from openprogram.models.gateway.agents.fasttools.session import as_dir
    folder = tmp_path / "my project"
    folder.mkdir()
    assert as_dir({"uri": folder.as_uri()}) == str(folder)


def test_an_image_is_read_by_its_uri(tmp_path) -> None:
    from types import SimpleNamespace
    from openprogram.models.gateway.mcp.vision import image_source
    picture = tmp_path / "my shot é.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n")
    call = SimpleNamespace(local=True)
    taken = image_source(call, str(picture), "t")
    assert taken.startswith("data:image/png;base64,")
    assert image_source(call, picture.as_uri(), "t") == taken
    # written without the escapes and the third slash
    assert image_source(call, "file://" + str(picture), "t") == taken


def _unescaped(path) -> list[str]:
    """``path`` behind ``file://`` as programs join them, with each separator the system takes."""
    text = str(path)
    if os.name != "nt":
        return ["file://" + text]
    slashes = text.replace("\\", "/")
    return ["file://" + text, "file://" + slashes, "file:///" + slashes, "file://" + "/".join(text.rsplit("\\", 1))]


#: Names whose characters mean something in a URI; Windows allows no ``?`` in one.
_NAMES = ["C#proj", "100%25 done", "a%20b"] + (["what?"] if os.name != "nt" else [])


@pytest.mark.parametrize("name", _NAMES)
def test_a_path_behind_file_without_escapes_is_the_path(tmp_path, name) -> None:
    from types import SimpleNamespace

    from openprogram.models.gateway.agents.fasttools.session import as_dir
    from openprogram.models.gateway.mcp.artifacts import Caller
    from openprogram.models.gateway.mcp.vision import image_source
    folder = tmp_path / name
    folder.mkdir()
    (tmp_path / "C").mkdir()  # what is left of the first name before its "#"
    (tmp_path / "what").mkdir(exist_ok=True)
    picture = folder / f"{name}.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n")
    call = SimpleNamespace(local=True)
    for uri in [*_unescaped(folder), folder.as_uri()]:
        assert as_dir(uri) == str(folder), uri
    for uri in [*_unescaped(picture), picture.as_uri()]:
        assert image_source(call, uri, "t").startswith("data:image/png;base64,"), uri
        assert Caller().read_local(uri, 100) == picture.read_bytes(), uri


def test_a_uri_escaped_but_for_the_hash_is_read_whole(tmp_path) -> None:
    from openprogram.host._platform.filesystem import written_file_uri_path
    folder = tmp_path / "my project#2"
    folder.mkdir()
    (tmp_path / "my project").mkdir()
    # JavaScript's encodeURI leaves "#" as it is.
    assert written_file_uri_path(folder.as_uri().replace("%23", "#")) == str(folder)
    # A fragment behind a file that is there is still a fragment.
    page = folder / "page.html"
    page.write_text("x", encoding="utf-8")
    assert written_file_uri_path(page.as_uri() + "#part") == str(page)
    assert written_file_uri_path(page.as_uri().replace("%23", "#") + "#part") == str(page)
    assert written_file_uri_path("https://example.com/p#part") == ""


def test_no_file_here_is_looked_up_for_a_caller_elsewhere(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.models.gateway.mcp import vision
    monkeypatch.setattr(vision, "written_file_uri_path", lambda uri: pytest.fail("looked up"))
    with pytest.raises(vision.ToolFailed, match="only for an agent on the computer"):
        vision.image_source(SimpleNamespace(local=False), (tmp_path / "a.png").as_uri(), "t")
