"""Immutable billing period finalization and idempotent Stripe Meter Events export."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Literal
import urllib.parse
import uuid

import httpcore
import httpx

from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

_BILLING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS billing_periods (
    period_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    period_start REAL NOT NULL,
    period_end REAL NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    total_cost_usd REAL NOT NULL,
    total_tokens INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    line_items_json TEXT NOT NULL,
    integrity_hash TEXT NOT NULL,
    finalized_at REAL NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(workspace_id, period_start, period_end)
);
CREATE TABLE IF NOT EXISTS billing_exports (
    export_id TEXT PRIMARY KEY,
    period_id TEXT NOT NULL,
    target TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    external_event_id TEXT NOT NULL DEFAULT '',
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(target, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_billing_periods_ws
    ON billing_periods(workspace_id, finalized_at DESC);
"""


@dataclass(frozen=True)
class BillingPeriod:
    """Immutable finalized workspace billing period."""

    period_id: str
    workspace_id: str
    period_start: float
    period_end: float
    currency: str
    status: str
    total_cost_usd: float
    total_tokens: int
    event_count: int
    line_items: tuple[dict[str, Any], ...]
    integrity_hash: str
    finalized_at: float
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["line_items"] = [dict(item) for item in self.line_items]
        return payload


def _canonical_period_hash(
    *,
    period_id: str,
    workspace_id: str,
    period_start: float,
    period_end: float,
    currency: str,
    total_cost_usd: float,
    total_tokens: int,
    event_count: int,
    line_items: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> str:
    payload = {
        "period_id": period_id,
        "workspace_id": workspace_id,
        "period_start": float(period_start),
        "period_end": float(period_end),
        "currency": currency,
        "total_cost_usd": round(float(total_cost_usd), 8),
        "total_tokens": int(total_tokens),
        "event_count": int(event_count),
        "line_items": [dict(item) for item in line_items],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class BillingPeriodStore:
    """WAL SQLite / PostgreSQL store for immutable finalized billing periods and idempotent export receipts."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        relational: RelationalStore | None = None,
    ) -> None:
        self._relational = relational
        self._lock = threading.Lock()
        self._closed = False
        if relational is None and configured_relational_dialect() == "postgres":
            from openprogram.state.paths import get_state_dir

            resolved = Path(db_path) if db_path is not None else (get_state_dir() / "billing_periods.sqlite")
            relational = open_relational_store("billing_periods", resolved)
            self._relational = relational
        if relational is not None:
            self.db_path = relational.db_path or Path("billing_periods.sqlite")
            self._conn: Any = relational
            relational.apply_migrations(
                "billing_periods",
                [SchemaMigration(version=1, description="initial billing periods and exports", sql_sqlite=_BILLING_SCHEMA_SQL)],
            )
            return
        if db_path is None:
            from openprogram.state.paths import get_state_dir

            self.db_path = get_state_dir() / "billing_periods.sqlite"
        else:
            self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_BILLING_SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    @staticmethod
    def _row_to_period(row: sqlite3.Row) -> BillingPeriod:
        try:
            items = tuple(dict(x) for x in json.loads(str(row["line_items_json"] or "[]")) if isinstance(x, dict))
        except ValueError:
            items = ()
        try:
            raw_meta = json.loads(str(row["metadata_json"] or "{}"))
            meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        except ValueError:
            meta = {}
        return BillingPeriod(
            period_id=str(row["period_id"]),
            workspace_id=str(row["workspace_id"]),
            period_start=float(row["period_start"]),
            period_end=float(row["period_end"]),
            currency=str(row["currency"]),
            status=str(row["status"]),
            total_cost_usd=float(row["total_cost_usd"]),
            total_tokens=int(row["total_tokens"]),
            event_count=int(row["event_count"]),
            line_items=items,
            integrity_hash=str(row["integrity_hash"]),
            finalized_at=float(row["finalized_at"]),
            metadata=meta,
        )

    def finalize_period(
        self,
        workspace_id: str,
        period_start: float,
        period_end: float,
        *,
        ledger: Any = None,
        currency: str = "usd",
        metadata: dict[str, Any] | None = None,
    ) -> BillingPeriod:
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        start_ts = float(period_start)
        end_ts = float(period_end)
        if end_ts <= start_ts:
            raise ValueError("period_end must be greater than period_start")
        cur = str(currency or "usd").strip().lower() or "usd"

        with self._lock:
            existing = self._conn.execute(
                """
                SELECT * FROM billing_periods
                WHERE workspace_id = ? AND period_start = ? AND period_end = ?
                LIMIT 1
                """,
                (ws, start_ts, end_ts),
            ).fetchone()
            if existing is not None:
                return self._row_to_period(existing)

        if ledger is None:
            from openprogram.models.usage.ledger import default_ledger

            ledger = default_ledger
        invoice = ledger.reconcile_workspace_invoice(ws, period_start=start_ts, period_end=end_ts)
        items = [dict(item) for item in (invoice.get("line_items") or []) if isinstance(item, dict)]
        total_cost = round(float(invoice.get("total_cost_usd") or 0.0), 8)
        total_tokens = sum(int(item.get("total_tokens") or 0) for item in items)
        event_count = int(invoice.get("total_events") or 0)
        period_id = f"bp_{hashlib.sha256(f'{ws}:{start_ts}:{end_ts}'.encode()).hexdigest()[:16]}"
        integrity = _canonical_period_hash(
            period_id=period_id,
            workspace_id=ws,
            period_start=start_ts,
            period_end=end_ts,
            currency=cur,
            total_cost_usd=total_cost,
            total_tokens=total_tokens,
            event_count=event_count,
            line_items=items,
        )
        now = time.time()
        meta = dict(metadata or {})
        meta.setdefault("unknown_cost_events", int(invoice.get("unknown_cost_events") or 0))
        meta.setdefault("reconciled", bool(invoice.get("reconciled", False)))

        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO billing_periods (
                    period_id, workspace_id, period_start, period_end, currency,
                    status, total_cost_usd, total_tokens, event_count,
                    line_items_json, integrity_hash, finalized_at, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    period_id,
                    ws,
                    start_ts,
                    end_ts,
                    cur,
                    "finalized",
                    total_cost,
                    total_tokens,
                    event_count,
                    json.dumps(items, ensure_ascii=False, sort_keys=True, default=str),
                    integrity,
                    now,
                    json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str),
                ),
            )
            row = self._conn.execute(
                """
                SELECT * FROM billing_periods
                WHERE workspace_id = ? AND period_start = ? AND period_end = ?
                LIMIT 1
                """,
                (ws, start_ts, end_ts),
            ).fetchone()
        assert row is not None
        return self._row_to_period(row)

    def get_period(self, period_id: str) -> BillingPeriod | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM billing_periods WHERE period_id = ? LIMIT 1",
                (str(period_id),),
            ).fetchone()
        return self._row_to_period(row) if row is not None else None

    def list_periods(self, workspace_id: str | None = None, *, limit: int = 100) -> list[BillingPeriod]:
        cap = max(1, min(int(limit), 500))
        with self._lock:
            if workspace_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM billing_periods WHERE workspace_id = ? ORDER BY finalized_at DESC LIMIT ?",
                    (str(workspace_id), cap),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM billing_periods ORDER BY finalized_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
        return [self._row_to_period(r) for r in rows]

    def verify_integrity(self, period_id: str) -> bool:
        period = self.get_period(period_id)
        if period is None:
            return False
        expected = _canonical_period_hash(
            period_id=period.period_id,
            workspace_id=period.workspace_id,
            period_start=period.period_start,
            period_end=period.period_end,
            currency=period.currency,
            total_cost_usd=period.total_cost_usd,
            total_tokens=period.total_tokens,
            event_count=period.event_count,
            line_items=period.line_items,
        )
        return hmac.compare_digest(expected, period.integrity_hash)

    def get_export(self, target: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM billing_exports
                WHERE target = ? AND idempotency_key = ?
                LIMIT 1
                """,
                (str(target), str(idempotency_key)),
            ).fetchone()
        return dict(row) if row is not None else None

    def record_export(
        self,
        *,
        period_id: str,
        target: str,
        idempotency_key: str,
        external_event_id: str,
        payload_hash: str,
        status: str = "exported",
    ) -> dict[str, Any]:
        export_id = f"bexp_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO billing_exports (
                    export_id, period_id, target, idempotency_key,
                    external_event_id, payload_hash, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    export_id,
                    str(period_id),
                    str(target),
                    str(idempotency_key),
                    str(external_event_id or ""),
                    str(payload_hash),
                    str(status),
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM billing_exports WHERE target = ? AND idempotency_key = ? LIMIT 1",
                (str(target), str(idempotency_key)),
            ).fetchone()
        return dict(row) if row is not None else {}


_STORE_LOCK = threading.Lock()
_STORE: BillingPeriodStore | None = None


def get_billing_period_store() -> BillingPeriodStore:
    global _STORE
    with _STORE_LOCK:
        if _STORE is None or _STORE._closed:
            if configured_relational_dialect() == "postgres":
                from openprogram.state.paths import get_state_dir

                _STORE = BillingPeriodStore(
                    relational=open_relational_store(
                        "billing_periods", get_state_dir() / "billing_periods.sqlite"
                    )
                )
            else:
                _STORE = BillingPeriodStore()
        return _STORE


def reset_billing_period_store() -> None:
    global _STORE
    with _STORE_LOCK:
        st = _STORE
        _STORE = None
    if st is not None:
        st.close()


class _NonClosingTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        return None


class StripeMeterExporter:
    """Idempotent exporter from finalized :class:`BillingPeriod` records to Stripe Billing Meter Events."""

    def export_period(
        self,
        period: BillingPeriod,
        *,
        stripe_customer_id: str,
        api_key: str | None = None,
        event_name: str = "openprogram_token_usage",
        value_mode: Literal["tokens", "cents"] = "tokens",
        store: BillingPeriodStore | None = None,
        transport: httpx.BaseTransport | None = None,
        api_base_url: str = "https://api.stripe.com",
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        if period.status != "finalized":
            raise ValueError("billing period must be finalized before export")
        cust = str(stripe_customer_id or "").strip()
        if not cust:
            raise ValueError("stripe_customer_id is required")
        ev_name = str(event_name or "openprogram_token_usage").strip()
        if not ev_name:
            raise ValueError("event_name is required")
        if value_mode not in {"tokens", "cents"}:
            raise ValueError(f"unsupported value_mode: {value_mode!r}")

        expected_self_hash = _canonical_period_hash(
            period_id=period.period_id,
            workspace_id=period.workspace_id,
            period_start=period.period_start,
            period_end=period.period_end,
            currency=period.currency,
            total_cost_usd=period.total_cost_usd,
            total_tokens=period.total_tokens,
            event_count=period.event_count,
            line_items=period.line_items,
        )
        if not hmac.compare_digest(expected_self_hash, period.integrity_hash):
            raise ValueError("billing period failed self-integrity verification")
        active_store = store or get_billing_period_store()
        if not active_store.verify_integrity(period.period_id):
            raise ValueError("billing period failed integrity verification")

        idem_raw = f"stripe:{period.period_id}:{ev_name}:{cust}:{value_mode}:{period.integrity_hash}"
        idempotency_key = hashlib.sha256(idem_raw.encode("utf-8")).hexdigest()[:32]
        existing = active_store.get_export("stripe_meter", idempotency_key)
        if existing is not None and existing.get("status") == "exported":
            return {
                "ok": True,
                "already_exported": True,
                "period_id": period.period_id,
                "idempotency_key": idempotency_key,
                "external_event_id": existing.get("external_event_id") or "",
                "value_mode": value_mode,
            }

        secret_key = str(api_key or os.environ.get("STRIPE_API_KEY", "")).strip()
        if not secret_key:
            raise ValueError("STRIPE_API_KEY is required")

        meter_value = (
            max(0, int(period.total_tokens))
            if value_mode == "tokens"
            else max(0, int(round(period.total_cost_usd * 100.0)))
        )
        form_data = {
            "event_name": ev_name,
            "identifier": idempotency_key,
            "timestamp": str(int(period.period_end)),
            "payload[stripe_customer_id]": cust,
            "payload[value]": str(meter_value),
            "payload[workspace_id]": period.workspace_id,
            "payload[period_id]": period.period_id,
        }
        payload_hash = hashlib.sha256(
            json.dumps(form_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        endpoint = f"{str(api_base_url).rstrip('/')}/v1/billing/meter_events"
        if transport is None:
            from openprogram.host.security.safe_http_network import DecisionNetworkBackend
            from openprogram.host.security.url_policy import URLTrustClass, evaluate_url, resolve_all

            decision = evaluate_url(
                "stripe_meter",
                "POST",
                endpoint,
                trust_class=URLTrustClass.FIXED_PUBLIC_SERVICE,
                fixed_origins=frozenset({"https://api.stripe.com"}),
                allowed_methods=frozenset({"POST"}),
                allowed_schemes=frozenset({"https"}),
                allowed_ports=frozenset({443}),
                resolver=resolve_all,
            )
            encoded = urllib.parse.urlencode(form_data).encode("utf-8")
            req_headers = [
                (b"authorization", f"Bearer {secret_key}".encode("utf-8")),
                (b"idempotency-key", idempotency_key.encode("utf-8")),
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"accept", b"application/json"),
            ]
            eff_timeout = float(timeout_s)
            with httpcore.ConnectionPool(network_backend=DecisionNetworkBackend(decision)) as pool:
                raw_resp = pool.request(
                    "POST",
                    decision.normalized_url,
                    headers=req_headers,
                    content=encoded,
                    extensions={"timeout": {"connect": eff_timeout, "read": eff_timeout, "write": eff_timeout, "pool": eff_timeout}},
                )
                resp = httpx.Response(
                    status_code=int(raw_resp.status),
                    headers=raw_resp.headers,
                    content=raw_resp.read(),
                )
        else:
            headers = {
                "Authorization": f"Bearer {secret_key}",
                "Idempotency-Key": idempotency_key,
            }
            with httpx.Client(
                timeout=float(timeout_s),
                follow_redirects=False,
                trust_env=False,
                transport=_NonClosingTransport(transport),
            ) as client:
                resp = client.post(endpoint, data=form_data, headers=headers)
        resp.raise_for_status()
        body = resp.json() if resp.content else {}

        ext_id = str(body.get("identifier") or body.get("id") or idempotency_key)
        active_store.record_export(
            period_id=period.period_id,
            target="stripe_meter",
            idempotency_key=idempotency_key,
            external_event_id=ext_id,
            payload_hash=payload_hash,
            status="exported",
        )
        return {
            "ok": True,
            "already_exported": False,
            "period_id": period.period_id,
            "idempotency_key": idempotency_key,
            "external_event_id": ext_id,
            "value": meter_value,
            "value_mode": value_mode,
        }


__all__ = [
    "BillingPeriod",
    "BillingPeriodStore",
    "StripeMeterExporter",
    "get_billing_period_store",
    "reset_billing_period_store",
]
