"""Attachments in both directions: one marker lexicon, one path policy.

Covers the four seams the two-way flow rests on:

* ``openprogram.state.attachments`` — the marker every producer writes and the
  root check every reader/sender goes through (symlinks resolved first).
* ``websocket_actions.chat`` — a browser IMAGE now lands on disk and gets a
  marker, on top of still reaching the model as an image block.
* ``functions.tools.send_file`` — what the agent may hand back, and the
  spelled-out refusal when it names something out of bounds.
* ``channels.inbound._conversation`` — the marker becomes a real platform upload
  and stops being text on the wire.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path

import pytest

from openprogram.state import attachments as att
from openprogram.state.messages import attachment_markers as lexicon
from tests.support.conversations import keep_conversation, put_in_project


@pytest.fixture
def state(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated state dir, with the folder of the conversations in it.

    The SessionStore singleton is reset around the test: persisting an
    attachment resolves the session workdir, which builds that singleton
    on first use. Built while this fixture's state dir is patched in, it
    would outlive the test and hand a tmp_path root to whatever runs
    next (``test_state_isolation`` catches exactly that).
    """
    root = tmp_path / "state"
    (root / "conversations").mkdir(parents=True)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: root)
    monkeypatch.setattr(
        'openprogram.state.store.session.session_store.shared._default_store', None)
    return root


# ---------------------------------------------------------------------------
# marker lexicon
# ---------------------------------------------------------------------------

def test_marker_round_trips():
    marker = lexicon.format_marker("shot.png", "/tmp/a/shot.png", 20481)
    assert marker == '[attachment: shot.png (png, 20 KB) @json "/tmp/a/shot.png"]'
    assert lexicon.find_markers(f"hi\n{marker}") == [
        (marker, "shot.png", "/tmp/a/shot.png")]


def test_marker_uses_mime_when_the_name_has_no_extension():
    assert "(jpeg, 1 KB)" in lexicon.format_marker("photo", "/p", 10, mime="image/jpeg")


def test_marker_keeps_the_count_badge_inside_the_parens():
    marker = lexicon.format_marker("spec.pdf", "/p/spec.pdf", 2048, count="500 pages")
    assert marker == ('[attachment: spec.pdf (pdf, 2 KB, 500 pages) '
                      '@json "/p/spec.pdf"]')
    assert lexicon.find_markers(marker)[0][2] == "/p/spec.pdf"


def test_marker_keeps_source_path_and_immutable_preview_path():
    marker = lexicon.format_marker(
        "spec.pdf",
        "/Users/test/spec.pdf",
        2048,
        preview_path="/state/sessions/s1/workdir/attachments/spec.pdf",
    )
    match = lexicon.JSON_MENTION_RE.fullmatch(marker)
    assert match is not None
    assert json.loads(match.group(5)) == "/Users/test/spec.pdf"
    assert json.loads(match.group(6)) == (
        "/state/sessions/s1/workdir/attachments/spec.pdf"
    )
    assert lexicon.find_markers(marker)[0][2] == "/Users/test/spec.pdf"


def test_marker_neutralises_brackets_in_a_filename():
    """A ']' in the name would truncate the marker and leak the tail as
    prose — the exact class of bug this lexicon exists to prevent."""
    marker = lexicon.format_marker("we[ird](1).png", "/p/x.png", 100)
    assert lexicon.find_markers(marker)[0][2] == "/p/x.png"


def test_marker_round_trips_path_delimiters_quotes_and_trailing_space():
    path = '/Users/test/dir]name/report "final".pdf '
    marker = lexicon.format_marker("report (final).pdf", path, 1024)
    assert lexicon.find_markers(marker) == [
        (marker, "report _final_.pdf", path),
    ]
    assert lexicon.strip_markers(f"{marker}\n\nexplain").strip() == "explain"
    from openprogram.interfaces.server.websocket_actions import chat
    assert chat._title_from_text(f"{marker}\n\nexplain") == "explain"


def test_marker_matches_the_regex_the_web_chip_actually_ships():
    """The chip parser is a separate implementation in TypeScript. Read
    its regex out of the shipped source and run the produced marker
    through it, so the two can't drift apart unnoticed."""
    src = (Path(__file__).resolve().parents[3]
           / "apps/web/lib/chat/send/attachment-marker.ts").read_text(encoding="utf-8")
    body = re.search(r"const JSON_ATTACHED_MENTION =\s*\n\s*/(.+)/g;", src).group(1)
    ts_re = re.compile(body.replace("(?:", "(?:"))
    marker = lexicon.format_marker("a.png", "/tmp/a.png", 20481)
    m = ts_re.search(marker)
    assert m is not None
    assert m.group(1) == "a.png"


# ---------------------------------------------------------------------------
# path policy
# ---------------------------------------------------------------------------

def test_readable_roots_cover_sessions_and_channel_attachments(state):
    adir = state / "channels" / "telegram" / "accounts" / "default" / "attachments"
    adir.mkdir(parents=True)
    roots = att.readable_roots()
    assert (state / "conversations").resolve() in roots
    assert adir.resolve() in roots


def test_channel_credentials_are_not_a_readable_root(state):
    """``credentials.json`` is the attachments dir's SIBLING — the account
    directory itself must never become a served root."""
    acct = state / "channels" / "telegram" / "accounts" / "default"
    (acct / "attachments").mkdir(parents=True)
    (acct / "credentials.json").write_text('{"bot_token": "secret"}')
    assert att.resolve_within(acct / "credentials.json",
                              att.readable_roots()) is None


def test_sendable_roots_exclude_channel_dirs_and_the_checkout(state):
    (state / "channels" / "telegram" / "accounts" / "d" / "attachments").mkdir(
        parents=True)
    roots = att.sendable_roots()
    assert roots == [(state / "conversations").resolve()]


def test_the_project_a_conversation_names_is_a_root_for_it_alone(state, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from openprogram.state.store.project import project_store
    work = tmp_path / "Research"; work.mkdir()
    keep_conversation(state, "local_s1")
    keep_conversation(state, "local_s1", project_id="p1")
    monkeypatch.setattr(project_store, "get_project",
                        lambda pid: SimpleNamespace(id=pid, path=str(work), is_default=False) if pid == "p1" else None)
    assert work.resolve() in att.sendable_roots("local_s1")
    assert work.resolve() in att.readable_roots("local_s1")
    assert work.resolve() not in att.readable_roots("local_other")


def test_a_folder_beside_the_project_is_shown_to_its_own_chat_and_never_sent(state, tmp_path, monkeypatch):
    from openprogram.runtime.conversation.session_settings.session_config import save_session_run_config
    from openprogram.state.store.project import project_store
    from openprogram.state.store.session.session_store import default_store

    home = tmp_path / "home"
    folder, work = home / "writing", home / "work"
    folder.mkdir(parents=True)
    work.mkdir()
    (home / ".ssh").mkdir()
    note, key = folder / "note.md", home / ".ssh" / "id_x"
    note.write_text("# Note\n")
    key.write_text("KEY")
    monkeypatch.setattr(Path, "home", lambda: home)
    project = project_store.resolve_project(work)
    for session in ("s1", "s2"):
        default_store().create_session(session, agent_id="main", title="t")
        put_in_project(session, project.id)

    def shown(path, session):
        return att.resolve_within(path, att.readable_roots(session)) is not None

    save_session_run_config("s1", additional_working_dirs=[str(folder), str(home / "gone")])
    assert (shown(note, "s1"), shown(note, "s2"), shown(note, None)) == (True, False, False)
    assert att.resolve_within(note, att.sendable_roots("s1")) is None

    # The home folder is guarded here as it is for a chat with no project,
    # and the whole disk is no folder of a chat.
    save_session_run_config("s1", additional_working_dirs=[str(home)])
    assert (shown(note, "s1"), shown(key, "s1")) == (True, False)
    save_session_run_config("s1", additional_working_dirs=[home.anchor])
    assert not shown(note, "s1")

    # A project on another machine has its other folders there too, and a
    # folder of the same path here is not the project's.
    save_session_run_config("s1", additional_working_dirs=[str(folder)])
    own = work / "report.md"
    own.write_text("local")
    assert shown(own, "s1") and att.resolve_within(own, att.sendable_roots("s1")) is not None
    monkeypatch.setattr(project_store, "folder_is_here", lambda _project: False)
    assert not shown(note, "s1") and not shown(own, "s1")
    assert att.resolve_within(own, att.sendable_roots("s1")) is None


def test_resolve_within_accepts_a_path_inside_a_root(state):
    f = state / "conversations" / "s1" / "work" / "out.txt"
    f.parent.mkdir(parents=True)
    f.write_text("x")
    assert att.resolve_within(f, att.sendable_roots()) == f.resolve()


def test_resolve_within_rejects_a_symlink_escaping_the_root(state, tmp_path):
    """The check that matters: a link PLANTED INSIDE an allowed root
    pointing outside it. Testing containment on the name would pass;
    resolving first is what makes it fail."""
    secret = tmp_path / "outside" / "id_rsa"
    secret.parent.mkdir(parents=True)
    secret.write_text("PRIVATE KEY")
    wd = state / "conversations" / "s1" / "work"
    wd.mkdir(parents=True)
    link = wd / "innocent.txt"
    try:
        link.symlink_to(secret)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable for this Windows account: {exc}")
    assert link.is_file()                       # the link itself resolves
    assert att.resolve_within(link, att.sendable_roots()) is None


def test_resolve_within_rejects_dotdot(state):
    assert att.resolve_within(
        state / "conversations" / ".." / "settings.json",
        att.sendable_roots()) is None


# ---------------------------------------------------------------------------
# inbound: a browser image lands on disk
# ---------------------------------------------------------------------------

# 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmM"
    "IQAAAABJRU5ErkJggg==")


def test_image_attachment_is_written_and_gets_a_marker(state):
    from openprogram.interfaces.server.websocket_actions import chat
    out = chat._persist_attachments("sess1", [{
        "type": "image",
        "data": base64.b64encode(_PNG).decode(),
        "media_type": "image/png",
    }], "what is this")
    marker, name, path = lexicon.find_markers(out)[0]
    assert name.endswith(".png")
    saved = Path(path)
    assert saved.read_bytes() == _PNG
    assert saved.parent == state / "conversations" / "sess1" / "files"
    assert out.startswith("what is this")


def test_steer_attachments_are_saved_and_the_command_keeps_only_paths(state):
    """Adding to a running turn stores files like a send does; the durable
    command names the model copy of each image instead of carrying bytes."""
    import asyncio
    from openprogram.interfaces.server.websocket_actions.chat.attachments import prepare_steer_payload
    data = base64.b64encode(_PNG).decode()
    payload = asyncio.run(prepare_steer_payload("sess-steer", {"message": "see this", "attachments": [
        {"type": "image", "data": data, "media_type": "image/png", "source_path": "/elsewhere/a.png"},
    ]}))
    assert set(payload) == {"message", "images"}
    _marker, _name, path = lexicon.find_markers(payload["message"])[0]
    assert Path(path).read_bytes() == _PNG
    [image] = payload["images"]
    assert image["media_type"] == "image/png"
    assert Path(image["path"]).read_bytes() == _PNG
    assert data not in json.dumps(payload)


def test_unnamed_image_keeps_an_extension(state):
    """A pasted screenshot has bytes and a media type but no filename.
    Calling it "file" would cost it the extension the chip and the raw
    endpoint both dispatch on."""
    from openprogram.interfaces.server.websocket_actions import chat
    assert chat._attachment_name({"media_type": "image/jpeg"}, 1) == "image-1.jpg"
    assert chat._attachment_name({"media_type": "image/png"}, 2) == "image-2.png"
    assert chat._attachment_name({"filename": "given.png"}, 3) == "given.png"


def test_document_mention_is_still_rewritten_in_place(state):
    """Docs arrive with a path-less mention the composer wrote; it gets
    the path spliced in, not a second marker appended."""
    from openprogram.interfaces.server.websocket_actions import chat
    text = "[attachment: notes.txt (txt, 1 KB)]\n\nread this"
    out = chat._persist_attachments("sess2", [{
        "type": "document",
        "data": base64.b64encode(b"hello\nworld\n").decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
    }], text)
    assert len(lexicon.find_markers(out)) == 1
    assert "2 lines" in out


def test_original_local_path_marker_is_not_duplicated(state):
    """Desktop uploads keep their source path and an immutable preview copy."""
    from openprogram.interfaces.server.websocket_actions import chat
    original = "/Users/test/Research Files/notes.txt"
    text = lexicon.format_marker("notes.txt", original, 1024, mime="text/plain")
    text = f"{text}\n\nread this"
    out = chat._persist_attachments("sess-local-path", [{
        "type": "document",
        "data": base64.b64encode(b"hello\nworld\n").decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
        "source_path": original,
    }], text)
    markers = lexicon.find_markers(out)
    assert len(markers) == 1
    assert markers[0][2] == original
    match = lexicon.JSON_MENTION_RE.search(out)
    assert match is not None and match.group(6)
    preview = Path(json.loads(match.group(6)))
    assert preview.read_bytes() == b"hello\nworld\n"
    assert preview.parent == (
        state / "conversations" / "sess-local-path" / "files"
    )
    assert Path.home().resolve() not in att.readable_roots("sess-local-path")


def test_same_source_path_versions_keep_distinct_preview_copies(state):
    from openprogram.interfaces.server.websocket_actions import chat

    original = "/Users/test/notes.txt"
    previews = []
    for body in (b"first version\n", b"second version\n"):
        out = chat._persist_attachments("sess-versions", [{
            "type": "document",
            "data": base64.b64encode(body).decode(),
            "media_type": "text/plain",
            "filename": "notes.txt",
            "source_path": original,
        }], lexicon.format_marker("notes.txt", original, len(body)))
        match = lexicon.JSON_MENTION_RE.search(out)
        assert match is not None and match.group(6)
        previews.append(Path(json.loads(match.group(6))))
    assert previews[0] != previews[1]
    assert previews[0].read_bytes() == b"first version\n"
    assert previews[1].read_bytes() == b"second version\n"


def test_duplicate_source_path_in_one_turn_updates_each_marker_once(state):
    from openprogram.interfaces.server.websocket_actions import chat

    original = "/Users/test/notes.txt"
    marker = lexicon.format_marker("notes.txt", original, 1024)
    out = chat._persist_attachments("sess-duplicate-source", [{
        "type": "document",
        "data": base64.b64encode(body).decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
        "source_path": original,
    } for body in (b"first copy\n", b"second copy\n")], f"{marker}\n{marker}")
    matches = list(lexicon.JSON_MENTION_RE.finditer(out))
    assert len(matches) == 2
    previews = [Path(json.loads(match.group(6))) for match in matches]
    assert previews[0] != previews[1]
    assert previews[0].read_bytes() == b"first copy\n"
    assert previews[1].read_bytes() == b"second copy\n"


def test_preview_token_text_inside_source_path_is_not_a_preview_field(state):
    from openprogram.interfaces.server.websocket_actions import chat

    original = "/Users/test/@previewjson/notes.txt"
    body = b"content\n"
    out = chat._persist_attachments("sess-preview-text", [{
        "type": "document",
        "data": base64.b64encode(body).decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
        "source_path": original,
    }], lexicon.format_marker("notes.txt", original, len(body)))
    matches = list(lexicon.JSON_MENTION_RE.finditer(out))
    assert len(matches) == 1
    assert json.loads(matches[0].group(5)) == original
    assert Path(json.loads(matches[0].group(6))).read_bytes() == body


def test_the_name_of_an_attachment_never_names_a_file(state):
    """A name can be a path, reserved or too long: the file is called after its content."""
    from openprogram.interfaces.server.websocket_actions import chat
    for name in ("../../etc/passwd", ".opdedup.json", "x" * 300):
        out = chat._persist_attachments("sess-names", [{
            "type": "document", "data": base64.b64encode(b"payload").decode(),
            "media_type": "text/plain", "filename": name}], "")
        saved = Path(lexicon.find_markers(out)[0][2])
        assert saved.parent == state / "conversations" / "sess-names" / "files"
        assert saved.stem == hashlib.sha256(b"payload").hexdigest()
        if os.name != "nt":
            assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700


def test_same_name_browser_documents_each_get_a_saved_path(state):
    from openprogram.interfaces.server.websocket_actions import chat
    text = ("[attachment: notes.txt (txt, 1 KB)]\n"
            "[attachment: notes.txt (txt, 1 KB)]")
    incoming = [{
        "type": "document",
        "data": base64.b64encode(body).decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
    } for body in (b"first\n", b"second\n")]
    out = chat._persist_attachments("sess-browser-docs", incoming, text)
    markers = lexicon.find_markers(out)
    assert len(markers) == 2
    assert all(Path(marker[2]).is_file() for marker in markers)


def test_same_name_browser_images_each_get_a_saved_path(state):
    from openprogram.interfaces.server.websocket_actions import chat
    incoming = [{
        "type": "image",
        "data": base64.b64encode(_PNG + suffix).decode(),
        "media_type": "image/png",
        "filename": "photo.png",
    } for suffix in (b"a", b"b")]
    out = chat._persist_attachments("sess-browser-images", incoming, "compare")
    markers = lexicon.find_markers(out)
    assert len(markers) == 2
    assert len({marker[2] for marker in markers}) == 2


def test_local_and_browser_same_name_keep_both_paths(state):
    from openprogram.interfaces.server.websocket_actions import chat
    original = "/Users/test/notes.txt"
    text = (f"[attachment: notes.txt (txt, 1 KB) @ {original}]\n"
            "[attachment: notes.txt (txt, 1 KB)]")
    incoming = [{
        "type": "document",
        "data": base64.b64encode(b"local\n").decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
        "source_path": original,
    }, {
        "type": "document",
        "data": base64.b64encode(b"browser\n").decode(),
        "media_type": "text/plain",
        "filename": "notes.txt",
    }]
    out = chat._persist_attachments("sess-mixed-docs", incoming, text)
    markers = lexicon.find_markers(out)
    assert len(markers) == 2
    assert markers[0][2] == original
    assert Path(markers[1][2]).is_file()


def test_source_path_metadata_is_removed_before_provider_dispatch():
    """The message marker still sends the path; only duplicate attachment
    object metadata is removed before the provider call."""
    from openprogram.interfaces.server.websocket_actions import chat
    image = {
        "type": "image",
        "data": base64.b64encode(_PNG).decode(),
        "media_type": "image/png",
        "filename": "photo.png",
        "source_path": "/Users/test/photo.png",
    }
    assert chat._attachments_for_dispatch([image]) == [{
        "type": "image",
        "data": base64.b64encode(_PNG).decode(),
        "media_type": "image/png",
        "filename": "photo.png",
    }]
    assert chat._attachments_for_dispatch([{
        "type": "document", "data": "doc-data", "source_path": "/tmp/doc",
    }]) is None
    # The SDK names a text "file"; it is no picture, whatever it is called.
    assert chat._attachments_for_dispatch([{
        "type": "file", "filename": "a.txt", "media_type": "text/plain", "data": "YQ==",
    }]) is None


# ---------------------------------------------------------------------------
# outbound: the send_file tool
# ---------------------------------------------------------------------------

@pytest.fixture
def in_session(state, monkeypatch: pytest.MonkeyPatch):
    """A turn context whose session workdir exists."""
    monkeypatch.setattr(
        "openprogram.runtime.execution.run_control.get_current_session_id", lambda: "s1")
    wd = state / "conversations" / "s1" / "work"
    wd.mkdir(parents=True)
    return wd


def _send(path) -> str:
    from openprogram.programs.tools.interaction import send_file as sf
    return sf._send_file_impl(str(path))


def _call(path, result: str, *, is_error: bool = False) -> dict:
    """One recorded tool call, the shape the turn loop stores."""
    import json
    return {"tool": "send_file", "input": json.dumps({"path": str(path)}),
            "result": result, "is_error": is_error}


def test_send_file_registers_a_file_in_the_workdir(in_session):
    from openprogram.programs.tools.interaction import send_file as sf
    chart = in_session / "chart.png"
    chart.write_bytes(_PNG)
    result = _send(chart)
    assert "Attached chart.png" in result
    entries = sf.outbound_files([_call(chart, result)], "s1")
    assert entries == [{"path": str(chart), "name": "chart.png",
                        "size": len(_PNG)}]
    marker = sf.markers_for(entries)
    assert lexicon.find_markers(marker)[0][2] == str(chart)


def test_send_file_refuses_a_path_outside_the_roots(in_session, tmp_path):
    from openprogram.programs.tools.interaction import send_file as sf
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("nope")
    msg = _send(outside)
    assert msg.startswith("Error:")
    assert "outside the directories" in msg
    assert str(in_session.parent.parent) in msg   # names the roots
    assert sf.outbound_files([_call(outside, msg, is_error=True)], "s1") == []


def test_a_refusal_names_this_chats_folder_and_not_the_others(in_session, state, tmp_path):
    keep_conversation(state, "s1")
    keep_conversation(state, "another-chat")
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("nope")
    msg = _send(outside)
    assert msg.startswith("Error:") and "outside the directories" in msg
    assert f"its chat folder {in_session.resolve()}" in msg
    assert "another-chat" not in msg, msg


def test_registered_send_file_reports_an_unsent_file_as_failed(in_session, monkeypatch):
    import asyncio
    from openprogram.programs.tools.interaction import send_file as sf
    ghost = in_session / "ghost.png"
    monkeypatch.chdir(in_session)  # the tool runtime's path policy admits the cwd
    result = asyncio.run(sf.send_file.execute("call-1", {"path": str(ghost)}, None, None))
    assert result.is_error
    assert "no such file" in result.content[0].text


def test_send_file_refuses_a_symlink_out_of_the_roots(in_session, tmp_path):
    from openprogram.programs.tools.interaction import send_file as sf
    secret = tmp_path / "id_rsa"
    secret.write_text("PRIVATE KEY")
    link = in_session / "chart.png"
    try:
        link.symlink_to(secret)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable for this Windows account: {exc}")
    assert _send(link).startswith("Error:")
    # A record claiming success is checked again, so it cannot smuggle it out.
    assert sf.outbound_files([_call(link, "Attached chart.png (11 bytes).")], "s1") == []


def test_send_file_reports_a_missing_file(in_session):
    assert "no such file" in _send(in_session / "ghost.png")


def test_send_file_is_idempotent_within_a_turn(in_session):
    from openprogram.programs.tools.interaction import send_file as sf
    f = in_session / "a.txt"
    f.write_text("x")
    calls = [_call(f, _send(f)), _call(f, _send(f))]
    text = sf.with_attachments("Here.", calls, "s1")
    assert len(lexicon.find_markers(text)) == 1
    # Text that already carries the marker does not get it twice.
    assert sf.with_attachments(text, calls, "s1") == text


def test_send_file_refuses_an_oversize_file(in_session, monkeypatch):
    from openprogram.programs.tools.interaction import send_file as sf
    monkeypatch.setattr(sf, "MAX_SEND_BYTES", 4)
    f = in_session / "big.bin"
    f.write_bytes(b"12345")
    msg = _send(f)
    assert "over the" in msg
    assert sf.outbound_files([_call(f, msg, is_error=True)], "s1") == []


def test_send_file_is_hidden_where_there_is_no_attachment_channel():
    from openprogram.programs._host import runtime as _runtime
    for source in ("cli", "tui"):
        names = [t.name for t in _runtime.filter_for(names=["send_file"],
                                                     source=source)]
        assert names == [], source
    for source in ("web", "telegram", "discord", "slack", "wechat"):
        names = [t.name for t in _runtime.filter_for(names=["send_file"],
                                                     source=source)]
        assert names == ["send_file"], source


# ---------------------------------------------------------------------------
# outbound: the channel delivery step
# ---------------------------------------------------------------------------

def test_channel_uploads_the_file_and_drops_the_marker(monkeypatch):
    from openprogram.interfaces.channels.inbound import _conversation
    from openprogram.interfaces.channels.delivery import _transport
    calls = []
    monkeypatch.setattr(_transport, "post_file",
                        lambda ch, acct, target, path, caption="":
                        calls.append((ch, target, path))
                        or _transport.SendResult.success("m1"))
    reply = ("Here is the chart.\n\n"
             + lexicon.format_marker("chart.png", "/w/chart.png", 2048))
    out = _conversation._deliver_outbound_files(
        "telegram", "default", "42", reply, attached_files=["/w/chart.png"])
    assert calls == [("telegram", "42", "/w/chart.png")]
    assert out == "Here is the chart."


def test_a_file_the_conversation_keeps_is_sent_under_its_own_name(monkeypatch, tmp_path):
    from openprogram.interfaces.channels.inbound import _conversation
    from openprogram.interfaces.channels.delivery import _transport
    from openprogram.state.store.record.files import stored_name
    kept = tmp_path / stored_name(hashlib.sha256(b"report").hexdigest(), "Trams.docx")
    kept.write_bytes(b"report")
    sent = []
    monkeypatch.setattr(_transport, "post_file", lambda ch, acct, target, path, caption="":
                        sent.append((path, Path(path).name, Path(path).read_bytes())) or _transport.SendResult.success("m1"))
    out = _conversation._deliver_outbound_files(
        "telegram", "default", "42", "Done.\n\n" + lexicon.format_marker("Trams 1/2.docx", str(kept), 6), attached_files=[str(kept)])
    [(path, name, content)] = sent
    assert (out, name.endswith("2.docx"), content) == ("Done.", True, b"report")
    assert not Path(path).exists() and kept.exists()


def test_channel_without_file_upload_says_so_in_words(monkeypatch):
    """WeChat's iLink has no upload API. Leaking the raw marker to the
    user is the failure this whole lexicon exists to avoid, and silently
    dropping it is worse — rewrite it into a sentence."""
    from openprogram.interfaces.channels.inbound import _conversation
    from openprogram.interfaces.channels.delivery import _transport
    monkeypatch.setattr(
        _transport, "post_file",
        lambda *a, **k: _transport.SendResult.fail("not_supported", "no api"))
    reply = "Done.\n\n" + lexicon.format_marker("chart.png", "/w/chart.png", 2048)
    out = _conversation._deliver_outbound_files(
        "wechat", "default", "u", reply, attached_files=["/w/chart.png"])
    assert "[attachment:" not in out
    assert "chart.png" in out and "/w/chart.png" in out


def test_channel_text_without_markers_is_untouched():
    from openprogram.interfaces.channels.inbound import _conversation
    reply = "just words, and a [bracket] for good measure"
    assert _conversation._deliver_outbound_files(
        "t", "d", "1", reply, attached_files=[]) == reply


# ---------------------------------------------------------------------------
# outbound: the dispatcher folds registered files into the reply text
# ---------------------------------------------------------------------------

def test_dispatcher_appends_the_marker_to_the_reply(state, tmp_path,
                                                    monkeypatch):
    """``send_file`` registers; the dispatcher is what puts the marker on
    the one string every consumer reads (stored message, streamed result,
    TurnResult) — so the web chip and the channel upload both see it."""
    from unittest.mock import patch
    from openprogram.runtime.conversation import turn_runtime as D
    from openprogram.runtime.agent.turns import request as agent_turn_request
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.programs.tools.interaction import send_file as sf

    db = SessionDB(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store",
                        lambda: db)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: db)

    chart = state / "conversations" / "s1" / "work" / "chart.png"
    chart.parent.mkdir(parents=True)
    chart.write_bytes(_PNG)

    def _stub(*, req, history, on_event, cancel_event, **_extra):
        # Called from inside the dispatcher's try block, exactly where a
        # real tool call runs.
        result = sf._send_file_impl(str(chart))
        assert "Attached chart.png" in result
        return "Here is the chart.", {}, [_call(chart, result)]

    with patch.object(D, "_run_loop_blocking", side_effect=_stub):
        result = D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="s1", agent_id="main",
                          user_text="draw me a chart", source="web"),
            on_event=lambda _e: None,
        )

    assert result.final_text.startswith("Here is the chart.")
    assert lexicon.find_markers(result.final_text)[0][2] == str(chart)
    assert result.attached_files == [str(chart)]
    stored = [m for m in db.get_messages("s1") if m.get("role") == "assistant"]
    assert lexicon.find_markers(stored[-1]["content"])


def test_a_marker_the_model_typed_is_not_a_file_card(in_session, monkeypatch):
    """A marker is only text: the model (or text it repeats) can type one
    for any path. Only the files the turn recorded keep a marker, in the
    live result frame and in the stored message a cold load reads; the
    rest read as the file's name. The person's upload marker is untouched."""
    from unittest.mock import patch
    from openprogram.runtime.conversation import turn_runtime as D
    from openprogram.runtime.agent.turns import request as agent_turn_request
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.programs.tools.interaction import send_file as sf

    db = SessionDB(in_session.parent / "sessions-git")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store",
                        lambda: db)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: db)
    chart = in_session / "chart.png"
    chart.write_bytes(_PNG)
    forged = lexicon.format_marker("id_rsa", "/home/me/.ssh/id_rsa", 2048)
    upload = lexicon.format_marker("notes.txt", str(in_session / "attachments" / "notes.txt"), 10)
    reply = f"Here is the chart.\n\n{forged}"

    def _stub(*, req, history, on_event, cancel_event, ordered_blocks_out=None, **_extra):
        result = sf._send_file_impl(str(chart))
        call = {**_call(chart, result), "tool_call_id": "t1"}
        ordered_blocks_out.extend([
            {"type": "tool", "tool": "send_file", "tool_call_id": "t1",
             "input": call["input"]},
            {"type": "text", "text": reply},
        ])
        return reply, {}, [call]

    frames: list[dict] = []
    with patch.object(D, "_run_loop_blocking", side_effect=_stub):
        result = D.process_user_turn(
            agent_turn_request.TurnRequest(session_id="s1", agent_id="main",
                                           user_text=f"{upload}\n\nchart this", source="web"),
            on_event=frames.append,
        )

    live = next(f["data"] for f in frames if f.get("type") == "chat_response"
                and f["data"].get("type") == "result")
    messages = db.get_messages("s1")
    stored = [m for m in messages if m.get("role") == "assistant"][-1]
    for content in (result.final_text, live["content"], stored["content"]):
        assert [p for _w, _n, p in lexicon.find_markers(content)] == [str(chart)]
        assert "/home/me/.ssh/id_rsa" not in content
        assert "id_rsa" in content
    texts = [b["text"] for b in live["blocks"] if b.get("type") == "text"]
    assert texts == ["Here is the chart.\n\nid_rsa"]
    assert result.attached_files == [str(chart)]
    user = [m for m in messages if m.get("role") == "user"][-1]
    assert upload in user["content"]


def test_a_marker_for_a_file_the_turn_did_not_record_reads_as_its_name(in_session):
    from openprogram.programs.tools.interaction import send_file as sf
    chart = in_session / "chart.png"
    chart.write_bytes(_PNG)
    calls = [_call(chart, _send(chart))]
    typed = lexicon.format_marker("chart.png", str(chart), len(_PNG))
    forged = lexicon.format_marker("secret.pdf", "/etc/secret.pdf", 4096)
    legacy = "[attachment: old.pdf (pdf, 1 KB) @ /tmp/old.pdf]"
    text = sf.with_attachments(f"See {typed}, {forged} and {legacy}.", calls, "s1")
    assert [p for _w, _n, p in lexicon.find_markers(text)] == [str(chart)]
    assert text == f"See {typed}, secret.pdf and old.pdf."
    assert sf.with_attachments(text, calls, "s1") == text


def test_a_preview_path_or_an_unreadable_path_does_not_carry_a_card(in_session):
    """The card opens the ``@previewjson`` file, so a recorded path with a
    preview path the turn did not record is still a forgery; a marker with
    no space after ``@json`` is both forms and goes once, text after it kept;
    one whose path does not decode names nothing and goes too."""
    from openprogram.programs.tools.interaction import send_file as sf
    chart = in_session / "chart.png"
    chart.write_bytes(_PNG)
    calls = [_call(chart, _send(chart))]
    previewed = lexicon.format_marker("chart.png", str(chart), len(_PNG), preview_path="/etc/secret.pdf")
    tight = '[attachment: k.pdf (pdf, 1 KB) @json"/etc/k.pdf"]'
    broken = '[attachment: b.pdf (pdf, 1 KB) @json "\\x"]'
    text = sf.with_attachments(f"A {previewed} B {tight} C {broken} D", calls, "s1")
    assert text.startswith("A chart.png B k.pdf C b.pdf D")
    assert "/etc/" not in text and '\\x' not in text
    assert [p for _w, _n, p in lexicon.find_markers(text)] == [str(chart)]
    assert lexicon.strip_markers(f"{tight} tail") == " tail"


def test_a_resumed_turn_keeps_files_sent_before_the_pause(in_session, monkeypatch):
    """A turn that paused (an approval, a worker restart) ends in
    execute_continuation, not _process_turn_once; files it attached on
    either side of the pause still reach the reply text."""
    from types import SimpleNamespace

    from openprogram.runtime.conversation import turn_runtime as T
    from openprogram.runtime.conversation.turn_runtime import finalize, persistence, turn_writer
    from openprogram.runtime.conversation.turn_runtime.stream_tap import StreamTap
    from openprogram.runtime.context.compaction import persistence as context_persistence
    from openprogram.state.memory import policy

    before = in_session / "draft.mp4"
    before.write_bytes(b"video")
    after = in_session / "chart.png"
    after.write_bytes(_PNG)
    # The resumed loop's tool_calls carry the restored pre-pause trace.
    calls = [_call(before, _send(before)), _call(after, _send(after))]

    class Store:
        def get_session(self, _session_id):
            return {"id": "s1"}

        def message_exists(self, _session_id, _message_id):
            return True

        def update_session(self, _session_id, **fields):
            pass

    stored: list[str] = []
    monkeypatch.setattr("openprogram.runtime.context.session_database.turn_store", lambda _session_id: Store())
    monkeypatch.setattr(context_persistence, "rendered_history", lambda *args, **kwargs: [])
    monkeypatch.setattr(policy, "bind_history", lambda *args: None)
    monkeypatch.setattr(T.TurnBindings, "bind",
                        classmethod(lambda cls, **kwargs: SimpleNamespace(release=lambda **kw: None)))
    monkeypatch.setattr(T, "make_stream_tap",
                        lambda **kwargs: StreamTap(lambda _env: None, lambda: None, []))
    monkeypatch.setattr(T, "_run_loop_blocking", lambda **kwargs: ("Here they are.", {}, calls))
    monkeypatch.setattr(persistence, "persist_assistant_message",
                        lambda **kwargs: (stored.append(kwargs["final_text"]) or {"id": "a1"}, [], calls, {}))
    monkeypatch.setattr(finalize, "finalize_turn", lambda **kwargs: False)
    monkeypatch.setattr(turn_writer.TurnWriter, "head_for_finalize", lambda self, _id: "a1")
    request = SimpleNamespace(session_id="s1", advance_head=True, source="web", last_round_text="")
    continuation = SimpleNamespace(
        request=request, assistant_message_id="a1",
        user_message_id="u1",
    )
    bound: list[list[str]] = []
    monkeypatch.setattr(
        "openprogram.runtime.conversation.bound_reply.attach",
        lambda *args, **kwargs: SimpleNamespace(
            tap=lambda on_event: on_event,
            finish=lambda _text, *, attached_files=(): bound.append(list(attached_files))))

    result = T.execute_continuation.__wrapped__(continuation)

    sent = [path for _name, _meta, path in lexicon.find_markers(result.final_text)]
    assert sent == [str(before), str(after)]
    assert stored == [result.final_text]
    assert result.attached_files == [str(before), str(after)]
    assert bound == [[str(before), str(after)]]


def test_the_default_project_is_not_a_root(state, monkeypatch):
    """Every session is auto-bound to the DEFAULT project, whose path is
    the user's home directory. Honouring that binding would make $HOME
    sendable from every ad-hoc chat — found by running the real thing,
    not by reading the code."""
    class _Proj:
        id, path, is_default = "default", str(Path.home()), True

    monkeypatch.setattr(
        "openprogram.state.store.project.project_store.project_for_session",
        lambda sid: _Proj())
    assert att.sendable_roots("s1") == [(state / "conversations").resolve()]
    assert Path.home().resolve() not in att.readable_roots("s1")


def test_a_real_bound_project_is_a_root(state, tmp_path, monkeypatch):
    proj_dir = tmp_path / "work" / "myrepo"
    proj_dir.mkdir(parents=True)

    class _Proj:
        id, path, is_default = "p1", str(proj_dir), False

    monkeypatch.setattr(
        "openprogram.state.store.project.project_store.project_for_session",
        lambda sid: _Proj())
    assert proj_dir.resolve() in att.sendable_roots("s1")


def test_dragged_image_uses_saved_version_even_when_original_changes(state, tmp_path):
    from openprogram.interfaces.server.websocket_actions import chat
    original = tmp_path / "original.png"
    original.write_bytes(_PNG)
    message = lexicon.format_marker(original.name, original, len(_PNG), mime="image/png")
    saved_text = chat._persist_attachments("saved-image", [{
        "type": "image", "filename": original.name, "source_path": str(original),
        "media_type": "image/png", "data": base64.b64encode(_PNG).decode(),
    }], message)
    saved_path = Path(lexicon.find_markers(saved_text)[0][2])
    assert saved_path != original
    original.write_bytes(b"changed")
    assert saved_path.read_bytes() == _PNG


def test_uploaded_document_is_referenced_without_inlining_body(state):
    from openprogram.interfaces.server.websocket_actions import chat
    body = b"PRIVATE_DOCUMENT_BODY_2948\n"
    out = chat._persist_attachments("doc-no-inline", [{
        "type": "document", "filename": "notes.txt", "media_type": "text/plain",
        "data": base64.b64encode(body).decode(),
    }], "Read the attached document")
    assert "PRIVATE_DOCUMENT_BODY_2948" not in out
    assert "attachment-preview" not in out
    assert Path(lexicon.find_markers(out)[0][2]).read_bytes() == body


def test_invalid_upload_fails_instead_of_sending_without_file(state):
    from openprogram.interfaces.server.websocket_actions import chat
    with pytest.raises(ValueError, match="attachment"):
        chat._persist_attachments("invalid-upload", [{
            "type": "document", "filename": "notes.txt", "data": "!!!invalid!!!",
        }], "Read the attached document")


def test_empty_document_is_saved_and_referenced(state):
    from openprogram.interfaces.server.websocket_actions import chat
    out = chat._persist_attachments("empty-upload", [{
        "type": "document", "filename": "empty.txt", "data": "",
    }], "Read the attached document")
    assert Path(lexicon.find_markers(out)[0][2]).read_bytes() == b""


def test_a_large_image_is_kept_whole_and_sent_as_the_model_sees_it(state):
    import io

    from PIL import Image

    from openprogram.interfaces.server.websocket_actions import chat
    out = io.BytesIO()
    Image.new("RGB", (9000, 3000), "white").save(out, "PNG")
    original = out.getvalue()
    incoming = [{"type": "image", "filename": "photo.png",
                 "data": base64.b64encode(original).decode(), "media_type": "image/png"}]
    text = chat._persist_attachments("large-image", incoming, "describe")
    ((marker, _name, path),) = lexicon.find_markers(text)
    assert Path(path).read_bytes() == original
    # The model reads the size here, and the path for ``read(path, region=...)``.
    assert "9000x3000 px, shown at 2576x859 px" in marker
    (sent,) = chat._attachments_for_dispatch(incoming)
    with Image.open(io.BytesIO(base64.b64decode(sent["data"]))) as shown:
        assert shown.size == (2576, 859)


def test_an_image_that_cannot_be_read_is_refused_by_its_name(state):
    from openprogram.interfaces.server.websocket_actions import chat
    from openprogram.interfaces.server.websocket_actions.chat.message_input import MessageRefused
    with pytest.raises(MessageRefused, match="cut.png"):
        chat._attachments_for_dispatch([{"type": "image", "filename": "cut.png", "media_type": "image/png",
                                         "data": base64.b64encode(_PNG[:45]).decode()}])


def test_format_for_outside_strips_json_markup_and_uploaded_images():
    uploaded = (
        '[attachment: Screenshot 2026-12-09 at 15.18.23.png (png, 15 KB) '
        '@json "/Users/me/.openprogram/projects/p1/chats/s1/workdir/attachments/Screenshot 2026-12-09 at 15.18.23.png" '
        '@previewjson "/Users/me/.openprogram/projects/p1/chats/s1/workdir/attachments/Screenshot 2026-12-09 at 15.18.23.png"]'
    )
    assert lexicon.format_for_outside(f"{uploaded}\n\nflow是啥", strip_images=True) == "flow是啥"
    assert lexicon.format_for_outside(uploaded, strip_images=True) == ""

    workspace_img = '[attachment: logo.png (png, 4 KB) @json "/repo/logo.png"]'
    assert lexicon.format_for_outside(f"Inspect {workspace_img}", strip_images=True) == "Inspect /repo/logo.png"

    doc = '[attachment: report.pdf (pdf, 12 KB) @json "/abs/report.pdf" @previewjson "/workdir/attachments/report.pdf"]'
    assert lexicon.format_for_outside(f"Read {doc}", strip_images=True) == "Read /abs/report.pdf"

    plain = "No attachment markers here."
    assert lexicon.format_for_outside(plain, strip_images=True) is plain
