"""Durable OpenAI-compatible ``/v1/batches`` job queue, JSONL parser, and execution engine."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Awaitable, Callable

from openprogram.state import work
from openprogram.state.api_files import ApiFileStore, get_api_file_store
from openprogram.state.authority import sanitize_authority_snapshot
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_log = logging.getLogger(__name__)

SUPPORTED_BATCH_ENDPOINTS = frozenset({
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/embeddings",
})
MAX_BATCH_REQUESTS = 10_000
BATCH_COST_MULTIPLIER = 0.5

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create api_batches table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS api_batches (
                batch_id TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL,
                input_file_id TEXT NOT NULL,
                output_file_id TEXT,
                error_file_id TEXT,
                completion_window TEXT NOT NULL,
                status TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                org_id TEXT,
                total_requests INTEGER NOT NULL,
                completed_requests INTEGER NOT NULL DEFAULT 0,
                failed_requests INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                in_progress_at INTEGER,
                expires_at INTEGER NOT NULL,
                completed_at INTEGER,
                failed_at INTEGER,
                cancelling_at INTEGER,
                cancelled_at INTEGER,
                metadata_json TEXT,
                errors_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_api_batches_ws_created
                ON api_batches(workspace_id, created_at DESC);
        """,
    ),
    SchemaMigration(
        version=2,
        description="add batch worker lease and attenuated caller authority",
        sql_sqlite="""
            ALTER TABLE api_batches ADD COLUMN claimed_by TEXT;
            ALTER TABLE api_batches ADD COLUMN lease_expires_at INTEGER;
            ALTER TABLE api_batches ADD COLUMN authority_json TEXT;
            CREATE INDEX IF NOT EXISTS idx_api_batches_claim_lease
                ON api_batches(status, lease_expires_at);
        """,
        sql_postgres="""
            ALTER TABLE api_batches ADD COLUMN IF NOT EXISTS claimed_by TEXT;
            ALTER TABLE api_batches ADD COLUMN IF NOT EXISTS lease_expires_at BIGINT;
            ALTER TABLE api_batches ADD COLUMN IF NOT EXISTS authority_json TEXT;
            CREATE INDEX IF NOT EXISTS idx_api_batches_claim_lease
                ON api_batches(status, lease_expires_at);
        """,
    ),
)


def parse_batch_jsonl(raw: bytes, *, expected_endpoint: str) -> list[dict[str, Any]]:
    """Validate and parse OpenAI Batch JSONL input lines strictly."""
    if expected_endpoint not in SUPPORTED_BATCH_ENDPOINTS:
        raise ValueError(f"unsupported batch endpoint: {expected_endpoint!r}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("batch input file must be valid UTF-8") from exc

    items: list[dict[str, Any]] = []
    seen_custom_ids: set[str] = set()
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {line_no}: invalid JSON ({exc.msg})") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"line {line_no}: batch item must be a JSON object")
        custom_id = obj.get("custom_id")
        if not isinstance(custom_id, str) or not custom_id.strip():
            raise ValueError(f"line {line_no}: custom_id must be a non-empty string")
        clean_id = custom_id.strip()
        if clean_id in seen_custom_ids:
            raise ValueError(f"line {line_no}: duplicate custom_id {clean_id!r}")
        seen_custom_ids.add(clean_id)
        method = str(obj.get("method") or "").upper()
        if method != "POST":
            raise ValueError(f"line {line_no}: method must be POST, got {method!r}")
        url = str(obj.get("url") or "").strip()
        if url != expected_endpoint:
            raise ValueError(
                f"line {line_no}: url {url!r} does not match batch endpoint {expected_endpoint!r}"
            )
        body = obj.get("body")
        if not isinstance(body, dict):
            raise ValueError(f"line {line_no}: body must be a JSON object")
        items.append({
            "custom_id": clean_id,
            "method": "POST",
            "url": url,
            "body": body,
        })
        if len(items) > MAX_BATCH_REQUESTS:
            raise ValueError(f"batch exceeds maximum of {MAX_BATCH_REQUESTS} requests")
    if not items:
        raise ValueError("batch input file contains no request items")
    return items


def _row_to_batch_dict(row: Any) -> dict[str, Any]:
    meta_raw = row["metadata_json"]
    errors_raw = row["errors_json"]
    metadata = json.loads(str(meta_raw)) if meta_raw else None
    errors = json.loads(str(errors_raw)) if errors_raw else None
    out: dict[str, Any] = {
        "id": str(row["batch_id"]),
        "object": "batch",
        "endpoint": str(row["endpoint"]),
        "errors": errors,
        "input_file_id": str(row["input_file_id"]),
        "completion_window": str(row["completion_window"]),
        "status": str(row["status"]),
        "output_file_id": str(row["output_file_id"]) if row["output_file_id"] else None,
        "error_file_id": str(row["error_file_id"]) if row["error_file_id"] else None,
        "created_at": int(row["created_at"]),
        "in_progress_at": int(row["in_progress_at"]) if row["in_progress_at"] is not None else None,
        "expires_at": int(row["expires_at"]),
        "completed_at": int(row["completed_at"]) if row["completed_at"] is not None else None,
        "failed_at": int(row["failed_at"]) if row["failed_at"] is not None else None,
        "cancelling_at": int(row["cancelling_at"]) if row["cancelling_at"] is not None else None,
        "cancelled_at": int(row["cancelled_at"]) if row["cancelled_at"] is not None else None,
        "request_counts": {
            "total": int(row["total_requests"]),
            "completed": int(row["completed_requests"]),
            "failed": int(row["failed_requests"]),
        },
        "discount_percent": 50,
        "cost_multiplier": BATCH_COST_MULTIPLIER,
        "pricing_tier": "batch_50pct",
        "workspace_id": str(row["workspace_id"]),
        "metadata": metadata,
    }
    if row["org_id"] is not None:
        out["org_id"] = str(row["org_id"])
    auth_raw = row["authority_json"] if "authority_json" in row.keys() else None
    if auth_raw:
        try:
            parsed_auth = json.loads(str(auth_raw))
            if isinstance(parsed_auth, dict):
                out["authority"] = parsed_auth
        except (TypeError, ValueError):
            pass
    if "claimed_by" in row.keys() and row["claimed_by"]:
        out["claimed_by"] = str(row["claimed_by"])
    if "lease_expires_at" in row.keys() and row["lease_expires_at"] is not None:
        out["lease_expires_at"] = int(row["lease_expires_at"])
    return out


class BatchJobStore:
    """Thread-safe durable store & executor for ``/v1/batches``."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        from openprogram.state.paths import get_state_dir

        resolved_db = Path(db_path) if db_path is not None else (get_state_dir() / "api_files" / "batches.sqlite")
        self._lock = threading.RLock()
        self._store = store or open_relational_store("api_batches", resolved_db)
        self._store.apply_migrations("api_batches", _MIGRATIONS)

    def create_batch(
        self,
        *,
        input_file_id: str,
        endpoint: str,
        completion_window: str = "24h",
        metadata: dict[str, str] | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        authority: dict[str, Any] | None = None,
        file_store: ApiFileStore | None = None,
    ) -> dict[str, Any]:
        clean_ep = str(endpoint or "").strip()
        if clean_ep not in SUPPORTED_BATCH_ENDPOINTS:
            raise ValueError(f"unsupported batch endpoint: {clean_ep!r}")
        clean_win = str(completion_window or "24h").strip()
        if clean_win != "24h":
            raise ValueError("only completion_window='24h' is supported")
        clean_ws = str(workspace_id or "default").strip() or "default"
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        files = file_store or get_api_file_store()
        loaded = files.read_content(input_file_id, workspace_id=clean_ws)
        if loaded is None:
            raise FileNotFoundError(f"input_file_id {input_file_id!r} not found")
        _meta, raw = loaded
        items = parse_batch_jsonl(raw, expected_endpoint=clean_ep)

        clean_meta = None
        if isinstance(metadata, dict):
            clean_meta = {str(k): str(v) for k, v in list(metadata.items())[:16]}
        auth_snap = sanitize_authority_snapshot(
            authority,
            workspace_id=clean_ws,
            org_id=clean_org,
        )
        now = int(time.time())
        batch_id = f"batch_{secrets.token_hex(12)}"
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO api_batches (
                    batch_id, endpoint, input_file_id, completion_window, status,
                    workspace_id, org_id, total_requests, completed_requests,
                    failed_requests, created_at, expires_at, metadata_json, authority_json
                ) VALUES (?, ?, ?, ?, 'validating', ?, ?, ?, 0, 0, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    clean_ep,
                    input_file_id,
                    clean_win,
                    clean_ws,
                    clean_org,
                    len(items),
                    now,
                    now + 86_400,
                    json.dumps(clean_meta, ensure_ascii=False) if clean_meta is not None else None,
                    json.dumps(auth_snap, ensure_ascii=False) if auth_snap is not None else None,
                ),
            )
        work.added(work.BATCHES)
        rec = self.get_batch(batch_id, workspace_id=clean_ws)
        assert rec is not None
        return rec

    def next_due(self) -> float | None:
        """When the next batch may be claimed: now for a waiting one, else when a lease runs out."""
        with self._lock:
            row = self._store.fetchone(
                "SELECT MIN(CASE status WHEN 'validating' THEN created_at ELSE lease_expires_at END) AS due "
                "FROM api_batches WHERE status = 'validating' OR (status = 'in_progress' AND lease_expires_at IS NOT NULL)")
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def get_batch(
        self,
        batch_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        row = self._store.fetchone(
            "SELECT * FROM api_batches WHERE batch_id = ?",
            (str(batch_id or ""),),
        )
        if row is None:
            return None
        if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
            return None
        return _row_to_batch_dict(row)

    def list_batches(
        self,
        *,
        workspace_id: str | None = None,
        limit: int = 20,
        after: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if after is not None and after.strip():
            if workspace_id is not None:
                anchor = self._store.fetchone(
                    "SELECT created_at FROM api_batches WHERE batch_id = ? AND workspace_id = ?",
                    (after.strip(), workspace_id),
                )
            else:
                anchor = self._store.fetchone(
                    "SELECT created_at FROM api_batches WHERE batch_id = ?",
                    (after.strip(),),
                )
            if anchor is not None:
                clauses.append("(created_at < ? OR (created_at = ? AND batch_id > ?))")
                params.extend([int(anchor["created_at"]), int(anchor["created_at"]), after.strip()])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(100, int(limit)))
        rows = self._store.fetchall(
            f"SELECT * FROM api_batches {where} ORDER BY created_at DESC, batch_id ASC LIMIT ?",
            (*params, lim),
        )
        return [_row_to_batch_dict(r) for r in rows]

    def request_cancel(
        self,
        batch_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock:
            existing = self.get_batch(batch_id, workspace_id=workspace_id)
            if existing is None:
                return None
            status = existing["status"]
            if status in {"completed", "failed", "cancelled", "expired"}:
                return existing
            next_status = "cancelled" if status == "validating" else "cancelling"
            cancelled_at = now if next_status == "cancelled" else None
            with self._store.transaction():
                self._store.execute(
                    """
                    UPDATE api_batches
                    SET status = ?, cancelling_at = COALESCE(cancelling_at, ?), cancelled_at = COALESCE(cancelled_at, ?)
                    WHERE batch_id = ?
                    """,
                    (next_status, now, cancelled_at, batch_id),
                )
        return self.get_batch(batch_id, workspace_id=workspace_id)

    def claim_next_pending_batch(
        self,
        *,
        worker_id: str | None = None,
        lease_ttl_s: int = 300,
    ) -> dict[str, Any] | None:
        """Atomically claim the oldest ``validating`` or lease-expired ``in_progress`` batch."""
        now = int(time.time())
        lease_until = now + max(10, int(lease_ttl_s))
        claimer = str(worker_id or "worker")
        skip_locked = " FOR UPDATE SKIP LOCKED" if self._store.dialect == "postgres" else ""
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    f"""
                    SELECT batch_id FROM api_batches
                    WHERE status = 'validating'
                       OR (status = 'in_progress' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                    ORDER BY created_at ASC
                    LIMIT 1{skip_locked}
                    """,
                    (now,),
                )
                if row is None:
                    return None
                bid = str(row["batch_id"])
                cur = self._store.execute(
                    """
                    UPDATE api_batches
                    SET status = 'in_progress',
                        in_progress_at = COALESCE(in_progress_at, ?),
                        claimed_by = ?,
                        lease_expires_at = ?
                    WHERE batch_id = ?
                      AND (
                        status = 'validating'
                        OR (status = 'in_progress' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                      )
                    """,
                    (now, claimer, lease_until, bid, now),
                )
                if cur.rowcount != 1:
                    return None
            return self.get_batch(bid)

    def renew_batch_lease(
        self,
        batch_id: str,
        *,
        worker_id: str | None = None,
        lease_ttl_s: int = 300,
    ) -> bool:
        """Extend the execution lease on an active batch."""
        now = int(time.time())
        lease_until = now + max(10, int(lease_ttl_s))
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                """
                UPDATE api_batches
                SET lease_expires_at = ?, claimed_by = COALESCE(?, claimed_by)
                WHERE batch_id = ? AND status = 'in_progress'
                """,
                (lease_until, str(worker_id) if worker_id else None, batch_id),
            )
            return cur.rowcount == 1

    def _mark_failed(self, batch_id: str, code: str, message: str) -> dict[str, Any]:
        now = int(time.time())
        err_payload = {"object": "list", "data": [{"code": code, "message": message}]}
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE api_batches
                SET status = 'failed',
                    failed_at = COALESCE(failed_at, ?),
                    lease_expires_at = NULL,
                    errors_json = ?
                WHERE batch_id = ? AND status IN ('validating', 'in_progress', 'cancelling')
                """,
                (now, json.dumps(err_payload, ensure_ascii=False), batch_id),
            )
        rec = self.get_batch(batch_id)
        assert rec is not None
        return rec

    def _begin_execution(
        self,
        batch_id: str,
        *,
        file_store: ApiFileStore | None,
        already_claimed: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], ApiFileStore]:
        files = file_store or get_api_file_store()
        with self._lock:
            batch = self.get_batch(batch_id)
            if batch is None:
                raise FileNotFoundError(f"batch {batch_id!r} not found")
            terminal_or_active = {"completed", "failed", "cancelled", "expired"}
            if not already_claimed:
                terminal_or_active.add("in_progress")
            if batch["status"] in terminal_or_active:
                raise ValueError(f"batch {batch_id!r} cannot execute from status {batch['status']!r}")
            try:
                loaded = files.read_content(batch["input_file_id"], workspace_id=batch["workspace_id"])
                if loaded is None:
                    raise FileNotFoundError(f"input file {batch['input_file_id']!r} not found")
                _meta, raw = loaded
                items = parse_batch_jsonl(raw, expected_endpoint=batch["endpoint"])
            except Exception as exc:
                self._mark_failed(batch_id, "input_invalid", str(exc))
                raise
            if batch["status"] != "in_progress":
                now = int(time.time())
                with self._store.transaction():
                    self._store.execute(
                        "UPDATE api_batches SET status = 'in_progress', in_progress_at = COALESCE(in_progress_at, ?) WHERE batch_id = ?",
                        (now, batch_id),
                    )
        return batch, items, files

    def _finish_execution(
        self,
        batch: dict[str, Any],
        files: ApiFileStore,
        *,
        output_lines: list[str],
        error_lines: list[str],
        completed_count: int,
        failed_count: int,
        cancelled: bool,
    ) -> dict[str, Any]:
        out_file_id: str | None = None
        err_file_id: str | None = None
        if output_lines:
            out_meta = files.create_file(
                f"{batch['id']}_output.jsonl",
                ("\n".join(output_lines) + "\n").encode("utf-8"),
                purpose="batch_output",
                mime_type="application/jsonl",
                workspace_id=batch["workspace_id"],
                org_id=batch.get("org_id"),
            )
            out_file_id = out_meta["id"]
        if error_lines:
            err_meta = files.create_file(
                f"{batch['id']}_error.jsonl",
                ("\n".join(error_lines) + "\n").encode("utf-8"),
                purpose="batch_output",
                mime_type="application/jsonl",
                workspace_id=batch["workspace_id"],
                org_id=batch.get("org_id"),
            )
            err_file_id = err_meta["id"]
        now = int(time.time())
        final_status = "cancelled" if cancelled else "completed"
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE api_batches
                SET status = ?,
                    output_file_id = ?,
                    error_file_id = ?,
                    completed_requests = ?,
                    failed_requests = ?,
                    completed_at = ?,
                    cancelled_at = ?
                WHERE batch_id = ?
                """,
                (
                    final_status,
                    out_file_id,
                    err_file_id,
                    completed_count,
                    failed_count,
                    None if cancelled else now,
                    now if cancelled else None,
                    batch["id"],
                ),
            )
        updated = self.get_batch(batch["id"])
        assert updated is not None
        return updated

    @staticmethod
    def _format_outcome(
        item: dict[str, Any],
        *,
        status_code: int | None = None,
        body: dict[str, Any] | None = None,
        error: tuple[str, str] | None = None,
    ) -> tuple[bool, str]:
        req_id = f"batch_req_{secrets.token_hex(8)}"
        if error is None and status_code is not None and 200 <= int(status_code) < 300:
            line = json.dumps({
                "id": req_id,
                "custom_id": item["custom_id"],
                "response": {
                    "status_code": int(status_code),
                    "request_id": req_id,
                    "body": body or {},
                },
                "error": None,
            }, ensure_ascii=False)
            return True, line
        err_code = error[0] if error else f"http_{status_code or 500}"
        err_msg = error[1] if error else str((body or {}).get("error") or "batch item failed")
        line = json.dumps({
            "id": req_id,
            "custom_id": item["custom_id"],
            "response": None,
            "error": {"code": err_code, "message": err_msg},
        }, ensure_ascii=False)
        return False, line

    def execute_batch(
        self,
        batch_id: str,
        executor_fn: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]],
        *,
        file_store: ApiFileStore | None = None,
        already_claimed: bool = False,
    ) -> dict[str, Any]:
        """Execute a batch synchronously item-by-item and persist JSONL output/error files."""
        batch, items, files = self._begin_execution(
            batch_id,
            file_store=file_store,
            already_claimed=already_claimed,
        )
        output_lines: list[str] = []
        error_lines: list[str] = []
        completed_cnt = 0
        failed_cnt = 0
        cancelled = False

        for item in items:
            cur = self.get_batch(batch_id)
            if cur is None or cur["status"] in {"cancelling", "cancelled"}:
                cancelled = True
                break
            try:
                status_code, resp_body = executor_fn(item)
                ok, line = self._format_outcome(item, status_code=status_code, body=resp_body)
            except Exception as exc:
                _log.debug("batch %s item %s failed", batch_id, item["custom_id"], exc_info=True)
                ok, line = self._format_outcome(item, error=("execution_error", str(exc)))
            if ok:
                output_lines.append(line)
                completed_cnt += 1
            else:
                error_lines.append(line)
                failed_cnt += 1

        return self._finish_execution(
            batch,
            files,
            output_lines=output_lines,
            error_lines=error_lines,
            completed_count=completed_cnt,
            failed_count=failed_cnt,
            cancelled=cancelled,
        )

    async def execute_batch_async(
        self,
        batch_id: str,
        async_executor: Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]],
        *,
        file_store: ApiFileStore | None = None,
        max_concurrency: int = 4,
        already_claimed: bool = False,
    ) -> dict[str, Any]:
        """Execute a batch asynchronously with bounded concurrency and ordered JSONL output."""
        batch, items, files = await asyncio.to_thread(
            self._begin_execution,
            batch_id,
            file_store=file_store,
            already_claimed=already_claimed,
        )
        sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        cancel_lock = asyncio.Lock()
        cancelled = False
        results: list[tuple[int, bool, str]] = []

        async def _run_item(idx: int, item: dict[str, Any]) -> None:
            nonlocal cancelled
            async with sem:
                async with cancel_lock:
                    if cancelled:
                        return
                cur = await asyncio.to_thread(self.get_batch, batch_id)
                if cur is None or cur["status"] in {"cancelling", "cancelled"}:
                    async with cancel_lock:
                        cancelled = True
                    return
                try:
                    status_code, resp_body = await async_executor(item)
                    ok, line = self._format_outcome(item, status_code=status_code, body=resp_body)
                except Exception as exc:
                    _log.debug("batch %s async item %s failed", batch_id, item["custom_id"], exc_info=True)
                    ok, line = self._format_outcome(item, error=("execution_error", str(exc)))
                results.append((idx, ok, line))

        await asyncio.gather(*(_run_item(idx, item) for idx, item in enumerate(items)))
        results.sort(key=lambda r: r[0])
        output_lines = [line for _, ok, line in results if ok]
        error_lines = [line for _, ok, line in results if not ok]
        completed_cnt = len(output_lines)
        failed_cnt = len(error_lines)

        return await asyncio.to_thread(
            self._finish_execution,
            batch,
            files,
            output_lines=output_lines,
            error_lines=error_lines,
            completed_count=completed_cnt,
            failed_count=failed_cnt,
            cancelled=cancelled,
        )

    def close(self) -> None:
        self._store.close()


_BATCH_STORE_LOCK = threading.Lock()
_DEFAULT_BATCH_STORE: BatchJobStore | None = None


def get_batch_job_store() -> BatchJobStore:
    """Return the process-wide :class:`BatchJobStore` singleton."""
    global _DEFAULT_BATCH_STORE
    with _BATCH_STORE_LOCK:
        if _DEFAULT_BATCH_STORE is None:
            _DEFAULT_BATCH_STORE = BatchJobStore()
        return _DEFAULT_BATCH_STORE


def reset_batch_job_store() -> None:
    """Close and reset the process-wide :class:`BatchJobStore` singleton."""
    global _DEFAULT_BATCH_STORE
    with _BATCH_STORE_LOCK:
        inst = _DEFAULT_BATCH_STORE
        _DEFAULT_BATCH_STORE = None
    if inst is not None:
        inst.close()


__all__ = [
    "BatchJobStore",
    "MAX_BATCH_REQUESTS",
    "SUPPORTED_BATCH_ENDPOINTS",
    "get_batch_job_store",
    "parse_batch_jsonl",
    "reset_batch_job_store",
]
