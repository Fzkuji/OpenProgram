from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import openprogram.interfaces.server.routes.openai_compatible as openai_compatible
import openprogram.interfaces.server.routes.openai_files_batches as openai_files_batches
from openprogram.models.gateway import media as gateway_media
from openprogram.models.gateway.conversion import GatewayError
from openprogram.models.providers.types import AssistantMessage, Model, ModelCost, Usage
from openprogram.models.usage.context import UsageContext, _current, apply_snapshot, snapshot, usage_scope
from openprogram.models.usage.event import CALL_KIND_BATCH
from openprogram.models.usage.recorder import build_message_event
from openprogram.operations.backup import (
    create_backup,
    create_pitr_checkpoint,
    download_backup_from_object_store,
    download_pitr_checkpoint_from_object_store,
    restore_pitr_checkpoint,
    upload_backup_to_object_store,
    upload_pitr_checkpoint_to_object_store,
)
from openprogram.state.api_batches import BATCH_COST_MULTIPLIER, BatchJobStore
from openprogram.state.api_files import ApiFileStore
from openprogram.state.object_store import (
    LocalFSObjectStore,
    S3ObjectStore,
    configured_object_store_backend,
    open_object_store,
)
from openprogram.state.relational import RelationalStore
from openprogram.host.backend.sandbox_snapshots import SandboxSnapshotRegistry


class _FakeS3NotFoundError(Exception):
    def __init__(self, code: str = "NoSuchKey") -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 404}}


class _FakeS3Body:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def read(self) -> bytes:
        return self._raw


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, dict] = {}
        self.head_bucket_calls = 0

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, Metadata: dict[str, str]):
        raw = bytes(Body)
        etag = f'"etag-{len(raw)}"'
        self.objects[f"{Bucket}/{Key}"] = {
            "body": raw,
            "content_type": ContentType,
            "metadata": dict(Metadata),
            "etag": etag,
        }
        return {"ETag": etag}

    def get_object(self, *, Bucket: str, Key: str):
        rec = self.objects.get(f"{Bucket}/{Key}")
        if rec is None:
            raise _FakeS3NotFoundError("NoSuchKey")
        return {"Body": _FakeS3Body(rec["body"]), "ContentType": rec["content_type"]}

    def head_object(self, *, Bucket: str, Key: str):
        rec = self.objects.get(f"{Bucket}/{Key}")
        if rec is None:
            raise _FakeS3NotFoundError("404")
        return {
            "ContentLength": len(rec["body"]),
            "ContentType": rec["content_type"],
            "ETag": rec["etag"],
            "Metadata": dict(rec["metadata"]),
        }

    def delete_object(self, *, Bucket: str, Key: str):
        self.objects.pop(f"{Bucket}/{Key}", None)
        return {}

    def list_objects_v2(self, *, Bucket: str, Prefix: str = "", MaxKeys: int = 1000, ContinuationToken: str | None = None):
        bucket_prefix = f"{Bucket}/"
        all_keys = sorted(
            full[len(bucket_prefix) :]
            for full in self.objects
            if full.startswith(bucket_prefix) and full[len(bucket_prefix) :].startswith(Prefix)
        )
        start = int(ContinuationToken) if ContinuationToken is not None else 0
        # Force 1-item pagination when start == 0 and multiple exist to exercise ContinuationToken
        page_size = 1 if len(all_keys) > 1 and start == 0 else MaxKeys
        chunk = all_keys[start : start + page_size]
        next_idx = start + len(chunk)
        truncated = next_idx < len(all_keys)
        return {
            "Contents": [{"Key": k} for k in chunk],
            "IsTruncated": truncated,
            "NextContinuationToken": str(next_idx) if truncated else None,
        }

    def generate_presigned_url(self, op: str, *, Params: dict[str, str], ExpiresIn: int) -> str:
        return f"https://s3.example.test/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}"

    def head_bucket(self, *, Bucket: str):
        self.head_bucket_calls += 1
        return {}


class _FakeTurnRun:
    def __init__(self, session_id: str, events: list[tuple[str, object]]) -> None:
        self.session_id = session_id
        self._events = list(events)
        self.left = False

    async def events(self):
        for item in self._events:
            yield item

    def leave(self) -> None:
        self.left = True


def test_wave14c_local_fs_object_store_crud_and_traversal(tmp_path: Path) -> None:
    store = LocalFSObjectStore(tmp_path / "obj")
    meta = store.put("nested/dir/hello.txt", b"world", content_type="text/plain", metadata={"k": "v"})
    assert meta.key == "nested/dir/hello.txt"
    assert meta.size == 5
    assert store.get("nested/dir/hello.txt") == b"world"
    assert store.head("nested/dir/hello.txt") is not None
    assert store.presign_get("nested/dir/hello.txt") is None

    store.put("nested/other.bin", b"123")
    assert store.list_keys("nested/") == ["nested/dir/hello.txt", "nested/other.bin"]
    assert store.list_keys("nested/", limit=1) == ["nested/dir/hello.txt"]

    assert store.delete("nested/dir/hello.txt") is True
    assert store.delete("nested/dir/hello.txt") is False
    assert store.get("nested/dir/hello.txt") is None

    for bad_key in ("../escape.txt", "a/../../b", "bad\\slash", "null\x00byte", "   "):
        with pytest.raises(ValueError):
            store.put(bad_key, b"x")

    assert store.health_check()["ok"] is True


def test_wave14c_s3_object_store_apifile_and_sandbox_snapshot_archive(tmp_path: Path, monkeypatch) -> None:
    client = _FakeS3Client()
    s3 = S3ObjectStore(bucket="prod-blobs", prefix="tenant-a", endpoint_url="https://r2.test", client=client)

    m1 = s3.put("files/doc1.txt", b"alpha", content_type="text/plain")
    m2 = s3.put("files/doc2.txt", b"beta", content_type="text/plain")
    assert m1.key == "files/doc1.txt"
    assert s3.get("files/doc1.txt") == b"alpha"
    assert s3.head("files/doc2.txt") is not None and m2.etag is not None
    # Verify pagination + prefix stripping
    assert s3.list_keys("files/") == ["files/doc1.txt", "files/doc2.txt"]
    assert "expires=300" in (s3.presign_get("files/doc1.txt", expires_s=300) or "")
    assert s3.health_check() == {"backend": "s3", "bucket": "prod-blobs", "ok": True}
    assert s3.delete("files/doc1.txt") is True
    assert s3.delete("files/doc1.txt") is False

    # Env backend detection
    monkeypatch.setenv("OPENPROGRAM_OBJECT_STORE_BACKEND", "r2")
    monkeypatch.setenv("OPENPROGRAM_OBJECT_STORE_BUCKET", "my-bucket")
    assert configured_object_store_backend() == "s3"
    monkeypatch.delenv("OPENPROGRAM_OBJECT_STORE_BACKEND")
    monkeypatch.delenv("OPENPROGRAM_OBJECT_STORE_BUCKET")
    assert configured_object_store_backend() == "local"
    assert isinstance(open_object_store("ns", tmp_path / "local_ns"), LocalFSObjectStore)

    # Wire S3ObjectStore into ApiFileStore
    file_store = ApiFileStore(tmp_path / "files.sqlite", blobs_dir=tmp_path / "blobs", object_store=s3)
    try:
        created = file_store.create_file("payload.jsonl", b'{"a":1}\n', purpose="batch", workspace_id="ws1")
        fid = created["id"]
        loaded = file_store.read_content(fid, workspace_id="ws1")
        assert loaded is not None and loaded[1] == b'{"a":1}\n'
        url = file_store.presign_download(fid, workspace_id="ws1", expires_s=120)
        assert url is not None and f"tenant-a/{fid}.bin" in url
        assert file_store.delete_file(fid, workspace_id="ws1") is True
        assert file_store.read_content(fid, workspace_id="ws1") is None
    finally:
        file_store.close()

    # SandboxSnapshotRegistry archive + restore + tamper/traversal rejection
    snap_dir = tmp_path / "snap_src"
    (snap_dir / "sub").mkdir(parents=True)
    (snap_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (snap_dir / "sub" / "data.json").write_text('{"x": 42}', encoding="utf-8")

    reg = SandboxSnapshotRegistry(tmp_path / "snaps.sqlite")
    try:
        rec = reg.record(backend_id="local", source_ref=str(snap_dir), artifact_ref=str(snap_dir), snapshot_id="snap_1")
        archived = reg.archive_snapshot_to_object_store(rec.snapshot_id, object_store=s3)
        assert archived["object_store_backend"] == "s3"

        restored_dir = reg.restore_snapshot_from_object_store(rec.snapshot_id, tmp_path / "snap_dst", object_store=s3)
        assert (restored_dir / "main.py").read_text(encoding="utf-8") == "print('ok')\n"
        assert (restored_dir / "sub" / "data.json").read_text(encoding="utf-8") == '{"x": 42}'

        # Checksum tamper detection
        evil_buf = io.BytesIO()
        with tarfile.open(fileobj=evil_buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("../evil.txt")
            data = b"pwn"
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        s3.put("sandbox_snapshots/snap_1.tar.gz", evil_buf.getvalue())
        with pytest.raises(ValueError, match="checksum mismatch"):
            reg.restore_snapshot_from_object_store("snap_1", tmp_path / "snap_bad1", object_store=s3)

        # Untracked traversal tarball detection
        reg.record(backend_id="local", source_ref="x", artifact_ref="x", snapshot_id="snap_evil", metadata={})
        s3.put("sandbox_snapshots/snap_evil.tar.gz", evil_buf.getvalue())
        with pytest.raises(ValueError, match="path traversal"):
            reg.restore_snapshot_from_object_store("snap_evil", tmp_path / "snap_bad2", object_store=s3)
    finally:
        reg.close()


def test_wave14c_50pct_batch_pricing_ledger_and_context_propagation(monkeypatch) -> None:
    model = Model(
        id="test-model",
        name="Test Model",
        api="openai-completions",
        provider="openai",
        base_url="https://api.openai.com/v1",
        cost=ModelCost(
            input=10.0,
            output=20.0,
            cache_read=2.0,
            cache_write=5.0,
            source="model_catalog",
        ),
    )

    def _fresh_msg() -> AssistantMessage:
        return AssistantMessage(
            content=[],
            api="openai-completions",
            provider="openai",
            model="test-model",
            usage=Usage(input=1_000_000, output=500_000, tokens_reported=True),
            stop_reason="stop",
            timestamp=1000,
        )

    direct_evt = build_message_event(model, _fresh_msg())
    assert direct_evt is not None
    assert direct_evt.cost_total == pytest.approx(20.0)
    assert direct_evt.cost_input == pytest.approx(10.0)
    assert direct_evt.cost_output == pytest.approx(10.0)

    with usage_scope(call_kind=CALL_KIND_BATCH, cost_multiplier=BATCH_COST_MULTIPLIER, workspace_id="ws-batch"):
        snap = snapshot()
        batch_evt = build_message_event(model, _fresh_msg())
    assert batch_evt is not None
    assert batch_evt.call_kind == CALL_KIND_BATCH
    assert batch_evt.workspace_id == "ws-batch"
    assert batch_evt.cost_total == pytest.approx(10.0)
    assert batch_evt.cost_input == pytest.approx(5.0)
    assert batch_evt.cost_output == pytest.approx(5.0)

    # Implicit 0.5x batch multiplier when call_kind == "batch" even without explicit multiplier
    with usage_scope(call_kind=CALL_KIND_BATCH):
        implicit_evt = build_message_event(model, _fresh_msg())
    assert implicit_evt is not None
    assert implicit_evt.cost_total == pytest.approx(10.0)

    # Thread snapshot preserves cost_multiplier across simulated worker thread clean context
    cleared_token = _current.set(UsageContext())
    try:
        restored_token = apply_snapshot(snap)
        try:
            evt_in_worker = build_message_event(model, _fresh_msg())
            assert evt_in_worker is not None
            assert evt_in_worker.call_kind == CALL_KIND_BATCH
            assert evt_in_worker.cost_total == pytest.approx(10.0)
        finally:
            _current.reset(restored_token)
    finally:
        _current.reset(cleared_token)

    # BatchJobStore + default batch executor handles /v1/embeddings inside batch scope
    observed_ctx: list[dict] = []

    async def _fake_retrieve(body, kind: str, *, harness: str):
        from openprogram.models.usage.context import current_usage_context

        ctx = current_usage_context()
        observed_ctx.append({"call_kind": ctx.call_kind, "cost_multiplier": ctx.cost_multiplier, "ws": ctx.workspace_id, "kind": kind})
        return 200, json.dumps({"object": "list", "data": [{"embedding": [0.1, 0.2], "index": 0}], "model": body["model"]}).encode("utf-8")

    monkeypatch.setattr(gateway_media, "retrieve", _fake_retrieve)
    executor = openai_files_batches._make_default_batch_executor({"workspace_id": "ws-b1"})
    status, resp = asyncio.run(
        executor({"url": "/v1/embeddings", "body": {"model": "openai/text-embedding-3-small", "input": "hello"}})
    )
    assert status == 200
    assert resp["object"] == "list"
    assert observed_ctx == [{"call_kind": "batch", "cost_multiplier": 0.5, "ws": "ws-b1", "kind": "embedding"}]


def test_wave14c_chat_completions_tool_calls_and_embeddings_route(tmp_path: Path, monkeypatch) -> None:
    # 1. Non-streaming _completion emits message.tool_calls + finish_reason="tool_calls"
    run1 = _FakeTurnRun(
        "sess_tc1",
        [
            ("tool_call", {"id": "call_abc", "name": "read_file", "arguments": {"path": "README.md"}}),
            ("done", SimpleNamespace(final_text="", failed=False, usage={"input": 10, "output": 5}, stop_reason="tool_use")),
        ],
    )
    resp1 = asyncio.run(openai_compatible._completion(run1, "main", "chatcmpl_1", 100))
    payload1 = json.loads(resp1.body.decode("utf-8"))
    choice1 = payload1["choices"][0]
    assert choice1["finish_reason"] == "tool_calls"
    assert choice1["message"]["tool_calls"] == [{
        "id": "call_abc",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "README.md"}'},
    }]

    # When agent finishes with text after tool calls (normal stop_reason), finish_reason == "stop"
    run2 = _FakeTurnRun(
        "sess_tc2",
        [
            ("tool_call", {"id": "call_xyz", "name": "ls", "arguments": {}}),
            ("text", "Here are the files."),
            ("done", SimpleNamespace(final_text="Here are the files.", failed=False, usage={"input": 10, "output": 5}, stop_reason="stop")),
        ],
    )
    resp2 = asyncio.run(openai_compatible._completion(run2, "main", "chatcmpl_2", 101))
    payload2 = json.loads(resp2.body.decode("utf-8"))
    assert payload2["choices"][0]["finish_reason"] == "stop"
    assert len(payload2["choices"][0]["message"]["tool_calls"]) == 1

    # 2. Streaming _chunks emits tool_calls delta chunks + finish_reason="tool_calls"
    run3 = _FakeTurnRun(
        "sess_tc3",
        [
            ("tool_call", {"id": "call_s1", "name": "grep", "arguments": {"q": "foo"}}),
            ("done", SimpleNamespace(final_text="", failed=False, usage={"input": 4, "output": 3}, stop_reason="tool_use")),
        ],
    )

    async def _collect_chat_sse():
        frames = []
        async for raw in openai_compatible._chunks(run3, "main", "chatcmpl_3", 102, True):
            text = raw.decode("utf-8")
            if text.startswith("data: ") and text[6:].strip() != "[DONE]":
                frames.append(json.loads(text[6:]))
        return frames

    sse_frames = asyncio.run(_collect_chat_sse())
    tc_chunk = next(f for f in sse_frames if f["choices"] and "tool_calls" in f["choices"][0]["delta"])
    assert tc_chunk["choices"][0]["delta"]["tool_calls"] == [{
        "index": 0,
        "id": "call_s1",
        "type": "function",
        "function": {"name": "grep", "arguments": '{"q": "foo"}'},
    }]
    finish_chunk = next(f for f in sse_frames if f["choices"] and f["choices"][0]["finish_reason"] is not None)
    assert finish_chunk["choices"][0]["finish_reason"] == "tool_calls"

    # 3. Top-level POST /v1/embeddings route
    app = FastAPI()
    monkeypatch.setattr(openai_compatible, "_authorize_v1", lambda req, scope: None)
    monkeypatch.setattr(openai_compatible, "_enforce_v1_model_policy", lambda model, auth: None)

    async def _mock_retrieve(body, kind: str, *, harness: str):
        assert kind == "embedding"
        assert harness == "openai-v1"
        if body["model"] == "bad-upstream":
            raise GatewayError(502, "api_error", "upstream refused", code="upstream_down")
        return 200, json.dumps({
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.25, 0.75]}],
            "model": body["model"],
            "usage": {"prompt_tokens": 3, "total_tokens": 3},
        }).encode("utf-8")

    monkeypatch.setattr(gateway_media, "retrieve", _mock_retrieve)
    openai_compatible.register(app)
    client = TestClient(app)

    r_ok = client.post("/v1/embeddings", json={"model": "openai/text-embedding-3-small", "input": "hello"})
    assert r_ok.status_code == 200
    assert r_ok.json()["data"][0]["embedding"] == [0.25, 0.75]

    r_bad_in = client.post("/v1/embeddings", json={"model": "openai/text-embedding-3-small"})
    assert r_bad_in.status_code == 400
    assert r_bad_in.json()["error"]["param"] == "input"

    r_gw_err = client.post("/v1/embeddings", json={"model": "bad-upstream", "input": "hello"})
    assert r_gw_err.status_code == 502
    assert r_gw_err.json()["error"]["code"] == "upstream_down"

    r_unknown = client.get("/v1/not-a-route")
    assert r_unknown.status_code == 404
    assert "POST /v1/embeddings" in r_unknown.json()["error"]["message"]


def test_wave14c_postgres_logical_pitr_and_object_store_archive(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()

    # Exercise Postgres-shaped logical snapshot & atomic restore with bytes/datetime/JSON types
    pg_store = RelationalStore(dialect="sqlite", db_path=tmp_path / "pg_sim.sqlite", store_name="pitr_pg_sim")
    try:
        pg_store.execute(
            """
            CREATE TABLE records (
                id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                blob BLOB,
                created_iso TEXT
            )
            """
        )
        sample_ts = datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)
        sample_day = date(2026, 12, 1)
        sample_dec = Decimal("12.34")
        encoded_json = json.dumps({"ts": sample_ts.isoformat(), "day": sample_day.isoformat(), "dec": str(sample_dec)})
        pg_store.execute(
            "INSERT INTO records (id, payload, blob, created_iso) VALUES (?, ?, ?, ?)",
            ("r1", encoded_json, b"\x00\x01\xffbin", sample_ts.isoformat()),
        )
        pg_store.execute(
            "INSERT INTO records (id, payload, blob, created_iso) VALUES (?, ?, ?, ?)",
            ("r2", '{"ok":true}', b"second", sample_day.isoformat()),
        )

        ckpt = create_pitr_checkpoint(
            label="pg-test",
            state_dir=state,
            postgres_store=pg_store,
            postgres_tables=["records"],
        )
        assert "postgres" in ckpt
        assert ckpt["postgres"]["table_count"] == 1
        assert ckpt["postgres"]["row_count"] == 2
        ckpt_id = str(ckpt["checkpoint_id"])

        # Upload PITR checkpoint & full backup archive to ObjectStore
        obj_store = LocalFSObjectStore(tmp_path / "remote_obj")
        uploaded = upload_pitr_checkpoint_to_object_store(ckpt_id, state_dir=state, object_store=obj_store)
        assert uploaded["checkpoint_id"] == ckpt_id

        # Mutate & wipe DB rows
        pg_store.execute("DELETE FROM records")
        assert pg_store.fetchall("SELECT * FROM records") == []

        # Re-download PITR checkpoint into fresh state dir and restore
        fresh_state = tmp_path / "fresh_state"
        fresh_state.mkdir()
        downloaded_dir = download_pitr_checkpoint_from_object_store(
            ckpt_id,
            state_dir=fresh_state,
            object_store=obj_store,
        )
        assert (downloaded_dir / "postgres_logical.json.gz").is_file()

        restored = restore_pitr_checkpoint(ckpt_id, state_dir=fresh_state, postgres_store=pg_store)
        assert "postgres:records" in restored

        rows = pg_store.fetchall("SELECT * FROM records ORDER BY id ASC")
        assert len(rows) == 2
        assert rows[0]["id"] == "r1"
        assert bytes(rows[0]["blob"]) == b"\x00\x01\xffbin"
        assert rows[1]["id"] == "r2"
        assert bytes(rows[1]["blob"]) == b"second"

        # Tamper detection on postgres_logical.json.gz
        (downloaded_dir / "postgres_logical.json.gz").write_bytes(b"corrupted")
        with pytest.raises(ValueError, match="checksum mismatch"):
            restore_pitr_checkpoint(ckpt_id, state_dir=fresh_state, postgres_store=pg_store)
    finally:
        pg_store.close()

    # Backup upload & download helpers + create_backup(object_store=...)
    remote_backups = LocalFSObjectStore(tmp_path / "remote_backups")
    assert BatchJobStore(state / "api_files" / "batches.sqlite") is not None
    # Verify upload_backup_to_object_store + download_backup_from_object_store
    sample_arc = tmp_path / "manual-snap.tar.gz"
    sample_arc.write_bytes(b"tar-gz-bytes")
    meta = upload_backup_to_object_store(sample_arc, object_store=remote_backups)
    dl_path = download_backup_from_object_store(meta.key, tmp_path / "dl", object_store=remote_backups)
    assert dl_path.read_bytes() == b"tar-gz-bytes"

    # Also exercise create_backup(..., object_store=...) end-to-end with patched _state_dir
    import openprogram.operations.backup as backup_mod

    orig_state = backup_mod._state_dir
    backup_mod._state_dir = lambda: state
    try:
        (state / "config.json").write_text('{"v": 1}\n', encoding="utf-8")
        arc = create_backup(label="remote", object_store=remote_backups)
        keys = remote_backups.list_keys("backups/")
        assert any(arc.name in k for k in keys)
    finally:
        backup_mod._state_dir = orig_state
