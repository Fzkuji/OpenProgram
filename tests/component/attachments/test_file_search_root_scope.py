"""/api/file-{search,read,resolve} — ``?root=`` may not escape the project.

The containment check in these routes compares ``target`` against the
root the *caller* supplied, so honouring an arbitrary ``root`` made it
vacuous: ``?root=/etc&path=passwd`` read /etc/passwd. ``_resolve_root``
now rejects roots outside the allowed set.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.state import attachments
from openprogram.state.messages import attachment_markers as lexicon
from openprogram.state.store.record import close_all
from openprogram.state.store.record.record import record_at
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import keep_conversation


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A fake project root with one file, made the default root."""
    root = tmp_path / "proj"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "hello.txt").write_text("hi there", encoding="utf-8")
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(root))
    return root


@pytest.fixture
def client(project):
    from openprogram.interfaces.server.routes.files import file_search
    app = FastAPI()
    file_search.register(app)
    return TestClient(app)


def test_read_without_root_uses_project_root(client):
    r = client.get("/api/file-read", params={"path": "sub/hello.txt"})
    assert r.status_code == 200
    assert r.json()["content"] == "hi there"


def test_read_with_explicit_root_inside_project_works(client, project):
    """The composer legitimately passes a workdir under the root."""
    r = client.get("/api/file-read", params={
        "path": "hello.txt", "root": str(project / "sub"),
    })
    assert r.status_code == 200
    assert r.json()["content"] == "hi there"


def test_read_rejects_arbitrary_root(client):
    r = client.get("/api/file-read", params={"root": "/etc", "path": "passwd"})
    assert r.status_code == 400
    assert "not allowed" in r.json()["detail"]


def test_resolve_rejects_arbitrary_root(client):
    r = client.get("/api/file-resolve", params={"root": "/etc", "path": "passwd"})
    assert r.status_code == 400


def test_search_rejects_arbitrary_root(client):
    r = client.get("/api/file-search", params={"root": "/etc", "q": "passwd"})
    assert r.status_code == 400


def test_read_still_rejects_dotdot_escape(client):
    r = client.get("/api/file-read", params={"path": "../../../../etc/passwd"})
    assert r.status_code == 400
    assert "escapes root" in r.json()["detail"]


# --- /api/file-raw + absolute-path /api/file-read -------------------------
#
# The chat's attachment viewer asks for bytes by ABSOLUTE path, because
# attachments live in the session workdir or a channel's inbound
# directory, not under a project id. The containment check moves to
# ``attachments.readable_roots()``; everything else about the response
# mirrors ``/files/raw``.

def test_raw_serves_a_file_inside_an_allowed_root(client, project):
    img = project / "sub" / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nBODY")
    r = client.get("/api/file-raw", params={"path": str(img)})
    assert r.status_code == 200
    assert r.content == b"\x89PNG\r\n\x1a\nBODY"
    assert r.headers["content-type"].startswith("image/png")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_raw_refuses_a_path_outside_every_root(client, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    assert client.get("/api/file-raw",
                      params={"path": str(outside)}).status_code == 403


def test_file_raw_streams_video_with_its_type_and_ranges(client, project):
    # A reply plays sent video in place: <video> needs the real type, and
    # seeking needs Range requests.
    clip = project / "sub" / "cut.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"0123456789")
    r = client.get("/api/file-raw", params={"path": str(clip)})
    assert r.headers["content-type"].startswith("video/mp4")
    assert r.headers["x-content-type-options"] == "nosniff"
    part = client.get("/api/file-raw", params={"path": str(clip)},
                      headers={"Range": "bytes=2-5"})
    assert part.status_code == 206
    assert part.content == b"2345"


def test_attachment_routes_keep_allowed_missing_file_404(client, project):
    missing = project / "sub" / "missing.png"
    assert client.get("/api/file-raw", params={"path": str(missing)}).status_code == 404
    assert client.get("/api/file-read", params={"path": str(missing)}).status_code == 404


def test_existing_legacy_path_falls_back_without_canonical(project, monkeypatch):
    legacy = project / ".openprogram" / "sessions" / "s1" / "workdir" / "attachments" / "old.txt"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("source", encoding="utf-8")
    monkeypatch.setattr(attachments, "_session_repo_candidates", lambda _sid: [])
    assert attachments.resolve_session_attachment(
        legacy, "s1", [project], allow_missing=False,
    ) == legacy.resolve()


@pytest.mark.skipif(os.name != "nt", reason="Windows file names")
def test_a_moved_attachment_is_found_by_its_own_name_only(tmp_path, monkeypatch):
    repo = tmp_path / "chats" / "s1"
    for folder in ("workdir/attachments", "media"):
        (repo / folder).mkdir(parents=True)
        (repo / folder / "a.txt").write_text("kept", encoding="utf-8")
    monkeypatch.setattr(attachments, "_session_repo_candidates", lambda _sid: [repo])
    old = tmp_path / "old"
    for folder, kept in ((old / ".openprogram" / "sessions" / "s1" / "workdir" / "attachments", "workdir/attachments"),
                         (old / "chats" / "s1" / "media", "media")):
        for name, found in (("a.txt", (repo / kept / "a.txt").resolve()), ("a.txt.", None), ("a.txt ", None),
                            ("a.txt::$DATA", None)):
            path = f"{folder}\\{name}"
            assert attachments.resolve_session_attachment(path, "s1", [tmp_path], allow_missing=True) == found, path


def test_raw_refuses_a_symlink_pointing_out_of_the_root(client, project, tmp_path):
    secret = tmp_path / "id_rsa"
    secret.write_text("PRIVATE KEY")
    link = project / "sub" / "innocent.png"
    link.symlink_to(secret)
    assert client.get("/api/file-raw",
                      params={"path": str(link)}).status_code == 403


def test_read_accepts_an_absolute_path_inside_a_root(client, project):
    f = project / "sub" / "hello.txt"
    r = client.get("/api/file-read", params={"path": str(f)})
    assert r.status_code == 200
    assert r.json()["content"] == "hi there"


def test_read_refuses_an_absolute_path_outside_every_root(client, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    assert client.get("/api/file-read",
                      params={"path": str(outside)}).status_code == 403


def test_read_reports_binary_so_the_viewer_shows_a_download_card(client, project):
    blob = project / "sub" / "x.bin"
    blob.write_bytes(b"\x00\x01\x02binary")
    assert client.get("/api/file-read",
                      params={"path": str(blob)}).json()["binary"] is True


def test_raw_finds_an_attachment_a_message_names_in_its_former_folder(tmp_path, monkeypatch):
    """A message keeps the path it was written with; the file is in the conversation's folder now."""
    project = tmp_path / "project"
    state = tmp_path / "state"
    old_attachment = project / ".openprogram" / "sessions" / "s1" / "workdir" / "attachments" / "report.txt"
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(project))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    dest = keep_conversation(state, "s1")
    SessionStore(state / "projects").append_message("s1", {"id": "u1", "role": "user", "content": lexicon.format_marker(
        "report.txt", old_attachment, len(b"legacy"), mime="text/plain")})
    with record_at(dest).write() as w:      # as the converter leaves it
        [(node,)] = w.sql("SELECT n FROM node WHERE id='u1'").fetchall()
        current_attachment = dest / "files" / w.file(
            node, b"legacy", name="report.txt", attrs={"use": "attachment", "path": str(old_attachment)})

    # A stale source copy may still exist. The public route
    # must prefer the canonical session attachment rather than serving it.
    old_attachment.parent.mkdir(parents=True, exist_ok=True)
    old_attachment.write_bytes(b"stale-source")

    app = FastAPI()
    from openprogram.interfaces.server.routes.files import file_search
    file_search.register(app)
    client = TestClient(app)
    response = client.get("/api/file-raw", params={
        "path": str(old_attachment), "session_id": "s1",
    })
    assert response.status_code == 200
    assert response.content == b"legacy"

    # The read tool takes the path as given while it is there.
    old_attachment.unlink()
    import asyncio
    from openprogram.runtime.execution.run_control import (
        reset_current_session_id,
        set_current_session_id,
    )
    from openprogram.programs.tools.files.read import read
    from openprogram.host import sandbox
    token = set_current_session_id("s1")
    try:
        read_result = asyncio.run(read.execute(
            "migration-read", {"file_path": str(old_attachment)}, None, None,
        ))
        read_text = "\n".join(
            block.text for block in (read_result.content or [])
            if getattr(block, "text", None) is not None
        )
        assert "legacy" in read_text
        monkeypatch.setattr(sandbox, "validate_read_path", lambda _path: "blocked")
        denied_result = asyncio.run(read.execute(
            "migration-read-denied", {"file_path": str(old_attachment)}, None, None,
        ))
        denied_text = "\n".join(
            block.text for block in (denied_result.content or [])
            if getattr(block, "text", None) is not None
        )
        assert denied_text.startswith("[blocked by sandbox]") and "blocked" in denied_text
    finally:
        reset_current_session_id(token)

    wrong_session = client.get("/api/file-raw", params={
        "path": str(old_attachment), "session_id": "other",
    })
    assert wrong_session.status_code == 403
    wrong_session_traversal = client.get("/api/file-raw", params={
        "path": str(old_attachment.parent / ".." / "attachments" / "report.txt"),
        "session_id": "other",
    })
    assert wrong_session_traversal.status_code == 403

    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"private")
    link = current_attachment.parent / "link.pdf"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    escaped = client.get("/api/file-raw", params={
        "path": str(link),
        "session_id": "s1",
    })
    assert escaped.status_code == 403

    root_outside = tmp_path / "outside-attachments"
    root_outside.mkdir()
    (root_outside / current_attachment.name).write_bytes(b"private-root")
    shutil.rmtree(current_attachment.parent)
    try:
        current_attachment.parent.symlink_to(root_outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    escaped_root = client.get("/api/file-raw", params={
        "path": str(old_attachment), "session_id": "s1",
    })
    assert escaped_root.status_code == 403


# --- @ mentions resolve in the chat's working directory --------------------

def test_search_and_resolve_use_the_chats_working_directory(client, tmp_path, monkeypatch):
    """A chat's ``@`` mentions name files where its agent works, not files
    of the OpenProgram checkout the worker runs from."""
    chat_dir = tmp_path / "work"
    (chat_dir / "src").mkdir(parents=True)
    (chat_dir / "src" / "main.py").write_text("print(1)", encoding="utf-8")
    from openprogram.runtime.conversation.session_settings import workdir
    monkeypatch.setattr(
        workdir, "runtime_location_for",
        lambda sid, use_context=True: {"workdir": str(chat_dir) if sid == "s1" else None},
    )
    monkeypatch.setattr(workdir, "session_workdir_for", lambda _sid: None)

    found = client.get("/api/file-search", params={"q": "main", "session_id": "s1"}).json()
    assert found["root"] == str(chat_dir.resolve())
    assert [m["path"] for m in found["matches"]] == ["src/main.py"]

    resolved = client.get("/api/file-resolve", params={"path": "src/main.py", "session_id": "s1"})
    assert resolved.status_code == 200
    assert resolved.json()["path"] == str((chat_dir / "src" / "main.py").resolve())
    escaped = client.get("/api/file-resolve", params={"path": "../outside.txt", "session_id": "s1"})
    assert escaped.status_code == 400


def test_a_chat_not_created_yet_searches_its_picked_project(client, tmp_path, monkeypatch):
    picked = tmp_path / "picked"
    picked.mkdir()
    (picked / "notes.md").write_text("n", encoding="utf-8")
    from types import SimpleNamespace
    from openprogram.state.store.project import project_store
    monkeypatch.setattr(
        project_store, "get_project",
        lambda pid: SimpleNamespace(path=str(picked)) if pid == "p1" else None,
    )
    found = client.get("/api/file-search", params={
        "q": "notes", "session_id": "local_draft", "project_id": "p1",
    }).json()
    assert found["root"] == str(picked.resolve())
    assert [m["path"] for m in found["matches"]] == ["notes.md"]


def test_no_chat_keeps_the_default_root(client, project):
    found = client.get("/api/file-search", params={"q": "hello"}).json()
    assert found["root"] == str(project.resolve())


def test_a_path_is_found_as_it_is_written_on_windows_and_from_the_folder(client):
    for query in ("sub\\hel", "./sub/hel", ".\\sub\\", "SUB/"):
        found = client.get("/api/file-search", params={"q": query}).json()
        assert "sub/hello.txt" in [match["path"] for match in found["matches"]], query
        assert "incomplete" not in found


def test_the_letters_typed_while_a_folder_is_read_do_not_read_it_again(client, monkeypatch):
    from openprogram.interfaces.server.routes.files import file_search
    reads = []
    list_folder = file_search._list_folder

    def slow(folder, max_scan):
        reads.append(folder)
        time.sleep(0.2)
        return list_folder(folder, max_scan)

    monkeypatch.setattr(file_search, "_list_folder", slow)
    monkeypatch.setattr(file_search, "_listings", {})
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(
            lambda query: client.get("/api/file-search", params={"q": query}).json(), ("h", "he", "hel", "zz")))
    assert len(reads) == 1
    assert [len(answer["matches"]) for answer in answers] == [1, 1, 1, 0]
    # A listing does not stay: a file written since is found.
    monkeypatch.setattr(file_search, "_listings", {key: (0.0, kept) for key, (_, kept) in file_search._listings.items()})
    (reads[0] / "zz.txt").write_text("new")
    assert client.get("/api/file-search", params={"q": "zz"}).json()["matches"] == [{"path": "zz.txt", "is_dir": False}]


def test_a_listing_leaves_the_memory_when_its_time_is_over(client, monkeypatch):
    from openprogram.interfaces.server.routes.files import file_search
    monkeypatch.setattr(file_search, "_LISTING_KEPT_SECONDS", 0.05)
    monkeypatch.setattr(file_search, "_listings", {})
    monkeypatch.setattr(file_search, "_listing_locks", {})
    assert client.get("/api/file-search", params={"q": "hel"}).json()["matches"]
    until = time.monotonic() + 10
    while (file_search._listings or file_search._listing_locks) and time.monotonic() < until:
        time.sleep(0.02)
    assert file_search._listings == {} and file_search._listing_locks == {}


@pytest.mark.parametrize("program", ["rg", None])
def test_a_folder_that_is_not_listed_whole_says_so(client, project, monkeypatch, program):
    from openprogram.host._platform import ripgrep
    from openprogram.interfaces.server.routes.files import file_search
    from openprogram.state.files import search_scope
    if program and not ripgrep.ripgrep():
        pytest.skip("ripgrep is not installed")
    if program is None:
        monkeypatch.setattr(ripgrep, "ripgrep", lambda: None)
    (project / "a.txt").write_text("")
    monkeypatch.setattr(file_search, "_listings", {})
    found = client.get("/api/file-search", params={"q": "", "max_scan": 1}).json()
    assert found["incomplete"] == "LIMIT_EXCEEDED" and len(found["matches"]) >= 1

    def slow(self, *_):
        raise search_scope.SearchTimeout(["sub/hello.txt"])

    monkeypatch.setattr(search_scope.SearchScope, "rg_files", slow)
    found = client.get("/api/file-search", params={"q": "hello"}).json()
    # What was listed until then is offered.
    assert found["incomplete"] == "TIMEOUT" and [match["path"] for match in found["matches"]] == ["sub/hello.txt"]


def test_a_machine_that_cannot_be_reached_is_named(client, monkeypatch):
    from openprogram.host.machines.remote import RefusedFS
    from openprogram.interfaces.server.routes.files import file_search
    from openprogram.interfaces.server.websocket_actions.files import remote
    project = type("Project", (), {"path": "/srv/app", "name": "app", "id": "p1"})()
    monkeypatch.setattr(file_search, "_remote_project", lambda *_: remote.Remote(project, RefusedFS("machine box is off")))
    found = client.get("/api/file-search", params={"q": "a", "project_id": "p1"}).json()
    assert found == {"root": "/srv/app", "matches": [], "incomplete": "UNREACHABLE", "detail": "machine box is off"}


# --- /api/file-paths: which paths in a reply name an openable file ---------

def test_file_paths_answers_each_path_in_one_request(client, project, tmp_path, monkeypatch):
    """A reply's paths are checked in one request: absolute and
    chat-relative paths come back under ``files`` for regular files and
    ``folders`` for directories; missing paths and paths outside every root
    come back null in both."""
    deck = project / "sub" / "plan.pptx"
    deck.write_bytes(b"PK")
    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    outside_dir = tmp_path / "secret-dir"
    outside_dir.mkdir()
    from openprogram.runtime.conversation.session_settings import workdir
    monkeypatch.setattr(
        workdir, "runtime_location_for",
        lambda sid, use_context=True: {"workdir": str(project) if sid == "s1" else None},
    )
    monkeypatch.setattr(workdir, "session_workdir_for", lambda _sid: None)
    asked = [
        str(deck), "sub/hello.txt", "sub/hello.txt/", "sub", "sub/",
        "sub/missing.pdf", str(outside), str(outside_dir), "../secret.txt",
    ]
    r = client.get("/api/file-paths", params={"path": asked, "session_id": "s1"})
    assert r.status_code == 200
    body = r.json()
    assert body["files"] == {
        str(deck): str(deck.resolve()),
        "sub/hello.txt": str((project / "sub" / "hello.txt").resolve()),
        "sub/hello.txt/": None,
        "sub": None,
        "sub/": None,
        "sub/missing.pdf": None,
        str(outside): None,
        str(outside_dir): None,
        "../secret.txt": None,
    }
    assert body["folders"] == {
        str(deck): None,
        "sub/hello.txt": None,
        "sub/hello.txt/": None,
        "sub": str((project / "sub").resolve()),
        "sub/": str((project / "sub").resolve()),
        "sub/missing.pdf": None,
        str(outside): None,
        str(outside_dir): None,
        "../secret.txt": None,
    }


def test_file_paths_without_a_chat_checks_absolute_paths_only(client, project):
    r = client.get("/api/file-paths", params={"path": [str(project / "sub" / "hello.txt"), "sub/hello.txt"]})
    assert r.json()["files"] == {
        str(project / "sub" / "hello.txt"): str((project / "sub" / "hello.txt").resolve()),
        "sub/hello.txt": None,
    }


# --- many projects ----------------------------------------------------------


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    """The folder of one conversation, beside 150 projects."""
    state = tmp_path / "state"
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    folder = keep_conversation(state, "local_s")
    for number in range(150):
        (state / "projects" / f"p{number:03}").mkdir(parents=True)
    return folder


def test_the_path_check_does_not_resolve_every_projects_folder(conversation, monkeypatch):
    from openprogram.interfaces.server.routes.files import file_search

    monkeypatch.setattr(file_search, "_chat_root", lambda *_: conversation)
    kept = [conversation / f"f{number}.txt" for number in range(60)]
    for path in kept[:30]:
        path.write_text("x", encoding="utf-8")
    counted = {"resolve": 0, "is_relative_to": 0}
    for name in counted:
        plain = getattr(attachments.Path, name)

        def count(self, *args, _name=name, _plain=plain, **kwargs):
            counted[_name] += 1
            return _plain(self, *args, **kwargs)
        monkeypatch.setattr(attachments.Path, name, count)
    found = file_search._existing_files([str(path) for path in kept], "local_s")
    assert [path for path in found.values() if path] == [str(path.resolve()) for path in kept[:30]]
    # One for each path, and a few for the folders of the conversation.
    assert counted["resolve"] < 60 + 90 and counted["is_relative_to"] < 60


def test_a_link_leads_out_of_the_folder_of_conversations(conversation, tmp_path):
    roots = attachments._chats_roots(tmp_path / "state")
    assert roots == [conversation.parent.resolve()]
    secret = tmp_path / "secret.txt"
    secret.write_text("x", encoding="utf-8")
    (conversation / "s").symlink_to(secret)
    assert attachments.resolve_within(conversation / "s", roots) is None


def test_a_conversation_is_found_only_where_conversations_are_kept(conversation, tmp_path):
    assert attachments._session_repo_candidates("local_s") == [conversation.resolve()]
    assert attachments._session_repo_candidates("../local_s") == []
    # A folder outside does not count, whatever leads to it.
    close_all()     # Windows moves no folder with an open file
    shutil.move(conversation, tmp_path / "elsewhere")
    assert attachments._session_repo_candidates("local_s") == []
    conversation.symlink_to(tmp_path / "elsewhere")
    assert attachments._session_repo_candidates("local_s") == []


def test_a_plain_root_admits_what_a_guarded_one_refuses(tmp_path):
    key = tmp_path / "home" / "work" / "id_rsa"
    key.parent.mkdir(parents=True)
    key.write_text("x", encoding="utf-8")
    home, work = attachments.WorkdirRoot((tmp_path / "home").resolve()), key.parent.resolve()
    assert attachments.resolve_within(key, [home]) is None
    assert attachments.resolve_within(key, [home, work]) == key.resolve()
    note = key.with_name("note.txt")
    assert attachments.resolve_within(note, [home]) == note.resolve()
