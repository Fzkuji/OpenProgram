"""Multi-tenant RBAC helpers and hashed scoped API key management (``opk_...``)."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
import logging
import math
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Iterator

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.state.authority import (
    RBAC_ROLES,
    ROLE_DEFAULT_SCOPES,
    SCOPED_SPEAKER_KINDS,
    authority_has_scope,
    extract_tenant_context,
    is_scoped_principal,
    normalize_authority,
)
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_API_KEYS_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create api_keys table and indexes",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS api_keys ("
            "key_id TEXT PRIMARY KEY, "
            "prefix TEXT NOT NULL, "
            "key_hash TEXT NOT NULL UNIQUE, "
            "name TEXT NOT NULL, "
            "principal_id TEXT NOT NULL, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "org_id TEXT, "
            "role TEXT NOT NULL DEFAULT 'member', "
            "scopes_json TEXT NOT NULL DEFAULT '[]', "
            "created_at REAL NOT NULL, "
            "expires_at REAL, "
            "revoked_at REAL, "
            "last_used_at REAL);"
            "CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);"
            "CREATE INDEX IF NOT EXISTS idx_api_keys_ws ON api_keys(workspace_id);"
        ),
    ),
    SchemaMigration(
        version=2,
        description="add rotated_at marker to api_keys",
        sql_sqlite="ALTER TABLE api_keys ADD COLUMN rotated_at REAL;",
        sql_postgres="ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS rotated_at DOUBLE PRECISION;",
    ),
)

_log = logging.getLogger(__name__)
KEY_PREFIX = "opk_"

WS_READ_ACTIONS = frozenset({
    "ping",
    "get_sessions",
    "get_history",
    "list_sessions",
    "get_session",
    "get_context",
    "get_models",
    "get_providers",
    "get_skills",
    "get_plugins",
    "get_mcp_servers",
    "list_jobs",
    "get_job",
    "get_execution_snapshot",
    "replay_execution",
    "get_config",
    "subscribe_sessions",
    "replay_frames",
    "attach_session",
    "changes_since",
    "client_language",
    "compare_options",
    "compare_state",
    "computer_use_apps",
    "detach_session",
    "embedded_windows",
    "execution.replay",
    "get_context_commit_detail",
    "get_full_tool_output",
    "get_project_config",
    "get_run_state",
    "get_running_sessions",
    "get_security_posture",
    "get_session_glance",
    "get_settings",
    "get_worktree",
    "git_folder_pull_request",
    "git_folder_status",
    "git_pull_request",
    "git_pull_request_changes",
    "git_pull_request_prepare",
    "git_pull_requests",
    "list_agents",
    "list_branches",
    "list_channel_accounts",
    "list_channel_bindings",
    "list_context_commits",
    "list_harnesses",
    "list_machine_folder",
    "list_machines",
    "list_models",
    "list_permission_presets",
    "list_permission_rules",
    "list_project_sessions",
    "list_projects",
    "list_security_audit_events",
    "list_session_aliases",
    "list_session_workdirs",
    "list_ssh_hosts",
    "list_user_errors",
    "list_worktrees",
    "load_session",
    "load_sub_agent_transcript",
    "my_devices_view",
    "predict_next_prompt",
    "project_file_info",
    "project_file_operation_status",
    "project_file_read",
    "project_file_search",
    "project_text_search",
    "project_file_tree",
    "project_folder_size",
    "review_file_diff",
    "review_scope",
    "rewind_list",
    "rewind_marks",
    "search_messages",
    "search_session",
    "session_worktrees",
    "stats",
    "subscribe_execution_stream",
    "turn_history_state",
    "turn_operation_status",
})
WS_EXEC_CONTROL_ACTIONS = frozenset({
    "pause",
    "continue",
    "step",
    "steer",
    "cancel",
    "fork",
    "retry",
    "execution_control",
    "execution.cancel",
    "execution.continue",
    "execution.fork",
    "execution.pause",
    "execution.retry",
    "execution.steer",
    "execution.step",
    "execution.wait.answer",
    "execution.wait.decline",
    "operation.cancel",
    "retry_function",
    "spawn_job",
})
WS_CHAT_WRITE_ACTIONS = frozenset({
    "chat",
    "send_message",
    "stop_generation",
    "new_session",
    "create_session",
    "answer_question",
    "resolve_question",
    "switch_branch",
    "compact",
    "set_model",
    "set_agent",
    "set_thinking_effort",
    "steer_message",
    "acknowledge_user_error",
    "archive_project_chats",
    "archive_stale_sessions",
    "attach_branch",
    "auto_name_branch",
    "batch_update_sessions",
    "branch_session",
    "checkout_branch",
    "close_view",
    "compare_retry",
    "compare_stop",
    "compare_take",
    "delete_branch",
    "delete_branch_name",
    "delete_nodes",
    "follow_up_answer",
    "mark_session_read",
    "mark_sessions_read",
    "merge_branches",
    "move_session_to_project",
    "private_chats_open",
    "reapply_turn",
    "reminder_shown",
    "rename_branch",
    "rename_session",
    "resolve_workspace_alignment",
    "restore_deleted_nodes",
    "revert_turn",
    "review_agent",
    "review_agent_cancel",
    "review_agent_wait",
    "review_revert_hunk",
    "review_stage",
    "revision.approve",
    "revision.draft.create",
    "revision.draft.discard",
    "revision.draft.get",
    "revision.draft.replace",
    "revision.publish",
    "revision.validate",
    "rewind",
    "rewind_redo",
    "rewind_undo",
    "set_attended",
    "set_message_chapter",
    "set_session_project",
    "set_window_hidden",
    "side_question",
    "spawn_agent",
    "switch_model",
    "update_session_flags",
})
WS_FILE_WRITE_ACTIONS = frozenset({
    "project_file_write",
    "project_file_delete",
    "cancel_project_worktree",
    "create_branch_worktree",
    "create_project_worktree",
    "discard_worktree",
    "git_create_pr",
    "git_create_worktree",
    "git_pull_request_comment",
    "git_pull_request_edit",
    "git_pull_request_merge",
    "git_pull_request_ready",
    "git_pull_request_repair",
    "git_pull_request_review",
    "git_pull_request_state",
    "git_pull_request_thread",
    "git_pull_request_update",
    "git_switch_branch",
    "keep_worktree",
    "merge_worktree",
    "project_file_copy",
    "project_file_create",
    "project_file_rename",
    "project_file_reveal",
})
WS_CHANNEL_MANAGE_ACTIONS = frozenset({
    "application_windows",
    "add_channel_account",
    "remove_channel_account",
    "add_binding",
    "embedded_window_attach",
    "embedded_window_detach",
    "embedded_window_input",
    "embedded_window_layout",
    "embedded_window_state",
    "framework_interface_register",
    "framework_interface_result",
    "remove_binding",
    "set_conversation_channel",
    "start_channel_login",
    "webtab_closed",
    "webtab_popup",
    "webtab_register",
    "webtab_result",
})
WS_ADMIN_ACTIONS = frozenset({
    "set_setting",
    "set_permission",
    "add_permission_rule",
    "apply_permission_preset",
    "set_sandbox",
    "set_site_rule",
    "set_working_dirs",
    "save_machine",
    "delete_machine",
    "connect_openprogram",
    "merge_machines",
    "my_devices",
    "my_devices_edit",
    "update_harness",
    "check_harness",
    "delete_session",
    "clear_sessions",
    "add_agent",
    "add_session_workdir",
    "batch_delete_sessions",
    "create_project",
    "delete_agent",
    "relocate_project",
    "remove_permission_rule",
    "remove_project",
    "remove_session_workdir",
    "restore_project",
    "sandbox",
    "set_default_agent",
    "set_machine_enabled",
    "set_project_config",
    "test_machine",
    "test_permission_rule",
    "update_project",
})
ALL_MAPPED_WS_ACTIONS = (
    WS_READ_ACTIONS
    | WS_EXEC_CONTROL_ACTIONS
    | WS_CHAT_WRITE_ACTIONS
    | WS_FILE_WRITE_ACTIONS
    | WS_CHANNEL_MANAGE_ACTIONS
    | WS_ADMIN_ACTIONS
)


def _hash_secret(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class APIKeyRecord:
    """Persisted metadata + salted/hashed digest for one scoped API key."""

    key_id: str
    prefix: str
    key_hash: str
    name: str
    principal_id: str
    workspace_id: str = "default"
    org_id: str | None = None
    role: str = "member"
    scopes: tuple[str, ...] = ()
    created_at: float = 0.0
    expires_at: float | None = None
    revoked_at: float | None = None
    last_used_at: float | None = None
    rotated_at: float | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "prefix": self.prefix,
            "name": self.name,
            "principal_id": self.principal_id,
            "workspace_id": self.workspace_id,
            "org_id": self.org_id,
            "role": self.role,
            "scopes": list(self.scopes),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "last_used_at": self.last_used_at,
            "rotated_at": self.rotated_at,
        }


class APIKeyStore:
    """Thread-safe WAL SQLite / PostgreSQL (or legacy atomic JSON) store for hashed ``opk_...`` API keys."""

    def __init__(self, path: Path | str, *, store: RelationalStore | None = None) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._injected_store = store
        self._is_db = store is not None or self.path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
        self._store: RelationalStore | None = None
        self._keys: dict[str, APIKeyRecord] = {}
        self._loaded_mtime_ns: int | None = None
        if self._is_db:
            self._init_db()
        else:
            self._load()

    def _init_db(self) -> None:
        self._store = self._injected_store or open_relational_store("rbac_api_keys", self.path)
        self._store.apply_migrations("rbac_api_keys", _API_KEYS_MIGRATIONS)
        with self._lock:
            cnt_row = self._store.fetchone("SELECT COUNT(*) AS cnt FROM api_keys")
            if cnt_row is not None and int(cnt_row["cnt"] or 0) == 0:
                legacy_json = self.path.with_suffix(".json")
                if legacy_json.is_file():
                    self._import_legacy_json_locked(legacy_json)

    def _import_legacy_json_locked(self, legacy_json: Path) -> None:
        assert self._store is not None
        try:
            raw = json.loads(legacy_json.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return
        raw_items = raw.get("keys") if isinstance(raw, dict) else None
        entries = (
            list(raw_items.values())
            if isinstance(raw_items, dict)
            else list(raw_items)
            if isinstance(raw_items, list)
            else []
        )
        for item in entries:
            if not isinstance(item, dict) or not item.get("key_id") or not item.get("key_hash"):
                continue
            scopes = [str(s) for s in (item.get("scopes") or ()) if isinstance(s, str)]
            self._store.execute(
                """
                INSERT OR IGNORE INTO api_keys (
                    key_id, prefix, key_hash, name, principal_id, workspace_id, org_id,
                    role, scopes_json, created_at, expires_at, revoked_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(item["key_id"]),
                    str(item.get("prefix") or ""),
                    str(item["key_hash"]),
                    str(item.get("name") or ""),
                    str(item.get("principal_id") or ""),
                    str(item.get("workspace_id") or "default"),
                    item.get("org_id"),
                    str(item.get("role") or "member"),
                    json.dumps(scopes, ensure_ascii=False),
                    float(item.get("created_at") or 0.0),
                    float(item["expires_at"]) if item.get("expires_at") is not None else None,
                    float(item["revoked_at"]) if item.get("revoked_at") is not None else None,
                    float(item["last_used_at"]) if item.get("last_used_at") is not None else None,
                ),
            )

    @staticmethod
    def _row_to_record(row: Any) -> APIKeyRecord:
        try:
            scopes_raw = json.loads(str(row["scopes_json"] or "[]"))
        except ValueError:
            scopes_raw = []
        return APIKeyRecord(
            key_id=str(row["key_id"]),
            prefix=str(row["prefix"] or ""),
            key_hash=str(row["key_hash"] or ""),
            name=str(row["name"] or ""),
            principal_id=str(row["principal_id"] or ""),
            workspace_id=str(row["workspace_id"] or "default"),
            org_id=row["org_id"],
            role=str(row["role"] or "member"),
            scopes=tuple(str(s) for s in scopes_raw if isinstance(s, str)),
            created_at=float(row["created_at"] or 0.0),
            expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
            revoked_at=float(row["revoked_at"]) if row["revoked_at"] is not None else None,
            last_used_at=float(row["last_used_at"]) if row["last_used_at"] is not None else None,
            rotated_at=float(row["rotated_at"]) if "rotated_at" in row.keys() and row["rotated_at"] is not None else None,
        )

    def close(self) -> None:
        with self._lock:
            if self._store is not None:
                self._store.close()
                self._store = None

    def _load(self) -> None:
        if self._is_db:
            return
        if not self.path.exists():
            self._keys = {}
            self._loaded_mtime_ns = None
            return
        try:
            st = self.path.stat()
            if self._loaded_mtime_ns == st.st_mtime_ns and self._keys:
                return
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            items = raw.get("keys") if isinstance(raw, dict) else []
            loaded: dict[str, APIKeyRecord] = {}
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict) or not item.get("key_id"):
                        continue
                    rec = APIKeyRecord(
                        key_id=str(item["key_id"]),
                        prefix=str(item.get("prefix") or ""),
                        key_hash=str(item.get("key_hash") or ""),
                        name=str(item.get("name") or ""),
                        principal_id=str(item.get("principal_id") or ""),
                        workspace_id=str(item.get("workspace_id") or "default"),
                        org_id=item.get("org_id"),
                        role=str(item.get("role") or "member"),
                        scopes=tuple(str(s) for s in (item.get("scopes") or ()) if isinstance(s, str)),
                        created_at=float(item.get("created_at") or 0.0),
                        expires_at=float(item["expires_at"]) if item.get("expires_at") is not None else None,
                        revoked_at=float(item["revoked_at"]) if item.get("revoked_at") is not None else None,
                        last_used_at=float(item["last_used_at"]) if item.get("last_used_at") is not None else None,
                        rotated_at=float(item["rotated_at"]) if item.get("rotated_at") is not None else None,
                    )
                    loaded[rec.key_id] = rec
            self._keys = loaded
            self._loaded_mtime_ns = st.st_mtime_ns
        except (OSError, ValueError, TypeError) as exc:
            _log.error("failed to load API keys store %s: %s", self.path, exc)
            raise RuntimeError(f"failed to load API key store {self.path}") from exc

    def _save(self) -> None:
        if self._is_db:
            return
        from openprogram.state.files.private import _private_atomic_write

        payload = json.dumps(
            {"version": 1, "keys": [asdict(k) for k in self._keys.values()]},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        _private_atomic_write(
            self.path,
            lambda handle: handle.write(payload),
            root=self.path.parent,
        )
        try:
            self._loaded_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            pass

    def issue_key(
        self,
        name: str,
        *,
        principal_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        role: str = "member",
        scopes: tuple[str, ...] | list[str] | None = None,
        ttl_seconds: float | None = None,
    ) -> tuple[str, APIKeyRecord]:
        cleaned_name = str(name or "").strip()
        if not cleaned_name:
            raise ValueError("key name must be non-empty")
        cleaned_role = str(role or "member").strip().lower()
        if cleaned_role not in RBAC_ROLES:
            raise ValueError(f"unsupported role: {role!r}")
        cleaned_ws = str(workspace_id or "default").strip() or "default"
        now = time.time()
        key_id = f"key_{secrets.token_hex(8)}"
        prefix = secrets.token_hex(4)
        secret_part = secrets.token_urlsafe(24)
        plaintext = f"{KEY_PREFIX}{prefix}_{secret_part}"
        eff_principal = str(principal_id or f"apikey/{cleaned_ws}/{key_id}")
        eff_scopes = (
            tuple(str(s).strip() for s in scopes if isinstance(s, str) and s.strip())
            if scopes is not None and len(scopes) > 0
            else tuple(sorted(ROLE_DEFAULT_SCOPES.get(cleaned_role, ())))
        )
        expires_at = None if ttl_seconds is None else now + max(1.0, float(ttl_seconds))
        rec = APIKeyRecord(
            key_id=key_id,
            prefix=prefix,
            key_hash=_hash_secret(plaintext),
            name=cleaned_name,
            principal_id=eff_principal,
            workspace_id=cleaned_ws,
            org_id=str(org_id).strip() if org_id else None,
            role=cleaned_role,
            scopes=eff_scopes,
            created_at=now,
            expires_at=expires_at,
        )
        with self._lock:
            if self._is_db:
                assert self._store is not None
                self._store.execute(
                    """
                    INSERT INTO api_keys (
                        key_id, prefix, key_hash, name, principal_id, workspace_id, org_id,
                        role, scopes_json, created_at, expires_at, revoked_at, last_used_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        rec.key_id,
                        rec.prefix,
                        rec.key_hash,
                        rec.name,
                        rec.principal_id,
                        rec.workspace_id,
                        rec.org_id,
                        rec.role,
                        json.dumps(list(rec.scopes), ensure_ascii=False),
                        rec.created_at,
                        rec.expires_at,
                    ),
                )
            else:
                self._load()
                self._keys[key_id] = rec
                self._save()
        return plaintext, rec

    def authenticate(self, raw_token: str, *, now: float | None = None) -> dict[str, Any] | None:
        if not isinstance(raw_token, str) or not raw_token.startswith(KEY_PREFIX):
            return None
        candidate_hash = _hash_secret(raw_token)
        ts = time.time() if now is None else float(now)
        matched: APIKeyRecord | None = None
        with self._lock:
            if self._is_db:
                assert self._store is not None
                row = self._store.fetchone(
                    "SELECT * FROM api_keys WHERE key_hash = ?",
                    (candidate_hash,),
                )
                if row is None:
                    return None
                matched = self._row_to_record(row)
                if not hmac.compare_digest(matched.key_hash, candidate_hash):
                    return None
                if matched.revoked_at is not None:
                    return None
                if matched.expires_at is not None and ts >= matched.expires_at:
                    return None
                if matched.last_used_at is None or (ts - matched.last_used_at) >= 60.0:
                    self._store.execute(
                        "UPDATE api_keys SET last_used_at = ? WHERE key_id = ?",
                        (ts, matched.key_id),
                    )
            else:
                self._load()
                for rec in self._keys.values():
                    if hmac.compare_digest(rec.key_hash, candidate_hash):
                        matched = rec
                        break
                if matched is None:
                    return None
                if matched.revoked_at is not None:
                    return None
                if matched.expires_at is not None and ts >= matched.expires_at:
                    return None
                should_persist = matched.last_used_at is None or (ts - matched.last_used_at) >= 60.0
                updated = APIKeyRecord(
                    **{**asdict(matched), "scopes": matched.scopes, "last_used_at": ts}
                )
                self._keys[matched.key_id] = updated
                if should_persist:
                    self._save()
        tier = "owner" if matched.role == "owner" else "paired"
        return {
            "speaker_kind": "api_key",
            "speaker_id": f"api_key/{matched.key_id}",
            "speaker_display": matched.name,
            "principal_id": matched.principal_id,
            "authority_tier": tier,
            "interaction": "non-interactive",
            "role": matched.role,
            "scopes": list(matched.scopes),
            "workspace_id": matched.workspace_id,
            "tenant_id": matched.workspace_id or matched.principal_id,
            "org_id": matched.org_id,
            "key_id": matched.key_id,
        }

    def list_keys(self, *, workspace_id: str | None = None) -> list[APIKeyRecord]:
        with self._lock:
            if self._is_db:
                assert self._store is not None
                if workspace_id is not None:
                    rows = self._store.fetchall(
                        "SELECT * FROM api_keys WHERE workspace_id = ? ORDER BY created_at DESC",
                        (workspace_id,),
                    )
                else:
                    rows = self._store.fetchall(
                        "SELECT * FROM api_keys ORDER BY created_at DESC"
                    )
                return [self._row_to_record(r) for r in rows]
            self._load()
            items = list(self._keys.values())
        if workspace_id is not None:
            items = [k for k in items if k.workspace_id == workspace_id]
        return sorted(items, key=lambda k: k.created_at, reverse=True)

    def revoke_key(self, key_id: str) -> bool:
        with self._lock:
            if self._is_db:
                assert self._store is not None
                row = self._store.fetchone(
                    "SELECT revoked_at FROM api_keys WHERE key_id = ?",
                    (key_id,),
                )
                if row is None:
                    return False
                if row["revoked_at"] is None:
                    self._store.execute(
                        "UPDATE api_keys SET revoked_at = ? WHERE key_id = ?",
                        (time.time(), key_id),
                    )
                return True
            self._load()
            rec = self._keys.get(key_id)
            if rec is None:
                return False
            if rec.revoked_at is None:
                self._keys[key_id] = APIKeyRecord(
                    **{**asdict(rec), "scopes": rec.scopes, "revoked_at": time.time()}
                )
                self._save()
            return True

    def get_key(self, key_id: str) -> APIKeyRecord | None:
        kid = str(key_id or "").strip()
        if not kid:
            return None
        with self._lock:
            if self._is_db:
                assert self._store is not None
                row = self._store.fetchone("SELECT * FROM api_keys WHERE key_id = ?", (kid,))
                return self._row_to_record(row) if row is not None else None
            self._load()
            return self._keys.get(kid)

    def rotate_key(
        self,
        key_id: str,
        *,
        grace_seconds: float = 3600.0,
        ttl_seconds: float | None = None,
        name: str | None = None,
        now: float | None = None,
    ) -> tuple[str, APIKeyRecord, APIKeyRecord] | None:
        """Issue a replacement key and apply a bounded grace window (or immediate revoke if 0) to ``key_id``."""
        if isinstance(grace_seconds, bool) or not isinstance(grace_seconds, (int, float)):
            raise ValueError("grace_seconds must be a finite non-negative number")
        grace = float(grace_seconds)
        if not math.isfinite(grace) or grace < 0.0 or grace > 30.0 * 86400.0:
            raise ValueError("grace_seconds must be between 0 and 2592000 seconds")
        if ttl_seconds is not None:
            if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
                raise ValueError("ttl_seconds must be a positive number")
            if not math.isfinite(float(ttl_seconds)) or float(ttl_seconds) <= 0.0:
                raise ValueError("ttl_seconds must be a positive finite number")

        kid = str(key_id or "").strip()
        if not kid:
            return None
        ts = time.time() if now is None else float(now)

        with self._lock:
            new_name = str(name or "").strip() if name is not None else None
            if new_name is not None and not new_name:
                raise ValueError("key name must be non-empty")

            if self._is_db:
                assert self._store is not None
                with self._store.transaction():
                    row = self._store.fetchone("SELECT * FROM api_keys WHERE key_id = ?", (kid,))
                    if row is None:
                        return None
                    old = self._row_to_record(row)
                    if old.revoked_at is not None:
                        raise ValueError("cannot rotate revoked key")
                    if old.rotated_at is not None:
                        raise ValueError("key has already been rotated")
                    if old.expires_at is not None and ts >= old.expires_at:
                        raise ValueError("cannot rotate expired key")

                    eff_name = new_name if new_name is not None else old.name
                    new_key_id = f"key_{secrets.token_hex(8)}"
                    prefix = secrets.token_hex(4)
                    secret_part = secrets.token_urlsafe(24)
                    plaintext = f"{KEY_PREFIX}{prefix}_{secret_part}"
                    if ttl_seconds is not None:
                        new_expires = ts + max(1.0, float(ttl_seconds))
                    elif old.expires_at is not None:
                        new_expires = ts + max(1.0, old.expires_at - ts)
                    else:
                        new_expires = None
                    new_rec = APIKeyRecord(
                        key_id=new_key_id,
                        prefix=prefix,
                        key_hash=_hash_secret(plaintext),
                        name=eff_name,
                        principal_id=old.principal_id,
                        workspace_id=old.workspace_id,
                        org_id=old.org_id,
                        role=old.role,
                        scopes=old.scopes,
                        created_at=ts,
                        expires_at=new_expires,
                    )

                    old_revoked_at = old.revoked_at
                    old_expires_at = old.expires_at
                    if grace == 0.0:
                        old_revoked_at = ts
                    else:
                        grace_deadline = ts + grace
                        old_expires_at = min(old_expires_at, grace_deadline) if old_expires_at is not None else grace_deadline

                    cur = self._store.execute(
                        """
                        UPDATE api_keys
                        SET expires_at = ?, revoked_at = ?, rotated_at = ?
                        WHERE key_id = ?
                          AND revoked_at IS NULL
                          AND rotated_at IS NULL
                          AND (expires_at IS NULL OR expires_at > ?)
                        """,
                        (old_expires_at, old_revoked_at, ts, old.key_id, ts),
                    )
                    if int(cur.rowcount or 0) != 1:
                        raise ValueError("key already rotated, revoked, or expired")

                    self._store.execute(
                        """
                        INSERT INTO api_keys (
                            key_id, prefix, key_hash, name, principal_id, workspace_id, org_id,
                            role, scopes_json, created_at, expires_at, revoked_at, last_used_at, rotated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
                        """,
                        (
                            new_rec.key_id,
                            new_rec.prefix,
                            new_rec.key_hash,
                            new_rec.name,
                            new_rec.principal_id,
                            new_rec.workspace_id,
                            new_rec.org_id,
                            new_rec.role,
                            json.dumps(list(new_rec.scopes), ensure_ascii=False),
                            new_rec.created_at,
                            new_rec.expires_at,
                        ),
                    )
                    updated_old = APIKeyRecord(
                        **{
                            **asdict(old),
                            "scopes": old.scopes,
                            "expires_at": old_expires_at,
                            "revoked_at": old_revoked_at,
                            "rotated_at": ts,
                        }
                    )
                return plaintext, new_rec, updated_old

            self._load()
            old_rec = self._keys.get(kid)
            if old_rec is None:
                return None
            old = old_rec
            if old.revoked_at is not None:
                raise ValueError("cannot rotate revoked key")
            if old.rotated_at is not None:
                raise ValueError("key has already been rotated")
            if old.expires_at is not None and ts >= old.expires_at:
                raise ValueError("cannot rotate expired key")

            eff_name = new_name if new_name is not None else old.name
            new_key_id = f"key_{secrets.token_hex(8)}"
            prefix = secrets.token_hex(4)
            secret_part = secrets.token_urlsafe(24)
            plaintext = f"{KEY_PREFIX}{prefix}_{secret_part}"
            if ttl_seconds is not None:
                new_expires = ts + max(1.0, float(ttl_seconds))
            elif old.expires_at is not None:
                new_expires = ts + max(1.0, old.expires_at - ts)
            else:
                new_expires = None
            new_rec = APIKeyRecord(
                key_id=new_key_id,
                prefix=prefix,
                key_hash=_hash_secret(plaintext),
                name=eff_name,
                principal_id=old.principal_id,
                workspace_id=old.workspace_id,
                org_id=old.org_id,
                role=old.role,
                scopes=old.scopes,
                created_at=ts,
                expires_at=new_expires,
            )

            old_revoked_at = old.revoked_at
            old_expires_at = old.expires_at
            if grace == 0.0:
                old_revoked_at = ts
            else:
                grace_deadline = ts + grace
                old_expires_at = min(old_expires_at, grace_deadline) if old_expires_at is not None else grace_deadline

            updated_old = APIKeyRecord(
                **{
                    **asdict(old),
                    "scopes": old.scopes,
                    "expires_at": old_expires_at,
                    "revoked_at": old_revoked_at,
                    "rotated_at": ts,
                }
            )
            self._keys[new_rec.key_id] = new_rec
            self._keys[old.key_id] = updated_old
            self._save()
            return plaintext, new_rec, updated_old


_KEY_LOCK = threading.Lock()
_DEFAULT_KEY_STORE: APIKeyStore | None = None


def get_api_key_store() -> APIKeyStore:
    from openprogram.state.paths import get_state_dir

    global _DEFAULT_KEY_STORE
    with _KEY_LOCK:
        if _DEFAULT_KEY_STORE is None:
            _DEFAULT_KEY_STORE = APIKeyStore(get_state_dir() / "api_keys.db")
        return _DEFAULT_KEY_STORE


def reset_api_key_store() -> None:
    global _DEFAULT_KEY_STORE
    with _KEY_LOCK:
        st = _DEFAULT_KEY_STORE
        _DEFAULT_KEY_STORE = None
    if st is not None:
        st.close()


def limited_access(scope: Any) -> bool:
    """Whether the request or connection of an ASGI ``scope`` has less than the owner's access.

    The owner's token, cookie and paired devices have all of it. An API key
    and the other scoped identities do not, whatever their scopes, nor does a
    speaker of a kind not known here, whatever its tier, nor a connection
    bound to one conversation, nor a request without an authority:
    it came in by a public path or by a token of its own that the route checks.
    """
    state = scope.get("state") if isinstance(scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict) or not authority:
        return True
    return bool(
        state.get("session_id")
        or authority.get("speaker_kind") != "owner"
        or is_scoped_principal(authority)
        or ("scopes" in authority and "*" not in (authority.get("scopes") or ()))
    )


def caller_tenant(actor: Any) -> tuple[str, str | None, bool, str]:
    """``(workspace, organization, unrestricted, principal)`` of a route's caller.

    Unrestricted, so served what is of other workspaces too, are the owner and
    a key with every scope.
    """
    actor = actor if isinstance(actor, dict) else {}

    def text(field: str) -> str | None:
        value = actor.get(field)
        return value.strip() or None if isinstance(value, str) else None

    unrestricted = actor.get("speaker_kind") == "owner" or "*" in (actor.get("scopes") or ())
    return text("workspace_id") or "default", text("org_id"), unrestricted, str(actor.get("principal_id") or "")


def authorize_route_actor(
    request: Request,
    required_scope: str,
    *,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Authenticate route caller via canonical owner OR scoped RBAC API key.

    Returns ``(actor, bound_session, error_status)``. ``error_status == 0``
    indicates success; otherwise ``401`` (unauthenticated) or ``403`` (forbidden).
    """
    from openprogram.runtime.permissions.authority import AuthorityError, owner_authority

    state = request.scope.get("state") if isinstance(request.scope, dict) else None
    if not isinstance(state, dict):
        return None, None, 401
    authority = state.get("authority")
    normalized = normalize_authority(authority)
    if not normalized:
        return None, None, 401
    principal_id = normalized.get("principal_id")
    if not isinstance(principal_id, str) or not principal_id:
        return None, None, 401

    raw_session = state.get("session_id")
    bound_session = raw_session if isinstance(raw_session, str) and raw_session else None

    if normalized.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        if not authority_has_scope(authority, required_scope, workspace_id=workspace_id):
            return None, None, 403
        return dict(authority) if isinstance(authority, dict) else normalized, bound_session, 0

    if normalized.get("authority_tier") != "owner":
        return None, None, 403
    try:
        canonical = owner_authority(principal_id)
    except AuthorityError:
        return None, None, 401
    if normalized != canonical:
        return None, None, 401
    if not authority_has_scope(authority, required_scope, workspace_id=workspace_id):
        return None, None, 403
    return dict(authority) if isinstance(authority, dict) else normalized, bound_session, 0


@contextmanager
def request_usage_scope(scope: Any) -> Iterator[None]:
    """Bind the authenticated principal/tenant/workspace from ASGI ``scope`` into UsageContext."""
    from openprogram.models.usage.context import usage_scope

    state = scope.get("state") if isinstance(scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    ctx = extract_tenant_context(authority)
    if (
        ctx["principal_id"] is None
        and ctx["tenant_id"] is None
        and ctx["workspace_id"] is None
        and ctx["org_id"] is None
    ):
        yield
        return
    with usage_scope(
        principal_id=ctx["principal_id"],
        tenant_id=ctx["tenant_id"],
        workspace_id=ctx["workspace_id"],
        org_id=ctx["org_id"],
    ):
        yield


def _has_org_hierarchy_store() -> bool:
    from openprogram.state import org_hierarchy
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    return bool(
        org_hierarchy._DEFAULT_HIERARCHY is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
    )


def resolve_project_workspace_id(project_id: str) -> str:
    """Resolve the tenant workspace_id owning *project_id* via OrgHierarchyStore, defaulting to *project_id*."""
    pid = str(project_id or "").strip()
    if not pid:
        return "default"
    try:
        from openprogram.state.org_hierarchy import get_org_hierarchy_store

        if _has_org_hierarchy_store():
            proj = get_org_hierarchy_store().get_project(pid)
            if proj is not None and proj.workspace_id:
                return proj.workspace_id
    except Exception:
        _log.debug("org_hierarchy lookup skipped for project %s", pid, exc_info=True)
    return pid


_WS_UNSCOPED_TENANT_MUTATIONS = frozenset({
    "archive_stale_sessions",
    "archive_project_chats",
    "batch_update_sessions",
    "batch_delete_sessions",
    "clear_sessions",
    "remove_project",
    "restore_project",
    "relocate_project",
    "update_project",
})


#: What a limited caller is never answered: a turn of the owner waits for
#: ``follow_up_answer``, and ``merge_branches`` starts one; ``compare_retry``, ``compare_stop`` and ``compare_take``
#: repeat, end or continue answers the owner asked for, and ``side_question`` asks a model outside every turn;
#: ``git_pull_request*`` use the owner's sign-in at GitHub or GitLab; the others tell of, or change, the whole
#: computer whatever their frame names.
_WS_OWNER_ACTIONS = frozenset({
    "clear_sessions",
    "compare_retry",
    "compare_stop",
    "compare_take",
    "computer_use_apps",
    "detach_session",
    "embedded_windows",
    "follow_up_answer",
    "git_create_worktree",
    "git_folder_pull_request",
    "git_folder_status",
    "git_pull_request",
    "git_pull_request_changes",
    "git_pull_request_comment",
    "git_pull_request_edit",
    "git_pull_request_merge",
    "git_pull_request_prepare",
    "git_pull_request_ready",
    "git_pull_request_repair",
    "git_pull_request_review",
    "git_pull_request_state",
    "git_pull_request_thread",
    "git_pull_request_update",
    "git_pull_requests",
    "git_switch_branch",
    "list_channel_accounts",
    "list_channel_bindings",
    "list_machine_folder",
    "list_machines",
    "list_projects",
    "list_session_aliases",
    "list_ssh_hosts",
    "merge_branches",
    "my_devices_edit",
    "my_devices_view",
    "side_question",
    "stats",
})

#: What a limited caller has to name in these, which else answer for every
#: conversation of this computer or for a folder at any path.
_WS_NAMED_BY = {
    "archive_project_chats": "project_id",
    "archive_stale_sessions": "project_id",
    "git_create_pr": "worktree_id",
    "list_jobs": "session_id",
    "list_security_audit_events": "session_id",
    "list_sessions": "project_id",
    "list_worktrees": "session_id",
    "search_messages": "project_id",
}

#: What a limited caller may ask without naming a project or a conversation:
#: what is the same for everyone, what is about the connection itself, a
#: message that starts a conversation, and what its handler checks by the run
#: or the revision it names.
_WS_NAMES_NOTHING = frozenset({
    "acknowledge_user_error",
    "changes_since",
    "chat",
    "client_language",
    "close_view",
    "execution.cancel",
    "execution.continue",
    "execution.fork",
    "execution.pause",
    "execution.replay",
    "execution.retry",
    "execution.steer",
    "execution.step",
    "execution.wait.answer",
    "execution.wait.decline",
    "get_running_sessions",
    "get_security_posture",
    "get_settings",
    "list_agents",
    "list_harnesses",
    "list_models",
    "list_permission_presets",
    "list_user_errors",
    "mark_session_read",
    "mark_sessions_read",
    "ping",
    "private_chats_open",
    "reminder_shown",
    "replay_frames",
    "review_agent_cancel",
    "review_agent_wait",
    "revision.approve",
    "revision.draft.create",
    "revision.draft.discard",
    "revision.draft.get",
    "revision.draft.replace",
    "revision.publish",
    "revision.validate",
    "set_window_hidden",
    "subscribe_sessions",
}) | WS_CHANNEL_MANAGE_ACTIONS | WS_ADMIN_ACTIONS

#: The actions on the files of a project (``websocket_actions/files``). They
#: keep to the project's folder, which for the home project is the whole home.
WS_PROJECT_FILE_ACTIONS = frozenset({
    "project_file_copy",
    "project_file_create",
    "project_file_delete",
    "project_file_info",
    "project_file_operation_status",
    "project_file_read",
    "project_file_rename",
    "project_file_reveal",
    "project_file_search",
    "project_file_tree",
    "project_file_write",
    "project_folder_size",
    "project_text_search",
})


def _limited_refusal(act: str, cmd: Any, target_sids: list[str]) -> str | None:
    """Why a limited caller is not answered this command, or ``None``."""
    if act in _WS_OWNER_ACTIONS:
        return f"forbidden: {act} is for the owner of this computer"
    if act in _WS_NAMES_NOTHING:
        return None
    field = _WS_NAMED_BY.get(act)
    value = cmd.get(field or "project_id")
    named = isinstance(value, str) and bool(value.strip()) or field is None and bool(target_sids)
    # These two look at the name only when the frame says so.
    if act == "list_worktrees" and cmd.get("scope") not in (None, "", "session"):
        named = False
    if act == "git_create_pr" and not cmd.get("verified"):
        named = False
    return None if named else f"forbidden: {act} must name a project or a conversation"


def authorize_session_tenant(
    authority: Any,
    session_id: str,
    required_scope: str,
    *,
    bound_session: str | None = None,
    require_session_id: bool = False,
) -> tuple[bool, str | None]:
    """Verify scoped actor is authorized to access *session_id* across bound_session, collab, and workspace."""
    if not isinstance(authority, dict):
        return False, "missing authority"
    if authority.get("speaker_kind") == "owner" and "*" in (authority.get("scopes") or ()):
        return True, None
    sid = str(session_id or "").strip()
    if not sid:
        if require_session_id:
            return False, "forbidden: session_id required"
        return True, None
    if bound_session and sid != bound_session:
        return False, "forbidden: session mismatch"
    auth_sessions = authority.get("session_ids")
    if isinstance(auth_sessions, (list, tuple, set, frozenset)) and sid not in auth_sessions:
        return False, "forbidden: session not in scope"

    principal_id = str(authority.get("principal_id") or "").strip()
    try:
        from openprogram.state.session_collab import (
            get_session_collab_store,
            has_initialized_collab_store,
        )

        if has_initialized_collab_store():
            cstore = get_session_collab_store()
            if cstore.session_has_collaborators(sid):
                if principal_id and cstore.can_principal_access(sid, principal_id):
                    return True, None
                return False, "forbidden: cross-tenant session"
    except Exception:
        _log.debug("collab lookup failed during session tenant check for %s", sid, exc_info=True)
        return False, "forbidden: session tenant unresolved"

    ctx = extract_tenant_context(authority)
    actor_ws = ctx.get("workspace_id")
    actor_org = ctx.get("org_id")
    actor_ws_ids = authority.get("workspace_ids")
    has_ws_ids = isinstance(actor_ws_ids, (list, tuple, set, frozenset)) and bool(actor_ws_ids)
    has_sess_ids = isinstance(auth_sessions, (list, tuple, set, frozenset)) and bool(auth_sessions)
    if (
        authority.get("speaker_kind") != "owner"
        and actor_ws is None
        and actor_org is None
        and not has_ws_ids
        and not has_sess_ids
    ):
        return False, "forbidden: unscoped tenant actor"
    if actor_ws is not None or actor_org is not None or has_ws_ids:
        try:
            from openprogram.state.org_hierarchy import (
                get_org_hierarchy_store,
                workspace_belongs_to_org,
            )
            from openprogram.state.store.project import project_for_session

            proj = project_for_session(sid)
            if proj is None or getattr(proj, "is_default", False):
                if actor_org is not None and actor_ws is None and not has_ws_ids:
                    return False, "forbidden: cross-org default session"
                if not authority_has_scope(authority, required_scope, workspace_id="default"):
                    return False, "forbidden: cross-tenant session"
            else:
                sess_ws = resolve_project_workspace_id(proj.id)
                if not authority_has_scope(authority, required_scope, workspace_id=sess_ws):
                    return False, "forbidden: cross-tenant session"
                if actor_org is not None:
                    if actor_ws is None and not has_ws_ids:
                        if not _has_org_hierarchy_store() or not workspace_belongs_to_org(sess_ws, actor_org):
                            return False, "forbidden: cross-org session"
                    elif _has_org_hierarchy_store():
                        ws = get_org_hierarchy_store().get_workspace(sess_ws)
                        if ws is not None and ws.org_id != actor_org:
                            return False, "forbidden: cross-org session"
        except Exception:
            _log.debug("project lookup failed during session tenant check for %s", sid, exc_info=True)
            return False, "forbidden: session tenant unresolved"
    return True, None


def named_session_ids(cmd: Any) -> list[str]:
    """Every conversation a WebSocket command names."""
    named = [cmd.get(key) for key in (
        "session_id",
        "source_session_id",
        "target_session_id",
        "anchor_session_id",
        "current_session_id",
    )]
    listed = cmd.get("session_ids")
    if isinstance(listed, (list, tuple)):
        named.extend(listed)
    return [sid.strip() for sid in named if isinstance(sid, str) and sid.strip()]


def authorize_ws_action(
    ws_scope: Any,
    action: str,
    *,
    cmd: Any = None,
) -> tuple[bool, str | None]:
    """Authorize a single WebSocket command frame.

    The owner may send any. A limited caller (``limited_access``) needs the
    scope of the action and, with ``cmd``, the right to what the frame names;
    an action that would tell of the whole computer has to name a project or
    a conversation. A paired computer's frames were checked against what the
    owner lets it do (``relay_rpc.dispatch_mesh_ws_action``) and need no name.
    """
    from collections.abc import Mapping

    if not limited_access(ws_scope):
        return True, None
    state = ws_scope.get("state") if isinstance(ws_scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict) or not authority:
        return False, "unauthorized"
    act = str(action or "").strip()
    if act in WS_READ_ACTIONS:
        req = "chat:read"
    elif act in WS_EXEC_CONTROL_ACTIONS:
        req = "executions:write"
    elif act in WS_CHAT_WRITE_ACTIONS:
        req = "chat:write"
    elif act in WS_FILE_WRITE_ACTIONS:
        req = "files:write"
    elif act in WS_CHANNEL_MANAGE_ACTIONS:
        req = "channels:manage"
    elif act in WS_ADMIN_ACTIONS:
        req = "system:reload"
    else:
        if "*" in (authority.get("scopes") or ()):
            req = "*"
        else:
            return False, f"unmapped ws action {act or '?'}"
    if req != "*" and not authority_has_scope(authority, req):
        return False, f"missing scope {req}"

    if isinstance(cmd, Mapping):
        raw_bound = state.get("session_id") if isinstance(state, dict) else None
        bound_session = raw_bound if isinstance(raw_bound, str) and raw_bound else None

        raw_actor_org = authority.get("org_id")
        actor_org = raw_actor_org.strip() if isinstance(raw_actor_org, str) and raw_actor_org.strip() else None
        raw_actor_ws = authority.get("workspace_id")
        actor_ws = raw_actor_ws.strip() if isinstance(raw_actor_ws, str) and raw_actor_ws.strip() else None

        target_ws = cmd.get("workspace_id")
        has_ws = isinstance(target_ws, str) and bool(target_ws.strip())
        if has_ws:
            t_ws = target_ws.strip()
            if not authority_has_scope(authority, req if req != "*" else "chat:read", workspace_id=t_ws):
                return False, "forbidden: cross-tenant workspace"
            if actor_org is not None and actor_ws is None:
                from openprogram.state.org_hierarchy import workspace_belongs_to_org

                if not _has_org_hierarchy_store() or not workspace_belongs_to_org(t_ws, actor_org):
                    return False, "forbidden: cross-org workspace"

        target_pid = cmd.get("project_id")
        has_pid = isinstance(target_pid, str) and bool(target_pid.strip())
        if has_pid:
            eff_ws = resolve_project_workspace_id(target_pid.strip())
            if not authority_has_scope(authority, req if req != "*" else "chat:read", workspace_id=eff_ws):
                return False, "forbidden: cross-tenant project"
            if actor_org is not None and actor_ws is None:
                from openprogram.state.org_hierarchy import workspace_belongs_to_org

                if not _has_org_hierarchy_store() or not workspace_belongs_to_org(eff_ws, actor_org):
                    return False, "forbidden: cross-org project"
            if act in WS_PROJECT_FILE_ACTIONS:
                from openprogram.interfaces.server.routes.files.limited_callers import is_home_project

                if is_home_project(target_pid.strip()):
                    return False, "forbidden: the files of the home project are for the owner of this computer"

        target_sids = named_session_ids(cmd)

        raw_wt = cmd.get("worktree_id")
        if isinstance(raw_wt, str) and raw_wt.strip():
            try:
                from openprogram.state.worktree.manager import get_manager

                wt = get_manager().get_worktree(raw_wt.strip())
                wt_sid = getattr(wt, "parent_session", None) if wt is not None else None
                if wt is None or not wt_sid:
                    return False, "forbidden: worktree tenant unresolved"
                target_sids.append(str(wt_sid).strip())
            except Exception:
                _log.debug("worktree lookup failed during ws auth for %s", raw_wt, exc_info=True)
                return False, "forbidden: worktree tenant unresolved"

        raw_job = cmd.get("job_id")
        if act == "get_job" and isinstance(raw_job, str) and raw_job.strip():
            from openprogram.runtime.jobs import get_runner

            job = get_runner().get_job(raw_job.strip())
            if job is None:
                return False, "forbidden: job tenant unresolved"
            target_sids.append(job.parent_session_id)

        if act in _WS_UNSCOPED_TENANT_MUTATIONS and not has_ws and not has_pid and not target_sids:
            return False, f"forbidden: {act} requires tenant scope"
        if authority.get("speaker_kind") != "mesh_peer":
            refusal = _limited_refusal(act, cmd, target_sids)
            if refusal is not None:
                return False, refusal

        for sid in target_sids:
            ok_sess, err_sess = authorize_session_tenant(
                authority,
                sid,
                req if req != "*" else "chat:read",
                bound_session=bound_session,
            )
            if not ok_sess:
                return False, err_sess
    return True, None


def require_route_scope(
    request: Request,
    required_scope: str,
    *,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    """Convenience wrapper returning ``(actor, bound_session, error_response)``."""
    actor, bound_session, err_code = authorize_route_actor(
        request, required_scope, workspace_id=workspace_id
    )
    if err_code:
        msg = "unauthorized" if err_code == 401 else "forbidden"
        return None, None, JSONResponse({"error": msg}, status_code=err_code)
    return actor, bound_session, None


def authorize_session_request(
    request: Request,
    session_id: str,
    required_scope: str,
    *,
    owner_only: bool = False,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Authenticate route caller and enforce multi-tenant ownership of *session_id*.

    With ``owner_only`` a limited caller is refused also in a conversation it
    may write in: the request acts on what a turn of the owner does.
    """
    actor, bound_session, auth_err = require_route_scope(request, required_scope)
    if auth_err is not None:
        return None, auth_err
    ok_sess, _ = authorize_session_tenant(
        actor,
        session_id,
        required_scope,
        bound_session=bound_session,
        require_session_id=True,
    )
    if not ok_sess or (owner_only and limited_access(request.scope)):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, None


def require_owner_route(
    request: Request,
    required_scope: str = "*",
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Require an unscoped host-owner route caller (rejecting scoped multi-tenant actors)."""
    actor, _bound, auth_err = require_route_scope(request, required_scope)
    if auth_err is not None or actor is None:
        return None, auth_err
    if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, None


__all__ = [
    "ALL_MAPPED_WS_ACTIONS",
    "APIKeyRecord",
    "APIKeyStore",
    "KEY_PREFIX",
    "WS_ADMIN_ACTIONS",
    "WS_CHANNEL_MANAGE_ACTIONS",
    "WS_CHAT_WRITE_ACTIONS",
    "WS_EXEC_CONTROL_ACTIONS",
    "WS_FILE_WRITE_ACTIONS",
    "WS_READ_ACTIONS",
    "authorize_route_actor",
    "authorize_session_request",
    "authorize_session_tenant",
    "authorize_ws_action",
    "caller_tenant",
    "get_api_key_store",
    "limited_access",
    "named_session_ids",
    "request_usage_scope",
    "require_owner_route",
    "require_route_scope",
    "reset_api_key_store",
    "resolve_project_workspace_id",
]
