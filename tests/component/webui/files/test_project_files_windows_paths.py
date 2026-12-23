"""The Files panel in a drive root, past Windows' path limit, and with names Windows changes."""
from __future__ import annotations

import asyncio
import codecs
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host._platform import changes
from openprogram.host._platform.filesystem import deep_directory, is_directory_link
from openprogram.interfaces.server.routes.files import document_changes, documents, file_search, upload
from openprogram.interfaces.server.websocket_actions import files as ws_files
from openprogram.interfaces.server.websocket_actions.files import metadata, mutations, shared
from openprogram.state import attachments
from openprogram.runtime.permissions.file_safety import check_path_safety
from openprogram.state.store.project import project_store

windows = pytest.mark.skipif(os.name != "nt", reason="Windows file names")


@pytest.fixture
def project(tmp_path, monkeypatch):
    """``project(folder)`` makes ``folder`` the project ``p1``."""
    def use(folder: Path) -> Path:
        monkeypatch.setattr(project_store, "get_project", lambda project_id: SimpleNamespace(
            id=project_id, path=str(folder), is_default=True, name="p1"))
        return folder
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    return use


def _tree(path: str) -> dict:
    sent = []

    class Socket:
        async def send_text(self, text):
            sent.append(json.loads(text))

    asyncio.run(ws_files.handle_project_file_tree(Socket(), {"project_id": "p1", "path": path}))
    return sent[0]["data"]


def test_the_root_of_a_drive_holds_the_files_below_it(tmp_path, project):
    (tmp_path / "note.txt").write_text("text")
    root = project(Path(tmp_path.anchor))
    relative = tmp_path.relative_to(root).as_posix() + "/note.txt"
    assert shared._resolve("p1", relative) == (os.path.realpath(tmp_path / "note.txt"), None)
    assert shared._resolve_entry("p1", relative)[1] is None
    assert shared._resolve("p1", "") == (str(root), None)
    assert mutations._read_file("p1", relative)["content"] == "text"
    # A write into a whole disk is asked about, whatever the project's folder is.
    assert not check_path_safety(str(tmp_path / "note.txt"), [str(root)])["safe"]


def test_a_neighbouring_folder_and_the_parent_stay_outside(tmp_path, project):
    for name in ("project", "project-other"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.txt").write_text(name)
    root = project(tmp_path / "project")
    for path in ("../project-other/a.txt", "..", "../project-other"):
        assert shared._resolve("p1", path) == (None, "path escapes project root")
    assert not check_path_safety(str(tmp_path / "project-other" / "a.txt"), [str(root)])["safe"]


def test_files_past_the_path_limit_are_listed_read_saved_renamed_and_copied(tmp_path, project):
    root = project(tmp_path / "project")
    folder = "/".join(["nested-folder"] * 20)
    native = deep_directory(root) / folder
    native.mkdir(parents=True)
    (native / "a.txt").write_bytes(b"one")

    assert [entry["name"] for entry in _tree(folder)["entries"]] == ["a.txt"]
    assert metadata.file_info("p1", f"{folder}/a.txt")["size"] == 3
    read = mutations._read_file("p1", f"{folder}/a.txt")
    assert read["content"] == "one"
    saved = mutations._write_file("p1", f"{folder}/a.txt", "two", None, read["revision"])
    assert saved["ok"] and (native / "a.txt").read_bytes() == b"two"
    target, _ = documents.resolve_document("p1", f"{folder}/a.txt")
    assert documents._current_content("p1", f"{folder}/a.txt").body == b"two" and documents.disk_version(target)

    assert mutations._create_entry("p1", f"{folder}/new", "dir") == {"ok": True}
    assert mutations._create_entry("p1", f"{folder}/new/b.txt", "file") == {"ok": True}
    assert mutations._rename_entry("p1", f"{folder}/new/b.txt", f"{folder}/new/c.txt") == {"ok": True}
    assert mutations._rename_entry("p1", f"{folder}/a.txt", f"{folder}/A.txt") == {"ok": True}
    assert mutations._copy_entry("p1", "nested-folder/nested-folder", "copy") == {"ok": True}
    assert (deep_directory(root / "copy").joinpath(*["nested-folder"] * 18, "A.txt")).read_bytes() == b"two"
    assert sorted(os.listdir(native)) == ["A.txt", "new"] and os.listdir(native / "new") == ["c.txt"]

    uploaded, refused = upload._prepare("p1", f"{folder}/drop/d.bin")
    assert refused is None and os.path.isdir(os.path.dirname(uploaded))


@windows
@pytest.mark.parametrize("name", ["note:1.md", "c:note.md", "trail.", "trail ", "NUL"])
def test_a_name_windows_would_change_is_refused(tmp_path, project, name):
    root = project(tmp_path / "project")
    root.mkdir()
    (root / "a.txt").write_text("x")
    for answer in (mutations._create_entry("p1", name, "file"), mutations._create_entry("p1", name, "dir"),
                   mutations._rename_entry("p1", "a.txt", name), mutations._copy_entry("p1", "a.txt", name)):
        assert "invalid file name" in answer["error"]
    target, refused = upload._prepare("p1", f"drop/{name}")
    assert target is None and refused.status_code == 400
    assert os.listdir(root) == ["a.txt"]


@windows
@pytest.mark.parametrize("name", ["note:1.md", "c:note.md", "trail.", "trail ", "folder./a.md", "NUL"])
def test_a_document_is_not_saved_under_a_name_windows_would_change(tmp_path, project, name):
    root = project(tmp_path / "project")
    (root / "folder").mkdir(parents=True)
    (root / "trail").write_bytes(b"another file")
    answer = mutations._write_file("p1", name, "text", None, "absent")
    assert answer.get("error") and "ok" not in answer and answer.get("error_code") in {None, "INVALID_REQUEST"}, answer
    app = FastAPI()
    documents.register(app)
    with TestClient(app) as client:
        put = client.put("/api/documents/content", params={"project_id": "p1", "path": name}, content=b"text",
                         headers={"X-Baseline-Revision": "absent", "Idempotency-Key": "k"})
    assert put.status_code == 400 and "invalid file name" in put.text
    assert sorted(os.listdir(root)) == ["folder", "trail"] and os.listdir(root / "folder") == []
    assert (root / "trail").read_bytes() == b"another file"


@windows
def test_a_device_name_that_is_an_ordinary_entry_works_in_the_project_folder(tmp_path, project):
    """LaTeX projects hold an ``aux`` folder. Windows 11 allows it, Windows 10 does not."""
    root = project(tmp_path / "project")
    root.mkdir()
    if os.path.abspath(root / "aux").startswith("\\\\.\\"):
        pytest.skip("aux is a device in every folder here")
    (root / "aux").mkdir()
    (root / "con").write_text("text", encoding="utf-8")
    assert mutations._read_file("p1", "con")["content"] == "text"
    assert mutations._copy_entry("p1", "con", "aux/con") == {"ok": True}
    target, refused = upload._prepare("p1", "aux/x.txt")
    assert refused is None and os.path.samefile(os.path.dirname(target), root / "aux")
    assert documents.resolve_document("p1", "con")[1] == "con"
    assert mutations._rename_entry("p1", "aux", "prn") == {"ok": True}
    for name in ("con", "prn"):
        assert mutations._delete_entry("p1", name).get("ok"), name
    assert os.listdir(root) == []


def test_utf16_text_is_shown_as_text_and_saved_in_its_encoding(tmp_path, project):
    root = project(tmp_path / "project")
    root.mkdir()
    raw = codecs.BOM_UTF16_LE + "Windows Registry Editor\r\n第二行".encode("utf-16-le")
    (root / "a.reg").write_bytes(raw)
    (root / "data.bin").write_bytes(codecs.BOM_UTF16_LE + b"\x00\xd8\x00\x00" * 8)
    read = mutations._read_file("p1", "a.reg")
    assert read["content"] == "Windows Registry Editor\r\n第二行" and "binary" not in read
    assert mutations._read_file("p1", "data.bin")["binary"] is True
    saved = mutations._write_file("p1", "a.reg", "changed 改", None, read["revision"])
    assert saved["ok"]
    assert (root / "a.reg").read_bytes() == codecs.BOM_UTF16_LE + "changed 改".encode("utf-16-le")


def _ask(handler, **command) -> dict:
    sent = []

    class Socket:
        async def send_text(self, text):
            sent.append(json.loads(text))

    asyncio.run(handler(Socket(), {"project_id": "p1", **command}))
    return sent[0]["data"]


@pytest.fixture
def workspace(tmp_path, project):
    """Two packages of a workspace whose junctions name each other, as npm and pnpm make them."""
    if os.name != "nt":
        pytest.skip("junctions are a Windows link")
    import _winapi

    root = project(tmp_path / "project")
    for name, other in (("a", "b"), ("b", "a")):
        (root / "packages" / name / "node_modules").mkdir(parents=True)
        (root / "packages" / name / "main.py").write_text(name, encoding="utf-8")
    for name, other in (("a", "b"), ("b", "a")):
        _winapi.CreateJunction(str(root / "packages" / other), str(root / "packages" / name / "node_modules" / other))
    _winapi.CreateJunction(str(root / "packages"), str(root / "current"))
    return root


def test_a_search_goes_past_a_junction(workspace):
    answer = _ask(ws_files.handle_project_file_search, path="", query="main")
    assert [row["path"] for row in answer["results"]] == ["packages/a/main.py", "packages/b/main.py"], answer


def test_a_copied_folder_keeps_its_junctions(workspace):
    assert mutations._copy_entry("p1", "packages", "copy") == {"ok": True}
    assert (workspace / "copy" / "b" / "main.py").read_text(encoding="utf-8") == "b"
    link = workspace / "copy" / "a" / "node_modules" / "b"
    assert is_directory_link(link) and os.path.samefile(link, workspace / "copy" / "b")
    (link / "main.py").write_text("changed", encoding="utf-8")
    assert (workspace / "packages" / "b" / "main.py").read_text(encoding="utf-8") == "b"
    assert mutations._copy_entry("p1", "current", "again") == {"ok": True}
    assert is_directory_link(workspace / "again") and os.path.samefile(workspace / "again", workspace / "packages")


def test_a_failed_copy_leaves_nothing(tmp_path, project, monkeypatch):
    root = project(tmp_path / "project")
    (root / "folder").mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (root / "folder" / name).write_text(name, encoding="utf-8")
    copy = shutil.copy2

    def full(source, target, **options):
        if os.fspath(source).endswith("b.txt"):
            Path(target).write_bytes(b"part")
            raise OSError(28, "No space left on device")
        return copy(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", full)
        patch.setattr(shutil.copytree, "__defaults__",
                      tuple(full if value is copy else value for value in shutil.copytree.__defaults__))
        assert "No space left" in mutations._copy_entry("p1", "folder", "copy")["error"]
        assert "No space left" in mutations._copy_entry("p1", "folder/b.txt", "b.txt")["error"]
    assert os.listdir(root) == ["folder"]
    assert mutations._copy_entry("p1", "folder", "copy") == {"ok": True}


def test_a_copy_of_too_many_levels_leaves_nothing(tmp_path, project, monkeypatch):
    root = project(tmp_path / "project")
    (root / "folder").mkdir(parents=True)

    def too_deep(_source, target):
        os.makedirs(os.path.join(target, "folder"))
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(mutations, "copy_tree", too_deep)
    assert "RecursionError" in mutations._copy_entry("p1", "folder", "copy")["error"]
    assert os.listdir(root) == ["folder"]


@windows
def test_a_folder_is_not_copied_into_itself_under_another_spelling(tmp_path, project):
    import _winapi

    root = project(tmp_path / "project")
    (root / "docs" / "sub").mkdir(parents=True)
    _winapi.CreateJunction(str(root / "docs" / "sub"), str(root / "link"))
    for source, target in (("DOCS", "docs/sub/docs"), ("docs", "Docs/SUB/docs"), ("docs", "link/docs")):
        assert "into itself" in mutations._copy_entry("p1", source, target)["error"]
    assert os.listdir(root / "docs" / "sub") == []
    # The junction is an entry of its own: its copy may lie in the folder it leads to.
    assert mutations._copy_entry("p1", "link", "docs/sub/link") == {"ok": True}


@pytest.mark.parametrize("names", [("readme.md", "README.md"), ("docs", "Docs")])
def test_a_rename_that_only_changes_the_case_of_a_name(tmp_path, project, names):
    root = project(tmp_path / "project")
    (root / "docs").mkdir(parents=True)
    (root / "readme.md").write_text("text", encoding="utf-8")
    old, new = names
    answer = _ask(ws_files.handle_project_file_rename, path=old, new_path=new, idempotency_key=f"case-{new}")
    assert answer["status"] == "ready", answer
    assert new in os.listdir(root) and old not in os.listdir(root)
    (root / "other").write_text("other", encoding="utf-8")
    answer = _ask(ws_files.handle_project_file_rename, path=new, new_path="other", idempotency_key=f"taken-{new}")
    assert not answer.get("ok") and (root / "other").read_text(encoding="utf-8") == "other"


@windows
def test_a_file_is_dropped_on_a_drive_without_hard_links(tmp_path, project, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError(22, "Incorrect function", None, 1)

    root = project(tmp_path / "project")
    root.mkdir()
    monkeypatch.setattr(os, "link", refuse)
    app = FastAPI()
    upload.register(app)
    with TestClient(app) as client:
        for status in (200, 409):
            answer = client.post("/api/files/upload", params={"project_id": "p1", "path": "drop/a.bin"},
                                 content=b"%d" % status)
            assert answer.status_code == status, answer.text
    assert os.listdir(root / "drop") == ["a.bin"] and (root / "drop" / "a.bin").read_bytes() == b"200"


def test_the_folders_above_an_open_document_can_be_renamed(tmp_path, project):
    """With the Worker's file events running, as they do beside the App."""
    root = project(tmp_path / "project")
    (root / "docs" / "guide").mkdir(parents=True)
    document = root / "docs" / "guide" / "a.md"
    document.write_text("one", encoding="utf-8")
    if not changes.start_watching():
        pytest.skip("no file events here")
    try:
        with changes.listen(document_changes.TOPIC) as listener:
            key = document_changes.follow(document)
            time.sleep(0.5)  # The watch opens the folder in a thread of its own.
            document.write_text("two, longer", encoding="utf-8")
            assert listener.wait(20) == {f"{document_changes.TOPIC}:{key}"}
            answer = mutations._rename_entry("p1", "docs", "handbook")
        assert answer == {"ok": True} and (root / "handbook" / "guide" / "a.md").is_file()
    finally:
        document_changes._forget_all()
        changes.stop_watching()


@windows
@pytest.mark.parametrize("name", ["a.", "a ", "a...", "a. "])
def test_an_action_on_a_name_does_not_reach_its_neighbour(tmp_path, project, monkeypatch, name):
    """Git Bash and WSL can make ``a.`` beside ``a``; Windows opens ``a`` for both."""
    root = project(tmp_path / "project")
    (root / "a").mkdir(parents=True)
    (root / "a" / "kept.txt").write_bytes(b"kept")
    (root / "b.txt").write_bytes(b"b")
    exact = "\\\\?\\" + str(root / "a") + name[1:]
    os.mkdir(exact)
    try:
        listed = sorted(entry["name"] for entry in _tree("")["entries"])
        assert listed == sorted(["a", name, "b.txt"])
        before = {entry: os.stat(root / entry).st_mtime_ns for entry in ("a", "b.txt")}
        answers = [
            _ask(ws_files.handle_project_file_delete, path=name, idempotency_key="delete"),
            _ask(ws_files.handle_project_file_delete, path=f"{name}/kept.txt"),
            _ask(ws_files.handle_project_file_rename, path=name, new_path="c", idempotency_key="rename"),
            _ask(ws_files.handle_project_file_rename, path=f"{name}/kept.txt", new_path="c.txt"),
            _ask(ws_files.handle_project_file_rename, path="b.txt", new_path=f"{name}/b.txt"),
            _ask(ws_files.handle_project_file_copy, path=name, new_path="c"),
            _ask(ws_files.handle_project_file_copy, path="b.txt", new_path=f"{name}/b.txt"),
            _ask(ws_files.handle_project_file_create, path=f"{name}/new.txt", kind="file"),
            _ask(ws_files.handle_project_file_read, path=f"{name}/kept.txt"),
            _ask(ws_files.handle_project_file_write, path=f"{name}/kept.txt", content="changed"),
        ]
        for answer in answers:
            assert "invalid file name" in answer["error"] and answer["error_code"] == "INVALID_REQUEST", answer
        assert "invalid file name" in mutations._reveal_entry("p1", name)["error"]
        assert upload._prepare("p1", f"{name}/new.txt")[1].status_code == 400

        monkeypatch.setattr(file_search, "_resolve_root", lambda *_args: root)
        monkeypatch.setattr(attachments, "readable_roots", lambda _session: [root])
        app = FastAPI()
        file_search.register(app)
        with TestClient(app) as client:
            for route, path in (("file-read", f"{name}/kept.txt"), ("file-resolve", f"{name}/kept.txt"),
                                ("file-read", str(root / "a") + f"{name[1:]}\\kept.txt"),
                                ("file-raw", str(root / "a") + f"{name[1:]}\\kept.txt")):
                assert client.get(f"/api/{route}", params={"path": path}).status_code in {400, 403}, (route, path)
            assert client.get("/api/file-read", params={"path": "a/kept.txt"}).json()["content"] == "kept"

        assert (root / "a" / "kept.txt").read_bytes() == b"kept" and os.listdir(root / "a") == ["kept.txt"]
        assert before == {entry: os.stat(root / entry).st_mtime_ns for entry in ("a", "b.txt")}
        assert sorted(os.listdir(root)) == sorted(["a", name, "b.txt"]) and os.listdir(exact) == []
    finally:
        os.rmdir(exact)
