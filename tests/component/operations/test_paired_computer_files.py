"""``write``, ``edit`` and ``apply_patch`` on a paired computer: it decodes, compares and encodes the file it has."""
from __future__ import annotations

import os

import pytest

from openprogram.host.backend import mesh
from openprogram.operations.mesh import remote_ops
from openprogram.operations.mesh.continuity import get_mesh_continuity_hub, reset_mesh_continuity_hub
from openprogram.programs.tools.files import _remote
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.mesh_state import MeshStateStore
from openprogram.state.store.session.session_store import SessionStore
from tests.component.host.machine_stand_in import use_tool
from tests.component.host.test_machine_changes import _texts, _turn

ROOT = "mesh://peer/p"


@pytest.fixture
def peer(tmp_path, monkeypatch):
    """A paired computer asked without a network, answering as its route does."""
    monkeypatch.setattr(remote_ops, "_audit_event", lambda **kwargs: None)
    reset_mesh_continuity_hub()
    folder = tmp_path / "project"
    folder.mkdir()
    store = MeshStateStore(tmp_path / "mesh.sqlite")
    store.upsert_projects(store.get_identity().node_id, [{"project_id": "p", "name": "P", "workdir": str(folder)}])
    statuses = {PermissionError: 403, FileNotFoundError: 404, ValueError: 400}

    class Backend(mesh.MeshExecutionBackend):
        def _request_json(self, method, path, body=None, *, timeout_s=None):
            try:
                return 200, remote_ops.execute_local_file_op(store, action=path.rpartition("/")[2], **body)
            except tuple(statuses) as exc:
                return next(code for kind, code in statuses.items() if isinstance(exc, kind)), {"error": str(exc)}

    backend = Backend("peer", "p", store=store)
    backend.folder = folder
    monkeypatch.setattr(mesh, "MeshExecutionBackend", lambda *_args, **_options: backend)
    _remote.set_mesh_backend_factory(lambda _target: backend)
    backend.sessions = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", backend.sessions, raising=False)
    try:
        yield backend
    finally:
        _remote.set_mesh_backend_factory(None)
        backend.sessions.close()
        reset_mesh_continuity_hub()


def _read(name: str) -> str:
    return _remote.mesh_read(f"{ROOT}/{name}", 1, 100)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig", "utf-8", "gbk"])
def test_a_text_there_keeps_its_form_and_undo_gives_its_bytes_again(peer, encoding):
    file = peer.folder / "a.py"
    head = ("# -*- coding: gbk -*-\r\n" if encoding == "gbk" else "") + "# 中文\r\n"
    original = f"{head}x = 1\r\n".encode(encoding)
    file.write_bytes(original)
    if os.name == "posix":
        file.chmod(0o755)

    def act():
        shown = _read("a.py")
        assert "# 中文" in shown and "\ufeff" not in shown and "cannot be changed" not in shown
        uri = f"{ROOT}/a.py"
        assert use_tool(None, "edit", file_path=uri, old_string="x = 1", new_string="x = 2").startswith("Edited ")
        assert file.read_bytes() == f"{head}x = 2\r\n".encode(encoding)
        text = f"{head}x = 3\r\n".replace("\r\n", "\n")
        assert "with the file's CRLF line ends" in use_tool(None, "write", file_path=uri, content=text)
        assert file.read_bytes() == f"{head}x = 3\r\n".encode(encoding)
        done = use_tool(None, "apply_patch", f"*** Update File: {uri}", "@@", "-x = 3", "+x = 4",
                        f"*** Add File: {ROOT}/new/b.txt", "+b")
        assert done.splitlines() == [f"Updated {uri} (1 hunk)", f"Added {ROOT}/new/b.txt (1 lines)"]

    _turn(peer.sessions, act)
    assert _texts(peer.folder) == {"a.py": f"{head}x = 4\r\n".encode(encoding), "new/b.txt": b"b\n"}
    if os.name == "posix":
        assert file.stat().st_mode & 0o777 == 0o755
    plan = plan_rewind("s", "u1")
    assert plan["status"] == "ready", plan
    result = rewind_to("s", "u1", idempotency_key=plan["idempotency_key"], expected_plan_hash=plan["plan_hash"])
    assert result["status"] == "committed", result
    assert _texts(peer.folder) == {"a.py": original}


def test_a_file_changed_there_meanwhile_stays_and_the_patch_is_taken_back(peer, monkeypatch):
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore

    before = {"a.txt": "one\n".encode("utf-16"), "b.txt": b"one\n"}
    for name, content in before.items():
        (peer.folder / name).write_bytes(content)
        _read(name)
    write, answers = peer.write_file, []

    def beside(rel_path, content, **options):
        if rel_path == "b.txt":
            (peer.folder / "b.txt").write_bytes(b"mine\n")
        return write(rel_path, content, **options)

    monkeypatch.setattr(peer, "write_file", beside)

    def act():
        for name in before:
            _read(name)
        answers.append(use_tool(None, "apply_patch", *(
            line for name in before for line in (f"*** Update File: {ROOT}/{name}", "@@", "-one", "+two"))))

    _turn(peer.sessions, act)
    assert "b.txt changed meanwhile; nothing was written" in answers[0] and "could not be put back" not in answers[0]
    assert _texts(peer.folder) == {**before, "b.txt": b"mine\n"}
    assert CheckpointStore(peer.sessions._session_dir("s")).list_file_history("r1") == []
    assert not get_mesh_continuity_hub()._resource_leases


def test_what_undo_could_not_restore_is_refused(peer, monkeypatch):
    """A deleted file would come back in UTF-8, and a masked or unreadable one without what is missing here."""
    files = {"wide.txt": "one\n".encode("utf-16"), "secret.txt": b"key = hunter2\none\n", "odd.txt": b"one \x81\xff\xfe\n"}
    for name, content in files.items():
        (peer.folder / name).write_bytes(content)
    monkeypatch.setattr(remote_ops, "_scrub_dlp", lambda text, **_kw: text.replace("hunter2", "[REDACTED]"))
    monkeypatch.setattr("openprogram.state.files.text_encoding._FALLBACK", "utf-8")

    assert "cannot be changed" not in _read("wide.txt")
    assert "would lose its encoding" in use_tool(None, "apply_patch", f"*** Delete File: {ROOT}/wide.txt")
    for name, reason in (("secret.txt", "masked a part of it"), ("odd.txt", "no encoding is known")):
        shown = _read(name)
        assert reason in shown and "hunter2" not in shown
        uri = f"{ROOT}/{name}"
        for answer in (use_tool(None, "edit", file_path=uri, old_string="one", new_string="two"),
                       use_tool(None, "write", file_path=uri, content="two\n")):
            assert answer.startswith(f"Error: refusing to change {uri}") and reason in answer
    assert _texts(peer.folder) == files
