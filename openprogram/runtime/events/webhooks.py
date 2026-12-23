"""Outbound HMAC-signed webhook subscriptions, SSRF validation, retries, and SQLite DLQ."""
from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable
import uuid

from openprogram.host._platform import background_passes
from openprogram.host.security.url_policy import (
    URLPolicyError,
    URLTrustClass,
    evaluate_url,
    resolve_all,
)
from openprogram.host._platform import changes
from openprogram.state import work
from openprogram.state.backend_adapter import stores_shared
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes, is_envelope
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store
from openprogram.state.secrets.removal import redact_pii_and_secrets
from openprogram.state.trace_context import current_traceparent
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")
# Its pinned transports subclass httpx's: loaded where a webhook is sent.
safe_http = on_use("openprogram.host.security.safe_http")

_WEBHOOK_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create webhook_subscriptions and webhook_deliveries tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS webhook_subscriptions ("
            "webhook_id TEXT PRIMARY KEY, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "url TEXT NOT NULL, "
            "event_types_json TEXT NOT NULL, "
            "secret_enc_json TEXT NOT NULL, "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_wh_sub_ws ON webhook_subscriptions(workspace_id, enabled);"
            "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
            "delivery_id TEXT PRIMARY KEY, "
            "webhook_id TEXT NOT NULL, "
            "event_id TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "max_attempts INTEGER NOT NULL DEFAULT 3, "
            "next_retry_at REAL NOT NULL DEFAULT 0, "
            "last_status_code INTEGER, "
            "last_error TEXT, "
            "created_at REAL NOT NULL, "
            "delivered_at REAL, "
            "updated_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_wh_deliv_status ON webhook_deliveries(status, next_retry_at);"
        ),
    ),
)

_log = logging.getLogger(__name__)
#: A delivery in flight this long is taken as given up and tried again.
_LEASE_SECONDS = 300.0
#: A look at the deliveries even when none was announced: another process may have queued one.
_RESYNC_SECONDS = 300.0
#: The longest wait for a retry: the clock of a wait may stand still while the computer sleeps.
_SLICE_SECONDS = 60.0
#: How long the subscriptions are taken from memory.
_KNOWN_SECONDS = 60.0


@dataclass(frozen=True)
class WebhookSubscription:
    webhook_id: str
    url: str
    event_types: tuple[str, ...] = ("*",)
    workspace_id: str = "default"
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True)
class WebhookDelivery:
    delivery_id: str
    webhook_id: str
    event_id: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    attempts: int = 0
    max_attempts: int = 3
    next_retry_at: float = 0.0
    last_status_code: int | None = None
    last_error: str | None = None
    created_at: float = 0.0
    delivered_at: float | None = None


def sign_webhook_payload(secret: str, timestamp: int, payload_bytes: bytes) -> str:
    """Compute ``sha256=<hex>`` signature over ``<timestamp>.<body_bytes>``."""
    signed = f"{int(timestamp)}.".encode("ascii") + payload_bytes
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def validate_webhook_url(url: str, *, allow_private_urls: bool = False) -> str:
    """Validate destination webhook URL against SSRF & scheme policy."""
    trust = URLTrustClass.OWNER_TOOL if allow_private_urls else URLTrustClass.UNTRUSTED_PUBLIC
    try:
        decision = evaluate_url(
            "outbound_webhook",
            "POST",
            url,
            trust_class=trust,
            allowed_methods=frozenset({"POST"}),
            resolver=(lambda host, port: ["127.0.0.1"]) if allow_private_urls else resolve_all,
            # Delivery goes through the managed client: decide as it will.
            proxy_resolves=not allow_private_urls and safe_http.proxy_resolves("runtime.webhooks.outbound", url),
        )
    except URLPolicyError as exc:
        raise ValueError(f"webhook url rejected ({exc}): {url}") from exc
    return decision.normalized_url


class WebhookStore:
    """Thread-safe WAL SQLite / PostgreSQL store for outbound webhook subscriptions and deliveries."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        state_dir: Path | str | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        self.path = Path(db_path)
        self._lock = threading.Lock()
        self._state_dir_override = Path(state_dir) if state_dir is not None else None
        self._store = store or open_relational_store("webhooks", self.path)
        self._store.apply_migrations("webhooks", _WEBHOOK_MIGRATIONS)
        #: The enabled subscriptions, when they were read, and how often they changed since.
        self._known: tuple[float, list[WebhookSubscription]] | None = None
        self._changes = 0

    def _subscriptions_changed(self) -> None:
        self._changes += 1
        self._known = None

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def _state_dir(self) -> Path:
        if self._state_dir_override is not None:
            return self._state_dir_override
        if os.environ.get("OPENPROGRAM_DATA_DIR"):
            from openprogram.state.paths import get_state_dir

            return Path(get_state_dir())
        return self.path.parent.parent if self.path.parent.name == "webhooks" else self.path.parent

    def _seal_secret(self, secret: str) -> str:
        env = encrypt_bytes(secret.encode("utf-8"), state_dir=self._state_dir())
        return json.dumps(env, ensure_ascii=False)

    def _open_secret(self, raw: str) -> str:
        if is_envelope(raw):
            return decrypt_bytes(raw, state_dir=self._state_dir()).decode("utf-8")
        return raw

    @staticmethod
    def _row_to_sub(row: Any) -> WebhookSubscription:
        return WebhookSubscription(
            webhook_id=str(row["webhook_id"]),
            url=str(row["url"]),
            event_types=tuple(str(t) for t in json.loads(row["event_types_json"] or '["*"]')),
            workspace_id=str(row["workspace_id"]),
            enabled=bool(row["enabled"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_delivery(row: Any) -> WebhookDelivery:
        return WebhookDelivery(
            delivery_id=str(row["delivery_id"]),
            webhook_id=str(row["webhook_id"]),
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            payload=json.loads(row["payload_json"] or "{}"),
            status=str(row["status"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            next_retry_at=float(row["next_retry_at"]),
            last_status_code=row["last_status_code"],
            last_error=row["last_error"],
            created_at=float(row["created_at"]),
            delivered_at=row["delivered_at"],
        )

    def create_subscription(
        self,
        url: str,
        *,
        event_types: list[str] | tuple[str, ...] | None = None,
        workspace_id: str = "default",
        secret: str | None = None,
        allow_private_urls: bool = False,
    ) -> tuple[WebhookSubscription, str]:
        normalized_url = validate_webhook_url(url, allow_private_urls=allow_private_urls)
        patterns = tuple(str(p).strip() for p in (event_types or ("*",)) if str(p).strip()) or ("*",)
        raw_secret = str(secret or f"whsec_{secrets.token_urlsafe(24)}")
        wid = f"wh_{uuid.uuid4().hex[:12]}"
        now = time.time()
        sealed = self._seal_secret(raw_secret)
        with self._lock:
            self._store.execute(
                """
                INSERT INTO webhook_subscriptions (
                    webhook_id, workspace_id, url, event_types_json, secret_enc_json, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (wid, workspace_id, normalized_url, json.dumps(list(patterns)), sealed, now, now),
            )
            self._subscriptions_changed()
        return (
            WebhookSubscription(
                webhook_id=wid,
                url=normalized_url,
                event_types=patterns,
                workspace_id=workspace_id,
                enabled=True,
                created_at=now,
                updated_at=now,
            ),
            raw_secret,
        )

    def list_subscriptions(self, *, workspace_id: str | None = None, enabled_only: bool = False) -> list[WebhookSubscription]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM webhook_subscriptions {where} ORDER BY created_at DESC",
                tuple(params),
            )
            return [self._row_to_sub(r) for r in rows]

    def subscriptions_for_events(self) -> list[WebhookSubscription]:
        """The enabled subscriptions, for a caller that asks at every event of the process.

        From memory: every change through this store is seen at once, one of
        another process within :data:`_KNOWN_SECONDS`.
        """
        known, changes_seen = self._known, self._changes
        if known is not None and time.monotonic() - known[0] < _KNOWN_SECONDS and not stores_shared():
            return known[1]
        found = self.list_subscriptions(enabled_only=True)
        with self._lock:
            if self._changes == changes_seen:  # else one of them may be missing here
                self._known = (time.monotonic(), found)
        return found

    def get_subscription_with_secret(self, webhook_id: str) -> tuple[WebhookSubscription, str] | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM webhook_subscriptions WHERE webhook_id = ?",
                (webhook_id,),
            )
            if row is None:
                return None
            return self._row_to_sub(row), self._open_secret(str(row["secret_enc_json"]))

    def delete_subscription(self, webhook_id: str) -> bool:
        with self._lock:
            cur = self._store.execute("DELETE FROM webhook_subscriptions WHERE webhook_id = ?", (webhook_id,))
            self._subscriptions_changed()
            return cur.rowcount > 0

    def enqueue_delivery(
        self,
        *,
        webhook_id: str,
        event_id: str,
        event_type: str,
        payload: dict[str, Any],
        max_attempts: int = 3,
    ) -> WebhookDelivery:
        did = f"whd_{uuid.uuid4().hex[:14]}"
        now = time.time()
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO webhook_deliveries (
                        delivery_id, webhook_id, event_id, event_type, payload_json,
                        status, attempts, max_attempts, next_retry_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                    """,
                    (
                        did,
                        webhook_id,
                        event_id,
                        event_type,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        max(1, int(max_attempts)),
                        now,
                        now,
                        now,
                    ),
                )
                row = self._store.fetchone("SELECT * FROM webhook_deliveries WHERE delivery_id = ?", (did,))
        work.added(work.WEBHOOKS)
        return self._row_to_delivery(row)

    def next_due(self) -> float | None:
        """When the next delivery may be tried, or one in flight counts as given up."""
        with self._lock:
            row = self._store.fetchone(
                "SELECT MIN(CASE status WHEN 'pending' THEN next_retry_at ELSE updated_at + ? END) AS due "
                "FROM webhook_deliveries WHERE status IN ('pending', 'in_flight')", (_LEASE_SECONDS,))
        return float(row["due"]) if row is not None and row["due"] is not None else None

    def get_delivery(self, delivery_id: str) -> WebhookDelivery | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
            )
            return self._row_to_delivery(row) if row is not None else None

    def list_dlq(self, *, limit: int = 100) -> list[WebhookDelivery]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM webhook_deliveries WHERE status = 'dead_lettered' ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            )
            return [self._row_to_delivery(r) for r in rows]

    def list_due_pending(
        self,
        *,
        now: float | None = None,
        limit: int = 50,
        lease_timeout_s: float = _LEASE_SECONDS,
    ) -> list[WebhookDelivery]:
        """List pending deliveries ready for delivery attempt, reclaiming stale ``in_flight`` rows."""
        cutoff = time.time() if now is None else float(now)
        stale_before = cutoff - max(1.0, float(lease_timeout_s))
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    UPDATE webhook_deliveries
                       SET status = 'pending',
                           last_error = COALESCE(last_error, 'stale in_flight lease reclaimed'),
                           updated_at = ?
                     WHERE status = 'in_flight' AND updated_at <= ?
                    """,
                    (cutoff, stale_before),
                )
                rows = self._store.fetchall(
                    """
                    SELECT * FROM webhook_deliveries
                     WHERE status = 'pending' AND next_retry_at <= ?
                     ORDER BY next_retry_at ASC, created_at ASC
                     LIMIT ?
                    """,
                    (cutoff, max(1, int(limit))),
                )
            return [self._row_to_delivery(r) for r in rows]

    def purge_workspace(self, workspace_id: str) -> dict[str, int]:
        """Delete subscriptions and their deliveries scoped to ``workspace_id``."""
        ws = str(workspace_id or "").strip()
        if not ws:
            return {"subscriptions_deleted": 0, "deliveries_deleted": 0}
        with self._lock:
            with self._store.transaction():
                wids = [
                    str(r["webhook_id"])
                    for r in self._store.fetchall(
                        "SELECT webhook_id FROM webhook_subscriptions WHERE workspace_id = ?",
                        (ws,),
                    )
                ]
                deliv_deleted = 0
                if wids:
                    marks = ", ".join("?" for _ in wids)
                    deliv_deleted = int(
                        self._store.execute(
                            f"DELETE FROM webhook_deliveries WHERE webhook_id IN ({marks})",
                            tuple(wids),
                        ).rowcount
                        or 0
                    )
                sub_deleted = int(
                    self._store.execute(
                        "DELETE FROM webhook_subscriptions WHERE workspace_id = ?",
                        (ws,),
                    ).rowcount
                    or 0
                )
            self._subscriptions_changed()
            return {
                "subscriptions_deleted": sub_deleted,
                "deliveries_deleted": deliv_deleted,
            }

    def record_attempt_outcome(
        self,
        delivery_id: str,
        *,
        ok: bool,
        status_code: int | None = None,
        error: str | None = None,
        backoff_base_s: float = 2.0,
    ) -> WebhookDelivery:
        now = time.time()
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    "SELECT * FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
                )
                if row is None:
                    raise KeyError(f"unknown webhook delivery: {delivery_id}")
                attempts = int(row["attempts"]) + 1
                max_attempts = int(row["max_attempts"])
                if ok:
                    new_status = "delivered"
                    delivered_at = now
                    next_retry = 0.0
                elif attempts >= max_attempts:
                    new_status = "dead_lettered"
                    delivered_at = row["delivered_at"]
                    next_retry = 0.0
                else:
                    new_status = "pending"
                    delivered_at = row["delivered_at"]
                    next_retry = now + backoff_base_s * (2 ** max(0, attempts - 1))
                self._store.execute(
                    """
                    UPDATE webhook_deliveries
                    SET status = ?, attempts = ?, next_retry_at = ?, last_status_code = ?,
                        last_error = ?, delivered_at = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (new_status, attempts, next_retry, status_code, error, delivered_at, now, delivery_id),
                )
                updated = self._store.fetchone(
                    "SELECT * FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
                )
        if new_status == "pending":
            work.added(work.WEBHOOKS)
        return self._row_to_delivery(updated)

    def claim_delivery(self, delivery_id: str) -> bool:
        """Atomically transition a ``pending`` delivery to ``in_flight``."""
        now = time.time()
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    """
                    UPDATE webhook_deliveries
                       SET status = 'in_flight', updated_at = ?
                     WHERE delivery_id = ? AND status = 'pending'
                    """,
                    (now, delivery_id),
                )
                return cur.rowcount == 1

    def reset_for_replay(self, delivery_id: str) -> WebhookDelivery:
        now = time.time()
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    """
                    UPDATE webhook_deliveries
                    SET status = 'pending', attempts = 0, next_retry_at = ?, last_error = NULL, updated_at = ?
                    WHERE delivery_id = ? AND status = 'dead_lettered'
                    """,
                    (now, now, delivery_id),
                )
                if cur.rowcount != 1:
                    existing = self._store.fetchone(
                        "SELECT status FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
                    )
                    if existing is None:
                        raise KeyError(f"unknown webhook delivery: {delivery_id}")
                    raise ValueError(f"delivery {delivery_id} status is {existing['status']!r}, not dead_lettered")
                row = self._store.fetchone(
                    "SELECT * FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
                )
        work.added(work.WEBHOOKS)
        return self._row_to_delivery(row)


def _default_post(
    url: str,
    headers: dict[str, str],
    body: bytes,
    *,
    timeout_s: float = 10.0,
    allow_private_urls: bool = False,
) -> tuple[int, str | None]:
    try:
        if allow_private_urls:
            with httpx.Client(follow_redirects=False, trust_env=False, timeout=timeout_s) as client:
                resp = client.post(url, headers=headers, content=body)
                code = int(resp.status_code)
        else:
            decision = evaluate_url(
                "runtime.webhooks.outbound",
                "POST",
                url,
                trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
                allowed_schemes=frozenset({"http", "https"}),
                allowed_methods=frozenset({"POST"}),
                proxy_resolves=safe_http.proxy_resolves("runtime.webhooks.outbound", url),
            )
            # A webhooks:write caller chose this URL: the managed client dials only
            # public addresses, checked again per request, and follows no redirect.
            # Only the status is read.
            with safe_http.safe_client("runtime.webhooks.outbound", timeout=timeout_s) as client:
                with client.stream("POST", decision.normalized_url, headers=headers, content=body) as resp:
                    code = int(resp.status_code)
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"
    if 300 <= code < 400:
        return code, f"HTTP {code} redirect blocked"
    if code >= 400:
        return code, f"HTTP {code}"
    return code, None


class WebhookDispatcher:
    """Matches EventBus events to webhook subscriptions and performs signed deliveries."""

    def __init__(
        self,
        store: WebhookStore,
        *,
        sender: Callable[[str, dict[str, str], bytes], tuple[int, str | None]] | None = None,
        allow_private_urls: bool = False,
        backoff_base_s: float = 0.0,
        redact_pii: bool = True,
    ) -> None:
        self.store = store
        self._allow_private_urls = allow_private_urls
        self._sender = sender or (
            lambda u, h, b: _default_post(u, h, b, allow_private_urls=self._allow_private_urls)
        )
        self._backoff_base_s = backoff_base_s
        self._redact_pii = bool(redact_pii)

    @staticmethod
    def _matches(patterns: tuple[str, ...], event_type: str) -> bool:
        return any(fnmatch.fnmatch(event_type, pat) for pat in patterns)

    def _build_payload(self, event: Any) -> tuple[str, str, dict[str, Any]]:
        event_type = str(getattr(event, "type", "") or "")
        event_id = str(getattr(event, "id", "") or uuid.uuid4().hex[:12])
        raw_inner = dict(getattr(event, "payload", None) or {})
        clean_inner = redact_pii_and_secrets(raw_inner) if self._redact_pii else raw_inner
        payload = {
            "event_id": event_id,
            "type": event_type,
            "ts": getattr(event, "ts", time.time()),
            "origin": getattr(event, "origin", "system"),
            "payload": clean_inner,
        }
        return event_type, event_id, payload

    def enqueue_event(self, event: Any, *, max_attempts: int = 3) -> list[WebhookDelivery]:
        """Persist pending deliveries for ``event`` without blocking on outbound HTTP."""
        event_type, event_id, payload = self._build_payload(event)
        raw_inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        raw_ws = raw_inner.get("workspace_id") if isinstance(raw_inner, dict) else None
        event_ws = raw_ws.strip() if isinstance(raw_ws, str) and raw_ws.strip() else None
        subs = self.store.subscriptions_for_events()
        queued: list[WebhookDelivery] = []
        for sub in subs:
            if event_ws is not None and sub.workspace_id not in (event_ws, "*"):
                continue
            if event_type == "ws.frame":
                if "ws.frame" not in sub.event_types:
                    continue
            elif not self._matches(sub.event_types, event_type):
                continue
            queued.append(
                self.store.enqueue_delivery(
                    webhook_id=sub.webhook_id,
                    event_id=event_id,
                    event_type=event_type,
                    payload=payload,
                    max_attempts=max_attempts,
                )
            )
        return queued

    def dispatch_event(self, event: Any, *, max_attempts: int = 3) -> list[WebhookDelivery]:
        outcomes: list[WebhookDelivery] = []
        for delivery in self.enqueue_event(event, max_attempts=max_attempts):
            outcomes.append(
                self.deliver_one(delivery.delivery_id, drain_retries=True, already_redacted=self._redact_pii)
            )
        return outcomes

    def deliver_one(
        self,
        delivery_id: str,
        *,
        drain_retries: bool = False,
        already_redacted: bool = False,
    ) -> WebhookDelivery:
        delivery = self.store.get_delivery(delivery_id)
        if delivery is None:
            raise KeyError(f"unknown delivery: {delivery_id}")
        sub_and_secret = self.store.get_subscription_with_secret(delivery.webhook_id)
        if sub_and_secret is None:
            return self.store.record_attempt_outcome(
                delivery_id, ok=False, status_code=0, error="subscription deleted", backoff_base_s=self._backoff_base_s
            )
        sub, secret = sub_and_secret
        try:
            url = validate_webhook_url(sub.url, allow_private_urls=self._allow_private_urls)
        except ValueError as exc:
            return self.store.record_attempt_outcome(
                delivery_id, ok=False, status_code=0, error=str(exc), backoff_base_s=self._backoff_base_s
            )
        outbound_payload = (
            redact_pii_and_secrets(delivery.payload)
            if (self._redact_pii and not already_redacted)
            else delivery.payload
        )
        body = json.dumps(outbound_payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        while True:
            if not self.store.claim_delivery(delivery.delivery_id):
                existing = self.store.get_delivery(delivery.delivery_id)
                return existing if existing is not None else delivery
            ts = int(time.time())
            headers = {
                "Content-Type": "application/json",
                "X-OpenProgram-Delivery-Id": delivery.delivery_id,
                "X-OpenProgram-Event": delivery.event_type,
                "X-OpenProgram-Timestamp": str(ts),
                "X-OpenProgram-Signature-256": sign_webhook_payload(secret, ts, body),
            }
            if tp := current_traceparent():
                headers["traceparent"] = tp
            code, err = self._sender(url, headers, body)
            ok = 200 <= code < 300
            delivery = self.store.record_attempt_outcome(
                delivery.delivery_id,
                ok=ok,
                status_code=code or None,
                error=err,
                backoff_base_s=self._backoff_base_s,
            )
            if ok or delivery.status == "dead_lettered" or not drain_retries:
                return delivery

    def replay_dlq(self, delivery_id: str) -> WebhookDelivery:
        self.store.reset_for_replay(delivery_id)
        return self.deliver_one(delivery_id, drain_retries=True)


class WebhookDeliveryWorker:
    """Sends pending deliveries as they are queued and as their retries fall due.

    It waits for the store to announce one (``state.work``) or for the next
    retry. With a distributed lock adapter other Workers queue deliveries
    too, which nothing here hears of: then it looks every ``poll_interval_s``.
    """

    def __init__(
        self,
        store: WebhookStore,
        dispatcher: WebhookDispatcher,
        *,
        poll_interval_s: float = 2.0,
        batch_size: int = 25,
        lock_adapter: Any = None,
        worker_id: str | None = None,
    ) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self.batch_size = max(1, int(batch_size))
        if lock_adapter is None:
            try:
                from openprogram.state.backend_adapter import (
                    distributed_coordination_enabled,
                    get_state_backend_adapter,
                )

                if distributed_coordination_enabled():
                    lock_adapter = get_state_backend_adapter()
            except Exception:
                _log.debug("webhook distributed lock adapter unavailable", exc_info=True)
        self._lock_adapter = lock_adapter
        self._worker_id = worker_id or f"wh-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._work: changes.Listener | None = None
        self._lock = threading.Lock()
        self._cycles = 0
        self._delivered_total = 0
        self._last_run_at: float | None = None

    def run_once(self, *, now: float | None = None) -> list[WebhookDelivery]:
        outcomes: list[WebhookDelivery] = []
        due = self.store.list_due_pending(now=now, limit=self.batch_size)
        for item in due:
            lock_key = f"webhook_delivery:{item.delivery_id}"
            acquired = True
            if self._lock_adapter is not None:
                acquired = bool(self._lock_adapter.acquire(lock_key, owner=self._worker_id, ttl_s=60.0))
            if not acquired:
                continue
            try:
                res = self.dispatcher.deliver_one(item.delivery_id, drain_retries=False)
                outcomes.append(res)
                if res.status == "delivered":
                    with self._lock:
                        self._delivered_total += 1
            except Exception:
                _log.debug("webhook delivery item failed for %s", item.delivery_id, exc_info=True)
            finally:
                if self._lock_adapter is not None:
                    try:
                        self._lock_adapter.release(lock_key, owner=self._worker_id)
                    except Exception:
                        _log.debug("webhook delivery lock release failed for %s", item.delivery_id, exc_info=True)
        with self._lock:
            self._cycles += 1
            self._last_run_at = time.time()
        return outcomes

    def _loop(self, queued: changes.Listener) -> None:
        resync = self.poll_interval_s if self._lock_adapter is not None or stores_shared() else _RESYNC_SECONDS
        while not self._stop.is_set():
            due: float | None = None
            try:
                sent = self.run_once()
                due = self.store.next_due()
                if due is not None and not sent and due <= time.time():
                    due = time.time() + self.poll_interval_s  # It could not be taken: not at once again.
            except Exception:
                _log.debug("webhook delivery worker cycle failed", exc_info=True)
                due = time.time() + self.poll_interval_s
            changes.wait_for(queued, resync=resync if due is None else min(resync, _SLICE_SECONDS), due=due)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._work = changes.listen(work.topic(work.WEBHOOKS))
            t = threading.Thread(target=self._loop, args=(self._work,), daemon=True, name="openprogram-webhook-worker")
            t.start()
            self._thread = t

    def stop(self, *, timeout_s: float = 2.0) -> None:
        with self._lock:
            self._stop.set()
            if self._work is not None:
                self._work.close()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_s)))

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = bool(self._thread is not None and self._thread.is_alive())
            return {
                "running": running,
                "worker_id": self._worker_id,
                "cycles": self._cycles,
                "delivered_total": self._delivered_total,
                "last_run_at": self._last_run_at,
            }


_WEBHOOK_LOCK = threading.Lock()
_DEFAULT_WEBHOOK_STORE: WebhookStore | None = None


def get_webhook_store() -> WebhookStore:
    from openprogram.state.paths import get_state_dir

    global _DEFAULT_WEBHOOK_STORE
    with _WEBHOOK_LOCK:
        if _DEFAULT_WEBHOOK_STORE is None:
            sd = get_state_dir()
            _DEFAULT_WEBHOOK_STORE = WebhookStore(sd / "webhooks" / "webhooks.db", state_dir=sd)
        return _DEFAULT_WEBHOOK_STORE


def reset_webhook_store() -> None:
    global _DEFAULT_WEBHOOK_STORE
    with _WEBHOOK_LOCK:
        st = _DEFAULT_WEBHOOK_STORE
        _DEFAULT_WEBHOOK_STORE = None
    if st is not None:
        st.close()


_BUS_BRIDGE_LOCK = threading.Lock()
_BUS_BRIDGE_UNSUB: Callable[[], None] | None = None


def uninstall_webhook_bus_bridge() -> None:
    """Detach the active EventBus -> WebhookDispatcher bridge, if installed."""
    global _BUS_BRIDGE_UNSUB
    with _BUS_BRIDGE_LOCK:
        unsub = _BUS_BRIDGE_UNSUB
        _BUS_BRIDGE_UNSUB = None
    if unsub is not None:
        unsub()


def install_webhook_bus_bridge(
    dispatcher: WebhookDispatcher | None = None,
    *,
    store: WebhookStore | None = None,
) -> Callable[[], None]:
    """Subscribe EventBus events to ``dispatcher.enqueue_event`` idempotently."""
    from openprogram.runtime.events.bus import WS_FRAME_EVENT, get_event_bus

    global _BUS_BRIDGE_UNSUB
    uninstall_webhook_bus_bridge()
    active_store = store or (dispatcher.store if dispatcher is not None else get_webhook_store())
    active_dispatcher = dispatcher or WebhookDispatcher(active_store)

    def _on_event(event: Any) -> None:
        try:
            etype = str(getattr(event, "type", "") or "")
            if etype == WS_FRAME_EVENT:
                subs = active_dispatcher.store.subscriptions_for_events()
                if not any(WS_FRAME_EVENT in s.event_types for s in subs):
                    return
            active_dispatcher.enqueue_event(event)
        except Exception:  # noqa: BLE001 — bus subscribers must never raise into emitters
            _log.debug("webhook bus bridge failed to enqueue event", exc_info=True)

    # A delivery is queued and sent later, so nothing waits for it.
    unsub = get_event_bus().subscribe(_on_event, types=None, passive=True)
    with _BUS_BRIDGE_LOCK:
        _BUS_BRIDGE_UNSUB = unsub
    return unsub


__all__ = [
    "WebhookDelivery",
    "WebhookDeliveryWorker",
    "WebhookDispatcher",
    "WebhookStore",
    "WebhookSubscription",
    "get_webhook_store",
    "install_webhook_bus_bridge",
    "reset_webhook_store",
    "sign_webhook_payload",
    "uninstall_webhook_bus_bridge",
    "validate_webhook_url",
]
