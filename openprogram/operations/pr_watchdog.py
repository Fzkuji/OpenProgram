"""Autonomous PR / CI verification watchdog and bounded self-healing loop."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import inspect
import json
import logging
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable

from openprogram.runtime.verification.gates import verify_repo_for_pr
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_log = logging.getLogger(__name__)

_SQL_V1_SQLITE = """
    CREATE TABLE IF NOT EXISTS pr_watchdog_runs (
        run_id TEXT PRIMARY KEY,
        repo_path TEXT NOT NULL,
        branch TEXT NOT NULL,
        base_branch TEXT NOT NULL,
        pr_number INTEGER,
        workspace_id TEXT NOT NULL,
        org_id TEXT,
        status TEXT NOT NULL,
        ready_to_merge INTEGER NOT NULL DEFAULT 0,
        repair_attempts INTEGER NOT NULL DEFAULT 0,
        max_repair_attempts INTEGER NOT NULL,
        cost_usd REAL NOT NULL DEFAULT 0.0,
        max_cost_usd REAL NOT NULL,
        last_report_json TEXT,
        history_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_pr_watchdog_ws_updated
        ON pr_watchdog_runs(workspace_id, updated_at DESC);
"""

_SQL_V1_POSTGRES = (
    _SQL_V1_SQLITE
    .replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")
    .replace(" REAL,", " DOUBLE PRECISION,")
    .replace(" REAL\n", " DOUBLE PRECISION\n")
)

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create pr_watchdog_runs table",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
)


@dataclass(frozen=True)
class CICheckResult:
    """Normalized CI check run result inspected by :class:`PRWatchdogService`."""

    name: str
    status: str  # "completed" | "queued" | "in_progress"
    conclusion: str  # "success" | "failure" | "timed_out" | "cancelled" | "neutral"
    summary: str = ""
    log_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CIFailureReport:
    """Actionable failure diagnosis passed to an autonomous repair callback."""

    run_id: str
    attempt: int
    failed_checks: list[dict[str, Any]]
    pr_issues: list[dict[str, Any]]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _row_to_run_dict(row: Any) -> dict[str, Any]:
    last_raw = row["last_report_json"]
    hist_raw = row["history_json"]
    return {
        "run_id": str(row["run_id"]),
        "repo_path": str(row["repo_path"]),
        "branch": str(row["branch"]),
        "base_branch": str(row["base_branch"]),
        "pr_number": int(row["pr_number"]) if row["pr_number"] is not None else None,
        "workspace_id": str(row["workspace_id"]),
        "org_id": str(row["org_id"]) if row["org_id"] is not None else None,
        "status": str(row["status"]),
        "ready_to_merge": bool(row["ready_to_merge"]),
        "repair_attempts": int(row["repair_attempts"]),
        "max_repair_attempts": int(row["max_repair_attempts"]),
        "cost_usd": float(row["cost_usd"]),
        "max_cost_usd": float(row["max_cost_usd"]),
        "last_report": json.loads(str(last_raw)) if last_raw else None,
        "history": json.loads(str(hist_raw)) if hist_raw else [],
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


class PRWatchdogService:
    """Monitors PR branches & CI checks, driving bounded self-healing repair loops before merge."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        from openprogram.state.paths import get_state_dir

        resolved = Path(db_path) if db_path is not None else (get_state_dir() / "sandboxes" / "pr_watchdog.sqlite")
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._store = store or open_relational_store("pr_watchdog", resolved)
        self._store.apply_migrations("pr_watchdog", _MIGRATIONS)

    def create_run(
        self,
        *,
        repo_path: str,
        branch: str,
        base_branch: str = "main",
        pr_number: int | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        clean_repo = str(repo_path or "").strip()
        clean_branch = str(branch or "").strip()
        clean_base = str(base_branch or "main").strip() or "main"
        if not clean_repo or not clean_branch:
            raise ValueError("repo_path and branch are required")
        clean_ws = str(workspace_id or "default").strip() or "default"
        clean_org = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        now = float(self._clock())
        run_id = f"prw-{secrets.token_hex(10)}"

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO pr_watchdog_runs (
                    run_id, repo_path, branch, base_branch, pr_number, workspace_id, org_id,
                    status, ready_to_merge, repair_attempts, max_repair_attempts,
                    cost_usd, max_cost_usd, last_report_json, history_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, ?, 0.0, ?, NULL, '[]', ?, ?)
                """,
                (
                    run_id,
                    clean_repo,
                    clean_branch,
                    clean_base,
                    int(pr_number) if pr_number is not None else None,
                    clean_ws,
                    clean_org,
                    max(0, int(max_repair_attempts)),
                    max(0.0, float(max_cost_usd)),
                    now,
                    now,
                ),
            )
        rec = self.get_run(run_id, workspace_id=clean_ws)
        assert rec is not None
        return rec

    def get_run(
        self,
        run_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        row = self._store.fetchone(
            "SELECT * FROM pr_watchdog_runs WHERE run_id = ?",
            (str(run_id or ""),),
        )
        if row is None:
            return None
        if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
            return None
        return _row_to_run_dict(row)

    def list_runs(
        self,
        *,
        workspace_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where = "WHERE workspace_id = ?" if workspace_id is not None else ""
        params: tuple[Any, ...] = (workspace_id,) if workspace_id is not None else ()
        lim = max(1, min(200, int(limit)))
        rows = self._store.fetchall(
            f"SELECT * FROM pr_watchdog_runs {where} ORDER BY updated_at DESC LIMIT ?",
            (*params, lim),
        )
        return [_row_to_run_dict(r) for r in rows]

    def list_active_runs(self, *, limit: int = 25) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit)))
        rows = self._store.fetchall(
            "SELECT * FROM pr_watchdog_runs WHERE status IN ('pending', 'healing') ORDER BY updated_at ASC LIMIT ?",
            (lim,),
        )
        return [_row_to_run_dict(r) for r in rows]

    @staticmethod
    def _build_default_forge_hooks(
        run_id: str,
        workspace_id: str,
        *,
        forge_transport: Any = None,
        forge_repair_runner: Callable[..., Any] | None = None,
    ) -> tuple[
        Callable[[dict[str, Any]], list[CICheckResult | dict[str, Any]]] | None,
        Callable[[dict[str, Any], CIFailureReport], dict[str, Any] | None] | None,
    ]:
        from openprogram.state.forge_connections import (
            get_forge_connection_store,
            has_initialized_forge_store,
        )

        if not has_initialized_forge_store():
            return None, None
        fstore = get_forge_connection_store()
        binding = fstore.find_pr_binding_by_watchdog_run(run_id, workspace_id=workspace_id)
        if binding is None:
            return None, None
        inst = fstore.get_installation(str(binding["installation_id"]), workspace_id=workspace_id)
        if inst is None or inst.get("status") != "active":
            return None, None

        provider = str(binding.get("provider") or inst.get("provider") or "")
        repo = str(binding.get("repo_full_name") or "")

        def _live_ci_fetcher(snap: dict[str, Any]) -> list[CICheckResult | dict[str, Any]]:
            from openprogram.operations.forge import GitHubAppClient, GitLabClient, is_repo_allowed

            if not is_repo_allowed(inst, repo):
                return []
            ref = str(binding.get("head_sha") or snap.get("branch") or binding.get("branch") or "")
            checks: list[dict[str, Any]] = []
            if provider == "github_app":
                gh = GitHubAppClient(inst, transport=forge_transport)
                for chk in gh.list_check_runs(repo, ref):
                    item = dict(chk)
                    if (
                        str(item.get("status") or "") == "completed"
                        and str(item.get("conclusion") or "") not in {"success", "neutral", "skipped"}
                        and item.get("job_id")
                    ):
                        try:
                            item["log_excerpt"] = gh.fetch_job_log(repo, item["job_id"])
                        except Exception:
                            _log.debug("failed fetching GitHub job log %s", item.get("job_id"), exc_info=True)
                    checks.append(item)
            elif provider == "gitlab":
                gl = GitLabClient(inst, transport=forge_transport)
                for chk in gl.list_mr_pipeline_jobs(repo, int(binding["pr_number"])):
                    item = dict(chk)
                    if (
                        str(item.get("status") or "") == "completed"
                        and str(item.get("conclusion") or "") not in {"success", "neutral", "skipped"}
                        and item.get("job_id")
                    ):
                        try:
                            item["log_excerpt"] = gl.fetch_job_trace(repo, item["job_id"])
                        except Exception:
                            _log.debug("failed fetching GitLab job trace %s", item.get("job_id"), exc_info=True)
                    checks.append(item)
            return checks

        def _live_repair_callback(snap: dict[str, Any], report: CIFailureReport) -> dict[str, Any] | None:
            from openprogram.runtime.execution.forge_solver import ForgeRepairRequest, ForgeSolver

            solver = ForgeSolver()
            rem_budget = max(0.0, float(snap.get("max_cost_usd") or 0.0) - float(snap.get("cost_usd") or 0.0))
            req = ForgeRepairRequest(
                workspace_id=workspace_id,
                repo_full_name=repo,
                repo_path=str(snap.get("repo_path") or binding.get("repo_path") or ""),
                branch=str(snap.get("branch") or binding.get("branch") or ""),
                base_branch=str(snap.get("base_branch") or binding.get("base_branch") or "main"),
                pr_number=binding.get("pr_number"),
                attempt=report.attempt,
                failed_checks=tuple(report.failed_checks),
                pr_issues=tuple(report.pr_issues),
                sandbox_id=binding.get("sandbox_id"),
                max_cost_usd=rem_budget,
            )
            res = solver.solve_ci_failure(req, repair_runner=forge_repair_runner)
            if not res.healed and res.cost_usd <= 0.0 and not res.diff_text:
                return None
            return res.to_dict()

        return _live_ci_fetcher, _live_repair_callback

    @staticmethod
    def _normalize_ci_checks(
        raw_checks: list[CICheckResult | dict[str, Any]] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        all_checks: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for item in raw_checks or ():
            cdict = item.to_dict() if isinstance(item, CICheckResult) else dict(item)
            all_checks.append(cdict)
            status = str(cdict.get("status") or "completed").lower()
            conclusion = str(cdict.get("conclusion") or "").lower()
            if status != "completed":
                pending.append(cdict)
            elif conclusion not in {"success", "neutral", "skipped"}:
                failed.append(cdict)
        return all_checks, failed, pending

    def evaluate_and_heal(
        self,
        run_id: str,
        *,
        ci_fetcher: Callable[[dict[str, Any]], list[CICheckResult | dict[str, Any]]] | None = None,
        verifier_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        repair_callback: Callable[[dict[str, Any], CIFailureReport], dict[str, Any] | None] | None = None,
        workspace_id: str | None = None,
        auto_wire_forge: bool = True,
        forge_transport: Any = None,
        forge_repair_runner: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate local PR gates & remote CI checks, invoking bounded repairs until green or escalated."""
        rec = self.get_run(run_id, workspace_id=workspace_id)
        if rec is None:
            raise FileNotFoundError(f"PR watchdog run {run_id!r} not found")

        if auto_wire_forge and (ci_fetcher is None or repair_callback is None):
            def_ci, def_repair = self._build_default_forge_hooks(
                run_id,
                str(rec["workspace_id"]),
                forge_transport=forge_transport,
                forge_repair_runner=forge_repair_runner,
            )
            if ci_fetcher is None and def_ci is not None:
                ci_fetcher = def_ci
            if repair_callback is None and def_repair is not None:
                repair_callback = def_repair

        history = list(rec["history"])
        attempts = int(rec["repair_attempts"])
        max_attempts = int(rec["max_repair_attempts"])
        cost_usd = float(rec["cost_usd"])
        max_cost = float(rec["max_cost_usd"])
        last_report: dict[str, Any] | None = rec.get("last_report")
        ready = False
        final_status = "failed"

        while True:
            cur_snapshot = {**rec, "repair_attempts": attempts, "cost_usd": cost_usd}
            if verifier_fn is not None:
                gate_res = dict(verifier_fn(cur_snapshot))
            else:
                gate_res = verify_repo_for_pr(
                    rec["repo_path"],
                    base_branch=rec["base_branch"],
                )
            pr_passed = bool(gate_res.get("passed", False))
            pr_issues = list(gate_res.get("failures") or ())

            raw_ci = ci_fetcher(cur_snapshot) if ci_fetcher is not None else []
            ci_all, ci_failed, ci_pending = self._normalize_ci_checks(raw_ci)

            if pr_passed and not ci_failed and ci_pending:
                history.append({
                    "event": "ci_pending",
                    "attempt": attempts,
                    "timestamp": float(self._clock()),
                    "pending_checks": [str(c.get("name") or "") for c in ci_pending],
                    "ci_checks": len(ci_all),
                })
                final_status = "pending"
                ready = False
                last_report = None
                break

            if pr_passed and not ci_failed:
                history.append({
                    "event": "verified",
                    "attempt": attempts,
                    "timestamp": float(self._clock()),
                    "checks": gate_res.get("checks", 0),
                    "ci_checks": len(ci_all),
                })
                final_status = "passed"
                ready = True
                last_report = None
                break

            report = CIFailureReport(
                run_id=run_id,
                attempt=attempts,
                failed_checks=ci_failed,
                pr_issues=pr_issues,
                summary=f"{len(pr_issues)} PR gate issue(s), {len(ci_failed)} failed CI check(s)",
            )
            last_report = report.to_dict()
            history.append({
                "event": "failure_detected",
                "attempt": attempts,
                "timestamp": float(self._clock()),
                "summary": report.summary,
            })

            if repair_callback is None:
                final_status = "failed"
                break
            if attempts >= max_attempts or cost_usd >= max_cost:
                final_status = "escalated"
                break

            repair_out = repair_callback(cur_snapshot, report)
            if inspect.isawaitable(repair_out):
                raise RuntimeError("evaluate_and_heal repair_callback must be synchronous")
            attempts += 1
            repair_cost = 0.0
            repair_summary = ""
            if isinstance(repair_out, dict):
                repair_cost = max(0.0, float(repair_out.get("cost_usd") or 0.0))
                repair_summary = str(repair_out.get("summary") or "")
            cost_usd = round(cost_usd + repair_cost, 6)
            history.append({
                "event": "repair_attempted",
                "attempt": attempts,
                "timestamp": float(self._clock()),
                "cost_usd": repair_cost,
                "summary": repair_summary,
            })

        now = float(self._clock())
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                UPDATE pr_watchdog_runs
                SET status = ?,
                    ready_to_merge = ?,
                    repair_attempts = ?,
                    cost_usd = ?,
                    last_report_json = ?,
                    history_json = ?,
                    updated_at = ?
                WHERE run_id = ?
                """,
                (
                    final_status,
                    1 if ready else 0,
                    attempts,
                    cost_usd,
                    json.dumps(last_report, ensure_ascii=False) if last_report is not None else None,
                    json.dumps(history, ensure_ascii=False),
                    now,
                    run_id,
                ),
            )
        updated = self.get_run(run_id, workspace_id=workspace_id)
        assert updated is not None
        return updated

    def close(self) -> None:
        self._store.close()


_WATCHDOG_LOCK = threading.Lock()
_DEFAULT_WATCHDOG: PRWatchdogService | None = None


def get_pr_watchdog_service() -> PRWatchdogService:
    """Return the process-wide :class:`PRWatchdogService` singleton."""
    global _DEFAULT_WATCHDOG
    with _WATCHDOG_LOCK:
        if _DEFAULT_WATCHDOG is None:
            _DEFAULT_WATCHDOG = PRWatchdogService()
        return _DEFAULT_WATCHDOG


def reset_pr_watchdog_service() -> None:
    """Close and reset the process-wide :class:`PRWatchdogService` singleton."""
    global _DEFAULT_WATCHDOG
    with _WATCHDOG_LOCK:
        inst = _DEFAULT_WATCHDOG
        _DEFAULT_WATCHDOG = None
    if inst is not None:
        inst.close()


__all__ = [
    "CICheckResult",
    "CIFailureReport",
    "PRWatchdogService",
    "get_pr_watchdog_service",
    "reset_pr_watchdog_service",
]
