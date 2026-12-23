"""Durable tenant-scoped OpenAI ``/v1/files`` metadata store and private blob storage."""
from __future__ import annotations

import hashlib
import logging
import mimetypes
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any

_log = logging.getLogger(__name__)

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.object_store import (
    LocalFSObjectStore,
    ObjectStore,
    configured_object_store_backend,
    open_object_store,
)
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

MAX_API_FILE_BYTES = 50 * 1024 * 1024
ALLOWED_FILE_PURPOSES = frozenset({
    "assistants",
    "batch",
    "batch_output",
    "vision",
    "user_data",
    "fine-tune",
    "evals",
})
_FILE_ID_RE = re.compile(r"^file[-_][a-zA-Z0-9]{8,64}$")

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create api_files metadata table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS api_files (
                file_id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                purpose TEXT NOT NULL,
                bytes INTEGER NOT NULL,
                mime_type TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                org_id TEXT,
                created_at INTEGER NOT NULL,
                expires_at INTEGER,
                status TEXT NOT NULL DEFAULT 'processed'
            );
            CREATE INDEX IF NOT EXISTS idx_api_files_ws_created
                ON api_files(workspace_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_api_files_purpose
                ON api_files(purpose);
        """,
    ),
)


def _infer_mime_type(filename: str, content: bytes, explicit: str | None) -> str:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.split(";", 1)[0].strip().lower()
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    lower_name = filename.lower()
    if lower_name.endswith(".jsonl"):
        return "application/jsonl"
    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    if b"\x00" not in content[:4096]:
        try:
            content[:4096].decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            return "application/octet-stream"
    return "application/octet-stream"


def _row_to_file_dict(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(row["file_id"]),
        "object": "file",
        "bytes": int(row["bytes"]),
        "created_at": int(row["created_at"]),
        "filename": str(row["filename"]),
        "purpose": str(row["purpose"]),
        "status": str(row["status"] or "processed"),
        "mime_type": str(row["mime_type"]),
        "sha256": str(row["sha256"]),
        "workspace_id": str(row["workspace_id"]),
    }
    if row["org_id"] is not None:
        out["org_id"] = str(row["org_id"])
    if row["expires_at"] is not None:
        out["expires_at"] = int(row["expires_at"])
    return out


class ApiFileStore:
    """Thread-safe durable metadata + atomic 0600 blob storage for ``/v1/files``."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        blobs_dir: Path | str | None = None,
        store: RelationalStore | None = None,
        object_store: ObjectStore | None = None,
    ) -> None:
        from openprogram.state.paths import get_state_dir

        base = get_state_dir() / "api_files"
        resolved_db = Path(db_path) if db_path is not None else (base / "files.sqlite")
        self._blobs_dir = (
            Path(blobs_dir)
            if blobs_dir is not None
            else (resolved_db.parent / "blobs")
        )
        self._blobs_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        if object_store is not None:
            self._object_store: ObjectStore = object_store
        elif configured_object_store_backend() == "s3":
            self._object_store = open_object_store("api_files")
        else:
            self._object_store = LocalFSObjectStore(self._blobs_dir)
        self._lock = threading.Lock()
        self._store = store or open_relational_store("api_files", resolved_db)
        self._store.apply_migrations("api_files", _MIGRATIONS)

    @staticmethod
    def _blob_key(file_id: str) -> str | None:
        if not _FILE_ID_RE.fullmatch(file_id):
            return None
        return f"{file_id}.bin"

    def _blob_path(self, file_id: str) -> Path | None:
        if not _FILE_ID_RE.fullmatch(file_id):
            return None
        return self._blobs_dir / f"{file_id}.bin"

    def create_file(
        self,
        filename: str,
        content: bytes,
        *,
        purpose: str = "user_data",
        mime_type: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        expires_at: int | None = None,
    ) -> dict[str, Any]:
        """Persist an uploaded file blob and its tenant-scoped metadata."""
        clean_name = Path(str(filename or "")).name.strip()
        if not clean_name:
            raise ValueError("filename must be non-empty")
        clean_purpose = str(purpose or "").strip()
        if clean_purpose not in ALLOWED_FILE_PURPOSES:
            raise ValueError(f"unsupported file purpose: {clean_purpose!r}")
        raw = bytes(content)
        if len(raw) > MAX_API_FILE_BYTES:
            raise ValueError(
                f"file exceeds maximum allowed size of {MAX_API_FILE_BYTES} bytes"
            )
        clean_ws = str(workspace_id or "default").strip() or "default"
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        detected_mime = _infer_mime_type(clean_name, raw, mime_type)
        digest = hashlib.sha256(raw).hexdigest()
        now = int(time.time())
        file_id = f"file-{secrets.token_hex(12)}"
        blob_key = self._blob_key(file_id)
        assert blob_key is not None

        with self._lock:
            self._object_store.put(
                blob_key,
                raw,
                content_type=detected_mime,
                metadata={
                    "file_id": file_id,
                    "filename": clean_name,
                    "purpose": clean_purpose,
                    "workspace_id": clean_ws,
                    "sha256": digest,
                },
            )
            try:
                with self._store.transaction():
                    self._store.execute(
                        """
                        INSERT INTO api_files (
                            file_id, filename, purpose, bytes, mime_type,
                            sha256, workspace_id, org_id, created_at, expires_at, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'processed')
                        """,
                        (
                            file_id,
                            clean_name,
                            clean_purpose,
                            len(raw),
                            detected_mime,
                            digest,
                            clean_ws,
                            clean_org,
                            now,
                            int(expires_at) if expires_at is not None else None,
                        ),
                    )
            except BaseException:
                try:
                    self._object_store.delete(blob_key)
                except Exception:
                    _log.debug("failed to clean up blob %s after DB insert failure", blob_key, exc_info=True)
                raise

        rec = self.get_file(file_id, workspace_id=clean_ws, include_expired=True)
        assert rec is not None
        return rec

    def get_file(
        self,
        file_id: str,
        *,
        workspace_id: str | None = None,
        include_expired: bool = False,
    ) -> dict[str, Any] | None:
        if not _FILE_ID_RE.fullmatch(str(file_id or "")):
            return None
        row = self._store.fetchone(
            "SELECT * FROM api_files WHERE file_id = ?",
            (file_id,),
        )
        if row is None:
            return None
        if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
            return None
        exp = row["expires_at"]
        if not include_expired and exp is not None and int(exp) <= int(time.time()):
            return None
        return _row_to_file_dict(row)

    def read_content(
        self,
        file_id: str,
        *,
        workspace_id: str | None = None,
    ) -> tuple[dict[str, Any], bytes] | None:
        meta = self.get_file(file_id, workspace_id=workspace_id)
        if meta is None:
            return None
        blob_key = self._blob_key(file_id)
        if blob_key is None:
            return None
        raw = self._object_store.get(blob_key)
        if raw is None:
            blob_path = self._blob_path(file_id)
            if blob_path is None or not blob_path.is_file():
                return None
            raw = blob_path.read_bytes()
        return meta, raw

    def presign_download(
        self,
        file_id: str,
        *,
        workspace_id: str | None = None,
        expires_s: int = 900,
    ) -> str | None:
        meta = self.get_file(file_id, workspace_id=workspace_id)
        if meta is None:
            return None
        blob_key = self._blob_key(file_id)
        if blob_key is None:
            return None
        return self._object_store.presign_get(blob_key, expires_s=expires_s)

    def list_files(
        self,
        *,
        purpose: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["(expires_at IS NULL OR expires_at > ?)"]
        params: list[Any] = [int(time.time())]
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if purpose is not None and purpose.strip():
            clauses.append("purpose = ?")
            params.append(purpose.strip())
        if after is not None and after.strip():
            if workspace_id is not None:
                anchor = self._store.fetchone(
                    "SELECT created_at FROM api_files WHERE file_id = ? AND workspace_id = ?",
                    (after.strip(), workspace_id),
                )
            else:
                anchor = self._store.fetchone(
                    "SELECT created_at FROM api_files WHERE file_id = ?",
                    (after.strip(),),
                )
            if anchor is not None:
                clauses.append("(created_at < ? OR (created_at = ? AND file_id > ?))")
                params.extend([int(anchor["created_at"]), int(anchor["created_at"]), after.strip()])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(1000, int(limit)))
        rows = self._store.fetchall(
            f"SELECT * FROM api_files {where} ORDER BY created_at DESC, file_id ASC LIMIT ?",
            (*params, lim),
        )
        return [_row_to_file_dict(r) for r in rows]

    def delete_file(
        self,
        file_id: str,
        *,
        workspace_id: str | None = None,
    ) -> bool:
        blob_key = self._blob_key(str(file_id or ""))
        if blob_key is None:
            return False
        with self._lock:
            existing = self.get_file(file_id, workspace_id=workspace_id)
            if existing is None:
                return False
            with self._store.transaction():
                cur = self._store.execute(
                    "DELETE FROM api_files WHERE file_id = ?",
                    (file_id,),
                )
            deleted = cur.rowcount > 0
            if deleted:
                self._object_store.delete(blob_key)
                blob_path = self._blob_path(file_id)
                if blob_path is not None:
                    blob_path.unlink(missing_ok=True)
            return deleted

    def close(self) -> None:
        self._store.close()


_FILE_STORE_LOCK = threading.Lock()
_DEFAULT_FILE_STORE: ApiFileStore | None = None


def get_api_file_store() -> ApiFileStore:
    """Return the process-wide :class:`ApiFileStore` singleton."""
    global _DEFAULT_FILE_STORE
    with _FILE_STORE_LOCK:
        if _DEFAULT_FILE_STORE is None:
            _DEFAULT_FILE_STORE = ApiFileStore()
        return _DEFAULT_FILE_STORE


def reset_api_file_store() -> None:
    """Close and reset the process-wide :class:`ApiFileStore` singleton."""
    global _DEFAULT_FILE_STORE
    with _FILE_STORE_LOCK:
        inst = _DEFAULT_FILE_STORE
        _DEFAULT_FILE_STORE = None
    if inst is not None:
        inst.close()


__all__ = [
    "ALLOWED_FILE_PURPOSES",
    "ApiFileStore",
    "MAX_API_FILE_BYTES",
    "get_api_file_store",
    "reset_api_file_store",
]
