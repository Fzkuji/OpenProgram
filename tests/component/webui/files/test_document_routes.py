"""Authenticated document publication, durable versions, and recovery behavior."""
from __future__ import annotations

import hashlib
import os
import types
import uuid

import pytest
from fastapi.testclient import TestClient

from openprogram.host._platform.filesystem import deep_directory, link_directory
from openprogram.state.store.project import project_store
from openprogram.state.store.project.identity import capture_directory_identity
from openprogram.state.store.snapshot.checkpoint import CheckpointStore


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def documents(tmp_path, monkeypatch, web_app, as_owner):
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    from openprogram.state.paths import get_state_dir
    state = get_state_dir()
    project = types.SimpleNamespace(id="p1", path=str(root),
                                    location_state="available", is_default=False,
                                    **capture_directory_identity(root))
    monkeypatch.setattr(project_store, "get_project", lambda key: project if key == "p1" else None)
    client = TestClient(web_app, raise_server_exceptions=False, **as_owner)
    yield client, root, state, project
    client.close()


def put(client, path, before, after, *, key=None, close=False):
    return client.put("/api/documents/content", params={"project_id": "p1", "path": path},
                      content=after, headers={"X-Baseline-Revision": digest(before),
                      "Idempotency-Key": key or str(uuid.uuid4()),
                      "X-History-Close": str(close).lower()})


def history(client, path):
    response = client.get("/api/documents/history", params={"project_id": "p1", "path": path})
    assert response.status_code == 200, response.text
    return response.json()["entries"]


def test_publication_retry_retains_exact_bytes_and_single_version(documents):
    client, root, _, _ = documents
    old, new = b"old\x00binary", b"new\x00binary"
    (root / "a.docx").write_bytes(old)
    key = str(uuid.uuid4())
    first = put(client, "a.docx", old, new, key=key)
    assert first.status_code == 200, first.text
    assert (root / "a.docx").read_bytes() == new
    retry = put(client, "a.docx", old, new, key=key)
    assert retry.status_code == 200, retry.text
    assert len(history(client, "a.docx")) == 1
    entry = history(client, "a.docx")[0]
    for side, content in (("before", old), ("after", new)):
        response = client.get("/api/documents/history/content", params={
            "project_id": "p1", "path": "a.docx", "version": entry["version_id"], "side": side})
        assert response.status_code == 200
        assert response.content == content


def test_idempotency_collision_cannot_overwrite_file(documents):
    client, root, _, _ = documents
    target = root / "a.txt"
    target.write_bytes(b"old")
    key = str(uuid.uuid4())
    assert put(client, "a.txt", b"old", b"first", key=key).status_code == 200
    response = put(client, "a.txt", b"first", b"second", key=key)
    assert response.status_code == 409
    assert target.read_bytes() == b"first"


def test_closed_edit_group_does_not_absorb_next_publication(documents):
    client, root, _, _ = documents
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"one", close=True).status_code == 200
    assert put(client, "a.txt", b"one", b"two").status_code == 200
    assert len(history(client, "a.txt")) == 2


def test_saved_history_is_readable_when_project_disk_is_missing(documents):
    client, root, _, project = documents
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"new").status_code == 200
    version = history(client, "a.txt")[0]["version_id"]
    root.rename(root.with_name("detached"))
    project.location_state = "missing"
    assert len(history(client, "a.txt")) == 1
    response = client.get("/api/documents/history/content", params={
        "project_id": "p1", "path": "a.txt", "version": version, "side": "before"})
    assert response.status_code == 200
    assert response.content == b"old"
    assert put(client, "a.txt", b"new", b"later").status_code != 200


def test_unicode_content_and_missing_file_have_correct_http_status(documents):
    client, root, _, _ = documents
    (root / "中文📝.txt").write_bytes(b"actual")
    response = client.get("/api/documents/content", params={"project_id": "p1", "path": "中文📝.txt"})
    assert response.status_code == 200
    assert response.content == b"actual"
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    missing = client.get("/api/documents/content", params={"project_id": "p1", "path": "missing.txt"})
    assert missing.status_code == 404


def test_untrusted_and_missing_revision_writes_do_not_mutate(documents):
    client, root, _, _ = documents
    (root / "a.txt").write_bytes(b"old")
    response = client.put("/api/documents/content", params={"project_id": "p1", "path": "a.txt"},
                          content=b"new", headers={"Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 400
    denied = client.put("/api/documents/content", params={"project_id": "p1", "path": "a.txt"},
                        content=b"new", headers={"Authorization": "Bearer invalid"})
    assert denied.status_code in (401, 403)
    assert (root / "a.txt").read_bytes() == b"old"


def test_publication_preserves_private_target_mode(documents):
    import os
    if os.name == "nt":
        pytest.skip("POSIX permission mode")
    client, root, _, _ = documents
    target = root / "private.txt"
    target.write_bytes(b"old")
    target.chmod(0o600)
    response = put(client, "private.txt", b"old", b"new")
    assert response.status_code == 200, response.text
    assert target.stat().st_mode & 0o777 == 0o600


def test_restore_old_version_is_new_record_and_retry_survives_new_service(documents):
    client, root, state, _ = documents
    from openprogram.state.store.document_history import DocumentHistory
    target = root / "a.txt"
    target.write_bytes(b"zero")
    assert put(client, "a.txt", b"zero", b"one", close=True).status_code == 200
    first = history(client, "a.txt")[0]["version_id"]
    assert put(client, "a.txt", b"one", b"two").status_code == 200
    payload = {"project_id": "p1", "path": "a.txt", "version": first, "side": "before",
               "baseline_revision": digest(b"two"), "idempotency_key": str(uuid.uuid4())}
    response = client.post("/api/documents/history/restore", json=payload)
    assert response.status_code == 200, response.text
    assert target.read_bytes() == b"zero"
    assert len(history(client, "a.txt")) == 3
    retry = DocumentHistory(state / "project-file-history").restore(
        "p1", "a.txt", first, side="before", baseline_revision=payload["baseline_revision"],
        idempotency_key=payload["idempotency_key"])
    assert retry["ok"]
    assert len(history(client, "a.txt")) == 3
    latest = history(client, "a.txt")[0]["version_id"]
    before = client.get("/api/documents/history/content", params={
        "project_id": "p1", "path": "a.txt", "version": latest, "side": "before"})
    assert before.content == b"two"


def test_history_group_has_five_minute_upper_bound_and_external_edits_start_new_group(documents, monkeypatch):
    client, root, _, _ = documents
    import openprogram.state.store.document_history as module
    now = [10_000.0]
    monkeypatch.setattr(module, "time", types.SimpleNamespace(time=lambda: now[0]))
    target = root / "a.txt"
    target.write_bytes(b"zero")
    for timestamp, before, after in ((10000, b"zero", b"one"), (10290, b"one", b"two"), (10301, b"two", b"three")):
        now[0] = timestamp
        assert put(client, "a.txt", before, after).status_code == 200
    assert len(history(client, "a.txt")) == 2
    target.write_bytes(b"outside")
    now[0] = 10302
    assert put(client, "a.txt", b"outside", b"four").status_code == 200
    assert len(history(client, "a.txt")) == 3


def test_prepare_failure_does_not_modify_target(documents, monkeypatch):
    client, root, _, _ = documents
    from openprogram.state.store.snapshot.checkpoint.store import CheckpointStore
    target = root / "a.txt"
    target.write_bytes(b"old")
    def fail(*args, **kwargs):
        raise OSError("injected snapshot failure")
    monkeypatch.setattr(CheckpointStore, "_capture_regular", fail)
    response = put(client, "a.txt", b"old", b"new")
    assert response.status_code == 503
    assert target.read_bytes() == b"old"
    assert history(client, "a.txt")[0]["status"] == "recovery_required"


def test_a_receipt_that_cannot_be_committed_puts_the_file_back_and_says_so(documents, monkeypatch):
    client, root, _, _ = documents
    from openprogram.state.store.snapshot.checkpoint import manifest
    original = manifest.save
    failed = [False]
    def fail_once(path, value):
        if value.get("status") == "committed" and not failed[0]:
            failed[0] = True
            raise OSError("injected receipt commit failure")
        return original(path, value)
    monkeypatch.setattr(manifest, "save", fail_once)
    (root / "a.txt").write_bytes(b"old")
    response = put(client, "a.txt", b"old", b"new")
    assert response.status_code == 503
    entry = history(client, "a.txt")[0]
    assert entry["status"] == "rolled_back"
    assert (root / "a.txt").read_bytes() == b"old"
    before = client.get("/api/documents/history/content", params={
        "project_id": "p1", "path": "a.txt", "version": entry["version_id"], "side": "before"})
    assert before.content == b"old"


def test_concurrent_clients_cannot_both_overwrite_the_same_baseline(documents):
    from concurrent.futures import ThreadPoolExecutor
    client, root, _, _ = documents
    (root / "a.txt").write_bytes(b"old")
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda n: put(client, "a.txt", b"old", str(n).encode()), range(8)))
    assert sum(response.status_code == 200 for response in responses) == 1
    assert all(response.status_code in (200, 409) for response in responses)
    assert len(history(client, "a.txt")) == 1


def test_restore_uses_relocated_project_and_does_not_touch_old_occupant(documents):
    client, root, _, project = documents
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"new", close=True).status_code == 200
    version = history(client, "a.txt")[0]["version_id"]
    moved = root.with_name("relocated")
    root.rename(moved)
    root.mkdir()
    (root / "a.txt").write_bytes(b"unrelated")
    project.path = str(moved)
    response = client.post("/api/documents/history/restore", json={
        "project_id": "p1", "path": "a.txt", "version": version, "side": "before",
        "baseline_revision": digest(b"new"), "idempotency_key": str(uuid.uuid4())})
    assert response.status_code == 200, response.text
    assert (moved / "a.txt").read_bytes() == b"old"
    assert (root / "a.txt").read_bytes() == b"unrelated"


def _version_in_a_deleted_folder(client, root):
    (root / "notes/deep").mkdir(parents=True)
    (root / "notes/deep/a.txt").write_bytes(b"one")
    assert put(client, "notes/deep/a.txt", b"one", b"two", close=True).status_code == 200
    (root / "notes/deep/a.txt").unlink()
    (root / "notes/deep").rmdir()
    (root / "notes").rmdir()
    (version,) = history(client, "notes/deep/a.txt")
    return {
        "project_id": "p1", "path": "notes/deep/a.txt", "version": version["version_id"], "side": "after",
        "baseline_revision": "absent", "idempotency_key": str(uuid.uuid4()),
    }


def test_restore_makes_the_deleted_folder_of_a_document_again(documents):
    client, root, _, _ = documents
    request = _version_in_a_deleted_folder(client, root)
    response = client.post("/api/documents/history/restore", json=request)
    assert response.status_code == 200, response.text
    assert (root / "notes/deep/a.txt").read_bytes() == b"two"


def test_a_save_does_not_make_a_deleted_folder_again(documents):
    client, root, _, _ = documents
    _version_in_a_deleted_folder(client, root)
    response = client.put("/api/documents/content", params={"project_id": "p1", "path": "notes/deep/a.txt"},
                          content=b"three", headers={"X-Baseline-Revision": "absent", "Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 404
    assert not (root / "notes").exists()


def test_a_document_restore_that_fails_takes_its_folders_away(documents, monkeypatch):
    client, root, _, _ = documents
    request = _version_in_a_deleted_folder(client, root)

    def fail(*_args, **_kwargs):
        raise OSError("injected")

    monkeypatch.setattr(CheckpointStore, "_apply_state", fail)
    assert client.post("/api/documents/history/restore", json=request).status_code != 200
    assert not (root / "notes").exists()


@pytest.mark.parametrize("name", ["notes", "notes/deep"])
def test_a_document_restore_follows_no_link_out_of_the_project(documents, tmp_path, name):
    client, root, _, _ = documents
    request = _version_in_a_deleted_folder(client, root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / name).parent.mkdir(exist_ok=True)
    link_directory(outside, root / name)
    assert client.post("/api/documents/history/restore", json=request).status_code == 400
    assert list(outside.iterdir()) == []


def test_corrupt_version_cannot_be_restored(documents):
    client, root, state, _ = documents
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"new", close=True).status_code == 200
    version = history(client, "a.txt")[0]["version_id"]
    # Damage the retained before bytes, as a disk corruption would do.
    blobs = [path for path in deep_directory(state / "project-file-history").rglob("*")
             if path.is_file() and path.read_bytes() == b"old"]
    assert blobs
    for blob in blobs:
        blob.write_bytes(b"corrupted")
    response = client.post("/api/documents/history/restore", json={
        "project_id": "p1", "path": "a.txt", "version": version, "side": "before",
        "baseline_revision": digest(b"new"), "idempotency_key": str(uuid.uuid4())})
    assert response.status_code == 503
    assert (root / "a.txt").read_bytes() == b"new"


def test_history_pagination_keeps_all_closed_versions(documents):
    client, root, _, _ = documents
    previous = b"zero"
    (root / "a.txt").write_bytes(previous)
    for n in range(5):
        current = str(n).encode()
        assert put(client, "a.txt", previous, current, close=True).status_code == 200
        previous = current
    versions, cursor = [], 0
    while cursor is not None:
        response = client.get("/api/documents/history", params={
            "project_id": "p1", "path": "a.txt", "limit": 2, "cursor": cursor})
        assert response.status_code == 200
        versions.extend(entry["version_id"] for entry in response.json()["entries"])
        cursor = response.json()["next_cursor"]
    assert len(versions) == len(set(versions)) == 5


def test_outside_path_unknown_project_and_oversize_body_are_rejected(documents):
    client, root, _, _ = documents
    outside = root.parent / "outside.txt"
    outside.write_bytes(b"private")
    headers = {"X-Baseline-Revision": digest(b"private"), "Idempotency-Key": str(uuid.uuid4())}
    for path in ("../outside.txt", str(outside)):
        response = client.put("/api/documents/content", params={"project_id": "p1", "path": path},
                              content=b"overwrite", headers=headers)
        assert response.status_code == 400
    assert outside.read_bytes() == b"private"
    unknown = client.put("/api/documents/content", params={"project_id": "unknown", "path": "a.txt"},
                         content=b"new", headers=headers)
    assert unknown.status_code == 404
    oversized = client.put("/api/documents/content", params={"project_id": "p1", "path": "a.txt"},
                           content=b"new", headers={**headers, "Content-Length": str(64 * 1024 * 1024 + 1)})
    assert oversized.status_code == 413
    assert not (root / "a.txt").exists()


def test_failed_autosave_keeps_previous_confirmed_version_visible(documents, monkeypatch):
    client, root, _, _ = documents
    from openprogram.state.store.snapshot.checkpoint.store import CheckpointStore
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"confirmed").status_code == 200
    confirmed = history(client, "a.txt")[0]["version_id"]
    def fail(*args, **kwargs):
        raise OSError("snapshot unavailable")
    monkeypatch.setattr(CheckpointStore, "_capture_regular", fail)
    assert put(client, "a.txt", b"confirmed", b"unconfirmed").status_code == 503
    entries = history(client, "a.txt")
    assert len(entries) == 2
    assert entries[0]["status"] == "recovery_required"
    assert entries[1]["version_id"] == confirmed
    assert entries[1]["status"] == "committed"
    response = client.get("/api/documents/history/content", params={
        "project_id": "p1", "path": "a.txt", "version": confirmed, "side": "after"})
    assert response.status_code == 200
    assert response.content == b"confirmed"


def test_malformed_receipt_remains_visible_as_unconfirmed_history(documents):
    import json
    client, root, state, _ = documents
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"new", close=True).status_code == 200
    intents = list(deep_directory(state / "project-file-history").rglob("intent.json"))
    assert len(intents) == 1
    value = json.loads(intents[0].read_text())
    value["before"] = "corrupt descriptor"
    intents[0].write_text(json.dumps(value))
    response = client.get("/api/documents/history", params={"project_id": "p1", "path": "a.txt"})
    assert response.status_code == 200, response.text
    assert response.json()["entries"][0]["status"] == "recovery_required"
    assert response.json()["entries"][0]["before_revision"] is None


def test_empty_history_blob_reference_reports_corruption(documents):
    import json
    client, root, state, _ = documents
    (root / "a.txt").write_bytes(b"old")
    assert put(client, "a.txt", b"old", b"new", close=True).status_code == 200
    version = history(client, "a.txt")[0]["version_id"]
    intent = next(deep_directory(state / "project-file-history").rglob("intent.json"))
    value = json.loads(intent.read_text())
    for side in ("before", "after"):
        value[side]["blob_ref"] = ""
    intent.write_text(json.dumps(value))
    for side in ("before", "after"):
        response = client.get("/api/documents/history/content", params={
            "project_id": "p1", "path": "a.txt", "version": version, "side": side})
        assert response.status_code == 503, response.text
        assert response.json()["error"] in ("HISTORY_CORRUPT", "RECOVERY_REQUIRED")
    assert history(client, "a.txt")[0]["status"] == "recovery_required"


def test_authenticated_model_history_content_and_opaque_cursor(documents, monkeypatch):
    from openprogram.state.store.document_history import DocumentHistory
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    client, root, state, project = documents
    sessions = SessionStore(root_path=state / "sessions")
    try:
        sessions.create_session("model-http", agent_id="main")
        monkeypatch.setattr("openprogram.state.store.default_store", lambda: sessions)
        target = root / "model.docx"
        target.write_bytes(b"before\0")
        journal = CheckpointStore(sessions._session_dir("model-http"))
        journal.backup_before_edit("turn", str(target), project_locator={
            "project_id":"p1", "path":"model.docx", "recorded_root":str(root),
            "directory_identity":project.directory_identity, "location_revision":0})
        target.write_bytes(b"model\xff")
        journal.commit_after_edit("turn",str(target), after=target.read_bytes())
        DocumentHistory().register_model_turn("model-http","turn",session_store=sessions)
        assert put(client,"model.docx",b"model\xff",b"manual",close=True).status_code==200
        page=client.get("/api/documents/history",params={"project_id":"p1","path":"model.docx","limit":1}).json()
        more=client.get("/api/documents/history",params={"project_id":"p1","path":"model.docx","limit":1,"cursor":page["next_cursor"]})
        assert more.status_code==200,more.text
        entry=more.json()["entries"][0]
        assert entry["actor"]=="model"
        params={"project_id":"p1","path":"model.docx","version":entry["version_id"]}
        assert client.get("/api/documents/history/content",params=params).content==b"model\xff"
        assert client.get("/api/documents/history/content",params=params,headers={"Authorization":"Bearer bad"}).status_code in (401,403)
    finally:
        sessions.close()


def test_document_stat_tracks_changes_without_returning_content(documents):
    client, root, _, _ = documents
    target = root / 'preview.txt'
    target.write_text('old')
    params = {'project_id': 'p1', 'path': 'preview.txt'}
    before = client.get('/api/documents/stat', params=params)
    assert before.status_code == 200, before.text
    assert set(before.json()) == {'version', 'watch'}
    content = client.get('/api/documents/content', params=params)
    assert content.headers['x-document-version'] == before.json()['version']
    assert before.headers['cache-control'] == 'no-store'
    target.write_text('updated')
    assert client.get('/api/documents/stat', params=params).json()['version'] != before.json()['version']
    assert client.get('/api/documents/stat', params={**params, 'path': '../outside.txt'}).status_code in (400, 403)
    assert client.get('/api/documents/stat', params={**params, 'path': 'missing.txt'}).status_code == 404
    assert client.get('/api/documents/stat', params=params, headers={'Authorization': 'Bearer bad'}).status_code in (401, 403)


def test_document_stat_uses_attachment_roots(documents, monkeypatch, tmp_path):
    client, root, _, _ = documents
    from openprogram.state import attachments
    monkeypatch.setattr(attachments, 'readable_roots', lambda *args, **kw: [root])
    target = root / 'preview.pdf'
    target.write_bytes(b'%PDF')
    params = {'session_id': 's', 'path': str(target)}
    stat = client.get('/api/documents/stat', params=params)
    assert stat.status_code == 200, stat.text
    raw = client.get('/api/file-raw', params=params)
    assert raw.headers['x-document-version'] == stat.json()['version']
    assert raw.headers['cache-control'] == 'no-store'
    outside = tmp_path / 'outside.pdf'
    outside.write_bytes(b'%PDF')
    assert client.get('/api/documents/stat', params={**params, 'path': str(outside)}).status_code == 403


def test_instructions_the_owner_saves_take_effect(documents, monkeypatch):
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config

    client, root, _, _ = documents
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    (root / "AGENTS.md").write_bytes(b"")
    assert put(client, "AGENTS.md", b"", b"Be brief.").status_code == 200
    assert folder_trust.allows(root / "AGENTS.md")
    (root / "CLAUDE.md").write_bytes(b"Strange.")
    assert put(client, "CLAUDE.md", b"Strange.", b"Strange!").status_code == 200
    assert not folder_trust.allows(root / "CLAUDE.md")


def test_an_edited_text_keeps_the_encoding_and_the_line_ends_of_its_file(documents):
    client, root, _, _ = documents
    text = "编码：gbk\r\n第二行\r\n"
    pages = {
        "declared.py": ("# coding: gbk\r\n" + text).encode("gbk"),
        "marked.csv": b"\xef\xbb\xbf" + text.encode("utf-8"),
        "wide.txt": b"\xff\xfe" + text.encode("utf-16-le"),
        "plain.txt": text.encode("utf-8"),
        "mixed.txt": "一\n二\r\n三\r\n".encode("utf-8"),
    }
    for name, raw in pages.items():
        (root / name).write_bytes(raw)
        where = {"project_id": "p1", "path": name}
        assert client.get("/api/documents/content", params=where).content == raw
        shown = client.get("/api/documents/content", params={**where, "text": "true"})
        assert shown.headers["X-Document-Revision"] == digest(raw)
        assert shown.headers["X-Document-Encoding"] == {"declared.py": "gbk", "wide.txt": "utf-16-le"}.get(name, "utf-8")
        # A text field of a browser gives every line end as "\n".
        edited = shown.content.decode("utf-8").replace("\r\n", "\n") + "新"
        saved = client.put("/api/documents/content", params=where, content=edited.encode("utf-8"), headers={
            "X-Baseline-Revision": digest(raw), "Idempotency-Key": name, "X-Document-Text": "true"})
        assert saved.status_code == 200, saved.text
        codec = {"declared.py": "gbk", "wide.txt": "utf-16-le"}.get(name, "utf-8")
        assert (root / name).read_bytes() == raw + "新".encode(codec)
        assert saved.json()["revision"] == digest(raw + "新".encode(codec))
    version = history(client, "declared.py")[0]["version_id"]
    earlier = client.get("/api/documents/history/content", params={
        "project_id": "p1", "path": "declared.py", "version": version, "side": "before", "text": "true"})
    assert earlier.content.decode("utf-8") == "# coding: gbk\r\n" + text

    before = (root / "declared.py").read_bytes()
    refused = client.put("/api/documents/content", params={"project_id": "p1", "path": "declared.py"},
                         content="# coding: gbk\n😀".encode("utf-8"), headers={
        "X-Baseline-Revision": digest(before), "Idempotency-Key": "lacking", "X-Document-Text": "true"})
    assert refused.status_code == 422 and "😀 (U+1F600)" in refused.json()["message"]
    assert (root / "declared.py").read_bytes() == before


def test_a_file_with_a_second_hard_link_opens_and_a_save_names_the_reason(documents):
    client, root, state, _ = documents
    (root / "index.js").write_bytes(b"old")
    os.link(root / "index.js", root / "store.js")
    shown = client.get("/api/documents/content", params={"project_id": "p1", "path": "index.js", "text": "true"})
    assert (shown.status_code, shown.content) == (200, b"old")
    refused = put(client, "index.js", b"old", b"new")
    assert refused.status_code == 422 and "hard link" in refused.json()["message"]
    assert (root / "index.js").read_bytes() == (root / "store.js").read_bytes() == b"old"
    assert not list(state.rglob("intent.json")) and not history(client, "index.js")
    assert put(client, "index.js", b"other", b"new").status_code == 409

    (root / "store.js").unlink()
    assert put(client, "index.js", b"old", b"new").status_code == 200


def test_document_content_supports_etag_304_and_byte_ranges(documents):
    client, root, _, _ = documents
    payload = b"0123456789abcdefghijklmnopqrstuvwxyz" * 4
    target = root / "report.pdf"
    target.write_bytes(payload)
    params = {"project_id": "p1", "path": "report.pdf"}

    first = client.get("/api/documents/content", params=params)
    assert first.status_code == 200
    assert first.content == payload
    assert first.headers["accept-ranges"] == "bytes"
    assert first.headers["x-document-revision"] == digest(payload)
    etag = first.headers["etag"]
    assert etag

    not_modified = client.get("/api/documents/content", params=params, headers={"If-None-Match": etag})
    assert not_modified.status_code == 304
    assert not_modified.content == b""
    assert not_modified.headers["etag"] == etag
    assert not_modified.headers["x-document-revision"] == digest(payload)

    ranged = client.get("/api/documents/content", params=params, headers={"Range": "bytes=0-9"})
    assert ranged.status_code == 206
    assert ranged.content == payload[:10]
    assert ranged.headers["content-range"] == f"bytes 0-9/{len(payload)}"

    updated = b"UPDATED-BYTES-PAYLOAD"
    target.write_bytes(updated)
    refreshed = client.get("/api/documents/content", params=params, headers={"If-None-Match": etag})
    assert refreshed.status_code == 200
    assert refreshed.content == updated
    assert refreshed.headers["etag"] != etag

    # Files above the streaming threshold stream via FileResponse while preserving ETag + SHA-256 + 304.
    large_payload = b"ABCD1234" * 40_000  # 320 KB > 256 KB threshold
    large = root / "large.bin"
    large.write_bytes(large_payload)
    large_params = {"project_id": "p1", "path": "large.bin"}
    streamed = client.get("/api/documents/content", params=large_params)
    assert streamed.status_code == 200
    assert streamed.content == large_payload
    assert streamed.headers["x-document-revision"] == digest(large_payload)
    assert streamed.headers["accept-ranges"] == "bytes"
    large_etag = streamed.headers["etag"]
    streamed_304 = client.get("/api/documents/content", params=large_params, headers={"If-None-Match": large_etag})
    assert streamed_304.status_code == 304
    assert streamed_304.headers["x-document-revision"] == digest(large_payload)


def test_file_raw_and_office_preview_support_etag_304_and_ranges(documents, monkeypatch):
    from pathlib import Path
    from openprogram.state import attachments

    client, root, _, _ = documents
    monkeypatch.setattr(attachments, "readable_roots", lambda *args, **kw: [root])
    pdf = root / "sample.pdf"
    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"
    pdf.write_bytes(pdf_bytes)

    raw = client.get("/api/file-raw", params={"session_id": "s", "path": str(pdf)})
    assert raw.status_code == 200
    assert raw.headers["cache-control"] == "no-store"
    assert raw.headers["accept-ranges"] == "bytes"
    raw_etag = raw.headers["etag"]
    assert client.get("/api/file-raw", params={"session_id": "s", "path": str(pdf)},
                      headers={"If-None-Match": raw_etag}).status_code == 304
    ranged = client.get("/api/file-raw", params={"session_id": "s", "path": str(pdf)},
                        headers={"Range": "bytes=0-7"})
    assert ranged.status_code == 206
    assert ranged.content == pdf_bytes[:8]

    fixture = Path(__file__).resolve().parents[3] / "e2e" / "web" / "files" / "fixtures" / "office-baseline.pptx"
    deck = root / "deck.pptx"
    deck.write_bytes(fixture.read_bytes())
    preview = client.get("/api/documents/office-preview", params={"project_id": "p1", "path": "deck.pptx"})
    assert preview.status_code == 200
    assert preview.json()["kind"] == "pptx"
    preview_etag = preview.headers["etag"]
    assert preview_etag
    cached = client.get("/api/documents/office-preview", params={"project_id": "p1", "path": "deck.pptx"},
                        headers={"If-None-Match": preview_etag})
    assert cached.status_code == 304
