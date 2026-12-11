"""GDPR / enterprise workspace purge and data-retention lifecycle operations."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any

from openprogram.runtime.events.webhooks import WebhookStore
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import configured_relational_dialect, open_relational_store

_log = logging.getLogger(__name__)
_SAFE_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_workspace_id(workspace_id: str) -> str:
    ws = str(workspace_id or "").strip()
    if (
        not ws
        or ws in {".", ".."}
        or ".." in ws
        or "/" in ws
        or "\\" in ws
        or "\x00" in ws
        or not _SAFE_WORKSPACE_ID_RE.fullmatch(ws)
    ):
        raise ValueError(f"invalid workspace_id: {workspace_id!r}")
    return ws


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _pg_has_table(rel: Any, table: str) -> bool:
    try:
        row = rel.fetchone("SELECT to_regclass(?)", (table,))
        return row is not None and row[0] is not None
    except Exception:
        return False


def _pg_table_columns(rel: Any, table: str) -> set[str]:
    try:
        rows = rel.fetchall(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ?",
            (table,),
        )
        return {str(r[0]) for r in rows}
    except Exception:
        return set()


def _connect_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _collect_workspace_session_ids(sd: Path, workspace_id: str) -> list[str]:
    session_ids: list[str] = []
    is_pg = configured_relational_dialect() == "postgres"
    chats_dir = sd / "projects" / workspace_id / "chats"
    if chats_dir.is_dir():
        for child in chats_dir.iterdir():
            if child.is_dir() and child.name:
                session_ids.append(child.name)
    sessions_root = sd / "sessions"
    if sessions_root.is_dir():
        for child in sessions_root.iterdir():
            meta_file = child / "session.json" if child.is_dir() else None
            if meta_file and meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    meta = {}
                if meta.get("workspace_id") == workspace_id or meta.get("project_id") == workspace_id:
                    session_ids.append(child.name)
    sessions_db = sd / "sessions.db"
    if is_pg:
        rel = open_relational_store("sessions", sessions_db)
        try:
            if _pg_has_table(rel, "sessions"):
                cols = _pg_table_columns(rel, "sessions")
                for col in ("workspace_id", "project_id"):
                    if col in cols:
                        rows = rel.fetchall(
                            f"SELECT session_id FROM sessions WHERE {col} = ?",
                            (workspace_id,),
                        )
                        session_ids.extend(str(r[0]) for r in rows if r[0])
        finally:
            rel.close()
    elif sessions_db.is_file():
        conn = _connect_sqlite(sessions_db)
        try:
            if _has_table(conn, "sessions"):
                cols = _table_columns(conn, "sessions")
                for col in ("workspace_id", "project_id"):
                    if col in cols:
                        rows = conn.execute(
                            f"SELECT session_id FROM sessions WHERE {col} = ?",
                            (workspace_id,),
                        ).fetchall()
                        session_ids.extend(str(r[0]) for r in rows if r[0])
        finally:
            conn.close()
    return sorted(set(session_ids))


def purge_tenant_workspace_data(
    workspace_id: str,
    *,
    state_dir: Path | str | None = None,
    delete_sessions: bool = True,
    anonymize_audit: bool = True,
    dry_run: bool = False,
    override_retention: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Purge or pseudonymize tenant/workspace data while preserving audit-chain integrity."""
    ws = _validate_workspace_id(workspace_id)
    sd = Path(state_dir) if state_dir is not None else Path(get_state_dir())
    is_pg = configured_relational_dialect() == "postgres"
    audit_db = sd / "audit" / "audit.db"
    blocked = False
    block_reason: str | None = None
    if not override_retention and (audit_db.is_file() or is_pg):
        chain = AuditChainStore(audit_db, state_dir=sd)
        try:
            blocked, block_reason = chain.is_purge_blocked(ws, now=now)
            if blocked and not dry_run:
                chain.append(
                    category="privacy",
                    action="workspace.purge_blocked",
                    outcome="denied",
                    workspace_id=ws,
                    resource=ws,
                    metadata={"reason": block_reason},
                    ts=now,
                )
                raise PermissionError(f"workspace {ws!r} purge blocked: {block_reason}")
        finally:
            chain.close()
    digest = hashlib.sha256(ws.encode("utf-8")).hexdigest()[:12]
    anon_ws = f"redacted:{digest}"

    usage_events_anonymized = 0
    prefix_baselines_deleted = 0
    subscriptions_deleted = 0
    deliveries_deleted = 0
    trigger_rules_deleted = 0
    sessions_deleted = 0
    files_removed = 0
    api_keys_revoked = 0

    ws_sessions = _collect_workspace_session_ids(sd, ws)

    usage_db = sd / "usage.db"
    if is_pg:
        rel = open_relational_store("usage_ledger", usage_db)
        try:
            if _pg_has_table(rel, "usage_events"):
                row = rel.fetchone(
                    "SELECT COUNT(*) FROM usage_events WHERE workspace_id = ? OR tenant_id = ?",
                    (ws, ws),
                )
                usage_events_anonymized = int(row[0] or 0) if row is not None else 0
                if not dry_run and usage_events_anonymized > 0:
                    rel.execute(
                        """
                        UPDATE usage_events
                           SET principal_id = ?,
                               tenant_id = ?,
                               workspace_id = ?,
                               session_id = ?,
                               credential_id = NULL
                         WHERE workspace_id = ? OR tenant_id = ?
                        """,
                        (anon_ws, anon_ws, anon_ws, anon_ws, ws, ws),
                    )
            if _pg_has_table(rel, "prefix_baselines"):
                cols = _pg_table_columns(rel, "prefix_baselines")
                if ws_sessions and "session_id" in cols:
                    marks = ", ".join("?" for _ in ws_sessions)
                    row = rel.fetchone(
                        f"SELECT COUNT(*) FROM prefix_baselines WHERE session_id IN ({marks})",
                        tuple(ws_sessions),
                    )
                    prefix_baselines_deleted = int(row[0] or 0) if row is not None else 0
                    if not dry_run and prefix_baselines_deleted > 0:
                        rel.execute(
                            f"DELETE FROM prefix_baselines WHERE session_id IN ({marks})",
                            tuple(ws_sessions),
                        )
        finally:
            rel.close()
    elif usage_db.is_file():
        conn = _connect_sqlite(usage_db)
        try:
            if _has_table(conn, "usage_events"):
                row = conn.execute(
                    "SELECT COUNT(*) FROM usage_events WHERE workspace_id = ? OR tenant_id = ?",
                    (ws, ws),
                ).fetchone()
                usage_events_anonymized = int(row[0] or 0) if row is not None else 0
                if not dry_run and usage_events_anonymized > 0:
                    conn.execute(
                        """
                        UPDATE usage_events
                           SET principal_id = ?,
                               tenant_id = ?,
                               workspace_id = ?,
                               session_id = ?,
                               credential_id = NULL
                         WHERE workspace_id = ? OR tenant_id = ?
                        """,
                        (anon_ws, anon_ws, anon_ws, anon_ws, ws, ws),
                    )
                    conn.commit()
            if _has_table(conn, "prefix_baselines"):
                cols = _table_columns(conn, "prefix_baselines")
                if ws_sessions and "session_id" in cols:
                    marks = ", ".join("?" for _ in ws_sessions)
                    row = conn.execute(
                        f"SELECT COUNT(*) FROM prefix_baselines WHERE session_id IN ({marks})",
                        tuple(ws_sessions),
                    ).fetchone()
                    prefix_baselines_deleted = int(row[0] or 0) if row is not None else 0
                    if not dry_run and prefix_baselines_deleted > 0:
                        conn.execute(
                            f"DELETE FROM prefix_baselines WHERE session_id IN ({marks})",
                            tuple(ws_sessions),
                        )
                        conn.commit()
        finally:
            conn.close()

    webhooks_db = sd / "webhooks" / "webhooks.db"
    if is_pg:
        if dry_run:
            rel = open_relational_store("webhooks", webhooks_db)
            try:
                if _pg_has_table(rel, "webhook_subscriptions"):
                    wids = [
                        str(r[0])
                        for r in rel.fetchall(
                            "SELECT webhook_id FROM webhook_subscriptions WHERE workspace_id = ?",
                            (ws,),
                        )
                    ]
                    subscriptions_deleted = len(wids)
                    if wids and _pg_has_table(rel, "webhook_deliveries"):
                        marks = ", ".join("?" for _ in wids)
                        row = rel.fetchone(
                            f"SELECT COUNT(*) FROM webhook_deliveries WHERE webhook_id IN ({marks})",
                            tuple(wids),
                        )
                        deliveries_deleted = int(row[0] or 0) if row is not None else 0
                if _pg_has_table(rel, "trigger_rules"):
                    row = rel.fetchone(
                        "SELECT COUNT(*) FROM trigger_rules WHERE workspace_id = ?",
                        (ws,),
                    )
                    trigger_rules_deleted = int(row[0] or 0) if row is not None else 0
            finally:
                rel.close()
        else:
            wh = WebhookStore(webhooks_db, state_dir=sd)
            try:
                counts = wh.purge_workspace(ws)
                subscriptions_deleted = int(counts.get("subscriptions_deleted", 0))
                deliveries_deleted = int(counts.get("deliveries_deleted", 0))
            finally:
                wh.close()
            rel = open_relational_store("trigger_rules", webhooks_db)
            try:
                if _pg_has_table(rel, "trigger_rules"):
                    cur = rel.execute(
                        "DELETE FROM trigger_rules WHERE workspace_id = ?",
                        (ws,),
                    )
                    trigger_rules_deleted = int(cur.rowcount or 0)
            finally:
                rel.close()
    elif webhooks_db.is_file():
        if dry_run:
            conn = _connect_sqlite(webhooks_db)
            try:
                if _has_table(conn, "webhook_subscriptions"):
                    wids = [
                        str(r[0])
                        for r in conn.execute(
                            "SELECT webhook_id FROM webhook_subscriptions WHERE workspace_id = ?",
                            (ws,),
                        ).fetchall()
                    ]
                    subscriptions_deleted = len(wids)
                    if wids and _has_table(conn, "webhook_deliveries"):
                        marks = ", ".join("?" for _ in wids)
                        row = conn.execute(
                            f"SELECT COUNT(*) FROM webhook_deliveries WHERE webhook_id IN ({marks})",
                            tuple(wids),
                        ).fetchone()
                        deliveries_deleted = int(row[0] or 0) if row is not None else 0
                if _has_table(conn, "trigger_rules"):
                    row = conn.execute(
                        "SELECT COUNT(*) FROM trigger_rules WHERE workspace_id = ?",
                        (ws,),
                    ).fetchone()
                    trigger_rules_deleted = int(row[0] or 0) if row is not None else 0
            finally:
                conn.close()
        else:
            wh = WebhookStore(webhooks_db, state_dir=sd)
            try:
                counts = wh.purge_workspace(ws)
                subscriptions_deleted = int(counts.get("subscriptions_deleted", 0))
                deliveries_deleted = int(counts.get("deliveries_deleted", 0))
            finally:
                wh.close()
            conn = _connect_sqlite(webhooks_db)
            try:
                if _has_table(conn, "trigger_rules"):
                    trigger_rules_deleted = int(
                        conn.execute(
                            "DELETE FROM trigger_rules WHERE workspace_id = ?",
                            (ws,),
                        ).rowcount
                        or 0
                    )
                    conn.commit()
            finally:
                conn.close()

    # Revoke workspace-scoped API keys in api_keys.json and api_keys.db when present
    keys_file = sd / "api_keys.json"
    if keys_file.is_file():
        try:
            raw_keys = json.loads(keys_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_keys = None
        if isinstance(raw_keys, dict):
            raw_collection = raw_keys.get("keys")
            entries = (
                list(raw_collection.values())
                if isinstance(raw_collection, dict)
                else list(raw_collection)
                if isinstance(raw_collection, list)
                else []
            )
            matching = [
                k for k in entries
                if isinstance(k, dict) and k.get("workspace_id") == ws and k.get("revoked_at") is None
            ]
            api_keys_revoked += len(matching)
            if not dry_run and matching:
                import time

                now_ts = time.time()
                for item in matching:
                    item["revoked_at"] = now_ts
                keys_file.write_text(json.dumps(raw_keys, indent=2), encoding="utf-8")

    keys_db = sd / "api_keys.db"
    if is_pg:
        krel = open_relational_store("rbac_api_keys", keys_db)
        try:
            if _pg_has_table(krel, "api_keys"):
                if dry_run:
                    row = krel.fetchone(
                        "SELECT COUNT(*) FROM api_keys WHERE workspace_id = ? AND revoked_at IS NULL",
                        (ws,),
                    )
                    api_keys_revoked += int(row[0] or 0) if row is not None else 0
                else:
                    import time

                    now_ts = time.time()
                    cur = krel.execute(
                        "UPDATE api_keys SET revoked_at = ? WHERE workspace_id = ? AND revoked_at IS NULL",
                        (now_ts, ws),
                    )
                    api_keys_revoked += int(cur.rowcount or 0)
        finally:
            krel.close()
    elif keys_db.is_file():
        kconn = _connect_sqlite(keys_db)
        try:
            if _has_table(kconn, "api_keys"):
                if dry_run:
                    row = kconn.execute(
                        "SELECT COUNT(*) FROM api_keys WHERE workspace_id = ? AND revoked_at IS NULL",
                        (ws,),
                    ).fetchone()
                    api_keys_revoked += int(row[0] or 0) if row is not None else 0
                else:
                    import time

                    now_ts = time.time()
                    cur = kconn.execute(
                        "UPDATE api_keys SET revoked_at = ? WHERE workspace_id = ? AND revoked_at IS NULL",
                        (now_ts, ws),
                    )
                    kconn.commit()
                    api_keys_revoked += int(cur.rowcount or 0)
        finally:
            kconn.close()

    secrets_deleted = 0
    secrets_db = sd / "secrets" / "secrets.db"
    if is_pg:
        if dry_run:
            srel = open_relational_store("secret_vault", secrets_db)
            try:
                if _pg_has_table(srel, "vault_secrets"):
                    row = srel.fetchone(
                        "SELECT COUNT(*) FROM vault_secrets WHERE scope_type = 'workspace' AND scope_id = ?",
                        (ws,),
                    )
                    secrets_deleted = int(row[0] or 0) if row is not None else 0
            finally:
                srel.close()
        else:
            from openprogram.state.secret_vault import SecretVaultStore

            vault = SecretVaultStore(secrets_db, state_dir=sd)
            try:
                secrets_deleted = vault.purge_workspace(ws)
            finally:
                vault.close()
    elif secrets_db.is_file():
        if dry_run:
            sconn = _connect_sqlite(secrets_db)
            try:
                if _has_table(sconn, "vault_secrets"):
                    row = sconn.execute(
                        "SELECT COUNT(*) FROM vault_secrets WHERE scope_type = 'workspace' AND scope_id = ?",
                        (ws,),
                    ).fetchone()
                    secrets_deleted = int(row[0] or 0) if row is not None else 0
            finally:
                sconn.close()
        else:
            from openprogram.state.secret_vault import SecretVaultStore

            vault = SecretVaultStore(secrets_db, state_dir=sd)
            try:
                secrets_deleted = vault.purge_workspace(ws)
            finally:
                vault.close()

    if delete_sessions:
        sessions_db = sd / "sessions.db"
        if is_pg and ws_sessions:
            srel = open_relational_store("sessions", sessions_db)
            try:
                if _pg_has_table(srel, "sessions"):
                    marks = ", ".join("?" for _ in ws_sessions)
                    sessions_deleted = len(ws_sessions)
                    if not dry_run:
                        srel.execute(
                            f"DELETE FROM sessions WHERE session_id IN ({marks})",
                            tuple(ws_sessions),
                        )
            finally:
                srel.close()
        elif sessions_db.is_file() and ws_sessions:
            conn = _connect_sqlite(sessions_db)
            try:
                if _has_table(conn, "sessions"):
                    marks = ", ".join("?" for _ in ws_sessions)
                    sessions_deleted = len(ws_sessions)
                    if not dry_run:
                        conn.execute(
                            f"DELETE FROM sessions WHERE session_id IN ({marks})",
                            tuple(ws_sessions),
                        )
                        conn.commit()
            finally:
                conn.close()

        candidate_pairs: list[tuple[Path, Path]] = [
            (sd / "projects", sd / "projects" / ws),
            (sd / "repo_index", sd / "repo_index" / ws),
            (sd / "project-file-history", sd / "project-file-history" / ws),
            *((sd / "sessions", sd / "sessions" / sid) for sid in ws_sessions),
            *((sd / "tool_results", sd / "tool_results" / sid) for sid in ws_sessions),
            *((sd / "large_nodes", sd / "large_nodes" / sid) for sid in ws_sessions),
        ]
        sd_resolved = sd.resolve()
        seen_paths: set[Path] = set()
        for base_dir, target in candidate_pairs:
            resolved = target.resolve()
            base_resolved = base_dir.resolve()
            if (
                resolved == base_resolved
                or resolved == sd_resolved
                or not resolved.is_relative_to(base_resolved)
            ):
                raise ValueError(f"purge target escapes allowed boundary: {target}")
            if resolved in seen_paths or not target.exists():
                continue
            seen_paths.add(resolved)
            files_removed += 1
            if not dry_run:
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)

    kg_purged: dict[str, int] = {"memories": 0, "entities": 0, "edges": 0, "history": 0}
    kg_db = sd / "memory" / "knowledge_graph.sqlite"
    try:
        from openprogram.state.memory.knowledge_graph import BiTemporalKnowledgeGraph
        from openprogram.state.relational import configured_relational_dialect

        if kg_db.is_file() or configured_relational_dialect() == "postgres":
            kg_store = BiTemporalKnowledgeGraph(kg_db)
            try:
                kg_purged = kg_store.purge_workspace(ws, dry_run=dry_run)
            finally:
                kg_store.close()
    except Exception:
        _log.debug("skipped knowledge graph purge for %s", ws, exc_info=True)

    taint_purged: dict[str, int] = {"sessions": 0, "policies": 0}
    taint_db = sd / "audit" / "taint_ledger.sqlite"
    try:
        from openprogram.state.relational import configured_relational_dialect
        from openprogram.state.taint_ledger import TaintLedgerStore

        if taint_db.is_file() or configured_relational_dialect() == "postgres":
            taint_store = TaintLedgerStore(taint_db)
            try:
                taint_purged = taint_store.purge_workspace(ws, dry_run=dry_run)
            finally:
                taint_store.close()
    except Exception:
        _log.debug("skipped taint ledger purge for %s", ws, exc_info=True)

    mcp_pins_purged: dict[str, int] = {"pins": 0, "drifts": 0, "policies": 0}
    mcp_pins_db = sd / "audit" / "mcp_supply_chain.sqlite"
    try:
        from openprogram.state.mcp_supply_chain import MCPSupplyChainStore
        from openprogram.state.relational import configured_relational_dialect

        if mcp_pins_db.is_file() or configured_relational_dialect() == "postgres":
            mcp_store = MCPSupplyChainStore(mcp_pins_db)
            try:
                mcp_pins_purged = mcp_store.purge_workspace(ws, dry_run=dry_run)
            finally:
                mcp_store.close()
    except Exception:
        _log.debug("skipped MCP supply-chain purge for %s", ws, exc_info=True)

    evals_optimizer_purged: dict[str, int] = {"simulations": 0, "optimizations": 0}
    opt_db = sd / "evals" / "optimizer.sqlite"
    try:
        from openprogram.operations.evals_optimizer import ClosedLoopOptimizer
        from openprogram.state.relational import configured_relational_dialect

        if opt_db.is_file() or configured_relational_dialect() == "postgres":
            opt_store = ClosedLoopOptimizer(opt_db)
            try:
                evals_optimizer_purged = opt_store.purge_workspace(ws, dry_run=dry_run)
            finally:
                opt_store.close()
    except Exception:
        _log.debug("skipped evals optimizer purge for %s", ws, exc_info=True)

    audit_event_id: str | None = None
    audit_db = sd / "audit" / "audit.db"
    if not dry_run and (is_pg or audit_db.parent.exists() or audit_db.is_file()):
        chain = AuditChainStore(audit_db, state_dir=sd)
        try:
            entry = chain.append(
                category="privacy",
                action="workspace.purged",
                outcome="success",
                workspace_id=anon_ws if anonymize_audit else ws,
                resource=anon_ws if anonymize_audit else ws,
                metadata={
                    "pseudonym": anon_ws,
                    "usage_events_anonymized": usage_events_anonymized,
                    "subscriptions_deleted": subscriptions_deleted,
                    "deliveries_deleted": deliveries_deleted,
                    "files_removed": files_removed,
                    "api_keys_revoked": api_keys_revoked,
                    "secrets_deleted": secrets_deleted,
                    "knowledge_graph_purged": kg_purged,
                    "taint_purged": taint_purged,
                    "mcp_pins_purged": mcp_pins_purged,
                    "evals_optimizer_purged": evals_optimizer_purged,
                },
            )
            audit_event_id = entry.event_id
        finally:
            chain.close()

    return {
        "workspace_id": ws,
        "pseudonym": anon_ws,
        "dry_run": dry_run,
        "usage_events_anonymized": usage_events_anonymized,
        "prefix_baselines_deleted": prefix_baselines_deleted,
        "subscriptions_deleted": subscriptions_deleted,
        "deliveries_deleted": deliveries_deleted,
        "trigger_rules_deleted": trigger_rules_deleted,
        "sessions_deleted": sessions_deleted,
        "files_removed": files_removed,
        "api_keys_revoked": api_keys_revoked,
        "secrets_deleted": secrets_deleted,
        "knowledge_graph_purged": kg_purged,
        "taint_purged": taint_purged,
        "mcp_pins_purged": mcp_pins_purged,
        "evals_optimizer_purged": evals_optimizer_purged,
        "audit_event_id": audit_event_id,
        "blocked": blocked,
        "block_reason": block_reason,
    }


__all__ = ["purge_tenant_workspace_data"]
