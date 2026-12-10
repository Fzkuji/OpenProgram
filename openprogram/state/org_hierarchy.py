"""Enterprise Organization -> Workspace -> Project hierarchy, cascading policy & SCIM v2 store."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_ORG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS organizations (
    org_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    name TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    name TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scim_users (
    user_id TEXT PRIMARY KEY,
    user_name TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    external_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scim_groups (
    group_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT 'viewer',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scim_group_members (
    group_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
"""

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PERMISSION_RANK = {"read_only": 0, "workspace": 1, "full": 2}


def _validate_id(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not _SAFE_ID_RE.fullmatch(cleaned):
        raise ValueError(f"invalid {label}: {value!r}")
    return cleaned


@dataclass(frozen=True)
class PolicySpec:
    """Tenant policy fragment stored at Org, Workspace, or Project level."""

    model_allowlist: tuple[str, ...] | None = None
    spend_cap_usd: float | None = None
    egress_allowed_domains: tuple[str, ...] | None = None
    audit_retention_lock_days: int | None = None
    permission_preset: str | None = None
    data_residency_region: str | None = None
    allowed_regions: tuple[str, ...] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PolicySpec":
        if not data:
            return cls()
        raw_models = data.get("model_allowlist")
        models = tuple(str(m).strip() for m in raw_models if str(m).strip()) if raw_models is not None else None
        raw_domains = data.get("egress_allowed_domains")
        domains = tuple(str(d).strip().lower() for d in raw_domains if str(d).strip()) if raw_domains is not None else None
        raw_cap = data.get("spend_cap_usd")
        cap = float(raw_cap) if raw_cap is not None else None
        if cap is not None and cap < 0:
            raise ValueError("spend_cap_usd must be >= 0")
        raw_days = data.get("audit_retention_lock_days")
        days = int(raw_days) if raw_days is not None else None
        if days is not None and days < 0:
            raise ValueError("audit_retention_lock_days must be >= 0")
        raw_preset = data.get("permission_preset")
        preset = str(raw_preset).strip().lower() if raw_preset is not None else None
        raw_residency = data.get("data_residency_region")
        residency = (
            str(raw_residency).strip().lower()
            if isinstance(raw_residency, str) and raw_residency.strip()
            else None
        )
        raw_regs = data.get("allowed_regions")
        regions = (
            tuple(str(r).strip().lower() for r in raw_regs if str(r).strip())
            if raw_regs is not None
            else None
        )
        return cls(
            model_allowlist=models,
            spend_cap_usd=cap,
            egress_allowed_domains=domains,
            audit_retention_lock_days=days,
            permission_preset=preset,
            data_residency_region=residency,
            allowed_regions=regions,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_allowlist": list(self.model_allowlist) if self.model_allowlist is not None else None,
            "spend_cap_usd": self.spend_cap_usd,
            "egress_allowed_domains": list(self.egress_allowed_domains) if self.egress_allowed_domains is not None else None,
            "audit_retention_lock_days": self.audit_retention_lock_days,
            "permission_preset": self.permission_preset,
            "data_residency_region": self.data_residency_region,
            "allowed_regions": list(self.allowed_regions) if self.allowed_regions is not None else None,
        }


@dataclass(frozen=True)
class EffectivePolicy:
    """Resolved cascading Org -> Workspace -> Project policy."""

    org_id: str | None
    workspace_id: str | None
    project_id: str | None
    model_allowlist: tuple[str, ...] | None
    spend_cap_usd: float | None
    egress_allowed_domains: tuple[str, ...] | None
    audit_retention_lock_days: int | None
    permission_preset: str | None
    data_residency_region: str | None = None
    allowed_regions: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "model_allowlist": list(self.model_allowlist) if self.model_allowlist is not None else None,
            "spend_cap_usd": self.spend_cap_usd,
            "egress_allowed_domains": list(self.egress_allowed_domains) if self.egress_allowed_domains is not None else None,
            "audit_retention_lock_days": self.audit_retention_lock_days,
            "permission_preset": self.permission_preset,
            "data_residency_region": self.data_residency_region,
            "allowed_regions": list(self.allowed_regions) if self.allowed_regions is not None else None,
        }


@dataclass(frozen=True)
class Organization:
    org_id: str
    name: str
    policy: PolicySpec
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "name": self.name,
            "policy": self.policy.to_dict(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class Workspace:
    workspace_id: str
    org_id: str
    name: str
    policy: PolicySpec
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "org_id": self.org_id,
            "name": self.name,
            "policy": self.policy.to_dict(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class Project:
    project_id: str
    workspace_id: str
    name: str
    policy: PolicySpec
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "workspace_id": self.workspace_id,
            "name": self.name,
            "policy": self.policy.to_dict(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SCIMUser:
    user_id: str
    user_name: str
    display_name: str
    email: str
    active: bool
    external_id: str | None
    groups: tuple[str, ...]
    created_at: float
    updated_at: float

    def to_scim_dict(self) -> dict[str, Any]:
        return {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
            "id": self.user_id,
            "userName": self.user_name,
            "displayName": self.display_name,
            "emails": [{"value": self.email, "primary": True}] if self.email else [],
            "active": self.active,
            "externalId": self.external_id,
            "groups": [{"value": g} for g in self.groups],
        }


@dataclass(frozen=True)
class SCIMGroup:
    group_id: str
    display_name: str
    role: str
    member_ids: tuple[str, ...]
    created_at: float
    updated_at: float

    def to_scim_dict(self) -> dict[str, Any]:
        return {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
            "id": self.group_id,
            "displayName": self.display_name,
            "role": self.role,
            "members": [{"value": m} for m in self.member_ids],
        }


def _intersect_tuples(a: tuple[str, ...] | None, b: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if a is None:
        return b
    if b is None:
        return a
    b_set = set(b)
    return tuple(item for item in a if item in b_set)


def _restrictive_preset(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    if a in _PERMISSION_RANK and b in _PERMISSION_RANK:
        return a if _PERMISSION_RANK[a] <= _PERMISSION_RANK[b] else b
    return b


class OrgHierarchyStore:
    """WAL SQLite store for Organizations, Workspaces, Projects, Policies, and SCIM v2 directory."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        relational: RelationalStore | None = None,
    ) -> None:
        self._relational = relational
        self._lock = threading.Lock()
        if relational is not None:
            self.path = relational.db_path or Path("org_hierarchy.db")
            self._conn: Any = relational
            relational.apply_migrations(
                "org_hierarchy",
                [SchemaMigration(version=1, description="initial org hierarchy and SCIM tables", sql_sqlite=_ORG_SCHEMA_SQL)],
            )
            return
        self.path = Path(path) if path is not None else (get_state_dir() / "identity" / "org_hierarchy.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_ORG_SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _parse_policy(raw: str | None) -> PolicySpec:
        if not raw:
            return PolicySpec()
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = {}
        return PolicySpec.from_dict(obj if isinstance(obj, dict) else {})

    def create_org(self, org_id: str, name: str, *, policy: PolicySpec | dict[str, Any] | None = None) -> Organization:
        oid = _validate_id(org_id, "org_id")
        nm = str(name or "").strip()
        if not nm:
            raise ValueError("org name must be non-empty")
        pol = policy if isinstance(policy, PolicySpec) else PolicySpec.from_dict(policy)
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO organizations (org_id, name, policy_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (oid, nm, json.dumps(pol.to_dict()), now, now),
            )
        return Organization(org_id=oid, name=nm, policy=pol, created_at=now, updated_at=now)

    def get_org(self, org_id: str) -> Organization | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM organizations WHERE org_id = ?", (org_id,)).fetchone()
        if row is None:
            return None
        return Organization(
            org_id=str(row["org_id"]),
            name=str(row["name"]),
            policy=self._parse_policy(row["policy_json"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def list_orgs(self) -> list[Organization]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM organizations ORDER BY org_id").fetchall()
        return [
            Organization(
                org_id=str(r["org_id"]),
                name=str(r["name"]),
                policy=self._parse_policy(r["policy_json"]),
                created_at=float(r["created_at"]),
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    def update_org_policy(self, org_id: str, policy: PolicySpec | dict[str, Any]) -> Organization:
        pol = policy if isinstance(policy, PolicySpec) else PolicySpec.from_dict(policy)
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE organizations SET policy_json = ?, updated_at = ? WHERE org_id = ?",
                (json.dumps(pol.to_dict()), now, org_id),
            )
            if int(cur.rowcount or 0) == 0:
                raise KeyError(f"org not found: {org_id}")
        org = self.get_org(org_id)
        assert org is not None
        return org

    def create_workspace(
        self,
        workspace_id: str,
        org_id: str,
        name: str,
        *,
        policy: PolicySpec | dict[str, Any] | None = None,
    ) -> Workspace:
        wid = _validate_id(workspace_id, "workspace_id")
        oid = _validate_id(org_id, "org_id")
        nm = str(name or "").strip()
        if not nm:
            raise ValueError("workspace name must be non-empty")
        pol = policy if isinstance(policy, PolicySpec) else PolicySpec.from_dict(policy)
        now = time.time()
        with self._lock:
            if self._conn.execute("SELECT 1 FROM organizations WHERE org_id = ?", (oid,)).fetchone() is None:
                raise KeyError(f"org not found: {oid}")
            self._conn.execute(
                "INSERT INTO workspaces (workspace_id, org_id, name, policy_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (wid, oid, nm, json.dumps(pol.to_dict()), now, now),
            )
        return Workspace(workspace_id=wid, org_id=oid, name=nm, policy=pol, created_at=now, updated_at=now)

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        if row is None:
            return None
        return Workspace(
            workspace_id=str(row["workspace_id"]),
            org_id=str(row["org_id"]),
            name=str(row["name"]),
            policy=self._parse_policy(row["policy_json"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def list_workspaces(self, org_id: str | None = None) -> list[Workspace]:
        with self._lock:
            if org_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM workspaces WHERE org_id = ? ORDER BY workspace_id", (org_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM workspaces ORDER BY workspace_id").fetchall()
        return [
            Workspace(
                workspace_id=str(r["workspace_id"]),
                org_id=str(r["org_id"]),
                name=str(r["name"]),
                policy=self._parse_policy(r["policy_json"]),
                created_at=float(r["created_at"]),
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    def update_workspace_policy(self, workspace_id: str, policy: PolicySpec | dict[str, Any]) -> Workspace:
        pol = policy if isinstance(policy, PolicySpec) else PolicySpec.from_dict(policy)
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE workspaces SET policy_json = ?, updated_at = ? WHERE workspace_id = ?",
                (json.dumps(pol.to_dict()), now, workspace_id),
            )
            if int(cur.rowcount or 0) == 0:
                raise KeyError(f"workspace not found: {workspace_id}")
        ws = self.get_workspace(workspace_id)
        assert ws is not None
        return ws

    def create_project(
        self,
        project_id: str,
        workspace_id: str,
        name: str,
        *,
        policy: PolicySpec | dict[str, Any] | None = None,
    ) -> Project:
        pid = _validate_id(project_id, "project_id")
        wid = _validate_id(workspace_id, "workspace_id")
        nm = str(name or "").strip()
        if not nm:
            raise ValueError("project name must be non-empty")
        pol = policy if isinstance(policy, PolicySpec) else PolicySpec.from_dict(policy)
        now = time.time()
        with self._lock:
            if self._conn.execute("SELECT 1 FROM workspaces WHERE workspace_id = ?", (wid,)).fetchone() is None:
                raise KeyError(f"workspace not found: {wid}")
            self._conn.execute(
                "INSERT INTO projects (project_id, workspace_id, name, policy_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (pid, wid, nm, json.dumps(pol.to_dict()), now, now),
            )
        return Project(project_id=pid, workspace_id=wid, name=nm, policy=pol, created_at=now, updated_at=now)

    def get_project(self, project_id: str) -> Project | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        if row is None:
            return None
        return Project(
            project_id=str(row["project_id"]),
            workspace_id=str(row["workspace_id"]),
            name=str(row["name"]),
            policy=self._parse_policy(row["policy_json"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def list_projects(self, workspace_id: str | None = None) -> list[Project]:
        with self._lock:
            if workspace_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM projects WHERE workspace_id = ? ORDER BY project_id", (workspace_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM projects ORDER BY project_id").fetchall()
        return [
            Project(
                project_id=str(r["project_id"]),
                workspace_id=str(r["workspace_id"]),
                name=str(r["name"]),
                policy=self._parse_policy(r["policy_json"]),
                created_at=float(r["created_at"]),
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    def update_project_policy(self, project_id: str, policy: PolicySpec | dict[str, Any]) -> Project:
        pol = policy if isinstance(policy, PolicySpec) else PolicySpec.from_dict(policy)
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE projects SET policy_json = ?, updated_at = ? WHERE project_id = ?",
                (json.dumps(pol.to_dict()), now, project_id),
            )
            if int(cur.rowcount or 0) == 0:
                raise KeyError(f"project not found: {project_id}")
        proj = self.get_project(project_id)
        assert proj is not None
        return proj

    def resolve_policy(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
        project_id: str | None = None,
    ) -> EffectivePolicy:
        """Resolve cascading Org -> Workspace -> Project restrictive policy."""
        proj = self.get_project(project_id) if project_id else None
        if proj is not None and workspace_id and proj.workspace_id != workspace_id:
            raise ValueError(
                f"project {project_id!r} belongs to workspace {proj.workspace_id!r}, not {workspace_id!r}"
            )
        eff_ws_id = workspace_id or (proj.workspace_id if proj is not None else None)
        ws = self.get_workspace(eff_ws_id) if eff_ws_id else None
        if ws is not None and org_id and ws.org_id != org_id:
            raise ValueError(
                f"workspace {eff_ws_id!r} belongs to org {ws.org_id!r}, not {org_id!r}"
            )
        eff_org_id = org_id or (ws.org_id if ws is not None else None)
        org = self.get_org(eff_org_id) if eff_org_id else None

        models: tuple[str, ...] | None = None
        cap: float | None = None
        domains: tuple[str, ...] | None = None
        lock_days: int | None = None
        preset: str | None = None
        residency: str | None = None
        regions: tuple[str, ...] | None = None
        for spec in (
            org.policy if org is not None else None,
            ws.policy if ws is not None else None,
            proj.policy if proj is not None else None,
        ):
            if spec is None:
                continue
            models = _intersect_tuples(models, spec.model_allowlist)
            domains = _intersect_tuples(domains, spec.egress_allowed_domains)
            regions = _intersect_tuples(regions, spec.allowed_regions)
            if spec.data_residency_region is not None:
                regions = _intersect_tuples(regions, (spec.data_residency_region,))
                if regions is not None and spec.data_residency_region in regions:
                    residency = spec.data_residency_region
                elif regions is not None and not regions:
                    residency = None
            elif regions is not None and residency is not None and residency not in regions:
                residency = None
            if spec.spend_cap_usd is not None:
                cap = spec.spend_cap_usd if cap is None else min(cap, spec.spend_cap_usd)
            if spec.audit_retention_lock_days is not None:
                lock_days = (
                    spec.audit_retention_lock_days
                    if lock_days is None
                    else max(lock_days, spec.audit_retention_lock_days)
                )
            preset = _restrictive_preset(preset, spec.permission_preset)

        return EffectivePolicy(
            org_id=eff_org_id,
            workspace_id=eff_ws_id,
            project_id=project_id,
            model_allowlist=models,
            spend_cap_usd=cap,
            egress_allowed_domains=domains,
            audit_retention_lock_days=lock_days,
            permission_preset=preset,
            data_residency_region=residency,
            allowed_regions=regions,
        )

    # ---- SCIM v2 Directory -------------------------------------------------

    def create_scim_user(
        self,
        user_id: str,
        user_name: str,
        *,
        display_name: str = "",
        email: str = "",
        active: bool = True,
        external_id: str | None = None,
    ) -> SCIMUser:
        uid = _validate_id(user_id, "user_id")
        uname = str(user_name or "").strip()
        if not uname:
            raise ValueError("userName must be non-empty")
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO scim_users (user_id, user_name, display_name, email, active, external_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, uname, str(display_name or uname), str(email or ""), int(bool(active)), external_id, now, now),
            )
        user = self.get_scim_user(uid)
        assert user is not None
        return user

    def get_scim_user(self, user_id: str) -> SCIMUser | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scim_users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                return None
            grp_rows = self._conn.execute(
                "SELECT group_id FROM scim_group_members WHERE user_id = ? ORDER BY group_id", (user_id,)
            ).fetchall()
        return SCIMUser(
            user_id=str(row["user_id"]),
            user_name=str(row["user_name"]),
            display_name=str(row["display_name"]),
            email=str(row["email"]),
            active=bool(row["active"]),
            external_id=row["external_id"],
            groups=tuple(str(g["group_id"]) for g in grp_rows),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def list_scim_users(self) -> list[SCIMUser]:
        with self._lock:
            rows = self._conn.execute("SELECT user_id FROM scim_users ORDER BY user_id").fetchall()
        return [u for u in (self.get_scim_user(str(r["user_id"])) for r in rows) if u is not None]

    def update_scim_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        email: str | None = None,
        active: bool | None = None,
    ) -> SCIMUser:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM scim_users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                raise KeyError(f"SCIM user not found: {user_id}")
            self._conn.execute(
                "UPDATE scim_users SET display_name = ?, email = ?, active = ?, updated_at = ? WHERE user_id = ?",
                (
                    str(display_name if display_name is not None else row["display_name"]),
                    str(email if email is not None else row["email"]),
                    int(bool(active if active is not None else row["active"])),
                    now,
                    user_id,
                ),
            )
        user = self.get_scim_user(user_id)
        assert user is not None
        return user

    def delete_scim_user(self, user_id: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM scim_group_members WHERE user_id = ?", (user_id,))
            cur = self._conn.execute("DELETE FROM scim_users WHERE user_id = ?", (user_id,))
            return int(cur.rowcount or 0) > 0

    def create_scim_group(
        self,
        group_id: str,
        display_name: str,
        *,
        role: str = "viewer",
        member_ids: tuple[str, ...] | list[str] = (),
    ) -> SCIMGroup:
        gid = _validate_id(group_id, "group_id")
        dname = str(display_name or "").strip()
        if not dname:
            raise ValueError("displayName must be non-empty")
        from openprogram.state.authority import RBAC_ROLES

        norm_role = str(role or "viewer").strip().lower()
        if norm_role not in RBAC_ROLES:
            raise ValueError(f"unsupported role: {role!r}")
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO scim_groups (group_id, display_name, role, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (gid, dname, norm_role, now, now),
            )
            for uid in member_ids:
                self._conn.execute(
                    "INSERT OR IGNORE INTO scim_group_members (group_id, user_id) VALUES (?, ?)",
                    (gid, str(uid).strip()),
                )
        grp = self.get_scim_group(gid)
        assert grp is not None
        return grp

    def get_scim_group(self, group_id: str) -> SCIMGroup | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM scim_groups WHERE group_id = ?", (group_id,)).fetchone()
            if row is None:
                return None
            mem_rows = self._conn.execute(
                "SELECT user_id FROM scim_group_members WHERE group_id = ? ORDER BY user_id", (group_id,)
            ).fetchall()
        return SCIMGroup(
            group_id=str(row["group_id"]),
            display_name=str(row["display_name"]),
            role=str(row["role"]),
            member_ids=tuple(str(m["user_id"]) for m in mem_rows),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def list_scim_groups(self) -> list[SCIMGroup]:
        with self._lock:
            rows = self._conn.execute("SELECT group_id FROM scim_groups ORDER BY group_id").fetchall()
        return [g for g in (self.get_scim_group(str(r["group_id"])) for r in rows) if g is not None]

    def update_scim_group(
        self,
        group_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        member_ids: tuple[str, ...] | list[str] | None = None,
    ) -> SCIMGroup:
        from openprogram.state.authority import RBAC_ROLES

        if role is not None and str(role).strip().lower() not in RBAC_ROLES:
            raise ValueError(f"unsupported role: {role!r}")
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM scim_groups WHERE group_id = ?", (group_id,)).fetchone()
            if row is None:
                raise KeyError(f"SCIM group not found: {group_id}")
            self._conn.execute(
                "UPDATE scim_groups SET display_name = ?, role = ?, updated_at = ? WHERE group_id = ?",
                (
                    str(display_name if display_name is not None else row["display_name"]),
                    str(role if role is not None else row["role"]).strip().lower(),
                    now,
                    group_id,
                ),
            )
            if member_ids is not None:
                self._conn.execute("DELETE FROM scim_group_members WHERE group_id = ?", (group_id,))
                for uid in member_ids:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO scim_group_members (group_id, user_id) VALUES (?, ?)",
                        (group_id, str(uid).strip()),
                    )
        grp = self.get_scim_group(group_id)
        assert grp is not None
        return grp

    def delete_scim_group(self, group_id: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM scim_group_members WHERE group_id = ?", (group_id,))
            cur = self._conn.execute("DELETE FROM scim_groups WHERE group_id = ?", (group_id,))
            return int(cur.rowcount or 0) > 0

    def resolve_scim_user_groups(
        self,
        *identifiers: str | None,
        user_id: str | None = None,
        external_id: str | None = None,
        user_name: str | None = None,
        email: str | None = None,
        org_id: str | None = None,
    ) -> tuple[str, ...]:
        """Resolve deduplicated SCIM group IDs & display names via exact column matching."""
        predicates: list[str] = []
        params: list[str] = []
        if isinstance(user_id, str) and user_id.strip():
            predicates.append("LOWER(u.user_id) = ?")
            params.append(user_id.strip().lower())
        if isinstance(external_id, str) and external_id.strip():
            predicates.append("LOWER(COALESCE(u.external_id, '')) = ?")
            params.append(external_id.strip().lower())
        if isinstance(user_name, str) and user_name.strip():
            predicates.append("LOWER(u.user_name) = ?")
            params.append(user_name.strip().lower())
        if isinstance(email, str) and email.strip():
            predicates.append("LOWER(u.email) = ?")
            params.append(email.strip().lower())
        cleaned = sorted({str(x).strip().lower() for x in identifiers if isinstance(x, str) and x.strip()})
        if cleaned:
            placeholders = ",".join("?" for _ in cleaned)
            predicates.append(f"LOWER(u.user_id) IN ({placeholders})")
            params.extend(cleaned)
            predicates.append(f"LOWER(COALESCE(u.external_id, '')) IN ({placeholders})")
            params.extend(cleaned)
        if not predicates:
            return ()
        _ = org_id  # reserved for future per-org SCIM table partitioning
        sql = (
            "SELECT DISTINCT g.group_id, g.display_name "
            "FROM scim_users u "
            "JOIN scim_group_members gm ON gm.user_id = u.user_id "
            "JOIN scim_groups g ON g.group_id = gm.group_id "
            f"WHERE u.active = 1 AND ({' OR '.join(predicates)}) "
            "ORDER BY g.display_name ASC, g.group_id ASC"
        )
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        out: list[str] = []
        seen: set[str] = set()
        for r in rows:
            for col in ("display_name", "group_id"):
                val = str(r[col] or "").strip()
                if val and len(val) <= 128 and val not in seen:
                    seen.add(val)
                    out.append(val)
                    if len(out) >= 128:
                        return tuple(out)
        return tuple(out)


_HIER_LOCK = threading.Lock()
_DEFAULT_HIERARCHY: OrgHierarchyStore | None = None


def workspace_belongs_to_org(workspace_id: str | None, org_id: str | None) -> bool:
    """Return True if ``workspace_id`` exists and belongs to ``org_id``."""
    ws_id = str(workspace_id or "").strip()
    o_id = str(org_id or "").strip()
    if not ws_id or not o_id:
        return False
    try:
        ws = get_org_hierarchy_store().get_workspace(ws_id)
        return ws is not None and ws.org_id == o_id
    except Exception:
        return False


def get_org_hierarchy_store() -> OrgHierarchyStore:
    global _DEFAULT_HIERARCHY
    with _HIER_LOCK:
        if _DEFAULT_HIERARCHY is None:
            default_path = get_state_dir() / "identity" / "org_hierarchy.db"
            if configured_relational_dialect() == "postgres":
                _DEFAULT_HIERARCHY = OrgHierarchyStore(
                    relational=open_relational_store("org_hierarchy", default_path)
                )
            else:
                _DEFAULT_HIERARCHY = OrgHierarchyStore(default_path)
        return _DEFAULT_HIERARCHY


def reset_org_hierarchy_store() -> None:
    global _DEFAULT_HIERARCHY
    with _HIER_LOCK:
        st = _DEFAULT_HIERARCHY
        _DEFAULT_HIERARCHY = None
    if st is not None:
        st.close()


_ = asdict  # keep imported helper referenced cleanly


__all__ = [
    "EffectivePolicy",
    "OrgHierarchyStore",
    "Organization",
    "PolicySpec",
    "Project",
    "SCIMGroup",
    "SCIMUser",
    "Workspace",
    "get_org_hierarchy_store",
    "reset_org_hierarchy_store",
    "workspace_belongs_to_org",
]
