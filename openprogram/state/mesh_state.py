"""Durable symmetric multi-computer mesh identity, peer trust, CRDT state, catalog, outbox & revocation store."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import math
from pathlib import Path
import re
import secrets
import socket
import threading
import time
from typing import Any, Mapping, Sequence
import weakref
import zlib

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes
from openprogram.state.mesh_use import USE_SQL, MeshUse, ask_store, forget, mesh_in_use, use_changed
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

DEFAULT_PEER_PERMISSIONS: tuple[str, ...] = (
    "read_projects",
    "send_messages",
    "read_files",
    "sync_memory",
    "transitive_introduce",
    "revoke_peers",
)
ALL_PEER_PERMISSIONS = frozenset({
    *DEFAULT_PEER_PERMISSIONS,
    "write_files",
    "remote_exec",
    "pty_attach",
    "sync_workspace",
    "port_tunnel",
    "sync_clipboard",
    "inference_host",
    "visual_control",
})
#: A paired computer holding this acts with the owner's authority here: a turn
#: its message starts may read and write files and run commands, and it may
#: approve, steer and answer for the owner. Running commands on this machine is
#: what the permission already grants, and each of those reaches the same end.
#: Without it the turn runs as ``runtime.permissions.authority.mesh_peer_authority``.
OWNER_AUTHORITY_PERMISSION = "remote_exec"
MESH_TOKEN_PREFIX = "opm1."
_MESH_TOKEN_RE = re.compile(r"^opm1\.([A-Za-z0-9_-]{8,64})\.([A-Za-z0-9_-]{24,128})$")
_SAFE_MESH_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_OUTBOUND_ENC_PREFIX = "encv1:"
_OUTBOUND_TOKEN_AAD = b"openprogram-mesh-peer-token-v1"
_STATIC_ED25519_AAD = b"openprogram-mesh-static-ed25519-v1"
_MAX_LAMPORT_SKEW = 1_000_000
_log = logging.getLogger(__name__)
DEFAULT_DELTA_PAGE_MAX_BYTES = 655_360  # 640 KiB, safely below 1 MiB HTTP mesh body limit
_MIN_DELTA_PAGE_MAX_BYTES = 1_024
_DELTA_CURSOR_RESERVE_BYTES = 512
_TRUNCATED_MESH_MARKER = "\n...[truncated for mesh sync]"
_DELTA_CURSOR_PHASES = frozenset({"revocations", "projects", "sessions", "crdt", "messages"})


def _json_encoded_bytes(obj: Any) -> int:
    """Measure UTF-8 JSON size using standard separators (upper bound for httpx)."""
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _truncate_str_to_json_bytes(
    text: str,
    max_json_bytes: int,
    *,
    marker: str = _TRUNCATED_MESH_MARKER,
) -> str:
    if _json_encoded_bytes(text) <= max_json_bytes:
        return text
    if max_json_bytes <= 2:
        return ""
    eff_marker = marker if _json_encoded_bytes(marker) <= max_json_bytes else ""
    lo, hi = 0, len(text)
    best = eff_marker
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid] + eff_marker
        if _json_encoded_bytes(candidate) <= max_json_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _bound_message_item(msg: dict[str, Any], max_item_bytes: int) -> dict[str, Any]:
    if _json_encoded_bytes(msg) <= max_item_bytes:
        return msg
    reply_present = msg.get("reply_text") is not None
    skeleton = {**msg, "content": "", "reply_text": "" if reply_present else None}
    overhead = _json_encoded_bytes(skeleton)
    avail = max(32, max_item_bytes - overhead)
    content = str(msg.get("content") or "")
    if not reply_present:
        return {**msg, "content": _truncate_str_to_json_bytes(content, avail)}
    reply = str(msg.get("reply_text") or "")
    c_bytes = _json_encoded_bytes(content)
    r_bytes = _json_encoded_bytes(reply)
    if c_bytes <= avail // 2:
        c_budget = c_bytes
        r_budget = max(16, avail - c_budget)
    elif r_bytes <= avail // 2:
        r_budget = r_bytes
        c_budget = max(16, avail - r_budget)
    else:
        c_budget = max(16, avail // 2)
        r_budget = max(16, avail - c_budget)
    return {
        **msg,
        "content": _truncate_str_to_json_bytes(content, c_budget),
        "reply_text": _truncate_str_to_json_bytes(reply, r_budget),
    }


def _bound_catalog_item(kind: str, item: dict[str, Any], max_item_bytes: int) -> dict[str, Any]:
    if _json_encoded_bytes(item) <= max_item_bytes:
        return item
    bounded = dict(item)
    if kind in ("project", "session") and bounded.get("metadata"):
        bounded["metadata"] = {}
        if _json_encoded_bytes(bounded) <= max_item_bytes:
            return bounded
    if kind == "session":
        skeleton = {**bounded, "title": "", "last_message_preview": ""}
        avail = max(32, max_item_bytes - _json_encoded_bytes(skeleton))
        bounded["title"] = _truncate_str_to_json_bytes(str(bounded.get("title") or ""), max(16, avail // 2))
        bounded["last_message_preview"] = _truncate_str_to_json_bytes(
            str(bounded.get("last_message_preview") or ""),
            max(16, avail - _json_encoded_bytes(bounded["title"])),
        )
        return bounded
    if kind == "project":
        skeleton = {**bounded, "name": ""}
        avail = max(16, max_item_bytes - _json_encoded_bytes(skeleton))
        bounded["name"] = _truncate_str_to_json_bytes(str(bounded.get("name") or ""), avail)
        return bounded
    if kind == "revocation":
        skeleton = {**bounded, "reason": ""}
        avail = max(16, max_item_bytes - _json_encoded_bytes(skeleton))
        bounded["reason"] = _truncate_str_to_json_bytes(str(bounded.get("reason") or ""), avail)
        return bounded
    return bounded


def parse_delta_cursor(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize a delta pagination cursor (legacy ``[ts, cid]`` or structured dict)."""
    if raw is None:
        return None
    if (
        isinstance(raw, (list, tuple))
        and len(raw) == 2
        and isinstance(raw[0], int)
        and not isinstance(raw[0], bool)
        and raw[0] >= 0
        and isinstance(raw[1], str)
        and len(raw[1]) <= 256
    ):
        return {"phase": "messages", "after": [int(raw[0]), str(raw[1])]}
    if not isinstance(raw, dict):
        return None
    phase = raw.get("phase")
    if not isinstance(phase, str) or phase not in _DELTA_CURSOR_PHASES:
        return None
    if phase in ("revocations", "projects", "sessions"):
        off = raw.get("offset", 0)
        if isinstance(off, bool) or not isinstance(off, int) or off < 0 or off > 100_000:
            return None
        return {"phase": phase, "offset": int(off)}
    after = raw.get("after")
    if after is None:
        return {"phase": phase, "after": None}
    if phase == "crdt":
        if (
            isinstance(after, (list, tuple))
            and len(after) == 3
            and isinstance(after[0], int)
            and not isinstance(after[0], bool)
            and after[0] >= 0
            and isinstance(after[1], str)
            and len(after[1]) <= 256
            and isinstance(after[2], str)
            and len(after[2]) <= 256
        ):
            return {"phase": "crdt", "after": [int(after[0]), str(after[1]), str(after[2])]}
        return None
    if phase == "messages":
        if (
            isinstance(after, (list, tuple))
            and len(after) == 2
            and isinstance(after[0], int)
            and not isinstance(after[0], bool)
            and after[0] >= 0
            and isinstance(after[1], str)
            and len(after[1]) <= 256
        ):
            return {"phase": "messages", "after": [int(after[0]), str(after[1])]}
        return None
    return None


MAX_OUTBOX_ATTEMPTS = 20
MAX_OUTBOX_ROWS = 2000
MAX_OUTBOX_TTL_S = 86400.0

_SQL_V1 = """
CREATE TABLE IF NOT EXISTS mesh_identity (
    singleton_id INTEGER PRIMARY KEY,
    node_id TEXT NOT NULL,
    mesh_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    lamport_clock INTEGER NOT NULL DEFAULT 0,
    capabilities_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_peers (
    node_id TEXT PRIMARY KEY,
    mesh_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    routes_json TEXT NOT NULL,
    active_route TEXT,
    outbound_token TEXT,
    inbound_token_hash TEXT,
    capabilities_json TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'online',
    last_seen_at REAL NOT NULL,
    last_sync_clock INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_peers_inhash ON mesh_peers(inbound_token_hash);

CREATE TABLE IF NOT EXISTS mesh_pairings (
    code_hash TEXT PRIMARY KEY,
    label TEXT,
    permissions_json TEXT NOT NULL,
    auto_mesh INTEGER NOT NULL DEFAULT 1,
    expires_at REAL NOT NULL,
    used_at REAL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_projects (
    mesh_project_id TEXT PRIMARY KEY,
    owner_node_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    workdir TEXT,
    repo_fingerprint TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    session_count INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mesh_projects_owner ON mesh_projects(owner_node_id);
CREATE INDEX IF NOT EXISTS idx_mesh_projects_repo ON mesh_projects(repo_fingerprint);

CREATE TABLE IF NOT EXISTS mesh_sessions (
    session_id TEXT PRIMARY KEY,
    owner_node_id TEXT NOT NULL,
    mesh_project_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle',
    last_message_preview TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mesh_sessions_owner ON mesh_sessions(owner_node_id);
CREATE INDEX IF NOT EXISTS idx_mesh_sessions_project ON mesh_sessions(mesh_project_id);

CREATE TABLE IF NOT EXISTS mesh_messages (
    client_msg_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    owner_node_id TEXT NOT NULL,
    origin_node_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL,
    reply_text TEXT,
    lamport_ts INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_messages_sess_ts ON mesh_messages(session_id, lamport_ts ASC);

CREATE TABLE IF NOT EXISTS mesh_kv_crdt (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    lamport_ts INTEGER NOT NULL,
    origin_node_id TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (namespace, key)
);
CREATE INDEX IF NOT EXISTS idx_mesh_crdt_lamport ON mesh_kv_crdt(lamport_ts ASC);

CREATE TABLE IF NOT EXISTS mesh_outbox (
    outbox_id TEXT PRIMARY KEY,
    target_node_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    client_msg_id TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_outbox_target ON mesh_outbox(target_node_id, status);

CREATE TABLE IF NOT EXISTS mesh_revocations (
    node_id TEXT PRIMARY KEY,
    revoked_by_node_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    lamport_ts INTEGER NOT NULL,
    created_at REAL NOT NULL
);
"""

_SQL_V2 = """
CREATE TABLE IF NOT EXISTS mesh_exec_jobs (
    job_id TEXT PRIMARY KEY,
    origin_node_id TEXT NOT NULL,
    target_node_id TEXT NOT NULL,
    session_id TEXT,
    project_id TEXT NOT NULL,
    command_json TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    stdout_text TEXT NOT NULL DEFAULT '',
    stderr_text TEXT NOT NULL DEFAULT '',
    audit_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_mesh_exec_jobs_target ON mesh_exec_jobs(target_node_id, created_at DESC);

CREATE TABLE IF NOT EXISTS mesh_handoffs (
    handoff_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    from_node_id TEXT NOT NULL,
    to_node_id TEXT NOT NULL,
    repo_fingerprint TEXT,
    patch_text TEXT,
    summary TEXT NOT NULL DEFAULT '',
    lamport_ts INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_mesh_handoffs_session ON mesh_handoffs(session_id, created_at DESC);
"""

_SQL_V3_SQLITE = """
CREATE TABLE IF NOT EXISTS mesh_relay_endpoints (
    relay_id TEXT PRIMARY KEY,
    relay_url TEXT NOT NULL,
    pubkey_b64 TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT 'default',
    rtt_ms REAL NOT NULL DEFAULT 0.0,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_sync_pairs (
    pair_id TEXT PRIMARY KEY,
    repo_fingerprint TEXT NOT NULL,
    local_project_id TEXT NOT NULL,
    peer_node_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'bidirectional',
    merkle_root_hash TEXT NOT NULL DEFAULT '',
    last_synced_lamport INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'idle',
    conflict_count INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_sync_pairs_proj_peer
    ON mesh_sync_pairs(local_project_id, peer_node_id);

CREATE TABLE IF NOT EXISTS mesh_sync_chunks (
    chunk_hash TEXT PRIMARY KEY,
    byte_size INTEGER NOT NULL,
    ref_count INTEGER NOT NULL DEFAULT 1,
    stored_path TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_pty_sessions (
    pty_id TEXT PRIMARY KEY,
    owner_node_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    command_json TEXT NOT NULL,
    cols INTEGER NOT NULL DEFAULT 120,
    rows INTEGER NOT NULL DEFAULT 32,
    status TEXT NOT NULL DEFAULT 'running',
    created_by_node_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    closed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_mesh_pty_owner_status
    ON mesh_pty_sessions(owner_node_id, status);

CREATE TABLE IF NOT EXISTS mesh_port_tunnels (
    tunnel_id TEXT PRIMARY KEY,
    owner_node_id TEXT NOT NULL,
    target_node_id TEXT NOT NULL,
    target_port INTEGER NOT NULL,
    local_bind_port INTEGER,
    protocol TEXT NOT NULL DEFAULT 'http',
    signed_token_hash TEXT NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_port_tunnels_target_status
    ON mesh_port_tunnels(target_node_id, status);
"""

_SQL_V3_POSTGRES = """
CREATE TABLE IF NOT EXISTS mesh_relay_endpoints (
    relay_id TEXT PRIMARY KEY,
    relay_url TEXT NOT NULL,
    pubkey_b64 TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT 'default',
    rtt_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_sync_pairs (
    pair_id TEXT PRIMARY KEY,
    repo_fingerprint TEXT NOT NULL,
    local_project_id TEXT NOT NULL,
    peer_node_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'bidirectional',
    merkle_root_hash TEXT NOT NULL DEFAULT '',
    last_synced_lamport BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'idle',
    conflict_count INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_sync_pairs_proj_peer
    ON mesh_sync_pairs(local_project_id, peer_node_id);

CREATE TABLE IF NOT EXISTS mesh_sync_chunks (
    chunk_hash TEXT PRIMARY KEY,
    byte_size INTEGER NOT NULL,
    ref_count INTEGER NOT NULL DEFAULT 1,
    stored_path TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_pty_sessions (
    pty_id TEXT PRIMARY KEY,
    owner_node_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    command_json TEXT NOT NULL,
    cols INTEGER NOT NULL DEFAULT 120,
    rows INTEGER NOT NULL DEFAULT 32,
    status TEXT NOT NULL DEFAULT 'running',
    created_by_node_id TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    closed_at DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_mesh_pty_owner_status
    ON mesh_pty_sessions(owner_node_id, status);

CREATE TABLE IF NOT EXISTS mesh_port_tunnels (
    tunnel_id TEXT PRIMARY KEY,
    owner_node_id TEXT NOT NULL,
    target_node_id TEXT NOT NULL,
    target_port INTEGER NOT NULL,
    local_bind_port INTEGER,
    protocol TEXT NOT NULL DEFAULT 'http',
    signed_token_hash TEXT NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mesh_port_tunnels_target_status
    ON mesh_port_tunnels(target_node_id, status);
"""

_SQL_V4_SQLITE = """
CREATE TABLE IF NOT EXISTS mesh_node_telemetry (
    node_id TEXT PRIMARY KEY,
    os TEXT NOT NULL DEFAULT '',
    arch TEXT NOT NULL DEFAULT '',
    cpu_cores INTEGER NOT NULL DEFAULT 1,
    cpu_load_1m REAL NOT NULL DEFAULT 0.0,
    ram_total_mb INTEGER NOT NULL DEFAULT 0,
    ram_free_mb INTEGER NOT NULL DEFAULT 0,
    gpu_devices_json TEXT NOT NULL DEFAULT '[]',
    disk_free_gb REAL NOT NULL DEFAULT 0.0,
    has_docker INTEGER NOT NULL DEFAULT 0,
    has_xcode INTEGER NOT NULL DEFAULT 0,
    installed_runtimes_json TEXT NOT NULL DEFAULT '[]',
    local_llm_models_json TEXT NOT NULL DEFAULT '[]',
    region TEXT NOT NULL DEFAULT '',
    on_battery INTEGER NOT NULL DEFAULT 0,
    peer_rtt_ms REAL NOT NULL DEFAULT 0.0,
    cloud_burst_cost_per_hr REAL NOT NULL DEFAULT 0.0,
    is_cloud_burst INTEGER NOT NULL DEFAULT 0,
    labels_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_compute_leases (
    lease_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    owner_node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    cpu_cores_reserved INTEGER NOT NULL DEFAULT 0,
    ram_mb_reserved INTEGER NOT NULL DEFAULT 0,
    gpu_indices_json TEXT NOT NULL DEFAULT '[]',
    vram_gb_reserved REAL NOT NULL DEFAULT 0.0,
    exclusive_gpu INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    expires_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    created_at REAL NOT NULL,
    released_at REAL
);
CREATE INDEX IF NOT EXISTS idx_mesh_compute_leases_node_status
    ON mesh_compute_leases(node_id, status);
CREATE INDEX IF NOT EXISTS idx_mesh_compute_leases_expires
    ON mesh_compute_leases(status, expires_at);
"""

_SQL_V4_POSTGRES = """
CREATE TABLE IF NOT EXISTS mesh_node_telemetry (
    node_id TEXT PRIMARY KEY,
    os TEXT NOT NULL DEFAULT '',
    arch TEXT NOT NULL DEFAULT '',
    cpu_cores INTEGER NOT NULL DEFAULT 1,
    cpu_load_1m DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    ram_total_mb BIGINT NOT NULL DEFAULT 0,
    ram_free_mb BIGINT NOT NULL DEFAULT 0,
    gpu_devices_json TEXT NOT NULL DEFAULT '[]',
    disk_free_gb DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    has_docker INTEGER NOT NULL DEFAULT 0,
    has_xcode INTEGER NOT NULL DEFAULT 0,
    installed_runtimes_json TEXT NOT NULL DEFAULT '[]',
    local_llm_models_json TEXT NOT NULL DEFAULT '[]',
    region TEXT NOT NULL DEFAULT '',
    on_battery INTEGER NOT NULL DEFAULT 0,
    peer_rtt_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    cloud_burst_cost_per_hr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    is_cloud_burst INTEGER NOT NULL DEFAULT 0,
    labels_json TEXT NOT NULL DEFAULT '{}',
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS mesh_compute_leases (
    lease_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    owner_node_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    cpu_cores_reserved INTEGER NOT NULL DEFAULT 0,
    ram_mb_reserved BIGINT NOT NULL DEFAULT 0,
    gpu_indices_json TEXT NOT NULL DEFAULT '[]',
    vram_gb_reserved DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    exclusive_gpu INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    expires_at DOUBLE PRECISION NOT NULL,
    heartbeat_at DOUBLE PRECISION NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    released_at DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_mesh_compute_leases_node_status
    ON mesh_compute_leases(node_id, status);
CREATE INDEX IF NOT EXISTS idx_mesh_compute_leases_expires
    ON mesh_compute_leases(status, expires_at);
"""

_SQL_V5 = """
CREATE TABLE IF NOT EXISTS mesh_sync_chunk_projects (
    chunk_hash TEXT NOT NULL,
    project_id TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (chunk_hash, project_id)
);
CREATE INDEX IF NOT EXISTS idx_mesh_sync_chunk_projects_pid
    ON mesh_sync_chunk_projects(project_id);
"""

_SQL_V5_SQLITE = _SQL_V5.replace("DOUBLE PRECISION", "REAL")

_SQL_V6 = """
ALTER TABLE mesh_outbox ADD COLUMN IF NOT EXISTS op_kind TEXT NOT NULL DEFAULT 'message';
ALTER TABLE mesh_outbox ADD COLUMN IF NOT EXISTS next_retry_at DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE mesh_outbox ADD COLUMN IF NOT EXISTS backoff_s DOUBLE PRECISION NOT NULL DEFAULT 2.0;
ALTER TABLE mesh_outbox ADD COLUMN IF NOT EXISTS expires_at DOUBLE PRECISION;
CREATE INDEX IF NOT EXISTS idx_mesh_outbox_due ON mesh_outbox(status, next_retry_at, target_node_id);
"""

_SQL_V6_SQLITE = """
ALTER TABLE mesh_outbox ADD COLUMN op_kind TEXT NOT NULL DEFAULT 'message';
ALTER TABLE mesh_outbox ADD COLUMN next_retry_at REAL NOT NULL DEFAULT 0;
ALTER TABLE mesh_outbox ADD COLUMN backoff_s REAL NOT NULL DEFAULT 2.0;
ALTER TABLE mesh_outbox ADD COLUMN expires_at REAL;
CREATE INDEX IF NOT EXISTS idx_mesh_outbox_due ON mesh_outbox(status, next_retry_at, target_node_id);
"""

_SQL_V7 = """
ALTER TABLE mesh_identity ADD COLUMN IF NOT EXISTS static_ed25519_priv_enc TEXT;
ALTER TABLE mesh_identity ADD COLUMN IF NOT EXISTS static_ed25519_pub_b64 TEXT;
ALTER TABLE mesh_identity ADD COLUMN IF NOT EXISTS key_epoch BIGINT NOT NULL DEFAULT 1;
ALTER TABLE mesh_peers ADD COLUMN IF NOT EXISTS static_ed25519_pub_b64 TEXT;
ALTER TABLE mesh_peers ADD COLUMN IF NOT EXISTS pubkey_b64 TEXT;
ALTER TABLE mesh_peers ADD COLUMN IF NOT EXISTS key_epoch BIGINT NOT NULL DEFAULT 0;
"""

_SQL_V7_SQLITE = """
ALTER TABLE mesh_identity ADD COLUMN static_ed25519_priv_enc TEXT;
ALTER TABLE mesh_identity ADD COLUMN static_ed25519_pub_b64 TEXT;
ALTER TABLE mesh_identity ADD COLUMN key_epoch INTEGER NOT NULL DEFAULT 1;
ALTER TABLE mesh_peers ADD COLUMN static_ed25519_pub_b64 TEXT;
ALTER TABLE mesh_peers ADD COLUMN pubkey_b64 TEXT;
ALTER TABLE mesh_peers ADD COLUMN key_epoch INTEGER NOT NULL DEFAULT 0;
"""

_SQL_V8 = """
CREATE TABLE IF NOT EXISTS mesh_peer_version_vectors (
    peer_node_id TEXT NOT NULL,
    origin_node_id TEXT NOT NULL,
    max_lamport_ts BIGINT NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (peer_node_id, origin_node_id)
);
CREATE INDEX IF NOT EXISTS idx_mesh_peer_vv_peer
    ON mesh_peer_version_vectors(peer_node_id);
"""

_SQL_V8_SQLITE = _SQL_V8.replace("BIGINT", "INTEGER").replace("DOUBLE PRECISION", "REAL")

# Lists of computers that are not paired: those reached with a pairing link of their
# own (``host.machines.peer``) were written here too, and revoking left the rest.
_SQL_V9 = "".join(
    f"""
DELETE FROM {table}
WHERE owner_node_id NOT IN (SELECT node_id FROM mesh_peers)
  AND owner_node_id NOT IN (SELECT node_id FROM mesh_identity);
"""
    for table in ("mesh_sessions", "mesh_projects")
)

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create multi-computer mesh federation tables",
        sql_sqlite=_SQL_V1,
        sql_postgres=_SQL_V1,
    ),
    SchemaMigration(
        version=2,
        description="add mesh remote execution jobs and session handoff ledger",
        sql_sqlite=_SQL_V2,
        sql_postgres=_SQL_V2,
    ),
    SchemaMigration(
        version=3,
        description="add Wave 21A live mesh relay, workspace sync, PTY & port tunnel tables",
        sql_sqlite=_SQL_V3_SQLITE,
        sql_postgres=_SQL_V3_POSTGRES,
    ),
    SchemaMigration(
        version=4,
        description="add Wave 21B mesh node hardware telemetry and compute leases tables",
        sql_sqlite=_SQL_V4_SQLITE,
        sql_postgres=_SQL_V4_POSTGRES,
    ),
    SchemaMigration(
        version=5,
        description="add Wave 21F-1 project-scoped chunk membership index",
        sql_sqlite=_SQL_V5_SQLITE,
        sql_postgres=_SQL_V5,
    ),
    SchemaMigration(
        version=6,
        description="add Wave 32B sleep-resilient outbox op_kind, backoff, and TTL columns",
        sql_sqlite=_SQL_V6_SQLITE,
        sql_postgres=_SQL_V6,
    ),
    SchemaMigration(
        version=7,
        description="add Wave 33A persistent Ed25519 node identity and peer key_epoch tracking",
        sql_sqlite=_SQL_V7_SQLITE,
        sql_postgres=_SQL_V7,
    ),
    SchemaMigration(
        version=8,
        description="add Wave 36B per-origin peer version vectors for anti-starvation sync",
        sql_sqlite=_SQL_V8_SQLITE,
        sql_postgres=_SQL_V8,
    ),
    SchemaMigration(
        version=9,
        description="drop the projects and sessions of computers that are not paired",
        sql_sqlite=_SQL_V9,
        sql_postgres=_SQL_V9,
    ),
)


_FTS_TOKEN_RE = re.compile(r"[\w]+|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_FTS_CJK_CHAR_RE = re.compile(r"([\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af])")


def _fts_normalize_cjk(text: str) -> str:
    if not text:
        return ""
    return _FTS_CJK_CHAR_RE.sub(r" \1 ", text)


def _fts_build_match_query(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(_fts_normalize_cjk(str(query or "")))
    if not tokens:
        return ""
    parts: list[str] = []
    for tok in tokens[:24]:
        esc = tok.replace('"', '""')
        parts.append(f'"{esc}"')
    return " AND ".join(parts)


def _fts_snippet(text: str, query: str, *, max_len: int = 240) -> str:
    raw = " ".join(str(text or "").split())
    if len(raw) <= max_len:
        return raw
    idx = raw.lower().find(str(query or "").strip().lower())
    if idx < 0:
        return raw[: max_len - 3] + "..."
    start = max(0, idx - max_len // 3)
    end = min(len(raw), start + max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(raw) else ""
    return f"{prefix}{raw[start:end]}{suffix}"


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return default
        return int(val)
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return default
    return default


def _safe_finite_float(val: Any, default: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return num


def _validate_lamport_ts(ts: int, current_clock: int) -> int:
    if ts < 0 or ts > current_clock + _MAX_LAMPORT_SKEW:
        raise ValueError(f"lamport_ts {ts} out of acceptable range [0, {current_clock + _MAX_LAMPORT_SKEW}]")
    return ts


def _seal_outbound_token(token: str | None) -> str | None:
    if token is None:
        return None
    raw = str(token)
    if not raw:
        return None
    if raw.startswith(_OUTBOUND_ENC_PREFIX):
        return raw
    env = encrypt_bytes(raw.encode("utf-8"), aad=_OUTBOUND_TOKEN_AAD)
    return _OUTBOUND_ENC_PREFIX + json.dumps(env, separators=(",", ":"))


def _unseal_outbound_token(stored: str | None) -> str | None:
    if stored is None:
        return None
    raw = str(stored)
    if not raw:
        return None
    if raw.startswith(_OUTBOUND_ENC_PREFIX):
        try:
            plain = decrypt_bytes(raw[len(_OUTBOUND_ENC_PREFIX):], aad=_OUTBOUND_TOKEN_AAD)
            return plain.decode("utf-8")
        except Exception:
            return None
    return raw


def _default_display_name() -> str:
    try:
        host = socket.gethostname().split(".", 1)[0].strip()
    except OSError:
        host = ""
    return f"OpenProgram ({host})" if host else "OpenProgram Node"


@dataclass(frozen=True)
class MeshIdentity:
    node_id: str
    mesh_id: str
    display_name: str
    lamport_clock: int
    capabilities: tuple[str, ...]
    created_at: float
    updated_at: float
    static_ed25519_pub_b64: str = ""
    key_epoch: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "mesh_id": self.mesh_id,
            "display_name": self.display_name,
            "lamport_clock": self.lamport_clock,
            "capabilities": list(self.capabilities),
            "static_ed25519_pub_b64": self.static_ed25519_pub_b64,
            "key_epoch": self.key_epoch,
        }


@dataclass(frozen=True)
class MeshPeer:
    node_id: str
    mesh_id: str
    display_name: str
    routes: tuple[str, ...]
    active_route: str | None
    outbound_token: str | None
    inbound_token_hash: str | None
    capabilities: tuple[str, ...]
    permissions: tuple[str, ...]
    status: str
    last_seen_at: float
    last_sync_clock: int
    created_at: float
    static_ed25519_pub_b64: str = ""
    pubkey_b64: str = ""
    key_epoch: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "mesh_id": self.mesh_id,
            "display_name": self.display_name,
            "routes": list(self.routes),
            "active_route": self.active_route,
            "capabilities": list(self.capabilities),
            "permissions": list(self.permissions),
            "status": self.status,
            "online": self.status == "online",
            "last_seen_at": self.last_seen_at,
            "last_sync_clock": self.last_sync_clock,
            "static_ed25519_pub_b64": self.static_ed25519_pub_b64,
            "pubkey_b64": self.pubkey_b64,
            "key_epoch": self.key_epoch,
        }


@dataclass(frozen=True)
class CRDTEntry:
    namespace: str
    key: str
    value: Any
    lamport_ts: int
    origin_node_id: str
    deleted: bool
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "key": self.key,
            "value": self.value,
            "lamport_ts": self.lamport_ts,
            "origin_node_id": self.origin_node_id,
            "deleted": self.deleted,
            "updated_at": self.updated_at,
        }


class MeshStateStore:
    """Thread-safe RelationalStore coordinating N-computer federation state."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or (get_state_dir() / "agents" / "mesh_federation.db")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("mesh_federation", resolved)
        self._store.apply_migrations("mesh_federation", _MIGRATIONS)
        self._fts_enabled: bool = False
        self._fts_backfilled: bool = False
        self._ensure_messages_fts()
        self._ensure_identity()

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def use(self) -> MeshUse:
        """What the rows say of the mesh's use (``state.mesh_use``)."""
        with self._lock:
            return MeshUse.from_row(self._store.fetchone(USE_SQL))

    def _generate_sealed_ed25519(self) -> tuple[str, str]:
        import base64 as _b64
        from cryptography.hazmat.primitives.asymmetric import ed25519 as _ed25519
        from cryptography.hazmat.primitives import serialization as _ser

        priv = _ed25519.Ed25519PrivateKey.generate()
        raw_priv = priv.private_bytes(
            encoding=_ser.Encoding.Raw,
            format=_ser.PrivateFormat.Raw,
            encryption_algorithm=_ser.NoEncryption(),
        )
        raw_pub = priv.public_key().public_bytes(
            encoding=_ser.Encoding.Raw,
            format=_ser.PublicFormat.Raw,
        )
        sealed = _OUTBOUND_ENC_PREFIX + json.dumps(
            encrypt_bytes(raw_priv, aad=_STATIC_ED25519_AAD),
            separators=(",", ":"),
        )
        return sealed, _b64.b64encode(raw_pub).decode("ascii")

    def _ensure_identity(self) -> None:
        now = time.time()
        nid = f"node_{secrets.token_urlsafe(10)}"
        mid = f"mesh_{secrets.token_urlsafe(10)}"
        caps = ["projects", "sessions", "messages", "crdt_kv", "outbox", "transitive_mesh"]
        sealed_priv, pub_b64 = self._generate_sealed_ed25519()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_identity (
                    singleton_id, node_id, mesh_id, display_name, lamport_clock,
                    capabilities_json, static_ed25519_priv_enc, static_ed25519_pub_b64,
                    key_epoch, created_at, updated_at
                ) VALUES (1, ?, ?, ?, 0, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(singleton_id) DO NOTHING
                """,
                (nid, mid, _default_display_name(), json.dumps(caps), sealed_priv, pub_b64, now, now),
            )
            row = self._store.fetchone(
                "SELECT static_ed25519_priv_enc, static_ed25519_pub_b64 FROM mesh_identity WHERE singleton_id = 1"
            )
            if row is not None and not str(row["static_ed25519_priv_enc"] or "").strip():
                self._store.execute(
                    """
                    UPDATE mesh_identity
                    SET static_ed25519_priv_enc = ?,
                        static_ed25519_pub_b64 = ?,
                        key_epoch = COALESCE(key_epoch, 1),
                        updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (sealed_priv, pub_b64, now),
                )

    @staticmethod
    def _row_to_identity(row: Any) -> MeshIdentity:
        return MeshIdentity(
            node_id=str(row["node_id"]),
            mesh_id=str(row["mesh_id"]),
            display_name=str(row["display_name"]),
            lamport_clock=int(row["lamport_clock"]),
            capabilities=tuple(json.loads(str(row["capabilities_json"] or "[]"))),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            static_ed25519_pub_b64=str(row["static_ed25519_pub_b64"] or "") if "static_ed25519_pub_b64" in row.keys() else "",
            key_epoch=max(1, _safe_int(row["key_epoch"], 1)) if "key_epoch" in row.keys() else 1,
        )

    @staticmethod
    def _row_to_peer(row: Any) -> MeshPeer:
        rkeys = row.keys()
        return MeshPeer(
            node_id=str(row["node_id"]),
            mesh_id=str(row["mesh_id"]),
            display_name=str(row["display_name"]),
            routes=tuple(json.loads(str(row["routes_json"] or "[]"))),
            active_route=str(row["active_route"]) if row["active_route"] is not None else None,
            outbound_token=_unseal_outbound_token(
                str(row["outbound_token"]) if row["outbound_token"] is not None else None
            ),
            inbound_token_hash=str(row["inbound_token_hash"]) if row["inbound_token_hash"] is not None else None,
            capabilities=tuple(json.loads(str(row["capabilities_json"] or "[]"))),
            permissions=tuple(json.loads(str(row["permissions_json"] or "[]"))),
            status=str(row["status"] or "online"),
            last_seen_at=float(row["last_seen_at"]),
            last_sync_clock=int(row["last_sync_clock"]),
            created_at=float(row["created_at"]),
            static_ed25519_pub_b64=str(row["static_ed25519_pub_b64"] or "") if "static_ed25519_pub_b64" in rkeys else "",
            pubkey_b64=str(row["pubkey_b64"] or "") if "pubkey_b64" in rkeys else "",
            key_epoch=max(0, _safe_int(row["key_epoch"], 0)) if "key_epoch" in rkeys else 0,
        )

    def get_identity_ed25519_private_bytes(self) -> bytes:
        with self._lock:
            row = self._store.fetchone(
                "SELECT static_ed25519_priv_enc FROM mesh_identity WHERE singleton_id = 1"
            )
        raw = str(row["static_ed25519_priv_enc"] or "") if row is not None else ""
        if not raw.startswith(_OUTBOUND_ENC_PREFIX):
            self._ensure_identity()
            with self._lock:
                row = self._store.fetchone(
                    "SELECT static_ed25519_priv_enc FROM mesh_identity WHERE singleton_id = 1"
                )
            raw = str(row["static_ed25519_priv_enc"] or "") if row is not None else ""
        env = json.loads(raw[len(_OUTBOUND_ENC_PREFIX) :])
        return decrypt_bytes(env, aad=_STATIC_ED25519_AAD)

    def bump_identity_key_epoch(self) -> int:
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE mesh_identity
                SET key_epoch = COALESCE(key_epoch, 1) + 1,
                    updated_at = ?
                WHERE singleton_id = 1
                """,
                (now,),
            )
            row = self._store.fetchone("SELECT key_epoch FROM mesh_identity WHERE singleton_id = 1")
            return max(1, _safe_int(row["key_epoch"], 1)) if row is not None else 1

    def update_peer_crypto_keys(
        self,
        node_id: str,
        *,
        pubkey_b64: str | None = None,
        static_ed25519_pub_b64: str | None = None,
        key_epoch: int | None = None,
    ) -> MeshPeer | None:
        nid = str(node_id or "").strip()
        if not nid:
            return None
        now = time.time()
        with self._lock, self._store.transaction():
            cur = self.get_peer(nid)
            if cur is None:
                return None
            new_static = cur.static_ed25519_pub_b64
            if static_ed25519_pub_b64:
                clean_s = str(static_ed25519_pub_b64).strip()
                if cur.static_ed25519_pub_b64 and not hmac.compare_digest(cur.static_ed25519_pub_b64, clean_s):
                    raise ValueError(f"peer {nid!r} static Ed25519 public key mismatch")
                new_static = clean_s
            new_epoch = cur.key_epoch
            new_pub = cur.pubkey_b64
            eff_epoch = _safe_int(key_epoch, cur.key_epoch) if key_epoch is not None else cur.key_epoch
            if eff_epoch > cur.key_epoch or (eff_epoch == cur.key_epoch and pubkey_b64 and not cur.pubkey_b64):
                new_epoch = max(cur.key_epoch, eff_epoch)
                if pubkey_b64:
                    new_pub = str(pubkey_b64).strip()
            self._store.execute(
                """
                UPDATE mesh_peers
                SET static_ed25519_pub_b64 = ?,
                    pubkey_b64 = ?,
                    key_epoch = ?,
                    last_seen_at = ?
                WHERE node_id = ?
                """,
                (new_static or None, new_pub or None, new_epoch, now, nid),
            )
            return self.get_peer(nid)

    def get_identity(self) -> MeshIdentity:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_identity WHERE singleton_id = 1")
            assert row is not None
            return self._row_to_identity(row)

    def update_identity(
        self,
        *,
        display_name: str | None = None,
        mesh_id: str | None = None,
        capabilities: tuple[str, ...] | list[str] | None = None,
    ) -> MeshIdentity:
        now = time.time()
        with self._lock, self._store.transaction():
            cur = self.get_identity()
            new_name = str(display_name).strip()[:96] if display_name is not None and display_name.strip() else cur.display_name
            new_mesh = str(mesh_id).strip()[:64] if mesh_id is not None and mesh_id.strip() else cur.mesh_id
            new_caps = list(capabilities) if capabilities is not None else list(cur.capabilities)
            self._store.execute(
                """
                UPDATE mesh_identity
                SET display_name = ?, mesh_id = ?, capabilities_json = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (new_name, new_mesh, json.dumps(new_caps), now),
            )
            return self.get_identity()

    def _tick_clock_locked(self, observed: int = 0) -> int:
        obs = max(0, _safe_int(observed, 0))
        now = time.time()
        self._store.execute(
            """
            UPDATE mesh_identity
            SET lamport_clock = CASE
                    WHEN lamport_clock >= ? THEN lamport_clock + 1
                    ELSE ? + 1
                END,
                updated_at = ?
            WHERE singleton_id = 1
            """,
            (obs, obs, now),
        )
        row = self._store.fetchone("SELECT lamport_clock FROM mesh_identity WHERE singleton_id = 1")
        return int(row["lamport_clock"]) if row is not None else obs + 1

    def _advance_clock_locked(self, observed: int) -> int:
        obs = max(0, _safe_int(observed, 0))
        now = time.time()
        self._store.execute(
            """
            UPDATE mesh_identity
            SET lamport_clock = CASE
                    WHEN lamport_clock < ? THEN ?
                    ELSE lamport_clock
                END,
                updated_at = ?
            WHERE singleton_id = 1
            """,
            (obs, obs, now),
        )
        row = self._store.fetchone("SELECT lamport_clock FROM mesh_identity WHERE singleton_id = 1")
        return int(row["lamport_clock"]) if row is not None else obs

    def tick_clock(self, observed: int = 0) -> int:
        with self._lock, self._store.transaction():
            return self._tick_clock_locked(observed)

    # ── Pairing & Peer Trust ──────────────────────────────────────────────

    def create_pairing_code(
        self,
        *,
        label: str | None = None,
        permissions: tuple[str, ...] | list[str] | None = None,
        auto_mesh: bool = True,
        ttl_s: float = 600.0,
    ) -> tuple[str, float]:
        code = f"opmp_{secrets.token_urlsafe(24)}"
        perms = [
            p for p in (permissions or DEFAULT_PEER_PERMISSIONS)
            if p in ALL_PEER_PERMISSIONS
        ] or list(DEFAULT_PEER_PERMISSIONS)
        now = time.time()
        raw_ttl = float(ttl_s) if not isinstance(ttl_s, bool) else 600.0
        if not math.isfinite(raw_ttl):
            raw_ttl = 600.0
        expires_at = now + max(30.0, min(3600.0, raw_ttl))
        with self._lock, self._store.transaction():
            self._store.execute("DELETE FROM mesh_pairings WHERE expires_at <= ?", (now,))
            self._store.execute(
                """
                INSERT INTO mesh_pairings (code_hash, label, permissions_json, auto_mesh, expires_at, used_at, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (_sha256_hex(code), str(label)[:64] if label else None, json.dumps(perms), 1 if auto_mesh else 0, expires_at, now),
            )
        use_changed()
        return code, expires_at

    def consume_pairing_code(self, code: str) -> dict[str, Any] | None:
        raw = str(code or "").strip()
        if not raw:
            return None
        ch = _sha256_hex(raw)
        now = time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mesh_pairings WHERE code_hash = ?", (ch,))
            if row is None or row["used_at"] is not None or float(row["expires_at"]) <= now:
                self._store.execute("DELETE FROM mesh_pairings WHERE expires_at <= ? AND used_at IS NULL", (now,))
                return None
            cur = self._store.execute(
                "UPDATE mesh_pairings SET used_at = ? WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (now, ch, now),
            )
            if cur.rowcount != 1:
                return None
        use_changed()
        return {
            "label": row["label"],
            "permissions": json.loads(str(row["permissions_json"] or "[]")),
            "auto_mesh": bool(int(row["auto_mesh"])),
        }

    def is_revoked(self, node_id: str) -> bool:
        nid = str(node_id or "").strip()
        if not nid:
            return False
        with self._lock:
            row = self._store.fetchone("SELECT node_id FROM mesh_revocations WHERE node_id = ?", (nid,))
        return row is not None

    def upsert_peer(
        self,
        *,
        node_id: str,
        mesh_id: str,
        display_name: str,
        routes: list[str] | tuple[str, ...],
        active_route: str | None = None,
        outbound_token: str | None = None,
        inbound_token: str | None = None,
        capabilities: list[str] | tuple[str, ...] = (),
        permissions: list[str] | tuple[str, ...] | None = None,
        status: str = "online",
    ) -> MeshPeer:
        nid = str(node_id or "").strip()
        if not nid:
            raise ValueError("peer node_id is required")
        clean_routes = list(dict.fromkeys(str(r).strip().rstrip("/") for r in routes if str(r).strip()))
        explicit_perms = (
            [p for p in permissions if p in ALL_PEER_PERMISSIONS] or list(DEFAULT_PEER_PERMISSIONS)
            if permissions is not None
            else None
        )
        sealed_out = _seal_outbound_token(outbound_token) if outbound_token else None
        in_hash = _sha256_hex(inbound_token) if inbound_token else None
        now = time.time()
        with self._lock, self._store.transaction():
            if self.is_revoked(nid):
                raise PermissionError(f"peer {nid!r} is revoked")
            existing = self._store.fetchone("SELECT * FROM mesh_peers WHERE node_id = ?", (nid,))
            if existing is None:
                init_perms = explicit_perms if explicit_perms is not None else list(DEFAULT_PEER_PERMISSIONS)
                self._store.execute(
                    """
                    INSERT INTO mesh_peers (
                        node_id, mesh_id, display_name, routes_json, active_route,
                        outbound_token, inbound_token_hash, capabilities_json, permissions_json,
                        status, last_seen_at, last_sync_clock, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        nid,
                        str(mesh_id or self.get_identity().mesh_id),
                        str(display_name or nid)[:96],
                        json.dumps(clean_routes),
                        active_route or (clean_routes[0] if clean_routes else None),
                        sealed_out,
                        in_hash,
                        json.dumps(list(capabilities)),
                        json.dumps(init_perms),
                        status,
                        now,
                        now,
                    ),
                )
            else:
                kept_perms = (
                    json.dumps(explicit_perms)
                    if explicit_perms is not None
                    else str(existing["permissions_json"] or json.dumps(list(DEFAULT_PEER_PERMISSIONS)))
                )
                self._store.execute(
                    """
                    UPDATE mesh_peers
                    SET mesh_id = ?,
                        display_name = ?,
                        routes_json = ?,
                        active_route = COALESCE(?, active_route),
                        outbound_token = COALESCE(?, outbound_token),
                        inbound_token_hash = COALESCE(?, inbound_token_hash),
                        capabilities_json = ?,
                        permissions_json = ?,
                        status = ?,
                        last_seen_at = ?
                    WHERE node_id = ?
                    """,
                    (
                        str(mesh_id or existing["mesh_id"]),
                        str(display_name or existing["display_name"])[:96],
                        json.dumps(clean_routes or json.loads(str(existing["routes_json"]))),
                        active_route or (clean_routes[0] if clean_routes else None),
                        sealed_out,
                        in_hash,
                        json.dumps(list(capabilities) if capabilities else json.loads(str(existing["capabilities_json"]))),
                        kept_perms,
                        status,
                        now,
                        nid,
                    ),
                )
            row = self._store.fetchone("SELECT * FROM mesh_peers WHERE node_id = ?", (nid,))
        assert row is not None
        if existing is None or "revoked" in (existing["status"], status):
            use_changed()
        return self._row_to_peer(row)

    def get_peer(self, node_id: str) -> MeshPeer | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_peers WHERE node_id = ?", (str(node_id or "").strip(),))
        return self._row_to_peer(row) if row is not None else None

    def list_peers(self) -> list[MeshPeer]:
        with self._lock:
            rows = self._store.fetchall("SELECT * FROM mesh_peers ORDER BY created_at ASC")
        return [self._row_to_peer(r) for r in rows]

    def set_peer_status(self, node_id: str, status: str, *, active_route: str | None = None, sync_clock: int | None = None) -> MeshPeer | None:
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE mesh_peers
                SET status = ?,
                    active_route = COALESCE(?, active_route),
                    last_seen_at = ?,
                    last_sync_clock = COALESCE(?, last_sync_clock)
                WHERE node_id = ?
                """,
                (status, active_route, now, sync_clock, node_id),
            )
            row = self._store.fetchone("SELECT * FROM mesh_peers WHERE node_id = ?", (node_id,))
        if status == "revoked":
            use_changed()
        return self._row_to_peer(row) if row is not None else None

    def update_peer_permissions(self, node_id: str, permissions: list[str] | tuple[str, ...]) -> MeshPeer | None:
        clean = [p for p in permissions if p in ALL_PEER_PERMISSIONS]
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE mesh_peers SET permissions_json = ? WHERE node_id = ?",
                (json.dumps(clean), node_id),
            )
            row = self._store.fetchone("SELECT * FROM mesh_peers WHERE node_id = ?", (node_id,))
        return self._row_to_peer(row) if row is not None else None

    def verify_peer_token(self, token: str) -> MeshPeer | None:
        raw = str(token or "").strip()
        if _MESH_TOKEN_RE.fullmatch(raw) is None:
            return None
        tok_hash = _sha256_hex(raw)
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM mesh_peers WHERE inbound_token_hash = ?",
                (tok_hash,),
            )
        if row is None or not row["inbound_token_hash"]:
            return None
        nid = str(row["node_id"])
        if str(row["status"] or "") == "revoked" or self.is_revoked(nid):
            return None
        if not hmac.compare_digest(tok_hash, str(row["inbound_token_hash"])):
            return None
        return self._row_to_peer(row)

    def _revoke_node_live_resources_locked(self, node_id: str, *, ts: float) -> dict[str, int]:
        cur1 = self._store.execute(
            """
            UPDATE mesh_pty_sessions
            SET status = 'revoked', closed_at = COALESCE(closed_at, ?)
            WHERE (owner_node_id = ? OR created_by_node_id = ?) AND status = 'running'
            """,
            (ts, node_id, node_id),
        )
        cur2 = self._store.execute(
            """
            UPDATE mesh_port_tunnels
            SET status = 'revoked'
            WHERE (owner_node_id = ? OR target_node_id = ?) AND status = 'active'
            """,
            (node_id, node_id),
        )
        cur3 = self._store.execute(
            """
            UPDATE mesh_compute_leases
            SET status = 'revoked', released_at = COALESCE(released_at, ?)
            WHERE (node_id = ? OR owner_node_id = ?) AND status = 'active'
            """,
            (ts, node_id, node_id),
        )
        self._store.execute("DELETE FROM mesh_node_telemetry WHERE node_id = ?", (node_id,))
        return {
            "ptys_revoked": int(getattr(cur1, "rowcount", 0) or 0),
            "tunnels_revoked": int(getattr(cur2, "rowcount", 0) or 0),
            "leases_revoked": int(getattr(cur3, "rowcount", 0) or 0),
        }

    def _unpair_locked(self, node_id: str, *, ts: float) -> None:
        # Its lists too: nothing brings them up to date any more.
        for sql in (
            "DELETE FROM mesh_peers WHERE node_id = ?",
            "DELETE FROM mesh_sessions WHERE owner_node_id = ?",
            "DELETE FROM mesh_projects WHERE owner_node_id = ?",
        ):
            self._store.execute(sql, (node_id,))
        self._revoke_node_live_resources_locked(node_id, ts=ts)

    def revoke_node_live_resources(self, node_id: str) -> dict[str, int]:
        """Revoke all active PTYs, port tunnels, and compute leases belonging to or targeting *node_id*."""
        nid = str(node_id or "").strip()
        if not nid:
            return {"ptys_revoked": 0, "tunnels_revoked": 0, "leases_revoked": 0}
        now = time.time()
        with self._lock, self._store.transaction():
            return self._revoke_node_live_resources_locked(nid, ts=now)

    def revoke_peer(self, node_id: str, *, reason: str = "") -> dict[str, Any]:
        nid = str(node_id or "").strip()
        if not nid:
            raise ValueError("node_id is required")
        now = time.time()
        with self._lock, self._store.transaction():
            ident = self.get_identity()
            ts = self._tick_clock_locked()
            self._store.execute(
                """
                INSERT INTO mesh_revocations (node_id, revoked_by_node_id, reason, lamport_ts, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    revoked_by_node_id = excluded.revoked_by_node_id,
                    reason = excluded.reason,
                    lamport_ts = excluded.lamport_ts
                """,
                (nid, ident.node_id, str(reason or "")[:256], ts, now),
            )
            self._unpair_locked(nid, ts=now)
        use_changed()
        return {
            "node_id": nid,
            "revoked_by_node_id": ident.node_id,
            "reason": str(reason or "")[:256],
            "lamport_ts": ts,
        }

    def apply_revocation(
        self,
        node_id: str,
        *,
        revoked_by_node_id: str,
        reason: str = "",
        lamport_ts: int = 0,
    ) -> bool:
        nid = str(node_id or "").strip()
        if not nid:
            return False
        now = time.time()
        with self._lock, self._store.transaction():
            ident = self.get_identity()
            if nid == ident.node_id:
                raise ValueError("cannot revoke local node identity")
            ts = _validate_lamport_ts(_safe_int(lamport_ts, 0), ident.lamport_clock)
            self._advance_clock_locked(ts)
            existing = self._store.fetchone("SELECT lamport_ts FROM mesh_revocations WHERE node_id = ?", (nid,))
            newer = existing is None or int(existing["lamport_ts"]) < ts
            if newer:
                self._store.execute(
                    """
                    INSERT INTO mesh_revocations (node_id, revoked_by_node_id, reason, lamport_ts, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        revoked_by_node_id = excluded.revoked_by_node_id,
                        reason = excluded.reason,
                        lamport_ts = excluded.lamport_ts
                    WHERE excluded.lamport_ts > mesh_revocations.lamport_ts
                    """,
                    (nid, str(revoked_by_node_id), str(reason or "")[:256], ts, now),
                )
            self._unpair_locked(nid, ts=now)
        use_changed()
        return newer

    # ── Unified Catalog: Projects & Sessions ──────────────────────────────

    def upsert_projects(self, owner_node_id: str, projects: list[dict[str, Any]]) -> int:
        nid = str(owner_node_id or "").strip()
        if not nid:
            return 0
        now = time.time()
        count = 0
        with self._lock, self._store.transaction():
            for proj in projects:
                if not isinstance(proj, dict):
                    continue
                pid = str(proj.get("project_id") or proj.get("id") or "").strip()
                if not pid:
                    continue
                mpid = f"{nid}:{pid}"
                name = str(proj.get("name") or pid).strip()[:160]
                workdir = str(proj.get("workdir") or proj.get("path") or "") or None
                # Left out keeps the stored one; an empty text says there is none.
                given = proj.get("repo_fingerprint")
                fp = None if given is None else str(given)
                scnt = max(0, _safe_int(proj.get("session_count"), 0))
                meta = proj.get("metadata") if isinstance(proj.get("metadata"), dict) else {}
                deleted = 1 if proj.get("deleted") else 0
                upd = _safe_finite_float(proj.get("updated_at"), now)
                existing = self._store.fetchone(
                    "SELECT owner_node_id, updated_at FROM mesh_projects WHERE mesh_project_id = ?",
                    (mpid,),
                )
                if existing is not None and (
                    str(existing["owner_node_id"]) != nid or float(existing["updated_at"]) > upd
                ):
                    continue
                cur = self._store.execute(
                    """
                    INSERT INTO mesh_projects (
                        mesh_project_id, owner_node_id, project_id, name, workdir,
                        repo_fingerprint, metadata_json, session_count, updated_at, deleted
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(mesh_project_id) DO UPDATE SET
                        name = excluded.name,
                        workdir = COALESCE(excluded.workdir, mesh_projects.workdir),
                        repo_fingerprint = COALESCE(excluded.repo_fingerprint, mesh_projects.repo_fingerprint),
                        metadata_json = excluded.metadata_json,
                        session_count = excluded.session_count,
                        updated_at = excluded.updated_at,
                        deleted = excluded.deleted
                    WHERE mesh_projects.owner_node_id = excluded.owner_node_id
                      AND excluded.updated_at >= mesh_projects.updated_at
                    """,
                    (mpid, nid, pid, name, workdir, fp, json.dumps(meta), scnt, upd, deleted),
                )
                if cur.rowcount == 1:
                    count += 1
        return count

    def refresh_local_repo_fingerprints(self, by_project: Mapping[str, str]) -> int:
        """Bring this computer's published projects to the fingerprints given; the number changed."""
        nid = self.get_identity().node_id
        changed = 0
        with self._lock, self._store.transaction():
            for row in self._store.fetchall(
                "SELECT project_id, repo_fingerprint FROM mesh_projects WHERE owner_node_id = ? AND deleted = 0",
                (nid,),
            ):
                fp = by_project.get(str(row["project_id"]))
                if fp is None or fp == str(row["repo_fingerprint"] or ""):
                    continue
                self._store.execute(
                    "UPDATE mesh_projects SET repo_fingerprint = ?, updated_at = ? "
                    "WHERE owner_node_id = ? AND project_id = ?",
                    (fp, time.time(), nid, str(row["project_id"])),
                )
                changed += 1
        return changed

    def list_unified_projects(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        ident = self.get_identity()
        peers = {p.node_id: p for p in self.list_peers()}
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM mesh_projects WHERE deleted = 0 ORDER BY updated_at DESC"
            )
        fp_nodes: dict[str, set[str]] = {}
        for r in rows:
            fp = r["repo_fingerprint"]
            if fp:
                fp_nodes.setdefault(str(fp), set()).add(str(r["owner_node_id"]))

        out: list[dict[str, Any]] = []
        for r in rows:
            owner_nid = str(r["owner_node_id"])
            if owner_nid == ident.node_id:
                online = True
                owner_name = ident.display_name
            elif owner_nid in peers:
                online = peers[owner_nid].status == "online"
                owner_name = peers[owner_nid].display_name
            else:
                online = False
                owner_name = owner_nid
            if not include_offline and not online:
                continue
            fp = str(r["repo_fingerprint"] or "") or None
            out.append({
                "mesh_project_id": str(r["mesh_project_id"]),
                "owner_node_id": owner_nid,
                "owner_display_name": owner_name,
                "project_id": str(r["project_id"]),
                "name": str(r["name"]),
                "workdir": str(r["workdir"]) if r["workdir"] is not None else None,
                "repo_fingerprint": fp,
                "linked_nodes": sorted(fp_nodes.get(fp, {owner_nid})) if fp else [owner_nid],
                "session_count": int(r["session_count"]),
                "metadata": json.loads(str(r["metadata_json"] or "{}")),
                "online": online,
                "local": owner_nid == ident.node_id,
                "updated_at": float(r["updated_at"]),
            })
        return out

    def upsert_sessions(self, owner_node_id: str, sessions: list[dict[str, Any]]) -> int:
        nid = str(owner_node_id or "").strip()
        if not nid:
            return 0
        now = time.time()
        count = 0
        with self._lock, self._store.transaction():
            for sess in sessions:
                if not isinstance(sess, dict):
                    continue
                sid = str(sess.get("session_id") or sess.get("id") or "").strip()
                if not sid or not _SAFE_MESH_ID_RE.match(sid) or sid in {".", ".."} or ".." in sid:
                    continue
                mpid = sess.get("mesh_project_id")
                if not mpid and sess.get("project_id"):
                    mpid = f"{nid}:{sess['project_id']}"
                title = str(sess.get("title") or "").strip()[:200]
                status = str(sess.get("status") or "idle").strip()[:32]
                preview = str(sess.get("last_message_preview") or "").strip()[:400]
                mcnt = max(0, _safe_int(sess.get("message_count"), 0))
                meta = sess.get("metadata") if isinstance(sess.get("metadata"), dict) else {}
                deleted = 1 if sess.get("deleted") else 0
                upd = _safe_finite_float(sess.get("updated_at"), now)
                existing = self._store.fetchone(
                    "SELECT owner_node_id, updated_at FROM mesh_sessions WHERE session_id = ?",
                    (sid,),
                )
                if existing is not None and (
                    str(existing["owner_node_id"]) != nid or float(existing["updated_at"]) > upd
                ):
                    continue
                cur = self._store.execute(
                    """
                    INSERT INTO mesh_sessions (
                        session_id, owner_node_id, mesh_project_id, title, status,
                        last_message_preview, message_count, metadata_json, updated_at, deleted
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        mesh_project_id = COALESCE(excluded.mesh_project_id, mesh_sessions.mesh_project_id),
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE mesh_sessions.title END,
                        status = excluded.status,
                        last_message_preview = CASE WHEN excluded.last_message_preview != '' THEN excluded.last_message_preview ELSE mesh_sessions.last_message_preview END,
                        message_count = CASE
                            WHEN excluded.message_count > mesh_sessions.message_count THEN excluded.message_count
                            ELSE mesh_sessions.message_count
                        END,
                        metadata_json = excluded.metadata_json,
                        updated_at = excluded.updated_at,
                        deleted = excluded.deleted
                    WHERE mesh_sessions.owner_node_id = excluded.owner_node_id
                      AND excluded.updated_at >= mesh_sessions.updated_at
                    """,
                    (sid, nid, str(mpid) if mpid else None, title, status, preview, mcnt, json.dumps(meta), upd, deleted),
                )
                if cur.rowcount == 1:
                    count += 1
        return count

    def list_unified_sessions(
        self,
        *,
        mesh_project_id: str | None = None,
        owner_node_id: str | None = None,
        include_offline: bool = True,
    ) -> list[dict[str, Any]]:
        ident = self.get_identity()
        peers = {p.node_id: p for p in self.list_peers()}
        clauses = ["deleted = 0"]
        params: list[Any] = []
        if mesh_project_id is not None:
            clauses.append("mesh_project_id = ?")
            params.append(mesh_project_id)
        if owner_node_id is not None:
            clauses.append("owner_node_id = ?")
            params.append(owner_node_id)
        where = "WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM mesh_sessions {where} ORDER BY updated_at DESC",
                tuple(params),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            onid = str(r["owner_node_id"])
            if onid == ident.node_id:
                online = True
                oname = ident.display_name
            elif onid in peers:
                online = peers[onid].status == "online"
                oname = peers[onid].display_name
            else:
                online = False
                oname = onid
            if not include_offline and not online:
                continue
            out.append({
                "session_id": str(r["session_id"]),
                "owner_node_id": onid,
                "owner_display_name": oname,
                "mesh_project_id": str(r["mesh_project_id"]) if r["mesh_project_id"] is not None else None,
                "title": str(r["title"]),
                "status": str(r["status"]),
                "last_message_preview": str(r["last_message_preview"]),
                "message_count": int(r["message_count"]),
                "metadata": json.loads(str(r["metadata_json"] or "{}")),
                "online": online,
                "local": onid == ident.node_id,
                "updated_at": float(r["updated_at"]),
            })
        return out

    def resolve_session_owner(self, session_id: str) -> str | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT owner_node_id FROM mesh_sessions WHERE session_id = ? AND deleted = 0",
                (sid,),
            )
        return str(row["owner_node_id"]) if row is not None else None

    @staticmethod
    def _row_to_project(row: Any) -> dict[str, Any]:
        return {
            "mesh_project_id": str(row["mesh_project_id"]),
            "owner_node_id": str(row["owner_node_id"]),
            "project_id": str(row["project_id"]),
            "name": str(row["name"]),
            "workdir": str(row["workdir"]) if row["workdir"] is not None else None,
            "repo_fingerprint": str(row["repo_fingerprint"] or "") or None,
            "metadata": json.loads(str(row["metadata_json"] or "{}")),
            "session_count": int(row["session_count"]),
            "updated_at": float(row["updated_at"]),
        }

    def get_local_project(self, project_id: str) -> dict[str, Any] | None:
        pid = str(project_id or "").strip()
        if not pid:
            return None
        ident = self.get_identity()
        with self._lock:
            row = self._store.fetchone(
                """
                SELECT * FROM mesh_projects
                WHERE owner_node_id = ? AND deleted = 0
                  AND (project_id = ? OR mesh_project_id = ?)
                """,
                (ident.node_id, pid, pid),
            )
        return self._row_to_project(row) if row is not None else None

    def find_local_project_by_fingerprint(self, repo_fingerprint: str) -> dict[str, Any] | None:
        fp = str(repo_fingerprint or "").strip()
        if not fp:
            return None
        ident = self.get_identity()
        with self._lock:
            row = self._store.fetchone(
                """
                SELECT * FROM mesh_projects
                WHERE owner_node_id = ? AND repo_fingerprint = ? AND deleted = 0
                ORDER BY updated_at DESC LIMIT 1
                """,
                (ident.node_id, fp),
            )
        return self._row_to_project(row) if row is not None else None

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM mesh_sessions WHERE session_id = ? AND deleted = 0",
                (sid,),
            )
        if row is None:
            return None
        return {
            "session_id": str(row["session_id"]),
            "owner_node_id": str(row["owner_node_id"]),
            "mesh_project_id": str(row["mesh_project_id"]) if row["mesh_project_id"] is not None else None,
            "title": str(row["title"]),
            "status": str(row["status"]),
            "last_message_preview": str(row["last_message_preview"]),
            "message_count": int(row["message_count"]),
            "metadata": json.loads(str(row["metadata_json"] or "{}")),
            "updated_at": float(row["updated_at"]),
        }

    def transfer_session_owner(
        self,
        session_id: str,
        new_owner_node_id: str,
        *,
        mesh_project_id: str | None = None,
        title: str | None = None,
        lamport_ts: int | None = None,
        expected_prev_owner_node_id: str | None = None,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        new_owner = str(new_owner_node_id or "").strip()
        if not sid or not new_owner:
            raise ValueError("session_id and new_owner_node_id are required")
        if not _SAFE_MESH_ID_RE.match(sid) or sid in {".", ".."} or ".." in sid:
            raise ValueError(f"invalid mesh session_id: {sid!r}")
        now = time.time()
        with self._lock, self._store.transaction():
            ident = self.get_identity()
            if lamport_ts is not None:
                ts = _validate_lamport_ts(_safe_int(lamport_ts, 0), ident.lamport_clock)
                self._advance_clock_locked(ts)
            else:
                self._tick_clock_locked()
            existing = self._store.fetchone("SELECT * FROM mesh_sessions WHERE session_id = ?", (sid,))
            if existing is None:
                self._store.execute(
                    """
                    INSERT INTO mesh_sessions (
                        session_id, owner_node_id, mesh_project_id, title, status,
                        last_message_preview, message_count, metadata_json, updated_at, deleted
                    ) VALUES (?, ?, ?, ?, 'active', '', 0, '{}', ?, 0)
                    """,
                    (sid, new_owner, mesh_project_id, str(title or sid)[:200], now),
                )
            else:
                cur_owner = str(existing["owner_node_id"])
                if expected_prev_owner_node_id is not None and cur_owner != expected_prev_owner_node_id:
                    raise PermissionError(
                        f"session {sid!r} owner mismatch ({cur_owner!r} != {expected_prev_owner_node_id!r})"
                    )
                self._store.execute(
                    """
                    UPDATE mesh_sessions
                    SET owner_node_id = ?,
                        mesh_project_id = COALESCE(?, mesh_project_id),
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        new_owner,
                        mesh_project_id,
                        str(title or "").strip()[:200],
                        str(title or "").strip()[:200],
                        now,
                        sid,
                    ),
                )
        sess = self.get_session(sid)
        assert sess is not None
        return sess

    # ── Durable Remote Exec Jobs & Handoffs ───────────────────────────────

    @staticmethod
    def _row_to_exec_job(row: Any) -> dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "origin_node_id": str(row["origin_node_id"]),
            "target_node_id": str(row["target_node_id"]),
            "session_id": str(row["session_id"]) if row["session_id"] is not None else None,
            "project_id": str(row["project_id"]),
            "command": json.loads(str(row["command_json"] or "[]")),
            "status": str(row["status"]),
            "exit_code": int(row["exit_code"]) if row["exit_code"] is not None else None,
            "stdout": str(row["stdout_text"] or ""),
            "stderr": str(row["stderr_text"] or ""),
            "audit_hash": str(row["audit_hash"]),
            "created_at": float(row["created_at"]),
            "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
        }

    def record_exec_job(
        self,
        *,
        origin_node_id: str,
        target_node_id: str,
        project_id: str,
        command: list[str],
        audit_hash: str,
        session_id: str | None = None,
        status: str = "running",
    ) -> dict[str, Any]:
        jid = f"mex_{secrets.token_urlsafe(10)}"
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_exec_jobs (
                    job_id, origin_node_id, target_node_id, session_id, project_id,
                    command_json, status, exit_code, stdout_text, stderr_text,
                    audit_hash, created_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, '', '', ?, ?, NULL)
                """,
                (jid, origin_node_id, target_node_id, session_id, project_id, json.dumps(command), status, audit_hash, now),
            )
            row = self._store.fetchone("SELECT * FROM mesh_exec_jobs WHERE job_id = ?", (jid,))
        assert row is not None
        return self._row_to_exec_job(row)

    def update_exec_job(
        self,
        job_id: str,
        *,
        status: str,
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE mesh_exec_jobs
                SET status = ?, exit_code = ?, stdout_text = ?, stderr_text = ?, finished_at = ?
                WHERE job_id = ?
                """,
                (status, exit_code, stdout, stderr, now, job_id),
            )
            row = self._store.fetchone("SELECT * FROM mesh_exec_jobs WHERE job_id = ?", (job_id,))
        return self._row_to_exec_job(row) if row is not None else None

    def get_exec_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_exec_jobs WHERE job_id = ?", (str(job_id or "").strip(),))
        return self._row_to_exec_job(row) if row is not None else None

    def list_exec_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        eff = max(1, min(200, _safe_int(limit, 50)))
        with self._lock:
            rows = self._store.fetchall("SELECT * FROM mesh_exec_jobs ORDER BY created_at DESC LIMIT ?", (eff,))
        return [self._row_to_exec_job(r) for r in rows]

    def record_handoff(
        self,
        *,
        session_id: str,
        from_node_id: str,
        to_node_id: str,
        repo_fingerprint: str | None = None,
        patch_text: str | None = None,
        summary: str = "",
        status: str = "completed",
        lamport_ts: int | None = None,
    ) -> dict[str, Any]:
        hid = f"mho_{secrets.token_urlsafe(10)}"
        now = time.time()
        with self._lock, self._store.transaction():
            ident = self.get_identity()
            ts = (
                _validate_lamport_ts(_safe_int(lamport_ts, 0), ident.lamport_clock)
                if lamport_ts is not None
                else self._tick_clock_locked()
            )
            self._store.execute(
                """
                INSERT INTO mesh_handoffs (
                    handoff_id, session_id, from_node_id, to_node_id,
                    repo_fingerprint, patch_text, summary, lamport_ts, status,
                    created_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (hid, session_id, from_node_id, to_node_id, repo_fingerprint, patch_text, summary[:512], ts, status, now, now),
            )
            row = self._store.fetchone("SELECT * FROM mesh_handoffs WHERE handoff_id = ?", (hid,))
        assert row is not None
        return {
            "handoff_id": str(row["handoff_id"]),
            "session_id": str(row["session_id"]),
            "from_node_id": str(row["from_node_id"]),
            "to_node_id": str(row["to_node_id"]),
            "repo_fingerprint": str(row["repo_fingerprint"]) if row["repo_fingerprint"] is not None else None,
            "patch_text": str(row["patch_text"]) if row["patch_text"] is not None else None,
            "summary": str(row["summary"]),
            "lamport_ts": int(row["lamport_ts"]),
            "status": str(row["status"]),
            "created_at": float(row["created_at"]),
            "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
        }

    def list_handoffs(self, *, session_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        eff = max(1, min(200, _safe_int(limit, 50)))
        with self._lock:
            if session_id:
                rows = self._store.fetchall(
                    "SELECT * FROM mesh_handoffs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                    (session_id, eff),
                )
            else:
                rows = self._store.fetchall("SELECT * FROM mesh_handoffs ORDER BY created_at DESC LIMIT ?", (eff,))
        return [
            {
                "handoff_id": str(r["handoff_id"]),
                "session_id": str(r["session_id"]),
                "from_node_id": str(r["from_node_id"]),
                "to_node_id": str(r["to_node_id"]),
                "repo_fingerprint": str(r["repo_fingerprint"]) if r["repo_fingerprint"] is not None else None,
                "summary": str(r["summary"]),
                "lamport_ts": int(r["lamport_ts"]),
                "status": str(r["status"]),
                "created_at": float(r["created_at"]),
                "completed_at": float(r["completed_at"]) if r["completed_at"] is not None else None,
            }
            for r in rows
        ]

    # ── Idempotent Messages & CRDT State ──────────────────────────────────

    def get_message(self, client_msg_id: str) -> dict[str, Any] | None:
        cid = str(client_msg_id or "").strip()
        if not cid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_messages WHERE client_msg_id = ?", (cid,))
        if row is None:
            return None
        return {
            "client_msg_id": str(row["client_msg_id"]),
            "session_id": str(row["session_id"]),
            "owner_node_id": str(row["owner_node_id"]),
            "origin_node_id": str(row["origin_node_id"]),
            "role": str(row["role"]),
            "content": str(row["content"]),
            "status": str(row["status"]),
            "reply_text": str(row["reply_text"]) if row["reply_text"] is not None else None,
            "lamport_ts": int(row["lamport_ts"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def record_message(
        self,
        client_msg_id: str,
        *,
        session_id: str,
        owner_node_id: str,
        origin_node_id: str,
        role: str,
        content: str,
        status: str,
        reply_text: str | None = None,
        lamport_ts: int | None = None,
        mesh_project_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently record a mesh message; returns ``(record, created_new)``."""
        sid = str(session_id or "").strip()
        if not sid or not _SAFE_MESH_ID_RE.match(sid) or sid in {".", ".."} or ".." in sid:
            raise ValueError(f"invalid mesh session_id: {session_id!r}")
        now = time.time()
        with self._lock, self._store.transaction():
            existing = self.get_message(client_msg_id)
            if existing is not None:
                return existing, False
            ident = self.get_identity()
            if lamport_ts is not None:
                ts = _validate_lamport_ts(_safe_int(lamport_ts, 0), ident.lamport_clock)
                self._advance_clock_locked(ts)
            else:
                ts = self._tick_clock_locked()
            cur = self._store.execute(
                """
                INSERT INTO mesh_messages (
                    client_msg_id, session_id, owner_node_id, origin_node_id,
                    role, content, status, reply_text, lamport_ts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_msg_id) DO NOTHING
                """,
                (client_msg_id, session_id, owner_node_id, origin_node_id, role, content, status, reply_text, ts, now, now),
            )
            if cur.rowcount == 0:
                existing = self.get_message(client_msg_id)
                assert existing is not None
                return existing, False
            sess_row = self._store.fetchone("SELECT owner_node_id, message_count FROM mesh_sessions WHERE session_id = ?", (session_id,))
            preview = (reply_text or content)[:240]
            if sess_row is None:
                self._store.execute(
                    """
                    INSERT INTO mesh_sessions (
                        session_id, owner_node_id, mesh_project_id, title, status,
                        last_message_preview, message_count, metadata_json, updated_at, deleted
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, '{}', ?, 0)
                    ON CONFLICT(session_id) DO NOTHING
                    """,
                    (session_id, owner_node_id, mesh_project_id, session_id, "active", preview, now),
                )
            elif str(sess_row["owner_node_id"]) == owner_node_id:
                self._store.execute(
                    """
                    UPDATE mesh_sessions
                    SET last_message_preview = ?, message_count = message_count + 1, updated_at = ?
                    WHERE session_id = ? AND owner_node_id = ?
                    """,
                    (preview, now, session_id, owner_node_id),
                )
            rec = self.get_message(client_msg_id)
            if self._fts_enabled:
                self._index_message_fts_locked(
                    client_msg_id=client_msg_id,
                    session_id=sid,
                    owner_node_id=owner_node_id,
                    role=role,
                    content=content,
                    reply_text=reply_text or "",
                )
        assert rec is not None
        return rec, True

    def _ensure_messages_fts(self) -> None:
        if self.dialect == "postgres":
            try:
                with self._lock, self._store.transaction():
                    self._store.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_mesh_messages_tsv_gin
                        ON mesh_messages
                        USING GIN (to_tsvector('simple', COALESCE(content, '') || ' ' || COALESCE(reply_text, '')))
                        """
                    )
                    self._fts_enabled = True
                    self._fts_backfilled = True
            except Exception:
                self._fts_enabled = False
            return
        try:
            with self._lock, self._store.transaction():
                self._store.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS mesh_messages_fts USING fts5(
                        client_msg_id UNINDEXED,
                        session_id UNINDEXED,
                        owner_node_id UNINDEXED,
                        role UNINDEXED,
                        content,
                        reply_text,
                        tokenize='unicode61'
                    )
                    """
                )
                self._fts_enabled = True
        except Exception:
            self._fts_enabled = False

    def _index_message_fts_locked(
        self,
        *,
        client_msg_id: str,
        session_id: str,
        owner_node_id: str,
        role: str,
        content: str,
        reply_text: str,
    ) -> None:
        if not self._fts_enabled or self.dialect == "postgres":
            return
        try:
            self._store.execute(
                """
                INSERT INTO mesh_messages_fts (
                    client_msg_id, session_id, owner_node_id, role, content, reply_text
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    client_msg_id,
                    session_id,
                    owner_node_id,
                    role,
                    _fts_normalize_cjk(content),
                    _fts_normalize_cjk(reply_text),
                ),
            )
        except Exception:
            logging.getLogger(__name__).debug("FTS5 message indexing skipped", exc_info=True)

    def _backfill_messages_fts_locked(self, *, max_rows: int = 2000) -> None:
        if not self._fts_enabled or self._fts_backfilled or self.dialect == "postgres":
            return
        eff_max = max(1, int(max_rows))
        try:
            rows = self._store.fetchall(
                """
                SELECT m.client_msg_id, m.session_id, m.owner_node_id, m.role, m.content, m.reply_text
                FROM mesh_messages m
                WHERE NOT EXISTS (
                    SELECT 1 FROM mesh_messages_fts f WHERE f.client_msg_id = m.client_msg_id
                )
                ORDER BY m.created_at DESC
                LIMIT ?
                """,
                (eff_max,),
            )
            for r in rows:
                self._index_message_fts_locked(
                    client_msg_id=str(r["client_msg_id"]),
                    session_id=str(r["session_id"]),
                    owner_node_id=str(r["owner_node_id"]),
                    role=str(r["role"]),
                    content=str(r["content"] or ""),
                    reply_text=str(r["reply_text"] or ""),
                )
            if len(rows) < eff_max:
                self._fts_backfilled = True
        except Exception:
            self._fts_backfilled = True

    def search_messages_fts(
        self,
        query: str,
        *,
        limit: int = 20,
        session_id: str | None = None,
        owner_node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        q_raw = str(query or "").strip()
        if not q_raw:
            return []
        eff_limit = max(1, min(100, int(limit)))
        results: list[dict[str, Any]] = []
        match_expr = _fts_build_match_query(q_raw)
        if self._fts_enabled and (self.dialect == "postgres" or match_expr):
            try:
                if self.dialect == "postgres":
                    with self._lock:
                        clauses = [
                            "to_tsvector('simple', COALESCE(m.content, '') || ' ' || COALESCE(m.reply_text, '')) @@ plainto_tsquery('simple', ?)"
                        ]
                        params = [q_raw, q_raw]
                        if session_id is not None:
                            clauses.append("m.session_id = ?")
                            params.append(str(session_id))
                        if owner_node_id is not None:
                            clauses.append("m.owner_node_id = ?")
                            params.append(str(owner_node_id))
                        params.append(eff_limit)
                        rows = self._store.fetchall(
                            f"""
                            SELECT m.*,
                                   ts_rank(
                                       to_tsvector('simple', COALESCE(m.content, '') || ' ' || COALESCE(m.reply_text, '')),
                                       plainto_tsquery('simple', ?)
                                   ) AS fts_rank
                            FROM mesh_messages m
                            WHERE {" AND ".join(clauses)}
                            ORDER BY fts_rank DESC, m.created_at DESC
                            LIMIT ?
                            """,
                            tuple(params),
                        )
                else:
                    with self._lock, self._store.transaction():
                        if not self._fts_backfilled:
                            self._backfill_messages_fts_locked()
                        clauses = ["mesh_messages_fts MATCH ?"]
                        params: list[Any] = [match_expr]
                        if session_id is not None:
                            clauses.append("m.session_id = ?")
                            params.append(str(session_id))
                        if owner_node_id is not None:
                            clauses.append("m.owner_node_id = ?")
                            params.append(str(owner_node_id))
                        params.append(eff_limit)
                        rows = self._store.fetchall(
                            f"""
                            SELECT m.*, bm25(mesh_messages_fts) AS fts_rank
                            FROM mesh_messages_fts
                            JOIN mesh_messages m ON m.client_msg_id = mesh_messages_fts.client_msg_id
                            WHERE {" AND ".join(clauses)}
                            ORDER BY fts_rank ASC, m.created_at DESC
                            LIMIT ?
                            """,
                            tuple(params),
                        )
                for r in rows:
                    combined = str(r["content"] or "")
                    if r["reply_text"]:
                        combined = f"{combined}\n{r['reply_text']}".strip()
                    rank_val = float(r["fts_rank"] or 0.0)
                    score = round(rank_val if self.dialect == "postgres" else -rank_val, 4)
                    results.append({
                        "client_msg_id": str(r["client_msg_id"]),
                        "session_id": str(r["session_id"]),
                        "owner_node_id": str(r["owner_node_id"]),
                        "origin_node_id": str(r["origin_node_id"]),
                        "role": str(r["role"]),
                        "status": str(r["status"]),
                        "snippet": _fts_snippet(combined, q_raw),
                        "lamport_ts": int(r["lamport_ts"]),
                        "created_at": float(r["created_at"]),
                        "score": score,
                    })
            except Exception:
                results = []
        if results:
            return results
        escaped = q_raw.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_pat = f"%{escaped}%"
        clauses = [
            "(LOWER(content) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(reply_text, '')) LIKE ? ESCAPE '\\')"
        ]
        params = [like_pat, like_pat]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(str(session_id))
        if owner_node_id is not None:
            clauses.append("owner_node_id = ?")
            params.append(str(owner_node_id))
        params.append(eff_limit)
        with self._lock:
            rows = self._store.fetchall(
                f"""
                SELECT * FROM mesh_messages
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(params),
            )
        return [
            {
                "client_msg_id": str(r["client_msg_id"]),
                "session_id": str(r["session_id"]),
                "owner_node_id": str(r["owner_node_id"]),
                "origin_node_id": str(r["origin_node_id"]),
                "role": str(r["role"]),
                "status": str(r["status"]),
                "snippet": _fts_snippet(
                    f"{r['content'] or ''}\n{r['reply_text'] or ''}".strip(),
                    q_raw,
                ),
                "lamport_ts": int(r["lamport_ts"]),
                "created_at": float(r["created_at"]),
                "score": 1.0,
            }
            for r in rows
        ]

    def list_messages(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        eff_limit = max(1, min(500, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM mesh_messages WHERE session_id = ? ORDER BY lamport_ts ASC LIMIT ?",
                (str(session_id or "").strip(), eff_limit),
            )
        return [
            {
                "client_msg_id": str(r["client_msg_id"]),
                "session_id": str(r["session_id"]),
                "owner_node_id": str(r["owner_node_id"]),
                "origin_node_id": str(r["origin_node_id"]),
                "role": str(r["role"]),
                "content": str(r["content"]),
                "status": str(r["status"]),
                "reply_text": str(r["reply_text"]) if r["reply_text"] is not None else None,
                "lamport_ts": int(r["lamport_ts"]),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    def put_crdt(
        self,
        namespace: str,
        key: str,
        value: Any,
        *,
        deleted: bool = False,
        lamport_ts: int | None = None,
        origin_node_id: str | None = None,
    ) -> tuple[CRDTEntry, bool]:
        """LWW-Element-Map CRDT upsert winning on deterministic ``(lamport_ts, origin_node_id)``."""
        ns = str(namespace or "").strip()[:64]
        k = str(key or "").strip()[:128]
        if not ns or not k:
            raise ValueError("namespace and key must be non-empty")
        now = time.time()
        val_json = json.dumps(value, ensure_ascii=False)
        del_int = 1 if deleted else 0
        with self._lock, self._store.transaction():
            ident = self.get_identity()
            orig = str(origin_node_id or ident.node_id)
            if lamport_ts is not None:
                ts = _validate_lamport_ts(_safe_int(lamport_ts, 0), ident.lamport_clock)
                self._advance_clock_locked(ts)
            else:
                ts = self._tick_clock_locked()
            cur = self._store.execute(
                """
                INSERT INTO mesh_kv_crdt (namespace, key, value_json, lamport_ts, origin_node_id, deleted, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    lamport_ts = excluded.lamport_ts,
                    origin_node_id = excluded.origin_node_id,
                    deleted = excluded.deleted,
                    updated_at = excluded.updated_at
                WHERE excluded.lamport_ts > mesh_kv_crdt.lamport_ts
                   OR (excluded.lamport_ts = mesh_kv_crdt.lamport_ts
                       AND excluded.origin_node_id > mesh_kv_crdt.origin_node_id)
                """,
                (ns, k, val_json, ts, orig, del_int, now),
            )
            applied = cur.rowcount == 1
            row = self._store.fetchone("SELECT * FROM mesh_kv_crdt WHERE namespace = ? AND key = ?", (ns, k))
        assert row is not None
        return (
            CRDTEntry(
                namespace=str(row["namespace"]),
                key=str(row["key"]),
                value=json.loads(str(row["value_json"])),
                lamport_ts=int(row["lamport_ts"]),
                origin_node_id=str(row["origin_node_id"]),
                deleted=bool(int(row["deleted"])),
                updated_at=float(row["updated_at"]),
            ),
            applied,
        )

    def list_crdt(
        self,
        namespace: str | None = None,
        *,
        since_lamport: int = 0,
        include_deleted: bool = False,
    ) -> list[CRDTEntry]:
        clauses = ["lamport_ts > ?"] if since_lamport > 0 else ["1 = 1"]
        params: list[Any] = [int(since_lamport)] if since_lamport > 0 else []
        if namespace is not None:
            clauses.append("namespace = ?")
            params.append(namespace)
        if not include_deleted:
            clauses.append("deleted = 0")
        where = "WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM mesh_kv_crdt {where} ORDER BY lamport_ts ASC",
                tuple(params),
            )
        return [
            CRDTEntry(
                namespace=str(r["namespace"]),
                key=str(r["key"]),
                value=json.loads(str(r["value_json"])),
                lamport_ts=int(r["lamport_ts"]),
                origin_node_id=str(r["origin_node_id"]),
                deleted=bool(int(r["deleted"])),
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    # ── Durable Offline Outbox & Delta Exchange ───────────────────────────

    def enqueue_outbox(
        self,
        target_node_id: str,
        session_id: str,
        client_msg_id: str,
        payload: dict[str, Any],
        *,
        op_kind: str = "message",
        ttl_s: float = MAX_OUTBOX_TTL_S,
    ) -> dict[str, Any]:
        oid = f"obx_{secrets.token_urlsafe(10)}"
        now = time.time()
        kind = str(op_kind or "message").strip()[:48] or "message"
        expires_at = now + max(60.0, float(ttl_s))
        with self._lock, self._store.transaction():
            existing = self._store.fetchone(
                "SELECT * FROM mesh_outbox WHERE client_msg_id = ?",
                (client_msg_id,),
            )
            if existing is not None:
                return {
                    "outbox_id": str(existing["outbox_id"]),
                    "target_node_id": str(existing["target_node_id"]),
                    "session_id": str(existing["session_id"]),
                    "client_msg_id": str(existing["client_msg_id"]),
                    "status": str(existing["status"]),
                    "op_kind": str(existing["op_kind"] or "message"),
                    "expires_at": float(existing["expires_at"]) if existing["expires_at"] is not None else None,
                }
            cnt_row = self._store.fetchone("SELECT COUNT(*) AS cnt FROM mesh_outbox")
            if cnt_row is not None and int(cnt_row["cnt"]) >= MAX_OUTBOX_ROWS:
                self._prune_outbox_locked(now=now, max_age_s=86400.0)
            self._store.execute(
                """
                INSERT INTO mesh_outbox (
                    outbox_id, target_node_id, session_id, client_msg_id,
                    payload_json, op_kind, next_retry_at, backoff_s, expires_at,
                    status, attempts, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0.0, 2.0, ?, 'queued', 0, NULL, ?, ?)
                """,
                (
                    oid,
                    target_node_id,
                    session_id,
                    client_msg_id,
                    json.dumps(payload, ensure_ascii=False),
                    kind,
                    expires_at,
                    now,
                    now,
                ),
            )
        return {
            "outbox_id": oid,
            "target_node_id": target_node_id,
            "session_id": session_id,
            "client_msg_id": client_msg_id,
            "status": "queued",
            "op_kind": kind,
            "expires_at": expires_at,
        }

    def list_outbox(
        self,
        *,
        target_node_id: str | None = None,
        status: str | None = "queued",
        due_only: bool = False,
    ) -> list[dict[str, Any]]:
        now = time.time()
        clauses: list[str] = []
        params: list[Any] = []
        if target_node_id is not None:
            clauses.append("target_node_id = ?")
            params.append(target_node_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if due_only:
            clauses.append("COALESCE(next_retry_at, 0) <= ?")
            params.append(now)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock, self._store.transaction():
            if status in (None, "queued"):
                self._store.execute(
                    """
                    UPDATE mesh_outbox
                    SET status = 'dead_letter',
                        last_error = COALESCE(last_error, 'expired'),
                        updated_at = ?
                    WHERE status = 'queued'
                      AND expires_at IS NOT NULL
                      AND expires_at <= ?
                    """,
                    (now, now),
                )
            rows = self._store.fetchall(f"SELECT * FROM mesh_outbox {where} ORDER BY created_at ASC", tuple(params))
        return [
            {
                "outbox_id": str(r["outbox_id"]),
                "target_node_id": str(r["target_node_id"]),
                "session_id": str(r["session_id"]),
                "client_msg_id": str(r["client_msg_id"]),
                "payload": json.loads(str(r["payload_json"])),
                "op_kind": str(r["op_kind"] or "message"),
                "next_retry_at": float(r["next_retry_at"] or 0.0),
                "backoff_s": float(r["backoff_s"] or 2.0),
                "expires_at": float(r["expires_at"]) if r["expires_at"] is not None else None,
                "status": str(r["status"]),
                "attempts": int(r["attempts"]),
                "last_error": str(r["last_error"]) if r["last_error"] is not None else None,
            }
            for r in rows
        ]

    def mark_outbox(
        self,
        outbox_id: str,
        status: str,
        *,
        last_error: str | None = None,
        defer_offline: bool = False,
        max_attempts: int = MAX_OUTBOX_ATTEMPTS,
    ) -> None:
        now = time.time()
        with self._lock, self._store.transaction():
            if status == "delivered":
                self._store.execute(
                    """
                    UPDATE mesh_outbox
                    SET status = 'delivered',
                        last_error = NULL,
                        updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (now, outbox_id),
                )
                return
            row = self._store.fetchone(
                "SELECT attempts, backoff_s, expires_at FROM mesh_outbox WHERE outbox_id = ?",
                (outbox_id,),
            )
            if row is None:
                return
            cur_attempts = int(row["attempts"] or 0)
            cur_backoff = float(row["backoff_s"] or 2.0)
            exp_raw = row["expires_at"]
            expired = exp_raw is not None and float(exp_raw) <= now
            if defer_offline and status in ("queued", "failed"):
                if expired:
                    self._store.execute(
                        """
                        UPDATE mesh_outbox
                        SET status = 'dead_letter',
                            last_error = ?,
                            updated_at = ?
                        WHERE outbox_id = ?
                        """,
                        (last_error or "expired", now, outbox_id),
                    )
                    return
                next_backoff = min(60.0, max(5.0, cur_backoff * 1.5))
                next_retry_at = now + next_backoff
                self._store.execute(
                    """
                    UPDATE mesh_outbox
                    SET status = 'queued',
                        backoff_s = ?,
                        next_retry_at = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (next_backoff, next_retry_at, last_error, now, outbox_id),
                )
                return

            next_attempts = cur_attempts + 1
            if status == "queued":
                final_status = "dead_letter" if (expired or next_attempts >= max(1, int(max_attempts))) else "queued"
                next_backoff = min(300.0, max(2.0, cur_backoff * 2.0))
                next_retry_at = now + next_backoff
            else:
                final_status = status
                next_backoff = cur_backoff
                next_retry_at = 0.0
            self._store.execute(
                """
                UPDATE mesh_outbox
                SET status = ?,
                    attempts = ?,
                    backoff_s = ?,
                    next_retry_at = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE outbox_id = ?
                """,
                (final_status, next_attempts, next_backoff, next_retry_at, last_error, now, outbox_id),
            )

    def reset_outbox_backoff_for_peer(self, target_node_id: str) -> int:
        now = time.time()
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                """
                UPDATE mesh_outbox
                SET next_retry_at = 0.0,
                    backoff_s = 2.0,
                    updated_at = ?
                WHERE target_node_id = ?
                  AND status = 'queued'
                """,
                (now, target_node_id),
            )
            return int(cur.rowcount or 0)

    def _prune_outbox_locked(self, *, now: float | None = None, max_age_s: float = 7 * 86400.0) -> int:
        ts = time.time() if now is None else now
        cutoff = ts - max(60.0, float(max_age_s))
        cur = self._store.execute(
            "DELETE FROM mesh_outbox WHERE status IN ('delivered', 'dead_letter') AND updated_at < ?",
            (cutoff,),
        )
        return int(cur.rowcount or 0)

    def prune_outbox(self, *, max_age_s: float = 7 * 86400.0) -> int:
        with self._lock, self._store.transaction():
            return self._prune_outbox_locked(max_age_s=max_age_s)

    def get_peer_version_vector(self, peer_node_id: str) -> dict[str, int]:
        """Return known ``{origin_node_id: max_lamport_ts}`` watermark vector for *peer_node_id*."""
        pnid = str(peer_node_id or "").strip()
        if not pnid:
            return {}
        with self._lock:
            rows = self._store.fetchall(
                "SELECT origin_node_id, max_lamport_ts FROM mesh_peer_version_vectors WHERE peer_node_id = ?",
                (pnid,),
            )
        return {str(r["origin_node_id"]): max(0, int(r["max_lamport_ts"])) for r in rows}

    def update_peer_version_vector(self, peer_node_id: str, vector: Mapping[str, Any]) -> dict[str, int]:
        """Monotonically advance per-origin version vector watermarks for *peer_node_id* (capped at 512 origins)."""
        pnid = str(peer_node_id or "").strip()
        if not pnid or not isinstance(vector, Mapping):
            return self.get_peer_version_vector(pnid)
        now = time.time()
        with self._lock, self._store.transaction():
            for raw_orig, raw_ts in vector.items():
                orig = str(raw_orig or "").strip()[:128]
                if not orig or isinstance(raw_ts, bool) or not isinstance(raw_ts, int) or raw_ts < 0:
                    continue
                self._store.execute(
                    """
                    INSERT INTO mesh_peer_version_vectors (peer_node_id, origin_node_id, max_lamport_ts, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(peer_node_id, origin_node_id) DO UPDATE SET
                        max_lamport_ts = excluded.max_lamport_ts,
                        updated_at = excluded.updated_at
                    WHERE excluded.max_lamport_ts > mesh_peer_version_vectors.max_lamport_ts
                    """,
                    (pnid, orig, int(raw_ts), now),
                )
            rows = self._store.fetchall(
                "SELECT origin_node_id, max_lamport_ts, updated_at FROM mesh_peer_version_vectors WHERE peer_node_id = ?",
                (pnid,),
            )
            if len(rows) > 512:
                rows_sorted = sorted(rows, key=lambda r: (float(r["updated_at"]), int(r["max_lamport_ts"])))
                for stale in rows_sorted[: len(rows) - 512]:
                    self._store.execute(
                        "DELETE FROM mesh_peer_version_vectors WHERE peer_node_id = ? AND origin_node_id = ?",
                        (pnid, str(stale["origin_node_id"])),
                    )
        return self.get_peer_version_vector(pnid)

    def local_version_vector(self) -> dict[str, int]:
        """Compute local maximum Lamport timestamp observed per ``origin_node_id``."""
        with self._lock:
            ident = self.get_identity()
            vec: dict[str, int] = {ident.node_id: int(ident.lamport_clock)}
            for table, col in (
                ("mesh_kv_crdt", "origin_node_id"),
                ("mesh_messages", "origin_node_id"),
                ("mesh_revocations", "revoked_by_node_id"),
            ):
                rows = self._store.fetchall(
                    f"SELECT {col} AS orig, MAX(lamport_ts) AS max_ts FROM {table} GROUP BY {col}"
                )
                for r in rows:
                    orig = str(r["orig"] or "").strip()
                    if orig:
                        mts = max(0, _safe_int(r["max_ts"], 0))
                        if mts > vec.get(orig, -1):
                            vec[orig] = mts
        return vec

    @staticmethod
    def _anti_entropy_bucket(kind: str, item_key: str, num_buckets: int) -> int:
        raw = f"{kind}:{item_key}".encode("utf-8", errors="replace")
        return zlib.crc32(raw) % max(1, int(num_buckets))

    def compute_anti_entropy_buckets(
        self,
        *,
        num_buckets: int = 32,
        include_crdt: bool = True,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        """Compute deterministic Merkle-bucket SHA-256 digests across CRDT and message records."""
        eff_buckets = max(4, min(128, int(num_buckets)))
        bucket_items: list[list[str]] = [[] for _ in range(eff_buckets)]
        with self._lock:
            if include_crdt:
                crdt_rows = self._store.fetchall(
                    "SELECT namespace, key, lamport_ts, origin_node_id, deleted FROM mesh_kv_crdt"
                )
                for r in crdt_rows:
                    ns = str(r["namespace"])
                    k = str(r["key"])
                    bidx = self._anti_entropy_bucket("c", f"{ns}\x00{k}", eff_buckets)
                    bucket_items[bidx].append(
                        f"c|{ns}|{k}|{int(r['lamport_ts'])}|{str(r['origin_node_id'])}|{int(r['deleted'])}"
                    )
            if include_messages:
                msg_rows = self._store.fetchall(
                    "SELECT client_msg_id, session_id, lamport_ts, origin_node_id FROM mesh_messages"
                )
                for r in msg_rows:
                    cid = str(r["client_msg_id"])
                    sid = str(r["session_id"])
                    bidx = self._anti_entropy_bucket("m", f"{sid}\x00{cid}", eff_buckets)
                    bucket_items[bidx].append(
                        f"m|{sid}|{cid}|{int(r['lamport_ts'])}|{str(r['origin_node_id'])}"
                    )
        digests: list[str] = []
        for items in bucket_items:
            items.sort()
            h = hashlib.sha256("\n".join(items).encode("utf-8", errors="replace")).hexdigest()
            digests.append(h)
        root_hash = hashlib.sha256(":".join(digests).encode("ascii")).hexdigest()
        return {"num_buckets": eff_buckets, "buckets": digests, "root_hash": root_hash}

    def export_anti_entropy_buckets(
        self,
        bucket_ids: Sequence[int],
        *,
        num_buckets: int = 32,
        limit: int = 500,
        include_crdt: bool = True,
        include_messages: bool = True,
        max_bytes: int | None = DEFAULT_DELTA_PAGE_MAX_BYTES,
    ) -> dict[str, Any]:
        """Export bounded CRDT and message records belonging to *bucket_ids* for partitioned repair."""
        eff_buckets = max(4, min(128, int(num_buckets)))
        wanted = {int(b) for b in bucket_ids if not isinstance(b, bool) and isinstance(b, int) and 0 <= int(b) < eff_buckets}
        eff_limit = max(1, min(1000, int(limit)))
        eff_max_bytes = (
            max(_MIN_DELTA_PAGE_MAX_BYTES, _safe_int(max_bytes, DEFAULT_DELTA_PAGE_MAX_BYTES))
            if max_bytes is not None
            else None
        )
        if not wanted:
            return {"crdt": [], "messages": [], "truncated": False}
        crdt_out: list[dict[str, Any]] = []
        msgs_out: list[dict[str, Any]] = []
        truncated = False
        used_bytes = 64
        max_item_bytes = max(256, eff_max_bytes - used_bytes) if eff_max_bytes is not None else None
        with self._lock:
            if include_crdt:
                for r in self._store.fetchall(
                    "SELECT * FROM mesh_kv_crdt ORDER BY lamport_ts ASC, namespace ASC, key ASC"
                ):
                    ns = str(r["namespace"])
                    k = str(r["key"])
                    if self._anti_entropy_bucket("c", f"{ns}\x00{k}", eff_buckets) not in wanted:
                        continue
                    if len(crdt_out) >= eff_limit:
                        truncated = True
                        break
                    entry_dict = CRDTEntry(
                        namespace=ns,
                        key=k,
                        value=json.loads(str(r["value_json"])),
                        lamport_ts=int(r["lamport_ts"]),
                        origin_node_id=str(r["origin_node_id"]),
                        deleted=bool(int(r["deleted"])),
                        updated_at=float(r["updated_at"]),
                    ).to_dict()
                    if eff_max_bytes is not None:
                        sz = _json_encoded_bytes(entry_dict) + 2
                        assert max_item_bytes is not None
                        if sz > max_item_bytes:
                            _log.warning(
                                "mesh anti-entropy skipping oversized CRDT entry %s/%s (%d bytes > %d)",
                                ns,
                                k,
                                sz,
                                max_item_bytes,
                            )
                            continue
                        if used_bytes + sz > eff_max_bytes and (crdt_out or msgs_out):
                            truncated = True
                            break
                        used_bytes += sz
                    crdt_out.append(entry_dict)
            if include_messages:
                rem = eff_limit - len(crdt_out)
                for r in self._store.fetchall(
                    "SELECT * FROM mesh_messages ORDER BY lamport_ts ASC, client_msg_id ASC"
                ):
                    cid = str(r["client_msg_id"])
                    sid = str(r["session_id"])
                    if self._anti_entropy_bucket("m", f"{sid}\x00{cid}", eff_buckets) not in wanted:
                        continue
                    if rem <= 0 or len(msgs_out) >= rem:
                        truncated = True
                        break
                    msg_dict = {
                        "client_msg_id": cid,
                        "session_id": sid,
                        "owner_node_id": str(r["owner_node_id"]),
                        "origin_node_id": str(r["origin_node_id"]),
                        "role": str(r["role"]),
                        "content": str(r["content"]),
                        "status": str(r["status"]),
                        "reply_text": r["reply_text"],
                        "lamport_ts": int(r["lamport_ts"]),
                    }
                    if eff_max_bytes is not None:
                        assert max_item_bytes is not None
                        msg_dict = _bound_message_item(msg_dict, max_item_bytes)
                        sz = _json_encoded_bytes(msg_dict) + 2
                        if used_bytes + sz > eff_max_bytes and (crdt_out or msgs_out):
                            truncated = True
                            break
                        used_bytes += sz
                    msgs_out.append(msg_dict)
        return {"crdt": crdt_out, "messages": msgs_out, "truncated": truncated}

    def export_delta_ack(
        self,
        *,
        include_crdt: bool = True,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        """Return a lightweight sync acknowledgement carrying clocks, vector, and anti-entropy root."""
        ident = self.get_identity()
        local_vec = self.local_version_vector()
        ae_summary = self.compute_anti_entropy_buckets(
            include_crdt=include_crdt,
            include_messages=include_messages,
        )
        return {
            "source_node_id": ident.node_id,
            "mesh_id": ident.mesh_id,
            "display_name": ident.display_name,
            "lamport_clock": ident.lamport_clock,
            "next_clock": ident.lamport_clock,
            "next_cursor": None,
            "has_more": False,
            "version_vector": local_vec,
            "anti_entropy_root": ae_summary["root_hash"],
            "projects": [],
            "sessions": [],
            "messages": [],
            "crdt": [],
            "revocations": [],
        }

    def export_delta_snapshot(
        self,
        *,
        since_lamport: int = 0,
        since_vector: Mapping[str, int] | None = None,
        message_cursor: tuple[int, str] | None = None,
        delta_cursor: Any = None,
        include_projects: bool = True,
        include_crdt: bool = True,
        include_messages: bool = True,
        include_crdt_on_page: bool = True,
        message_limit: int = 500,
        max_bytes: int | None = DEFAULT_DELTA_PAGE_MAX_BYTES,
    ) -> dict[str, Any]:
        ident = self.get_identity()
        eff_since = max(0, _safe_int(since_lamport, 0))
        eff_limit = max(1, min(1000, _safe_int(message_limit, 500)))
        eff_max_bytes = (
            max(_MIN_DELTA_PAGE_MAX_BYTES, _safe_int(max_bytes, DEFAULT_DELTA_PAGE_MAX_BYTES))
            if max_bytes is not None
            else None
        )
        clean_vec: dict[str, int] | None = None
        if since_vector is not None:
            clean_vec = {
                str(k): max(0, _safe_int(v, 0))
                for k, v in since_vector.items()
                if str(k or "").strip()
            }

        parsed_cursor = parse_delta_cursor(delta_cursor)
        if parsed_cursor is None and message_cursor is not None:
            parsed_cursor = {
                "phase": "messages",
                "after": [int(message_cursor[0]), str(message_cursor[1])],
            }
        start_phase = str(parsed_cursor["phase"]) if parsed_cursor is not None else "revocations"
        start_offset = int(parsed_cursor.get("offset", 0)) if parsed_cursor is not None else 0
        crdt_after: tuple[int, str, str] | None = None
        if parsed_cursor is not None and start_phase == "crdt" and parsed_cursor.get("after") is not None:
            raw_ca = parsed_cursor["after"]
            crdt_after = (int(raw_ca[0]), str(raw_ca[1]), str(raw_ca[2]))
        msg_after: tuple[int, str] | None = None
        if parsed_cursor is not None and start_phase == "messages" and parsed_cursor.get("after") is not None:
            raw_ma = parsed_cursor["after"]
            msg_after = (int(raw_ma[0]), str(raw_ma[1]))

        want_revs = start_phase == "revocations"
        want_projs = include_projects and start_phase in ("revocations", "projects")
        want_sess = include_projects and start_phase in ("revocations", "projects", "sessions")
        want_crdt = include_crdt and (
            start_phase == "crdt"
            or (start_phase in ("revocations", "projects", "sessions") and include_crdt_on_page)
        )

        with self._lock:
            projs = (
                self._store.fetchall(
                    "SELECT * FROM mesh_projects ORDER BY updated_at DESC, mesh_project_id ASC LIMIT 200"
                )
                if want_projs
                else []
            )
            sess = (
                self._store.fetchall(
                    "SELECT * FROM mesh_sessions ORDER BY updated_at DESC, session_id ASC LIMIT 500"
                )
                if want_sess
                else []
            )
            if include_messages:
                if clean_vec is not None:
                    raw_msgs = self._store.fetchall(
                        "SELECT * FROM mesh_messages ORDER BY lamport_ts ASC, client_msg_id ASC"
                    )
                    filtered_msgs = [
                        r
                        for r in raw_msgs
                        if int(r["lamport_ts"]) > clean_vec.get(str(r["origin_node_id"]), 0)
                    ]
                    if msg_after is not None:
                        c_ts, c_cid = msg_after
                        filtered_msgs = [
                            r
                            for r in filtered_msgs
                            if (int(r["lamport_ts"]), str(r["client_msg_id"])) > (c_ts, c_cid)
                        ]
                    msg_rows = filtered_msgs[: eff_limit + 1]
                elif msg_after is not None:
                    c_ts, c_cid = msg_after
                    msg_rows = self._store.fetchall(
                        "SELECT * FROM mesh_messages "
                        "WHERE (lamport_ts > ? OR (lamport_ts = ? AND client_msg_id > ?)) "
                        "ORDER BY lamport_ts ASC, client_msg_id ASC LIMIT ?",
                        (c_ts, c_ts, c_cid, eff_limit + 1),
                    )
                else:
                    msg_rows = self._store.fetchall(
                        "SELECT * FROM mesh_messages WHERE lamport_ts > ? ORDER BY lamport_ts ASC, client_msg_id ASC LIMIT ?",
                        (eff_since, eff_limit + 1),
                    )
            else:
                msg_rows = []
            if want_revs:
                if clean_vec is not None:
                    all_revs = self._store.fetchall(
                        "SELECT * FROM mesh_revocations ORDER BY lamport_ts ASC, node_id ASC"
                    )
                    revs = [
                        r
                        for r in all_revs
                        if int(r["lamport_ts"]) > clean_vec.get(str(r["revoked_by_node_id"]), 0)
                    ]
                else:
                    revs = self._store.fetchall(
                        "SELECT * FROM mesh_revocations WHERE lamport_ts > ? ORDER BY lamport_ts ASC, node_id ASC",
                        (eff_since,),
                    )
            else:
                revs = []
            crdt_candidates: list[dict[str, Any]] = []
            if want_crdt:
                if clean_vec is not None:
                    raw_crdt = self._store.fetchall(
                        "SELECT * FROM mesh_kv_crdt ORDER BY lamport_ts ASC, namespace ASC, key ASC"
                    )
                    for r in raw_crdt:
                        if int(r["lamport_ts"]) <= clean_vec.get(str(r["origin_node_id"]), 0):
                            continue
                        key_tuple = (int(r["lamport_ts"]), str(r["namespace"]), str(r["key"]))
                        if crdt_after is not None and key_tuple <= crdt_after:
                            continue
                        crdt_candidates.append(
                            CRDTEntry(
                                namespace=str(r["namespace"]),
                                key=str(r["key"]),
                                value=json.loads(str(r["value_json"])),
                                lamport_ts=int(r["lamport_ts"]),
                                origin_node_id=str(r["origin_node_id"]),
                                deleted=bool(int(r["deleted"])),
                                updated_at=float(r["updated_at"]),
                            ).to_dict()
                        )
                else:
                    raw_crdt = self._store.fetchall(
                        "SELECT * FROM mesh_kv_crdt WHERE lamport_ts > ? ORDER BY lamport_ts ASC, namespace ASC, key ASC",
                        (eff_since,),
                    )
                    for r in raw_crdt:
                        key_tuple = (int(r["lamport_ts"]), str(r["namespace"]), str(r["key"]))
                        if crdt_after is not None and key_tuple <= crdt_after:
                            continue
                        crdt_candidates.append(
                            CRDTEntry(
                                namespace=str(r["namespace"]),
                                key=str(r["key"]),
                                value=json.loads(str(r["value_json"])),
                                lamport_ts=int(r["lamport_ts"]),
                                origin_node_id=str(r["origin_node_id"]),
                                deleted=bool(int(r["deleted"])),
                                updated_at=float(r["updated_at"]),
                            ).to_dict()
                        )

        local_vec = self.local_version_vector()
        ae_summary = self.compute_anti_entropy_buckets(
            include_crdt=include_crdt,
            include_messages=include_messages,
        )

        envelope: dict[str, Any] = {
            "source_node_id": ident.node_id,
            "mesh_id": ident.mesh_id,
            "display_name": ident.display_name,
            "lamport_clock": ident.lamport_clock,
            "next_clock": ident.lamport_clock,
            "next_cursor": None,
            "has_more": False,
            "version_vector": local_vec,
            "anti_entropy_root": ae_summary["root_hash"],
            "projects": [],
            "sessions": [],
            "messages": [],
            "crdt": [],
            "revocations": [],
        }

        revs_out: list[dict[str, Any]] = []
        projs_out: list[dict[str, Any]] = []
        sess_out: list[dict[str, Any]] = []
        crdt_out: list[dict[str, Any]] = []
        msgs_out: list[dict[str, Any]] = []
        has_more = False
        next_cursor: Any = None

        rev_dicts = [
            {
                "node_id": str(r["node_id"]),
                "revoked_by_node_id": str(r["revoked_by_node_id"]),
                "reason": str(r["reason"]),
                "lamport_ts": int(r["lamport_ts"]),
            }
            for r in revs
        ]
        proj_dicts = [
            {
                "mesh_project_id": str(r["mesh_project_id"]),
                "owner_node_id": str(r["owner_node_id"]),
                "project_id": str(r["project_id"]),
                "name": str(r["name"]),
                "workdir": r["workdir"],
                "repo_fingerprint": r["repo_fingerprint"],
                "metadata": json.loads(str(r["metadata_json"] or "{}")),
                "session_count": int(r["session_count"]),
                "updated_at": float(r["updated_at"]),
                "deleted": bool(int(r["deleted"])),
            }
            for r in projs
        ]
        sess_dicts = [
            {
                "session_id": str(r["session_id"]),
                "owner_node_id": str(r["owner_node_id"]),
                "mesh_project_id": r["mesh_project_id"],
                "title": str(r["title"]),
                "status": str(r["status"]),
                "last_message_preview": str(r["last_message_preview"]),
                "message_count": int(r["message_count"]),
                "metadata": json.loads(str(r["metadata_json"] or "{}")),
                "updated_at": float(r["updated_at"]),
                "deleted": bool(int(r["deleted"])),
            }
            for r in sess
        ]
        more_msgs_beyond_limit = len(msg_rows) > eff_limit
        msg_dicts = [
            {
                "client_msg_id": str(r["client_msg_id"]),
                "session_id": str(r["session_id"]),
                "owner_node_id": str(r["owner_node_id"]),
                "origin_node_id": str(r["origin_node_id"]),
                "role": str(r["role"]),
                "content": str(r["content"]),
                "status": str(r["status"]),
                "reply_text": r["reply_text"],
                "lamport_ts": int(r["lamport_ts"]),
            }
            for r in msg_rows[:eff_limit]
        ]

        if eff_max_bytes is None:
            revs_out = rev_dicts[start_offset:] if start_phase == "revocations" else []
            projs_out = proj_dicts[start_offset:] if start_phase == "projects" else proj_dicts
            sess_out = sess_dicts[start_offset:] if start_phase == "sessions" else sess_dicts
            crdt_out = crdt_candidates
            msgs_out = msg_dicts
            has_more = more_msgs_beyond_limit
            if has_more and msgs_out:
                next_cursor = [int(msgs_out[-1]["lamport_ts"]), str(msgs_out[-1]["client_msg_id"])]
        else:
            base_bytes = _json_encoded_bytes(envelope)
            reserve = min(_DELTA_CURSOR_RESERVE_BYTES, max(128, max(0, eff_max_bytes - base_bytes) // 8))
            used_bytes = base_bytes + reserve
            max_item_bytes = max(256, eff_max_bytes - used_bytes)
            page_has_items = False

            if want_revs:
                r_start = start_offset if start_phase == "revocations" else 0
                for idx in range(r_start, len(rev_dicts)):
                    item = _bound_catalog_item("revocation", rev_dicts[idx], max_item_bytes)
                    sz = _json_encoded_bytes(item) + 2
                    if used_bytes + sz > eff_max_bytes and page_has_items:
                        has_more = True
                        next_cursor = {"phase": "revocations", "offset": idx}
                        break
                    revs_out.append(item)
                    used_bytes += sz
                    page_has_items = True

            if not has_more and want_projs:
                p_start = start_offset if start_phase == "projects" else 0
                for idx in range(p_start, len(proj_dicts)):
                    item = _bound_catalog_item("project", proj_dicts[idx], max_item_bytes)
                    sz = _json_encoded_bytes(item) + 2
                    if used_bytes + sz > eff_max_bytes and page_has_items:
                        has_more = True
                        next_cursor = {"phase": "projects", "offset": idx}
                        break
                    projs_out.append(item)
                    used_bytes += sz
                    page_has_items = True

            if not has_more and want_sess:
                s_start = start_offset if start_phase == "sessions" else 0
                for idx in range(s_start, len(sess_dicts)):
                    item = _bound_catalog_item("session", sess_dicts[idx], max_item_bytes)
                    sz = _json_encoded_bytes(item) + 2
                    if used_bytes + sz > eff_max_bytes and page_has_items:
                        has_more = True
                        next_cursor = {"phase": "sessions", "offset": idx}
                        break
                    sess_out.append(item)
                    used_bytes += sz
                    page_has_items = True

            if not has_more and want_crdt:
                last_crdt_key: tuple[int, str, str] | None = crdt_after
                for c_dict in crdt_candidates:
                    c_key = (int(c_dict["lamport_ts"]), str(c_dict["namespace"]), str(c_dict["key"]))
                    sz = _json_encoded_bytes(c_dict) + 2
                    if sz > max_item_bytes:
                        _log.warning(
                            "mesh delta skipping oversized CRDT entry %s/%s (%d bytes > %d)",
                            c_key[1],
                            c_key[2],
                            sz,
                            max_item_bytes,
                        )
                        last_crdt_key = c_key
                        continue
                    if used_bytes + sz > eff_max_bytes and page_has_items:
                        has_more = True
                        next_cursor = {
                            "phase": "crdt",
                            "after": [last_crdt_key[0], last_crdt_key[1], last_crdt_key[2]]
                            if last_crdt_key is not None
                            else None,
                        }
                        break
                    crdt_out.append(c_dict)
                    used_bytes += sz
                    page_has_items = True
                    last_crdt_key = c_key

            if not has_more and include_messages:
                stopped_early = False
                for m_raw in msg_dicts:
                    m_dict = _bound_message_item(m_raw, max_item_bytes)
                    sz = _json_encoded_bytes(m_dict) + 2
                    if used_bytes + sz > eff_max_bytes and page_has_items:
                        has_more = True
                        stopped_early = True
                        if msgs_out:
                            next_cursor = [int(msgs_out[-1]["lamport_ts"]), str(msgs_out[-1]["client_msg_id"])]
                        else:
                            next_cursor = {
                                "phase": "messages",
                                "after": [msg_after[0], msg_after[1]] if msg_after is not None else None,
                            }
                        break
                    msgs_out.append(m_dict)
                    used_bytes += sz
                    page_has_items = True
                if not stopped_early and more_msgs_beyond_limit and msgs_out:
                    has_more = True
                    next_cursor = [int(msgs_out[-1]["lamport_ts"]), str(msgs_out[-1]["client_msg_id"])]

        next_clock = (
            max((int(r["lamport_ts"]) for r in msgs_out), default=eff_since)
            if has_more
            else ident.lamport_clock
        )
        envelope["next_clock"] = next_clock
        envelope["next_cursor"] = next_cursor
        envelope["has_more"] = has_more
        envelope["projects"] = projs_out
        envelope["sessions"] = sess_out
        envelope["messages"] = msgs_out
        envelope["crdt"] = crdt_out
        envelope["revocations"] = revs_out
        return envelope

    def apply_delta_snapshot(
        self,
        source_node_id: str,
        snapshot: dict[str, Any],
        *,
        source_peer_node_id: str | None = None,
        allow_crdt: bool = True,
        allow_messages: bool = True,
        allow_revocations: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(snapshot, dict):
            return {"projects": 0, "sessions": 0, "messages": 0, "crdt": 0, "revocations": 0, "revoked_node_ids": []}
        ident = self.get_identity()
        known_peers = {p.node_id for p in self.list_peers()}
        effective_sender = source_peer_node_id or source_node_id
        snap_clock = _safe_int(snapshot.get("lamport_clock"), 0)
        if 0 <= snap_clock <= ident.lamport_clock + _MAX_LAMPORT_SKEW:
            with self._lock, self._store.transaction():
                self._advance_clock_locked(snap_clock)

        applied_vector: dict[str, int] = {}
        rev_applied = 0
        revoked_node_ids: list[str] = []
        if allow_revocations:
            for rev in snapshot.get("revocations") or ():
                if not isinstance(rev, dict) or not rev.get("node_id"):
                    continue
                target_rev_nid = str(rev["node_id"]).strip()
                if not target_rev_nid or target_rev_nid == ident.node_id:
                    continue
                rts = _safe_int(rev.get("lamport_ts"), 0)
                if rts < 0 or rts > ident.lamport_clock + _MAX_LAMPORT_SKEW:
                    continue
                rev_by = str(rev.get("revoked_by_node_id") or effective_sender)
                if self.apply_revocation(
                    target_rev_nid,
                    revoked_by_node_id=rev_by,
                    reason=str(rev.get("reason") or ""),
                    lamport_ts=rts,
                ):
                    rev_applied += 1
                    revoked_node_ids.append(target_rev_nid)
                    if rts > applied_vector.get(rev_by, -1):
                        applied_vector[rev_by] = rts

        def _valid_owner(onid: str) -> bool:
            if not onid or onid == ident.node_id or self.is_revoked(onid):
                return False
            if source_peer_node_id is not None and onid != source_peer_node_id and onid not in known_peers:
                return False
            return True

        projs_by_owner: dict[str, list[dict[str, Any]]] = {}
        for p in snapshot.get("projects") or ():
            if isinstance(p, dict):
                onid = str(p.get("owner_node_id") or effective_sender).strip()
                if _valid_owner(onid):
                    projs_by_owner.setdefault(onid, []).append(p)
        p_cnt = sum(self.upsert_projects(onid, plist) for onid, plist in projs_by_owner.items())

        sess_by_owner: dict[str, list[dict[str, Any]]] = {}
        for s in snapshot.get("sessions") or ():
            if isinstance(s, dict):
                onid = str(s.get("owner_node_id") or effective_sender).strip()
                if _valid_owner(onid):
                    sess_by_owner.setdefault(onid, []).append(s)
        s_cnt = sum(self.upsert_sessions(onid, slist) for onid, slist in sess_by_owner.items())

        m_cnt = 0
        if allow_messages:
            for msg in snapshot.get("messages") or ():
                if not isinstance(msg, dict) or not msg.get("client_msg_id") or not msg.get("session_id"):
                    continue
                onid = str(msg.get("owner_node_id") or effective_sender).strip()
                orig_nid = str(msg.get("origin_node_id") or onid).strip()
                if not _valid_owner(onid) or orig_nid == ident.node_id or self.is_revoked(orig_nid):
                    continue
                mts = _safe_int(msg.get("lamport_ts"), -1)
                if mts < 0 or mts > ident.lamport_clock + _MAX_LAMPORT_SKEW:
                    continue
                _, created = self.record_message(
                    str(msg["client_msg_id"]),
                    session_id=str(msg["session_id"]),
                    owner_node_id=onid,
                    origin_node_id=orig_nid,
                    role=str(msg.get("role") or "user"),
                    content=str(msg.get("content") or ""),
                    status=str(msg.get("status") or "delivered"),
                    reply_text=msg.get("reply_text"),
                    lamport_ts=mts,
                )
                if created:
                    m_cnt += 1
                if mts > applied_vector.get(orig_nid, -1):
                    applied_vector[orig_nid] = mts

        c_cnt = 0
        if allow_crdt:
            for entry in snapshot.get("crdt") or ():
                if not isinstance(entry, dict) or not entry.get("namespace") or not entry.get("key"):
                    continue
                orig = str(entry.get("origin_node_id") or effective_sender).strip()
                if not orig or orig == ident.node_id or self.is_revoked(orig):
                    continue
                if source_peer_node_id is not None and orig != source_peer_node_id and orig not in known_peers:
                    continue
                cts = _safe_int(entry.get("lamport_ts"), -1)
                if cts < 0 or cts > ident.lamport_clock + _MAX_LAMPORT_SKEW:
                    continue
                _, applied = self.put_crdt(
                    str(entry["namespace"]),
                    str(entry["key"]),
                    entry.get("value"),
                    deleted=bool(entry.get("deleted", False)),
                    lamport_ts=cts,
                    origin_node_id=orig,
                )
                if applied:
                    c_cnt += 1
                if cts > applied_vector.get(orig, -1):
                    applied_vector[orig] = cts

        return {
            "projects": p_cnt,
            "sessions": s_cnt,
            "messages": m_cnt,
            "crdt": c_cnt,
            "revocations": rev_applied,
            "revoked_node_ids": revoked_node_ids,
            "applied_vector": applied_vector,
        }

    # ── Wave 21A: Relay Endpoints, Merkle Sync, Live PTY & Port Tunnels ───

    def upsert_relay_endpoint(
        self,
        relay_id: str,
        *,
        relay_url: str,
        pubkey_b64: str = "",
        region: str = "default",
        rtt_ms: float = 0.0,
        active: bool = True,
    ) -> dict[str, Any]:
        rid = str(relay_id or "").strip()
        url = str(relay_url or "").strip().rstrip("/")
        if not rid or not url:
            raise ValueError("relay_id and relay_url are required")
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_relay_endpoints (relay_id, relay_url, pubkey_b64, region, rtt_ms, active, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(relay_id) DO UPDATE SET
                    relay_url = excluded.relay_url,
                    pubkey_b64 = excluded.pubkey_b64,
                    region = excluded.region,
                    rtt_ms = excluded.rtt_ms,
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (rid, url, str(pubkey_b64 or ""), str(region or "default"), _safe_finite_float(rtt_ms, 0.0), int(bool(active)), now),
            )
            row = self._store.fetchone("SELECT * FROM mesh_relay_endpoints WHERE relay_id = ?", (rid,))
            assert row is not None
        use_changed()
        return dict(row)

    def list_relay_endpoints(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM mesh_relay_endpoints WHERE active = 1 ORDER BY rtt_ms ASC, updated_at DESC"
            if active_only
            else "SELECT * FROM mesh_relay_endpoints ORDER BY updated_at DESC"
        )
        with self._lock:
            return [dict(r) for r in self._store.fetchall(sql)]

    def upsert_sync_pair(
        self,
        pair_id: str,
        *,
        repo_fingerprint: str,
        local_project_id: str,
        peer_node_id: str,
        mode: str = "bidirectional",
        merkle_root_hash: str = "",
        last_synced_lamport: int = 0,
        status: str = "idle",
        conflict_count: int = 0,
    ) -> dict[str, Any]:
        pid = str(pair_id or "").strip()
        if not pid or not local_project_id or not peer_node_id:
            raise ValueError("pair_id, local_project_id, and peer_node_id are required")
        if mode not in {"bidirectional", "push_only", "pull_only"}:
            raise ValueError(f"unsupported sync mode: {mode!r}")
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_sync_pairs (
                    pair_id, repo_fingerprint, local_project_id, peer_node_id, mode,
                    merkle_root_hash, last_synced_lamport, status, conflict_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_id) DO UPDATE SET
                    repo_fingerprint = excluded.repo_fingerprint,
                    mode = excluded.mode,
                    merkle_root_hash = excluded.merkle_root_hash,
                    last_synced_lamport = excluded.last_synced_lamport,
                    status = excluded.status,
                    conflict_count = excluded.conflict_count,
                    updated_at = excluded.updated_at
                """,
                (
                    pid,
                    str(repo_fingerprint or ""),
                    str(local_project_id),
                    str(peer_node_id),
                    mode,
                    str(merkle_root_hash or ""),
                    max(0, int(last_synced_lamport)),
                    str(status or "idle"),
                    max(0, int(conflict_count)),
                    now,
                ),
            )
            row = self._store.fetchone("SELECT * FROM mesh_sync_pairs WHERE pair_id = ?", (pid,))
            assert row is not None
            return dict(row)

    def get_sync_pair(self, pair_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_sync_pairs WHERE pair_id = ?", (str(pair_id),))
            return dict(row) if row is not None else None

    def list_sync_pairs(self, *, project_id: str | None = None, peer_node_id: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("local_project_id = ?")
            params.append(project_id)
        if peer_node_id:
            clauses.append("peer_node_id = ?")
            params.append(peer_node_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM mesh_sync_pairs {where} ORDER BY updated_at DESC",
                tuple(params),
            )
            return [dict(r) for r in rows]

    def update_sync_pair_state(
        self,
        pair_id: str,
        *,
        merkle_root_hash: str | None = None,
        last_synced_lamport: int | None = None,
        status: str | None = None,
        conflict_count: int | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mesh_sync_pairs WHERE pair_id = ?", (pair_id,))
            if row is None:
                return None
            self._store.execute(
                """
                UPDATE mesh_sync_pairs
                SET merkle_root_hash = ?, last_synced_lamport = ?, status = ?, conflict_count = ?, updated_at = ?
                WHERE pair_id = ?
                """,
                (
                    merkle_root_hash if merkle_root_hash is not None else str(row["merkle_root_hash"]),
                    max(0, int(last_synced_lamport)) if last_synced_lamport is not None else int(row["last_synced_lamport"]),
                    status if status is not None else str(row["status"]),
                    max(0, int(conflict_count)) if conflict_count is not None else int(row["conflict_count"]),
                    now,
                    pair_id,
                ),
            )
            fresh = self._store.fetchone("SELECT * FROM mesh_sync_pairs WHERE pair_id = ?", (pair_id,))
            return dict(fresh) if fresh is not None else None

    def record_sync_chunk(
        self,
        chunk_hash: str,
        *,
        byte_size: int,
        stored_path: str,
        project_id: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        pid = str(project_id or "").strip()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_sync_chunks (chunk_hash, byte_size, ref_count, stored_path, created_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(chunk_hash) DO UPDATE SET
                    ref_count = mesh_sync_chunks.ref_count + 1,
                    stored_path = excluded.stored_path
                """,
                (chunk_hash, max(0, int(byte_size)), str(stored_path), now),
            )
            if pid:
                self._store.execute(
                    """
                    INSERT INTO mesh_sync_chunk_projects (chunk_hash, project_id, created_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chunk_hash, project_id) DO NOTHING
                    """,
                    (chunk_hash, pid, now),
                )
            row = self._store.fetchone("SELECT * FROM mesh_sync_chunks WHERE chunk_hash = ?", (chunk_hash,))
            assert row is not None
            return dict(row)

    def chunk_belongs_to_projects(self, chunk_hash: str, project_ids: Sequence[str]) -> bool:
        pids = [str(p).strip() for p in project_ids if str(p).strip()]
        if not pids:
            return False
        placeholders = ", ".join("?" for _ in pids)
        with self._lock:
            row = self._store.fetchone(
                f"SELECT 1 AS ok FROM mesh_sync_chunk_projects WHERE chunk_hash = ? AND project_id IN ({placeholders}) LIMIT 1",
                (chunk_hash, *pids),
            )
            return row is not None

    def get_sync_pair_for_peer_project(self, local_project_id: str, peer_node_id: str) -> dict[str, Any] | None:
        pid = str(local_project_id or "").strip()
        pnid = str(peer_node_id or "").strip()
        if not pid or not pnid:
            return None
        with self._lock:
            row = self._store.fetchone(
                """
                SELECT * FROM mesh_sync_pairs
                WHERE local_project_id = ? AND peer_node_id = ? AND status != 'revoked'
                ORDER BY updated_at DESC LIMIT 1
                """,
                (pid, pnid),
            )
            return dict(row) if row is not None else None

    def get_sync_chunk(self, chunk_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_sync_chunks WHERE chunk_hash = ?", (chunk_hash,))
            return dict(row) if row is not None else None

    def create_pty_session(
        self,
        pty_id: str,
        *,
        owner_node_id: str,
        project_id: str,
        command: list[str] | tuple[str, ...],
        cols: int = 120,
        rows: int = 32,
        created_by_node_id: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_pty_sessions (
                    pty_id, owner_node_id, project_id, command_json, cols, rows,
                    status, created_by_node_id, created_at, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, NULL)
                """,
                (
                    pty_id,
                    owner_node_id,
                    project_id,
                    json.dumps(list(command)),
                    max(20, min(int(cols), 400)),
                    max(5, min(int(rows), 200)),
                    created_by_node_id,
                    now,
                ),
            )
            row = self._store.fetchone("SELECT * FROM mesh_pty_sessions WHERE pty_id = ?", (pty_id,))
            assert row is not None
            d = dict(row)
            d["command"] = json.loads(str(d.pop("command_json") or "[]"))
            return d

    def get_pty_session(self, pty_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_pty_sessions WHERE pty_id = ?", (pty_id,))
            if row is None:
                return None
            d = dict(row)
            d["command"] = json.loads(str(d.pop("command_json") or "[]"))
            return d

    def list_pty_sessions(self, *, owner_node_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if owner_node_id:
            clauses.append("owner_node_id = ?")
            params.append(owner_node_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(f"SELECT * FROM mesh_pty_sessions {where} ORDER BY created_at DESC LIMIT 100", tuple(params))
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["command"] = json.loads(str(d.pop("command_json") or "[]"))
            out.append(d)
        return out

    def close_pty_session(self, pty_id: str, *, status: str = "closed") -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE mesh_pty_sessions SET status = ?, closed_at = COALESCE(closed_at, ?) WHERE pty_id = ?",
                (status, now, pty_id),
            )
            row = self._store.fetchone("SELECT * FROM mesh_pty_sessions WHERE pty_id = ?", (pty_id,))
            if row is None:
                return None
            d = dict(row)
            d["command"] = json.loads(str(d.pop("command_json") or "[]"))
            return d

    def create_port_tunnel(
        self,
        tunnel_id: str,
        *,
        owner_node_id: str,
        target_node_id: str,
        target_port: int,
        local_bind_port: int | None = None,
        protocol: str = "http",
        signed_token_hash: str,
        expires_at: float,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_port_tunnels (
                    tunnel_id, owner_node_id, target_node_id, target_port, local_bind_port,
                    protocol, signed_token_hash, expires_at, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    tunnel_id,
                    owner_node_id,
                    target_node_id,
                    int(target_port),
                    local_bind_port,
                    str(protocol or "http"),
                    signed_token_hash,
                    float(expires_at),
                    now,
                ),
            )
            row = self._store.fetchone("SELECT * FROM mesh_port_tunnels WHERE tunnel_id = ?", (tunnel_id,))
            assert row is not None
            return dict(row)

    def get_port_tunnel(self, tunnel_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_port_tunnels WHERE tunnel_id = ?", (tunnel_id,))
            return dict(row) if row is not None else None

    def list_port_tunnels(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM mesh_port_tunnels WHERE status = 'active' ORDER BY created_at DESC LIMIT 100"
            if active_only
            else "SELECT * FROM mesh_port_tunnels ORDER BY created_at DESC LIMIT 100"
        )
        with self._lock:
            return [dict(r) for r in self._store.fetchall(sql)]

    def close_port_tunnel(self, tunnel_id: str, *, status: str = "closed") -> dict[str, Any] | None:
        with self._lock, self._store.transaction():
            self._store.execute("UPDATE mesh_port_tunnels SET status = ? WHERE tunnel_id = ?", (status, tunnel_id))
            row = self._store.fetchone("SELECT * FROM mesh_port_tunnels WHERE tunnel_id = ?", (tunnel_id,))
            return dict(row) if row is not None else None

    # ── Wave 21B: Node Telemetry & Compute Leases ─────────────────────────

    @staticmethod
    def _row_to_telemetry(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jkey, outkey, fallback in (
            ("gpu_devices_json", "gpu_devices", []),
            ("installed_runtimes_json", "installed_runtimes", []),
            ("local_llm_models_json", "local_llm_models", []),
            ("labels_json", "labels", {}),
        ):
            raw = d.pop(jkey, None)
            try:
                parsed = json.loads(str(raw or "")) if raw else fallback
            except ValueError:
                parsed = fallback
            d[outkey] = parsed if isinstance(parsed, type(fallback)) else fallback
        d["has_docker"] = bool(int(d.get("has_docker") or 0))
        d["has_xcode"] = bool(int(d.get("has_xcode") or 0))
        d["on_battery"] = bool(int(d.get("on_battery") or 0))
        d["is_cloud_burst"] = bool(int(d.get("is_cloud_burst") or 0))
        return d

    @staticmethod
    def _row_to_lease(row: Any) -> dict[str, Any]:
        d = dict(row)
        raw_gpus = d.pop("gpu_indices_json", None)
        try:
            gpus = json.loads(str(raw_gpus or "[]"))
        except ValueError:
            gpus = []
        d["gpu_indices"] = [int(x) for x in gpus if isinstance(x, int) and not isinstance(x, bool)] if isinstance(gpus, list) else []
        d["exclusive_gpu"] = bool(int(d.get("exclusive_gpu") or 0))
        return d

    def upsert_node_telemetry(
        self,
        node_id: str,
        telemetry: dict[str, Any],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        nid = str(node_id or "").strip()
        if not nid or len(nid) > 128:
            raise ValueError("valid node_id is required")
        if not isinstance(telemetry, dict):
            raise ValueError("telemetry must be an object")
        ts = _safe_finite_float(now, time.time()) if now is not None else time.time()

        os_name = str(telemetry.get("os") or "").strip().lower()[:64]
        arch = str(telemetry.get("arch") or "").strip().lower()[:64]
        cpu_cores = max(1, min(4096, _safe_int(telemetry.get("cpu_cores"), 1)))
        cpu_load_1m = max(0.0, _safe_finite_float(telemetry.get("cpu_load_1m"), 0.0))
        ram_total_mb = max(0, _safe_int(telemetry.get("ram_total_mb"), 0))
        ram_free_mb = max(0, _safe_int(telemetry.get("ram_free_mb"), 0))
        if ram_total_mb > 0:
            ram_free_mb = min(ram_free_mb, ram_total_mb)
        disk_free_gb = max(0.0, _safe_finite_float(telemetry.get("disk_free_gb"), 0.0))
        has_docker = int(bool(telemetry.get("has_docker", False)))
        has_xcode = int(bool(telemetry.get("has_xcode", False)))
        region = str(telemetry.get("region") or "").strip().lower()[:64]
        on_battery = int(bool(telemetry.get("on_battery", False)))
        peer_rtt_ms = max(0.0, _safe_finite_float(telemetry.get("peer_rtt_ms"), 0.0))
        cloud_cost = max(0.0, _safe_finite_float(telemetry.get("cloud_burst_cost_per_hr"), 0.0))
        is_cloud_burst = int(bool(telemetry.get("is_cloud_burst", False)))

        clean_gpus: list[dict[str, Any]] = []
        raw_gpus = telemetry.get("gpu_devices") or ()
        if isinstance(raw_gpus, (list, tuple)):
            for idx_pos, g in enumerate(raw_gpus[:32]):
                if not isinstance(g, dict):
                    continue
                g_idx = max(0, _safe_int(g.get("index"), idx_pos))
                v_tot = max(0.0, _safe_finite_float(g.get("vram_total_gb"), 0.0))
                v_free = max(0.0, _safe_finite_float(g.get("vram_free_gb"), v_tot))
                if v_tot > 0.0:
                    v_free = min(v_free, v_tot)
                clean_gpus.append({
                    "index": g_idx,
                    "name": str(g.get("name") or "GPU")[:128],
                    "vram_total_gb": v_tot,
                    "vram_free_gb": v_free,
                    "vendor": str(g.get("vendor") or "unknown").strip().lower()[:32],
                })

        raw_runtimes = telemetry.get("installed_runtimes") or ()
        runtimes = sorted({
            str(r).strip().lower()[:64]
            for r in (raw_runtimes if isinstance(raw_runtimes, (list, tuple)) else ())
            if str(r).strip()
        })

        clean_llms: list[dict[str, Any]] = []
        raw_llms = telemetry.get("local_llm_models") or ()
        if isinstance(raw_llms, (list, tuple)):
            for item in raw_llms[:64]:
                if not isinstance(item, dict):
                    continue
                model_name = str(item.get("model") or "").strip()[:128]
                base_url = str(item.get("base_url") or "").strip()[:512]
                if not model_name or not base_url:
                    continue
                clean_llms.append({
                    "backend": str(item.get("backend") or "ollama").strip().lower()[:32],
                    "model": model_name,
                    "base_url": base_url,
                    "context_len": max(512, min(2_000_000, _safe_int(item.get("context_len"), 8192))),
                    "quantized": bool(item.get("quantized", False)),
                })

        raw_labels = telemetry.get("labels") or {}
        clean_labels = (
            {str(k).strip()[:64]: str(v).strip()[:128] for k, v in raw_labels.items() if str(k).strip()}
            if isinstance(raw_labels, dict)
            else {}
        )

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mesh_node_telemetry (
                    node_id, os, arch, cpu_cores, cpu_load_1m, ram_total_mb, ram_free_mb,
                    gpu_devices_json, disk_free_gb, has_docker, has_xcode,
                    installed_runtimes_json, local_llm_models_json, region, on_battery,
                    peer_rtt_ms, cloud_burst_cost_per_hr, is_cloud_burst, labels_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    os = excluded.os,
                    arch = excluded.arch,
                    cpu_cores = excluded.cpu_cores,
                    cpu_load_1m = excluded.cpu_load_1m,
                    ram_total_mb = excluded.ram_total_mb,
                    ram_free_mb = excluded.ram_free_mb,
                    gpu_devices_json = excluded.gpu_devices_json,
                    disk_free_gb = excluded.disk_free_gb,
                    has_docker = excluded.has_docker,
                    has_xcode = excluded.has_xcode,
                    installed_runtimes_json = excluded.installed_runtimes_json,
                    local_llm_models_json = excluded.local_llm_models_json,
                    region = excluded.region,
                    on_battery = excluded.on_battery,
                    peer_rtt_ms = excluded.peer_rtt_ms,
                    cloud_burst_cost_per_hr = excluded.cloud_burst_cost_per_hr,
                    is_cloud_burst = excluded.is_cloud_burst,
                    labels_json = excluded.labels_json,
                    updated_at = excluded.updated_at
                """,
                (
                    nid,
                    os_name,
                    arch,
                    cpu_cores,
                    cpu_load_1m,
                    ram_total_mb,
                    ram_free_mb,
                    json.dumps(clean_gpus, separators=(",", ":")),
                    disk_free_gb,
                    has_docker,
                    has_xcode,
                    json.dumps(runtimes, separators=(",", ":")),
                    json.dumps(clean_llms, separators=(",", ":")),
                    region,
                    on_battery,
                    peer_rtt_ms,
                    cloud_cost,
                    is_cloud_burst,
                    json.dumps(clean_labels, separators=(",", ":"), sort_keys=True),
                    ts,
                ),
            )
            row = self._store.fetchone("SELECT * FROM mesh_node_telemetry WHERE node_id = ?", (nid,))
            assert row is not None
            return self._row_to_telemetry(row)

    def get_node_telemetry(self, node_id: str) -> dict[str, Any] | None:
        nid = str(node_id or "").strip()
        if not nid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_node_telemetry WHERE node_id = ?", (nid,))
            return self._row_to_telemetry(row) if row is not None else None

    def list_node_telemetry(
        self,
        *,
        max_age_s: float | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = _safe_finite_float(now, time.time()) if now is not None else time.time()
        with self._lock:
            if max_age_s is not None:
                cutoff = ts - max(0.0, float(max_age_s))
                rows = self._store.fetchall(
                    "SELECT * FROM mesh_node_telemetry WHERE updated_at >= ? ORDER BY updated_at DESC",
                    (cutoff,),
                )
            else:
                rows = self._store.fetchall("SELECT * FROM mesh_node_telemetry ORDER BY updated_at DESC")
            return [self._row_to_telemetry(r) for r in rows]

    def expire_stale_compute_leases(self, *, now: float | None = None) -> int:
        ts = _safe_finite_float(now, time.time()) if now is not None else time.time()
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                """
                UPDATE mesh_compute_leases
                SET status = 'expired', released_at = COALESCE(released_at, ?)
                WHERE status = 'active' AND expires_at <= ?
                """,
                (ts, ts),
            )
            return int(getattr(cur, "rowcount", 0) or 0)

    def acquire_compute_lease(
        self,
        *,
        node_id: str,
        owner_node_id: str,
        job_id: str,
        workspace_id: str = "default",
        cpu_cores_reserved: int = 0,
        ram_mb_reserved: int = 0,
        gpu_indices: tuple[int, ...] | list[int] = (),
        vram_gb_reserved: float = 0.0,
        exclusive_gpu: bool = False,
        ttl_s: float = 300.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        nid = str(node_id or "").strip()
        onid = str(owner_node_id or "").strip()
        jid = str(job_id or "").strip()
        ws = str(workspace_id or "default").strip() or "default"
        if not nid or not onid or not jid:
            raise ValueError("node_id, owner_node_id, and job_id are required")
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not math.isfinite(float(ttl_s)) or float(ttl_s) <= 0.0:
            raise ValueError("ttl_s must be a positive finite number")
        eff_ttl = max(1.0, min(86_400.0, float(ttl_s)))
        ts = _safe_finite_float(now, time.time()) if now is not None else time.time()
        req_cpu = max(0, _safe_int(cpu_cores_reserved, 0))
        req_ram = max(0, _safe_int(ram_mb_reserved, 0))
        req_vram = max(0.0, _safe_finite_float(vram_gb_reserved, 0.0))
        req_gpus = sorted({int(g) for g in gpu_indices if isinstance(g, int) and not isinstance(g, bool) and g >= 0})
        is_excl = bool(exclusive_gpu)
        lease_id = f"mlease_{secrets.token_urlsafe(12)}"

        with self._lock, self._store.transaction():
            if self._store.dialect == "postgres":
                self._store.fetchone(
                    "SELECT pg_advisory_xact_lock(hashtext(?))",
                    (f"mesh_lease:{nid}",),
                )
            self._store.execute(
                """
                UPDATE mesh_compute_leases
                SET status = 'expired', released_at = COALESCE(released_at, ?)
                WHERE node_id = ? AND status = 'active' AND expires_at <= ?
                """,
                (ts, nid, ts),
            )
            active_rows = self._store.fetchall(
                "SELECT * FROM mesh_compute_leases WHERE node_id = ? AND status = 'active'",
                (nid,),
            )
            active = [self._row_to_lease(r) for r in active_rows]

            excl_booked: set[int] = set()
            any_booked: set[int] = set()
            used_cpu = 0
            used_ram = 0
            used_vram = 0.0
            per_gpu_used_vram: dict[int, float] = {}
            for al in active:
                used_cpu += int(al.get("cpu_cores_reserved") or 0)
                used_ram += int(al.get("ram_mb_reserved") or 0)
                al_vram = float(al.get("vram_gb_reserved") or 0.0)
                used_vram += al_vram
                g_list = al.get("gpu_indices") or []
                any_booked.update(g_list)
                if al.get("exclusive_gpu"):
                    excl_booked.update(g_list)
                if g_list and al_vram > 0.0:
                    share = al_vram / float(len(g_list))
                    for gi in g_list:
                        per_gpu_used_vram[int(gi)] = per_gpu_used_vram.get(int(gi), 0.0) + share

            for gidx in req_gpus:
                if gidx in excl_booked:
                    raise ValueError(f"gpu_conflict: GPU {gidx} on {nid} is exclusively leased")
                if is_excl and gidx in any_booked:
                    raise ValueError(f"gpu_conflict: GPU {gidx} on {nid} already has an active lease")

            t_row = self._store.fetchone("SELECT * FROM mesh_node_telemetry WHERE node_id = ?", (nid,))
            if t_row is None:
                if req_cpu > 0 or req_ram > 0 or req_vram > 0.0 or req_gpus:
                    raise ValueError(f"telemetry_missing: no hardware telemetry registered for {nid}")
            else:
                tele = self._row_to_telemetry(t_row)
                if req_cpu > 0 and int(tele.get("cpu_cores") or 0) > 0:
                    free_cpu = int(tele.get("cpu_cores") or 0) - used_cpu
                    if free_cpu < req_cpu:
                        raise ValueError(f"cpu_conflict: {nid} free CPU {free_cpu} < {req_cpu}")
                if req_ram > 0 and int(tele.get("ram_total_mb") or 0) > 0:
                    free_ram = int(tele.get("ram_free_mb") or 0) - used_ram
                    if free_ram < req_ram:
                        raise ValueError(f"ram_conflict: {nid} free RAM {free_ram}MB < {req_ram}MB")
                if req_vram > 0.0 or req_gpus:
                    gpu_list = tele.get("gpu_devices") or []
                    if req_gpus:
                        by_idx = {int(g["index"]): float(g.get("vram_free_gb") or 0.0) for g in gpu_list}
                        per_gpu_req = (req_vram / float(len(req_gpus))) if req_vram > 0.0 else 0.0
                        for gidx in req_gpus:
                            if gidx not in by_idx:
                                raise ValueError(f"gpu_conflict: GPU {gidx} absent on {nid}")
                            g_free = by_idx[gidx] - per_gpu_used_vram.get(gidx, 0.0)
                            if per_gpu_req > 0.0 and (g_free + 1e-6) < per_gpu_req:
                                raise ValueError(
                                    f"vram_conflict: GPU {gidx} on {nid} free VRAM {g_free:.2f}GB < {per_gpu_req:.2f}GB"
                                )
                    total_vram = sum(float(g.get("vram_free_gb") or 0.0) for g in gpu_list)
                    if req_vram > 0.0 and (total_vram - used_vram) + 1e-6 < req_vram:
                        raise ValueError(f"vram_conflict: {nid} free VRAM {total_vram - used_vram:.2f}GB < {req_vram:.2f}GB")

            self._store.execute(
                """
                INSERT INTO mesh_compute_leases (
                    lease_id, node_id, owner_node_id, job_id, workspace_id,
                    cpu_cores_reserved, ram_mb_reserved, gpu_indices_json,
                    vram_gb_reserved, exclusive_gpu, status, expires_at,
                    heartbeat_at, created_at, released_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, NULL)
                """,
                (
                    lease_id,
                    nid,
                    onid,
                    jid,
                    ws,
                    req_cpu,
                    req_ram,
                    json.dumps(req_gpus, separators=(",", ":")),
                    req_vram,
                    int(is_excl),
                    ts + eff_ttl,
                    ts,
                    ts,
                ),
            )
            row = self._store.fetchone("SELECT * FROM mesh_compute_leases WHERE lease_id = ?", (lease_id,))
            assert row is not None
        use_changed()  # It runs out at a time of its own, in use or not.
        return self._row_to_lease(row)

    def heartbeat_compute_lease(
        self,
        lease_id: str,
        *,
        ttl_s: float = 300.0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        lid = str(lease_id or "").strip()
        if not lid:
            return None
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not math.isfinite(float(ttl_s)) or float(ttl_s) <= 0.0:
            raise ValueError("ttl_s must be a positive finite number")
        eff_ttl = max(1.0, min(86_400.0, float(ttl_s)))
        ts = _safe_finite_float(now, time.time()) if now is not None else time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mesh_compute_leases WHERE lease_id = ?", (lid,))
            if row is None or str(row["status"]) != "active" or float(row["expires_at"]) <= ts:
                return None
            self._store.execute(
                "UPDATE mesh_compute_leases SET heartbeat_at = ?, expires_at = ? WHERE lease_id = ? AND status = 'active'",
                (ts, ts + eff_ttl, lid),
            )
            fresh = self._store.fetchone("SELECT * FROM mesh_compute_leases WHERE lease_id = ?", (lid,))
            return self._row_to_lease(fresh) if fresh is not None else None

    def release_compute_lease(
        self,
        lease_id: str,
        *,
        reason: str = "released",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        lid = str(lease_id or "").strip()
        if not lid:
            return None
        st_name = "revoked" if reason == "revoked" else "expired" if reason == "expired" else "released"
        ts = _safe_finite_float(now, time.time()) if now is not None else time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mesh_compute_leases WHERE lease_id = ?", (lid,))
            if row is None:
                return None
            if str(row["status"]) == "active":
                self._store.execute(
                    "UPDATE mesh_compute_leases SET status = ?, released_at = COALESCE(released_at, ?) WHERE lease_id = ?",
                    (st_name, ts, lid),
                )
            fresh = self._store.fetchone("SELECT * FROM mesh_compute_leases WHERE lease_id = ?", (lid,))
            return self._row_to_lease(fresh) if fresh is not None else None

    def get_compute_lease(self, lease_id: str) -> dict[str, Any] | None:
        lid = str(lease_id or "").strip()
        if not lid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mesh_compute_leases WHERE lease_id = ?", (lid,))
            return self._row_to_lease(row) if row is not None else None

    def list_compute_leases(
        self,
        *,
        node_id: str | None = None,
        status: str | None = "active",
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if node_id:
            clauses.append("node_id = ?")
            params.append(str(node_id).strip())
        if status:
            clauses.append("status = ?")
            params.append(str(status).strip())
        if workspace_id:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM mesh_compute_leases {where} ORDER BY created_at DESC LIMIT 500",
                tuple(params),
            )
            return [self._row_to_lease(r) for r in rows]


_DEFAULT_STORE: MeshStateStore | None = None
ask_store(lambda: _DEFAULT_STORE)
_STORE_LOCK = threading.Lock()
_MESH_STORE_REGISTRY: weakref.WeakValueDictionary[str, MeshStateStore] = weakref.WeakValueDictionary()


def register_mesh_store(store: MeshStateStore) -> None:
    """Register an active store by its local ``node_id`` for in-process credential lookup."""
    nid = str(store.get_identity().node_id or "").strip()
    if nid:
        with _STORE_LOCK:
            _MESH_STORE_REGISTRY[nid] = store


def resolve_mesh_store_for_owner(owner_node_id: str | None = None) -> MeshStateStore | None:
    """Return the active store matching *owner_node_id* without creating empty DBs."""
    oid = str(owner_node_id or "").strip()
    with _STORE_LOCK:
        if oid:
            reg = _MESH_STORE_REGISTRY.get(oid)
            if reg is not None:
                return reg
        default = _DEFAULT_STORE
    if default is None:
        if not mesh_in_use():
            return None
        default = get_mesh_state_store()
    if oid and str(default.get_identity().node_id or "").strip() != oid:
        return None
    return default


def get_mesh_state_store() -> MeshStateStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = MeshStateStore()
            forget()
        return _DEFAULT_STORE


def reset_mesh_state_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        _MESH_STORE_REGISTRY.clear()
        if _DEFAULT_STORE is not None:
            try:
                _DEFAULT_STORE.close()
            finally:
                _DEFAULT_STORE = None
    forget()


__all__ = [
    "ALL_PEER_PERMISSIONS",
    "CRDTEntry",
    "DEFAULT_DELTA_PAGE_MAX_BYTES",
    "DEFAULT_PEER_PERMISSIONS",
    "OWNER_AUTHORITY_PERMISSION",
    "MESH_TOKEN_PREFIX",
    "MeshIdentity",
    "MeshPeer",
    "MeshStateStore",
    "get_mesh_state_store",
    "parse_delta_cursor",
    "register_mesh_store",
    "reset_mesh_state_store",
    "resolve_mesh_store_for_owner",
]
