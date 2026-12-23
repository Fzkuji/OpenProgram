"""Declarative ABAC Policy-as-Code rule engine with Postgres/SQLite persistence."""
from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass
import fnmatch
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Literal, Mapping

from openprogram.host._platform.filesystem import drive_path, plain_path, resolved_path
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

ABACEffect = Literal["allow", "deny", "require_approval"]
_VALID_EFFECTS = frozenset({"allow", "deny", "require_approval"})
_EFFECT_RANK: dict[str, int] = {
    "deny": 3,
    "require_approval": 2,
    "allow": 1,
    "abstain": 0,
}

_ABAC_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create abac_policies table",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS abac_policies (
                policy_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                org_id TEXT,
                name TEXT NOT NULL,
                effect TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 100,
                enabled INTEGER NOT NULL DEFAULT 1,
                conditions_json TEXT NOT NULL,
                reason TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_abac_policies_ws_pri
                ON abac_policies(workspace_id, enabled, priority DESC);
        """,
    ),
)


@dataclass(frozen=True)
class ABACRule:
    """One persisted declarative ABAC policy rule."""

    policy_id: str
    workspace_id: str
    org_id: str | None
    name: str
    effect: ABACEffect
    priority: int
    enabled: bool
    conditions: dict[str, Any]
    reason: str | None
    version: int
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ABACDecision:
    """Deterministic result from evaluating ABAC rules against an access tuple."""

    effect: Literal["allow", "deny", "require_approval", "abstain"]
    matched_rule_id: str | None
    matched_rule_name: str | None
    reason: str
    evaluated_count: int
    matched_rules: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect": self.effect,
            "matched_rule_id": self.matched_rule_id,
            "matched_rule_name": self.matched_rule_name,
            "reason": self.reason,
            "evaluated_count": self.evaluated_count,
            "matched_rules": list(self.matched_rules),
        }


_MISSING = object()


def _lookup_attr(ctx: Mapping[str, Any], path: str) -> Any:
    """Resolve dotted attribute lookup like ``actor.role`` or ``resource.memory_mb`` safely."""
    cur: Any = ctx
    for part in str(path or "").split("."):
        if not part:
            return _MISSING
        if isinstance(cur, Mapping):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        else:
            return _MISSING
    return cur


def _strict_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def _in_seq(actual: Any, seq: Any) -> bool:
    if not isinstance(seq, (list, tuple, set, frozenset)):
        return False
    return any(_strict_equal(actual, item) for item in seq)


def _eval_leaf(actual: Any, spec: Any) -> bool:
    """Evaluate one attribute predicate (scalar equality or operator dict)."""
    if not isinstance(spec, Mapping):
        if actual is _MISSING:
            return False
        return _strict_equal(actual, spec)

    for op, expected in spec.items():
        if op == "exists":
            present = actual is not _MISSING and actual is not None
            if bool(expected) != present:
                return False
            continue
        if actual is _MISSING:
            return False
        if op == "eq":
            if not _strict_equal(actual, expected):
                return False
        elif op == "neq":
            if _strict_equal(actual, expected):
                return False
        elif op == "in":
            if not _in_seq(actual, expected):
                return False
        elif op == "not_in":
            if not isinstance(expected, (list, tuple, set, frozenset)) or _in_seq(actual, expected):
                return False
        elif op == "prefix":
            if not isinstance(actual, str) or not isinstance(expected, str) or not actual.startswith(expected):
                return False
        elif op == "glob":
            if not isinstance(actual, str) or not isinstance(expected, str) or not fnmatch.fnmatchcase(actual, expected):
                return False
        elif op in {"gt", "gte", "lt", "lte"}:
            if isinstance(actual, bool) or isinstance(expected, bool):
                return False
            try:
                lhs = float(actual)
                rhs = float(expected)
            except (TypeError, ValueError):
                return False
            if not (math.isfinite(lhs) and math.isfinite(rhs)):
                return False
            if op == "gt" and not (lhs > rhs):
                return False
            if op == "gte" and not (lhs >= rhs):
                return False
            if op == "lt" and not (lhs < rhs):
                return False
            if op == "lte" and not (lhs <= rhs):
                return False
        elif op == "contains":
            if isinstance(actual, (list, tuple, set, frozenset)):
                if not _in_seq(expected, actual):
                    return False
            elif isinstance(actual, str) and isinstance(expected, str):
                if expected not in actual:
                    return False
            else:
                return False
        elif op == "not_contains":
            if isinstance(actual, (list, tuple, set, frozenset)):
                if _in_seq(expected, actual):
                    return False
            elif isinstance(actual, str) and isinstance(expected, str):
                if expected in actual:
                    return False
            else:
                return False
        elif op == "intersects":
            if not isinstance(actual, (list, tuple, set, frozenset)) or not isinstance(
                expected, (list, tuple, set, frozenset)
            ):
                return False
            if not any(_in_seq(item, actual) for item in expected):
                return False
        elif op == "subset_of":
            if not isinstance(actual, (list, tuple, set, frozenset)) or not isinstance(
                expected, (list, tuple, set, frozenset)
            ):
                return False
            if not all(_in_seq(item, expected) for item in actual):
                return False
        else:
            # Unknown operator fails closed (does not match allow, and warns only in debug)
            return False
    return True


#: Tool arguments that hold a path. Windows opens one file by many spellings.
_PATH_ATTRIBUTE = re.compile(r"resource\.args\.(?:path|paths|file|file_path|target_file|notebook_path|workdir|cwd)")
_PATH_OPS = frozenset({"eq", "in", "prefix", "glob", "contains", "intersects", "subset_of"})
_PATH_NOT_OPS = frozenset({"neq", "not_in", "not_contains"})


def _one_spelling(value: Any, op: str = "eq", *, follow: bool = True) -> Any:
    r"""``value`` as the one spelling a Windows path is compared in; a list item by item.

    ``C:/x``, ``c:\X``, ``/c/x``, ``\\localhost\C$\x``, ``\x`` on the current
    drive and a path through a link of a folder all become the same text;
    without ``follow`` links keep their names. Of a ``prefix`` or a ``glob``
    only the folders in front of the last or first unfinished name are read
    this way. A relative path, and the text ``contains`` looks for, keep their
    words.
    """
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_one_spelling(item, op, follow=follow) for item in value]
    if not isinstance(value, str):
        return value
    path = value if op == "contains" else drive_path(plain_path(value))
    wildcard = re.search(r"[*?\[]", path) if op == "glob" else None
    head, rest = (path[:wildcard.start()], path[wildcard.start():]) if wildcard else (path, "")
    if op != "contains" and re.match(r"(?:[A-Za-z]:)?[\\/]", head):
        absolute = resolved_path if follow else os.path.abspath
        if op in ("prefix", "glob"):
            folder, name = os.path.split(head)
            head = os.path.join(absolute(folder), name)
        else:
            folder, name = os.path.split(absolute(head))
            # ``x.txt:stream`` is part of the file ``x.txt``.
            head = os.path.join(folder, name.split(":", 1)[0])
    return (head + rest).replace("\\", "/").casefold()


def _names_folder_of(expected: Any, op: str, path: Any) -> bool:
    """Whether a ``prefix`` or ``glob`` that ends at a whole folder name holds for ``path``.

    The name may be a link to a folder: ``C:\\link`` and ``C:\\link*`` hold for what
    is in it by its own path too.
    """
    if not isinstance(expected, str) or not isinstance(path, str):
        return False
    folder, star, rest = expected.partition("*") if op == "glob" else (expected, "", "")
    if not re.match(r"(?:/|\\|[A-Za-z]:[\\/]).", folder) or re.search(r"[?\[]", folder):
        return False
    named = _one_spelling(folder).rstrip("/") + "/" + star + rest.replace("\\", "/").casefold()
    return any(_eval_leaf(_one_spelling(path) + end, {op: named}) for end in ("", "/"))


def _remote_spelling(value: Any) -> Any:
    """``value`` as written on another machine: only a drive path has several spellings there."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_remote_spelling(item) for item in value]
    if isinstance(value, str) and re.match(r"[A-Za-z]:[\\/]|\\\\", value):
        return value.replace("\\", "/").casefold()
    return value


def _eval_path_leaf(actual: Any, spec: Any, *, remote: bool = False) -> bool:
    """:func:`_eval_leaf` for a path on Windows, where a policy holds for every spelling of a file.

    A ``remote`` path names a file of another machine, so nothing on this one is looked up for it.
    """
    if actual is _MISSING:
        return _eval_leaf(actual, spec)
    for op, expected in (spec if isinstance(spec, Mapping) else {"eq": spec}).items():
        met = _eval_leaf(actual, {op: expected})
        # What one spelling meets is met; what one spelling breaks is broken.
        if remote and op in _PATH_OPS | _PATH_NOT_OPS:
            read = _eval_leaf(_remote_spelling(actual), {op: _remote_spelling(expected)})
            met = met or read if op in _PATH_OPS else met and read
        elif op in _PATH_OPS | _PATH_NOT_OPS:
            read_as = op.removeprefix("not_")
            if read_as == "contains" and not isinstance(actual, str):
                read_as = "eq"  # A whole path in a list of them.
            for follow in (True, False):
                if met is (op in _PATH_OPS):
                    break
                met = _eval_leaf(_one_spelling(actual, follow=follow),
                                 {op: _one_spelling(expected, read_as, follow=follow)})
            if not met and op in ("prefix", "glob"):
                met = _names_folder_of(expected, op, actual)
        if not met:
            return False
    return True


def evaluate_conditions(conditions: Any, ctx: Mapping[str, Any]) -> bool:
    """Safely evaluate declarative JSON condition trees against ``ctx`` without eval/exec."""
    if not isinstance(conditions, Mapping) or not conditions:
        return True
    for key, val in conditions.items():
        if key == "all_of":
            if not isinstance(val, list) or not all(evaluate_conditions(sub, ctx) for sub in val):
                return False
        elif key == "any_of":
            if not isinstance(val, list) or not any(evaluate_conditions(sub, ctx) for sub in val):
                return False
        elif key == "not":
            if evaluate_conditions(val, ctx):
                return False
        else:
            actual = _lookup_attr(ctx, key)
            on_windows = os.name == "nt" and _PATH_ATTRIBUTE.fullmatch(str(key))
            if on_windows:
                met = _eval_path_leaf(actual, val, remote=_lookup_attr(ctx, "context.remote_files") is True)
            else:
                met = _eval_leaf(actual, val)
            if not met:
                return False
    return True


_ALLOWED_OPS = frozenset({
    "eq", "neq", "in", "not_in", "prefix", "glob", "gt", "gte", "lt", "lte", "exists",
    "contains", "not_contains", "intersects", "subset_of",
})
_MAX_COND_CLAUSES = 128
_MAX_IN_ITEMS = 256
_MAX_GLOB_WILDCARDS = 8


def _validate_conditions(conditions: Any) -> dict[str, Any]:
    if conditions is None:
        return {}
    if not isinstance(conditions, Mapping):
        raise ValueError("conditions must be a JSON object")
    counter = [0]
    _check_condition_node(conditions, depth=0, counter=counter)
    return dict(conditions)


def _check_condition_node(node: Any, *, depth: int, counter: list[int]) -> None:
    if depth > 8:
        raise ValueError("conditions nesting exceeds max depth (8)")
    if not isinstance(node, Mapping):
        raise ValueError("each condition clause must be a JSON object")
    for k, v in node.items():
        counter[0] += 1
        if counter[0] > _MAX_COND_CLAUSES:
            raise ValueError(f"conditions exceed max clause count ({_MAX_COND_CLAUSES})")
        ks = str(k)
        if ks in {"all_of", "any_of"}:
            if not isinstance(v, list):
                raise ValueError(f"{ks} must be a list of condition objects")
            for sub in v:
                _check_condition_node(sub, depth=depth + 1, counter=counter)
        elif ks == "not":
            _check_condition_node(v, depth=depth + 1, counter=counter)
        elif isinstance(v, Mapping):
            unknown = set(v.keys()) - _ALLOWED_OPS
            if unknown:
                raise ValueError(f"unsupported condition operator(s) on {ks!r}: {', '.join(sorted(unknown))}")
            for op_name, op_val in v.items():
                if op_name in {"in", "not_in", "intersects", "subset_of"}:
                    if not isinstance(op_val, (list, tuple, set, frozenset)):
                        raise ValueError(f"{op_name} value must be a list")
                    if len(op_val) > _MAX_IN_ITEMS:
                        raise ValueError(f"{op_name} list exceeds max length ({_MAX_IN_ITEMS})")
                elif op_name == "glob":
                    if not isinstance(op_val, str):
                        raise ValueError("glob value must be a string")
                    wc = op_val.count("*") + op_val.count("?")
                    if wc > _MAX_GLOB_WILDCARDS:
                        raise ValueError(f"glob pattern exceeds max wildcards ({_MAX_GLOB_WILDCARDS})")
                elif op_name in {"gt", "gte", "lt", "lte"}:
                    if isinstance(op_val, bool):
                        raise ValueError(f"{op_name} threshold must be numeric, not bool")
                    try:
                        fval = float(op_val)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"{op_name} threshold must be numeric") from exc
                    if not math.isfinite(fval):
                        raise ValueError(f"{op_name} threshold must be finite")


class ABACPolicyEngine:
    """RelationalStore-backed declarative ABAC policy registry and evaluator."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        store: RelationalStore | None = None,
        persist: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._db_path_override = Path(db_path) if db_path is not None else None
        self._store: RelationalStore | None = store
        self._persist = bool(persist)
        self._rules_cache: list[ABACRule] | None = None
        self._cache_loaded_at: float = 0.0
        self._cache_version: str | None = None
        self._cache_ttl_s: float = 1.0
        self._pubsub_seq: int = 0
        self._pubsub_drain_lock = threading.Lock()
        if self._store is not None:
            self._store.apply_migrations("abac_policies", _ABAC_MIGRATIONS)

    def _default_db_path(self) -> Path:
        if self._db_path_override is not None:
            return self._db_path_override
        from openprogram.state.paths import get_state_dir

        return get_state_dir() / "audit" / "abac_policies.sqlite"

    def _ensure_store(self, *, create_if_missing: bool) -> RelationalStore | None:
        with self._lock:
            if self._store is not None:
                return self._store
            if not self._persist:
                return None
            resolved = self._default_db_path()
            if (
                not create_if_missing
                and not resolved.exists()
                and configured_relational_dialect() != "postgres"
            ):
                return None
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._store = open_relational_store("abac_policies", resolved)
            self._store.apply_migrations("abac_policies", _ABAC_MIGRATIONS)
            return self._store

    @staticmethod
    def _row_to_rule(row: Mapping[str, Any]) -> ABACRule:
        raw_cond = row.get("conditions_json") or "{}"
        try:
            cond = json.loads(raw_cond) if isinstance(raw_cond, str) else dict(raw_cond)
        except (TypeError, ValueError):
            cond = {}
        return ABACRule(
            policy_id=str(row["policy_id"]),
            workspace_id=str(row["workspace_id"]),
            org_id=str(row["org_id"]) if row.get("org_id") else None,
            name=str(row["name"]),
            effect=str(row["effect"]),  # type: ignore[arg-type]
            priority=int(row.get("priority", 100)),
            enabled=bool(row.get("enabled", 1)),
            conditions=cond if isinstance(cond, dict) else {},
            reason=str(row["reason"]) if row.get("reason") else None,
            version=int(row.get("version", 1)),
            created_at=float(row.get("created_at", 0.0)),
            updated_at=float(row.get("updated_at", 0.0)),
        )

    @staticmethod
    def _remote_policy_version() -> str | None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return None
            raw = get_state_backend_adapter().get("abac_policies", "version")
            return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else (str(raw) if raw is not None else "0")
        except Exception:
            return None

    @staticmethod
    def _bump_policy_version() -> None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return
            ver = secrets.token_hex(8)
            adapter = get_state_backend_adapter()
            adapter.set("abac_policies", "version", ver.encode("utf-8"))
            adapter.publish("abac:invalidate", ver)
        except Exception:
            _log.debug("failed bumping abac policy version", exc_info=True)

    @staticmethod
    def _audit_event(
        action: str,
        *,
        outcome: str,
        actor_principal: str | None = None,
        workspace_id: str | None = None,
        resource: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            from openprogram.state.audit_chain import get_audit_chain_store

            get_audit_chain_store().append(
                category="abac",
                action=action,
                outcome=outcome,
                actor_principal=actor_principal,
                workspace_id=workspace_id,
                resource=resource,
                metadata=metadata,
            )
        except Exception:
            _log.debug("failed recording ABAC audit event %s", action, exc_info=True)

    @staticmethod
    def _resolve_workspace_org(workspace_id: str) -> str | None:
        if not workspace_id or workspace_id in {"default", "*"}:
            return None
        try:
            from openprogram.state import org_hierarchy as oh_mod
            from openprogram.state.paths import get_state_dir

            if (
                oh_mod._DEFAULT_HIERARCHY is None
                and configured_relational_dialect() != "postgres"
                and not (get_state_dir() / "identity" / "org_hierarchy.db").exists()
            ):
                return None
            ws_rec = oh_mod.get_org_hierarchy_store().get_workspace(workspace_id)
            return str(ws_rec.org_id) if ws_rec is not None and ws_rec.org_id else None
        except Exception:
            return None

    def _load_rules_cached(self) -> list[ABACRule]:
        now = time.monotonic()
        remote_ver = self._remote_policy_version()
        pubsub_invalidated = False
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                adapter = get_state_backend_adapter()
                with self._pubsub_drain_lock:
                    for _ in range(64):
                        events = adapter.replay_since("abac:invalidate", self._pubsub_seq, limit=32)
                        if not events:
                            break
                        last_seq = int(events[-1][0])
                        if last_seq <= self._pubsub_seq:
                            break
                        self._pubsub_seq = last_seq
                        pubsub_invalidated = True
                        if len(events) < 32:
                            break
        with self._lock:
            version_match = (not pubsub_invalidated) and ((remote_ver is None) or (self._cache_version == remote_ver))
            if (
                version_match
                and self._rules_cache is not None
                and (now - self._cache_loaded_at) < self._cache_ttl_s
            ):
                return list(self._rules_cache)
        store = self._ensure_store(create_if_missing=False)
        if store is None:
            with self._lock:
                self._rules_cache = []
                self._cache_loaded_at = now
                self._cache_version = remote_ver
            return []
        rows = store.fetchall(
            "SELECT * FROM abac_policies ORDER BY priority DESC, policy_id ASC"
        )
        rules = [self._row_to_rule(r) for r in rows]
        with self._lock:
            self._rules_cache = rules
            self._cache_loaded_at = now
            self._cache_version = remote_ver
        return list(rules)

    def has_active_policies(self) -> bool:
        """Fast check whether any enabled ABAC rules exist (avoids overhead when empty)."""
        return any(r.enabled for r in self._load_rules_cached())

    def upsert_policy(
        self,
        *,
        policy_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        name: str,
        effect: str,
        conditions: Mapping[str, Any] | None = None,
        priority: int = 100,
        enabled: bool = True,
        reason: str | None = None,
    ) -> dict[str, Any]:
        eff = str(effect or "").strip().lower()
        if eff not in _VALID_EFFECTS:
            raise ValueError(f"effect must be one of {sorted(_VALID_EFFECTS)}")
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("name must not be empty")
        ws = str(workspace_id or "default").strip() or "default"
        cond_dict = _validate_conditions(conditions)
        pid = str(policy_id or f"pol-{secrets.token_hex(8)}").strip()
        now = time.time()

        store = self._ensure_store(create_if_missing=True)
        if store is None:
            raise RuntimeError("ABAC policy store unavailable")

        with self._lock, store.transaction():
            existing = store.fetchone(
                "SELECT policy_id, workspace_id, org_id, version, created_at FROM abac_policies WHERE policy_id = ?",
                (pid,),
            )
            if existing is not None:
                ex_org = str(existing["org_id"]) if existing.get("org_id") else None
                if str(existing["workspace_id"]) != ws or (org_id is not None and ex_org != org_id) or (org_id is None and ex_org is not None):
                    raise PermissionError("policy access denied")
                version = int(existing["version"]) + 1
                created_at = float(existing["created_at"])
                store.execute(
                    """
                    UPDATE abac_policies
                    SET org_id = ?, name = ?, effect = ?, priority = ?, enabled = ?,
                        conditions_json = ?, reason = ?, version = ?, updated_at = ?
                    WHERE policy_id = ?
                    """,
                    (
                        org_id,
                        clean_name,
                        eff,
                        int(priority),
                        1 if enabled else 0,
                        json.dumps(cond_dict, ensure_ascii=False, sort_keys=True),
                        reason,
                        version,
                        now,
                        pid,
                    ),
                )
            else:
                version = 1
                created_at = now
                store.execute(
                    """
                    INSERT INTO abac_policies (
                        policy_id, workspace_id, org_id, name, effect, priority, enabled,
                        conditions_json, reason, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        ws,
                        org_id,
                        clean_name,
                        eff,
                        int(priority),
                        1 if enabled else 0,
                        json.dumps(cond_dict, ensure_ascii=False, sort_keys=True),
                        reason,
                        version,
                        created_at,
                        now,
                    ),
                )
            self._rules_cache = None
            self._cache_version = None
        self._bump_policy_version()
        self._audit_event(
            "abac.policy.upserted",
            outcome="success",
            workspace_id=ws,
            resource=pid,
            metadata={"name": clean_name, "effect": eff, "priority": int(priority), "org_id": org_id},
        )

        row = store.fetchone("SELECT * FROM abac_policies WHERE policy_id = ?", (pid,))
        assert row is not None
        return self._row_to_rule(row).to_dict()

    def get_policy(self, policy_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        store = self._ensure_store(create_if_missing=False)
        if store is None:
            return None
        row = store.fetchone("SELECT * FROM abac_policies WHERE policy_id = ?", (policy_id,))
        if row is None:
            return None
        rule = self._row_to_rule(row)
        if workspace_id is not None and rule.workspace_id not in {workspace_id, "*"}:
            return None
        return rule.to_dict()

    def list_policies(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        include_global: bool = True,
    ) -> list[dict[str, Any]]:
        rules = self._load_rules_cached()
        out: list[dict[str, Any]] = []
        for r in rules:
            if workspace_id is not None:
                if r.workspace_id == workspace_id:
                    pass
                elif include_global and r.workspace_id == "*":
                    pass
                else:
                    continue
            if org_id is not None and r.org_id is not None and r.org_id != org_id:
                continue
            out.append(r.to_dict())
        return out

    def delete_policy(self, policy_id: str, *, workspace_id: str | None = None) -> bool:
        store = self._ensure_store(create_if_missing=False)
        if store is None:
            return False
        with self._lock, store.transaction():
            row = store.fetchone("SELECT workspace_id FROM abac_policies WHERE policy_id = ?", (policy_id,))
            if row is None:
                return False
            if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
                return False
            store.execute("DELETE FROM abac_policies WHERE policy_id = ?", (policy_id,))
            self._rules_cache = None
            self._cache_version = None
        self._bump_policy_version()
        self._audit_event(
            "abac.policy.deleted",
            outcome="success",
            workspace_id=str(row["workspace_id"]),
            resource=policy_id,
        )
        return True

    def evaluate(
        self,
        *,
        actor: Mapping[str, Any] | None = None,
        action: str,
        resource: Mapping[str, Any] | None = None,
        context: Mapping[str, Any] | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
        allow_actor_org_fallback: bool = True,
        record_audit: bool = True,
    ) -> ABACDecision:
        """Evaluate enabled ABAC policies with explicit-deny-wins precedence."""
        all_rules = self._load_rules_cached()
        eff_ws = workspace_id or (
            str(actor.get("workspace_id")).strip()
            if isinstance(actor, Mapping) and isinstance(actor.get("workspace_id"), str) and actor.get("workspace_id")
            else "default"
        )
        if org_id is not None:
            eff_org: str | None = org_id
        elif allow_actor_org_fallback and isinstance(actor, Mapping) and isinstance(actor.get("org_id"), str) and actor.get("org_id"):
            eff_org = str(actor.get("org_id")).strip()
        else:
            eff_org = None
        if eff_org is None:
            eff_org = self._resolve_workspace_org(eff_ws)
        ctx_doc: dict[str, Any] = {
            "actor": dict(actor) if isinstance(actor, Mapping) else {},
            "action": str(action or ""),
            "resource": dict(resource) if isinstance(resource, Mapping) else {},
            "context": dict(context) if isinstance(context, Mapping) else {},
        }
        applicable: list[ABACRule] = []
        for r in all_rules:
            if not r.enabled:
                continue
            if r.workspace_id not in {eff_ws, "*"}:
                continue
            if r.org_id is not None and eff_org != r.org_id:
                continue
            applicable.append(r)

        matched: list[ABACRule] = [r for r in applicable if evaluate_conditions(r.conditions, ctx_doc)]
        if not matched:
            return ABACDecision(
                effect="abstain",
                matched_rule_id=None,
                matched_rule_name=None,
                reason="no_matching_policy",
                evaluated_count=len(applicable),
                matched_rules=(),
            )

        matched.sort(key=lambda r: (-_EFFECT_RANK.get(r.effect, 0), -r.priority, r.policy_id))
        winner = matched[0]
        if record_audit and winner.effect in {"deny", "require_approval"}:
            audit_act = (
                "abac.decision.denied"
                if winner.effect == "deny"
                else "abac.decision.approval_required"
            )
            principal = str(actor.get("principal_id")) if isinstance(actor, Mapping) and actor.get("principal_id") else None
            self._audit_event(
                audit_act,
                outcome="denied" if winner.effect == "deny" else "approval_required",
                actor_principal=principal,
                workspace_id=eff_ws,
                resource=str(action),
                metadata={"policy_id": winner.policy_id, "policy_name": winner.name, "org_id": eff_org},
            )
        return ABACDecision(
            effect=winner.effect,
            matched_rule_id=winner.policy_id,
            matched_rule_name=winner.name,
            reason=winner.reason or f"matched policy {winner.name!r} ({winner.effect})",
            evaluated_count=len(applicable),
            matched_rules=tuple(
                {
                    "policy_id": m.policy_id,
                    "name": m.name,
                    "effect": m.effect,
                    "priority": m.priority,
                    "reason": m.reason,
                }
                for m in matched
            ),
        )

    def simulate(
        self,
        *,
        actor: Mapping[str, Any] | None = None,
        action: str,
        resource: Mapping[str, Any] | None = None,
        context: Mapping[str, Any] | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
        allow_actor_org_fallback: bool = True,
    ) -> dict[str, Any]:
        return self.evaluate(
            actor=actor,
            action=action,
            resource=resource,
            context=context,
            workspace_id=workspace_id,
            org_id=org_id,
            allow_actor_org_fallback=allow_actor_org_fallback,
            record_audit=False,
        ).to_dict()

    def close(self) -> None:
        with self._lock:
            st = self._store
            self._store = None
            self._rules_cache = None
        if st is not None:
            st.close()


_ENGINE_LOCK = threading.Lock()
_DEFAULT_ENGINE: ABACPolicyEngine | None = None


def get_abac_policy_engine() -> ABACPolicyEngine:
    global _DEFAULT_ENGINE
    with _ENGINE_LOCK:
        if _DEFAULT_ENGINE is None:
            _DEFAULT_ENGINE = ABACPolicyEngine()
        return _DEFAULT_ENGINE


def reset_abac_policy_engine() -> None:
    global _DEFAULT_ENGINE
    with _ENGINE_LOCK:
        eng = _DEFAULT_ENGINE
        _DEFAULT_ENGINE = None
    if eng is not None:
        eng.close()


__all__ = [
    "ABACDecision",
    "ABACEffect",
    "ABACPolicyEngine",
    "ABACRule",
    "evaluate_conditions",
    "get_abac_policy_engine",
    "reset_abac_policy_engine",
]
