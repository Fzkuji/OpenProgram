"""Built-in evaluation suite management and execution REST routes."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.host._platform.lean_imports import on_use

evals = on_use("openprogram.runtime.evals")


def _require_owner(
    request: Request,
    *,
    scope: str = "evals:read",
) -> tuple[dict[str, Any] | None, str | None, int]:
    from openprogram.interfaces.server.rbac import authorize_route_actor

    return authorize_route_actor(request, scope)


def _auth_err(err_code: int) -> JSONResponse:
    return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)


def _parse_version_param(raw_version: Any) -> int | None:
    if raw_version is None:
        return None
    if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
        raise ValueError("version must be an integer >= 1")
    return raw_version


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("body must be a JSON object")
    return parsed


class EvalAssertionSchema(BaseModel):
    kind: str
    value: Any = None
    weight: float = 1.0


class EvalCaseSchema(BaseModel):
    case_id: str | None = None
    execution_id: str
    assertions: list[EvalAssertionSchema] = Field(default_factory=list)
    counterfactual: dict[str, Any] | None = None
    description: str = ""


class EvalSuiteCreateRequest(BaseModel):
    name: str
    cases: list[EvalCaseSchema]
    description: str = ""
    suite_id: str | None = None


class EvalRunRequest(BaseModel):
    suite_id: str
    version: int | None = None


class EvalMatrixRequest(BaseModel):
    variants: list[dict[str, Any]]
    version: int | None = None
    vcr_mode: str = "off"
    cassette_name: str | None = None


class EvalGateRequest(BaseModel):
    baseline_run_id: str | None = None
    min_pass_rate: float = 0.95
    max_regression: float = 0.02
    fail_on_case_regression: bool = True
    version: int | None = None
    vcr_mode: str = "off"
    cassette_name: str | None = None


def _cassette_namespace(actor: dict[str, Any] | None, bound_session: str | None) -> str:
    if bound_session:
        raw = f"sess_{bound_session}"
    elif isinstance(actor, dict) and "*" not in (actor.get("scopes") or ()):
        ws = actor.get("workspace_id")
        raw = f"ws_{ws}" if isinstance(ws, str) and ws.strip() else f"actor_{actor.get('principal_id') or 'anon'}"
    else:
        raw = "default"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip("._") or "default"
    return safe[:64]


def _resolve_eval_cassette_path(
    cassette_name: str | None,
    *,
    namespace: str = "default",
) -> Path | None:
    if cassette_name is None:
        return None
    name = str(cassette_name).strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ValueError("cassette_name must be a plain filename without path separators")
    from openprogram.state.paths import get_state_dir

    safe_ns = re.sub(r"[^A-Za-z0-9._-]", "_", str(namespace or "default")).strip("._") or "default"
    root = (get_state_dir() / "eval_cassettes" / safe_ns).resolve()
    candidate = (root / name).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        raise ValueError("cassette_name escapes eval_cassettes root")
    return candidate


class EvalSuiteUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    cases: list[EvalCaseSchema] | None = None


class TestImpactRequest(BaseModel):
    changed_files: list[str] = Field(default_factory=list)
    repo_root: str | None = None
    depth: int = 3
    workspace_id: str | None = None
    exclude_quarantined: bool = True


class TestQuarantineUpdateRequest(BaseModel):
    test_id: str
    workspace_id: str | None = None
    passed: bool | None = None
    quarantined: bool | None = None
    reason: str | None = None
    duration_ms: float = 0.0


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def _parse_eval_cases(raw_cases: Any) -> list[evals.EvalCase]:
    if not isinstance(raw_cases, list):
        raise ValueError("cases must be a list")
    parsed_cases: list[evals.EvalCase] = []
    for idx, item in enumerate(raw_cases):
        if not isinstance(item, dict):
            raise ValueError("each eval case must be a JSON object")
        exec_id = str(item.get("execution_id") or "").strip()
        if not exec_id:
            raise ValueError(f"case {idx} missing execution_id")
        raw_assertions = item.get("assertions")
        if raw_assertions is not None and not isinstance(raw_assertions, list):
            raise ValueError(f"case {idx} assertions must be a list")
        parsed_assertions: list[evals.EvalAssertion] = []
        for a_idx, a in enumerate(raw_assertions or ()):
            if not isinstance(a, dict):
                raise ValueError(f"case {idx} assertion {a_idx} must be a JSON object")
            raw_w = a.get("weight", 1.0)
            if (
                isinstance(raw_w, bool)
                or not isinstance(raw_w, (int, float))
                or not math.isfinite(float(raw_w))
                or float(raw_w) < 0.0
            ):
                raise ValueError(f"case {idx} assertion {a_idx} weight must be a finite number >= 0")
            parsed_assertions.append(
                evals.EvalAssertion(
                    kind=str(a.get("kind") or ""),
                    value=a.get("value"),
                    weight=float(raw_w),
                )
            )
        cf = item.get("counterfactual")
        if cf is not None:
            if not isinstance(cf, dict):
                raise ValueError(f"case {idx} counterfactual must be a JSON object")
            fork_step = cf.get("fork_at_step", 0)
            if isinstance(fork_step, bool) or not isinstance(fork_step, int) or fork_step < 0:
                raise ValueError(f"case {idx} counterfactual.fork_at_step must be an integer >= 0")
        parsed_cases.append(evals.EvalCase(
            case_id=str(item.get("case_id") or f"case_{idx + 1}"),
            execution_id=exec_id,
            assertions=tuple(parsed_assertions),
            counterfactual=cf,
            description=str(item.get("description") or ""),
        ))
    return parsed_cases


def _check_suite_access(suite: Any, bound_session: str | None) -> bool:
    if bound_session is None:
        return True
    from openprogram.runtime.execution import default_store

    exec_store = default_store()
    for case in suite.cases:
        ex = exec_store.get_execution(case.execution_id)
        if ex is not None and ex.session_id != bound_session:
            return False
    return True


def _check_report_access(report: Any, bound_session: str | None) -> bool:
    if bound_session is None:
        return True
    from openprogram.runtime.execution import default_store

    exec_store = default_store()
    for case in report.cases:
        ex = exec_store.get_execution(case.execution_id)
        if ex is not None and ex.session_id != bound_session:
            return False
    return True


def register(app) -> None:
    """Register ``/api/evals/*`` routes on the FastAPI app."""
    router = APIRouter()

    @router.post("/api/evals/suites", openapi_extra=_openapi_body(EvalSuiteCreateRequest))
    async def api_create_eval_suite(request: Request):
        _, _, err_code = _require_owner(request, scope="evals:write")
        if err_code:
            return _auth_err(err_code)
        try:
            body = await _json_body(request)
            raw_name = body.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ValueError("name is required")
            name = raw_name.strip()
            parsed_cases = _parse_eval_cases(body.get("cases"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        try:
            suite = await asyncio.to_thread(
                evals.get_eval_store().create_suite,
                name,
                parsed_cases,
                description=str(body.get("description") or ""),
                suite_id=body.get("suite_id"),
            )
        except sqlite3.IntegrityError:
            return JSONResponse({"error": "eval suite_id already exists"}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "suite": asdict(suite)}, status_code=201)

    @router.post(
        "/api/evals/suites/{suite_id}/versions",
        openapi_extra=_openapi_body(EvalSuiteUpdateRequest),
    )
    async def api_update_eval_suite(suite_id: str, request: Request):
        _, bound_session, err_code = _require_owner(request, scope="evals:write")
        if err_code:
            return _auth_err(err_code)
        try:
            body = await _json_body(request)
            if "name" in body and body.get("name") is not None and not isinstance(body.get("name"), str):
                raise ValueError("name must be a string")
            if "description" in body and body.get("description") is not None and not isinstance(body.get("description"), str):
                raise ValueError("description must be a string")
            parsed_cases = (
                _parse_eval_cases(body.get("cases"))
                if "cases" in body and body.get("cases") is not None
                else None
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        existing = await asyncio.to_thread(evals.get_eval_store().get_suite, suite_id)
        if existing is None:
            return JSONResponse({"error": f"unknown eval suite: {suite_id}"}, status_code=404)
        if not _check_suite_access(existing, bound_session):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            updated = await asyncio.to_thread(
                evals.get_eval_store().update_suite,
                suite_id,
                parsed_cases,
                name=body.get("name"),
                description=body.get("description"),
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "suite": asdict(updated)})

    @router.get("/api/evals/suites")
    async def api_list_eval_suites(request: Request, limit: int = 100):
        _, _, err_code = _require_owner(request)
        if err_code:
            return _auth_err(err_code)
        bounded = max(1, min(int(limit), 500))
        suites = await asyncio.to_thread(evals.get_eval_store().list_suites, limit=bounded)
        return JSONResponse({"suites": [asdict(s) for s in suites]})

    @router.post("/api/evals/run", openapi_extra=_openapi_body(EvalRunRequest))
    async def api_run_eval_suite(request: Request):
        _, bound_session, err_code = _require_owner(request, scope="evals:run")
        if err_code:
            return _auth_err(err_code)
        try:
            body = await _json_body(request)
            version = _parse_version_param(body.get("version"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        suite_id = str(body.get("suite_id") or "").strip()
        if not suite_id:
            return JSONResponse({"error": "suite_id is required"}, status_code=400)
        if bound_session is not None:
            suite = await asyncio.to_thread(
                evals.get_eval_store().get_suite_version if version is not None else evals.get_eval_store().get_suite,
                *((suite_id, version) if version is not None else (suite_id,)),
            )
            if suite is None:
                return JSONResponse({"error": f"unknown eval suite: {suite_id}"}, status_code=404)
            if not _check_suite_access(suite, bound_session):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            report = await evals.EvalRunner().evaluate_suite(suite_id, version=version)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "report": asdict(report)})

    @router.post("/api/evals/suites/{suite_id}/matrix", openapi_extra=_openapi_body(EvalMatrixRequest))
    async def api_run_eval_matrix(suite_id: str, request: Request):
        actor, bound_session, err_code = _require_owner(request, scope="evals:run")
        if err_code:
            return _auth_err(err_code)
        try:
            body = await _json_body(request)
            version = _parse_version_param(body.get("version"))
            vcr_mode = str(body.get("vcr_mode") or "off").strip().lower()
            cassette_path = _resolve_eval_cassette_path(
                body.get("cassette_name"),
                namespace=_cassette_namespace(actor, bound_session),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        variants = body.get("variants")
        if not isinstance(variants, list) or not variants:
            return JSONResponse({"error": "variants must be a non-empty list"}, status_code=400)
        if bound_session is not None:
            suite = await asyncio.to_thread(
                evals.get_eval_store().get_suite_version if version is not None else evals.get_eval_store().get_suite,
                *((suite_id, version) if version is not None else (suite_id,)),
            )
            if suite is None:
                return JSONResponse({"error": f"unknown eval suite: {suite_id}"}, status_code=404)
            if not _check_suite_access(suite, bound_session):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            matrix = await evals.EvalRunner().run_ab_matrix(
                suite_id,
                variants,
                version=version,
                vcr_mode=vcr_mode,  # type: ignore[arg-type]
                cassette_path=cassette_path,
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **matrix})

    @router.post("/api/evals/suites/{suite_id}/gate", openapi_extra=_openapi_body(EvalGateRequest))
    async def api_run_eval_gate(suite_id: str, request: Request):
        actor, bound_session, err_code = _require_owner(request, scope="evals:run")
        if err_code:
            return _auth_err(err_code)
        try:
            body = await _json_body(request)
            req_model = EvalGateRequest.model_validate(body)
            version = _parse_version_param(req_model.version)
            if not (math.isfinite(req_model.min_pass_rate) and 0.0 <= req_model.min_pass_rate <= 1.0):
                raise ValueError("min_pass_rate must be a finite number in [0.0, 1.0]")
            if not (math.isfinite(req_model.max_regression) and req_model.max_regression >= 0.0):
                raise ValueError("max_regression must be a finite non-negative number")
            cassette_path = _resolve_eval_cassette_path(
                req_model.cassette_name,
                namespace=_cassette_namespace(actor, bound_session),
            )
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if bound_session is not None:
            suite = await asyncio.to_thread(
                evals.get_eval_store().get_suite_version if version is not None else evals.get_eval_store().get_suite,
                *((suite_id, version) if version is not None else (suite_id,)),
            )
            if suite is None:
                return JSONResponse({"error": f"unknown eval suite: {suite_id}"}, status_code=404)
            if not _check_suite_access(suite, bound_session):
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if req_model.baseline_run_id is not None:
                baseline_run = await asyncio.to_thread(evals.get_eval_store().get_run, req_model.baseline_run_id)
                if baseline_run is None:
                    return JSONResponse({"error": f"unknown baseline run: {req_model.baseline_run_id}"}, status_code=404)
                if not _check_report_access(baseline_run, bound_session):
                    return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            gate = await evals.EvalRunner().evaluate_pr_gate(
                suite_id,
                baseline_run_id=req_model.baseline_run_id,
                min_pass_rate=req_model.min_pass_rate,
                max_regression=req_model.max_regression,
                fail_on_case_regression=req_model.fail_on_case_regression,
                version=version,
                vcr_mode=req_model.vcr_mode,  # type: ignore[arg-type]
                cassette_path=cassette_path,
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **gate})

    @router.get("/api/evals/runs/{run_id}")
    async def api_get_eval_run(run_id: str, request: Request):
        _, bound_session, err_code = _require_owner(request)
        if err_code:
            return _auth_err(err_code)
        report = await asyncio.to_thread(evals.get_eval_store().get_run, run_id)
        if report is None:
            return JSONResponse({"error": "not_found", "run_id": run_id}, status_code=404)
        if not _check_report_access(report, bound_session):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return JSONResponse({"report": asdict(report)})

    @router.get("/api/evals/runs/{baseline_id}/diff/{candidate_id}")
    async def api_diff_eval_runs(baseline_id: str, candidate_id: str, request: Request):
        _, bound_session, err_code = _require_owner(request)
        if err_code:
            return _auth_err(err_code)
        store = evals.get_eval_store()
        baseline = await asyncio.to_thread(store.get_run, baseline_id)
        if baseline is None:
            return JSONResponse({"error": "not_found", "run_id": baseline_id}, status_code=404)
        candidate = await asyncio.to_thread(store.get_run, candidate_id)
        if candidate is None:
            return JSONResponse({"error": "not_found", "run_id": candidate_id}, status_code=404)
        if not (_check_report_access(baseline, bound_session) and _check_report_access(candidate, bound_session)):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        diff = evals.diff_eval_runs(baseline, candidate)
        return JSONResponse({"diff": asdict(diff)})

    def _guardrail_auth_and_workspace(
        request: Request,
        scope: str,
        requested_ws: Any,
    ) -> tuple[str | None, JSONResponse | None]:
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope

        actor, _bound_session, err_code = _require_owner(request, scope=scope)
        if err_code:
            return None, _auth_err(err_code)
        is_scoped = (
            isinstance(actor, dict)
            and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
            and "*" not in (actor.get("scopes") or ())
        )
        if is_scoped and not authority_has_scope(actor, scope):
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        actor_ws = (
            str(actor.get("workspace_id")).strip()
            if is_scoped and isinstance(actor.get("workspace_id"), str) and actor.get("workspace_id").strip()
            else None
        )
        actor_org = (
            str(actor.get("org_id")).strip()
            if is_scoped and isinstance(actor.get("org_id"), str) and actor.get("org_id").strip()
            else None
        )
        req_ws = str(requested_ws).strip() if isinstance(requested_ws, str) and requested_ws.strip() else None
        if actor_ws is not None:
            if req_ws is not None and req_ws != actor_ws:
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
            return actor_ws, None
        if is_scoped:
            if actor_org is None:
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
            target_ws = req_ws or "default"
            from openprogram.state.org_hierarchy import workspace_belongs_to_org

            if not workspace_belongs_to_org(target_ws, actor_org):
                return None, JSONResponse({"error": "forbidden"}, status_code=403)
            return target_ws, None
        return (req_ws or "default"), None

    @router.post("/api/evals/guardrails/evaluate")
    async def api_evaluate_guardrails(request: Request):
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:run", body.get("workspace_id"))
        if err is not None:
            return err
        text = body.get("text")
        if not isinstance(text, str):
            return JSONResponse({"error": "text must be a string"}, status_code=400)
        from openprogram.runtime.evals.online_guardrails import get_guardrail_pipeline

        try:
            report = await get_guardrail_pipeline().aevaluate(
                text,
                mode=str(body.get("mode") or "enforce"),
                rules=body.get("rules") if isinstance(body.get("rules"), dict) else None,
                context=body.get("context") if isinstance(body.get("context"), dict) else None,
                workspace_id=ws_id,
                trace_id=str(body["trace_id"]) if body.get("trace_id") is not None else None,
            )
            return JSONResponse({"report": report.to_dict()})
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/evals/guardrails/summary")
    async def api_guardrails_summary(request: Request, workspace_id: str | None = None):
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", workspace_id)
        if err is not None:
            return err
        from openprogram.runtime.evals.online_guardrails import get_guardrail_pipeline

        summary = await asyncio.to_thread(get_guardrail_pipeline().summary, workspace_id=ws_id)
        return JSONResponse({"summary": summary})

    @router.put("/api/evals/guardrails/policy")
    async def api_put_guardrail_policy(request: Request):
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:write", body.get("workspace_id"))
        if err is not None:
            return err
        from openprogram.runtime.evals.live_hook import get_live_guardrail_registry

        try:
            policy = await asyncio.to_thread(
                get_live_guardrail_registry().set_policy,
                ws_id,
                enabled=bool(body.get("enabled", True)),
                mode=str(body.get("mode") or "enforce"),
                rules=body.get("rules") if isinstance(body.get("rules"), dict) else None,
            )
            return JSONResponse({"policy": policy})
        except (ValueError, TypeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/evals/guardrails/policy")
    async def api_get_guardrail_policy(request: Request, workspace_id: str | None = None):
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", workspace_id)
        if err is not None:
            return err
        from openprogram.runtime.evals.live_hook import get_live_guardrail_registry

        policy = await asyncio.to_thread(get_live_guardrail_registry().get_policy, ws_id)
        return JSONResponse({"policy": policy})

    @router.delete("/api/evals/guardrails/policy")
    async def api_delete_guardrail_policy(request: Request, workspace_id: str | None = None):
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:write", workspace_id)
        if err is not None:
            return err
        from openprogram.runtime.evals.live_hook import get_live_guardrail_registry

        deleted = await asyncio.to_thread(get_live_guardrail_registry().delete_policy, ws_id)
        return JSONResponse({"deleted": bool(deleted), "workspace_id": ws_id})

    @router.post("/api/evals/tests/impact", openapi_extra=_openapi_body(TestImpactRequest))
    async def api_eval_test_impact(request: Request):
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", body.get("workspace_id"))
        if err is not None:
            return err
        changed = body.get("changed_files")
        if not isinstance(changed, list):
            return JSONResponse({"error": "changed_files must be a list of paths"}, status_code=400)
        raw_depth = body.get("depth", 3)
        if isinstance(raw_depth, bool) or not isinstance(raw_depth, int) or raw_depth < 1:
            return JSONResponse({"error": "depth must be an integer >= 1"}, status_code=400)
        raw_root = body.get("repo_root")
        if raw_root is not None and (not isinstance(raw_root, str) or not raw_root.strip()):
            return JSONResponse({"error": "repo_root must be a non-empty string"}, status_code=400)
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        actor, _bs, _ec = _require_owner(request)
        is_scoped = (
            isinstance(actor, dict)
            and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
            and "*" not in (actor.get("scopes") or ())
        )
        exclude_quarantined = bool(body.get("exclude_quarantined", True))
        changed_paths = [str(p) for p in changed]

        def _compute_impact() -> tuple[int, dict[str, Any]]:
            from openprogram.runtime.verification.gates import select_impacted_tests

            cwd_root = Path(os.getcwd()).resolve()
            if isinstance(raw_root, str):
                target_root = Path(raw_root).resolve()
                if is_scoped and not target_root.is_relative_to(cwd_root):
                    return 403, {"error": "forbidden: repo_root escapes server workspace"}
            else:
                target_root = cwd_root
            if not target_root.is_dir():
                return 400, {"error": "repo_root directory does not exist"}
            res = select_impacted_tests(
                target_root,
                changed_paths,
                depth=raw_depth,
                workspace_id=ws_id or "default",
                exclude_quarantined=exclude_quarantined,
                min_interval_s=2.0,
            )
            return 200, res

        status_code, payload = await asyncio.to_thread(_compute_impact)
        return JSONResponse(payload, status_code=status_code)

    @router.get("/api/evals/tests/quarantine")
    async def api_list_quarantined_tests(
        request: Request,
        workspace_id: str | None = None,
        quarantined_only: bool = False,
    ):
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", workspace_id)
        if err is not None:
            return err
        from openprogram.state.test_quarantine import get_flaky_test_quarantine_store

        def _fetch():
            st = get_flaky_test_quarantine_store()
            eff = ws_id or "default"
            return {
                "tests": st.list_tests(workspace_id=eff, quarantined_only=bool(quarantined_only)),
                "summary": st.summary(workspace_id=eff),
            }

        return JSONResponse(await asyncio.to_thread(_fetch))

    @router.post("/api/evals/tests/quarantine", openapi_extra=_openapi_body(TestQuarantineUpdateRequest))
    async def api_update_test_quarantine(request: Request):
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:write", body.get("workspace_id"))
        if err is not None:
            return err
        actor, _bs, _ec = _require_owner(request, scope="evals:write")
        test_id = str(body.get("test_id") or "").strip()
        if not test_id:
            return JSONResponse({"error": "test_id is required"}, status_code=400)
        eff_ws = ws_id or "default"

        def _apply() -> dict[str, Any]:
            from openprogram.state.audit_chain import get_audit_chain_store
            from openprogram.state.test_quarantine import get_flaky_test_quarantine_store

            st = get_flaky_test_quarantine_store()
            if "passed" in body and body["passed"] is not None:
                if not isinstance(body["passed"], bool):
                    raise ValueError("passed must be a boolean")
                raw_dur = body.get("duration_ms", 0.0)
                if raw_dur is None:
                    raw_dur = 0.0
                rec = st.record_outcome(
                    test_id,
                    passed=body["passed"],
                    workspace_id=eff_ws,
                    duration_ms=raw_dur,
                )
            else:
                qflag = body.get("quarantined", True)
                if not isinstance(qflag, bool):
                    raise ValueError("quarantined must be a boolean")
                rec = st.set_quarantine(
                    test_id,
                    quarantined=qflag,
                    workspace_id=eff_ws,
                    reason=body.get("reason") if isinstance(body.get("reason"), str) else None,
                )
            get_audit_chain_store().append(
                category="evals",
                action="tests.quarantine.updated",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=eff_ws,
                resource=test_id,
                metadata={"quarantined": rec.quarantined, "reason": rec.quarantine_reason},
            )
            return rec.to_dict()

        try:
            record = await asyncio.to_thread(_apply)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "record": record})

    # -- Wave 20C: Statistical Gates, Pairwise Arena, Multi-Turn Simulator & Auto-Optimizer

    def _num_int(val: Any, name: str) -> int:
        if isinstance(val, bool):
            raise ValueError(f"{name} must be an integer, not bool")
        return int(val)

    def _num_float(val: Any, name: str) -> float:
        if isinstance(val, bool):
            raise ValueError(f"{name} must be a finite float, not bool")
        f = float(val)
        if not math.isfinite(f):
            raise ValueError(f"{name} must be finite")
        return f

    @router.post("/api/evals/statistics/gate")
    async def api_evals_statistical_gate(request: Request):
        _, init_err = _guardrail_auth_and_workspace(request, "evals:read", None)
        if init_err is not None:
            return init_err
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", body.get("workspace_id"))
        if err is not None:
            return err
        base_p = body.get("baseline_passed")
        cand_p = body.get("candidate_passed")
        if not isinstance(base_p, list) or not isinstance(cand_p, list):
            return JSONResponse({"error": "baseline_passed and candidate_passed must be boolean lists"}, status_code=400)
        if any(not isinstance(x, bool) for x in base_p) or any(not isinstance(x, bool) for x in cand_p):
            return JSONResponse({"error": "baseline_passed and candidate_passed entries must be booleans"}, status_code=400)
        from openprogram.runtime.evals.statistics_and_judge import evaluate_statistical_gate

        try:
            base_scores = body.get("baseline_scores")
            cand_scores = body.get("candidate_scores")
            if base_scores is not None and not isinstance(base_scores, list):
                raise ValueError("baseline_scores must be a list")
            if cand_scores is not None and not isinstance(cand_scores, list):
                raise ValueError("candidate_scores must be a list")
            k_val = _num_int(body.get("k", 3), "k")
            min_pr = _num_float(body["min_pass_rate"], "min_pass_rate") if body.get("min_pass_rate") is not None else None
            min_ppk = (
                _num_float(body["min_pass_power_k"], "min_pass_power_k")
                if body.get("min_pass_power_k") is not None
                else None
            )
            max_reg_p = _num_float(body.get("max_regression_p", 0.05), "max_regression_p")
            verdict = await asyncio.to_thread(
                evaluate_statistical_gate,
                list(base_p),
                list(cand_p),
                baseline_scores=[_num_float(x, "baseline_scores") for x in base_scores]
                if base_scores is not None
                else None,
                candidate_scores=[_num_float(x, "candidate_scores") for x in cand_scores]
                if cand_scores is not None
                else None,
                k=k_val,
                min_pass_rate=min_pr,
                min_pass_power_k=min_ppk,
                max_regression_p=max_reg_p,
                require_improvement=bool(body.get("require_improvement", False)),
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"workspace_id": ws_id, "verdict": verdict.to_dict()})

    @router.post("/api/evals/arena/compare")
    async def api_evals_arena_compare(request: Request):
        _, init_err = _guardrail_auth_and_workspace(request, "evals:run", None)
        if init_err is not None:
            return init_err
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:run", body.get("workspace_id"))
        if err is not None:
            return err
        from openprogram.runtime.evals.statistics_and_judge import PairwiseArena, RubricCriterion

        try:
            rubric = tuple(
                RubricCriterion.from_dict(r)
                for r in (body.get("rubric") or ())
                if isinstance(r, dict)
            )
            arena = PairwiseArena(rubric=rubric)
            matches = body.get("matches")
            if isinstance(matches, list) and matches:
                if len(matches) > 200:
                    raise ValueError("matches list cannot exceed 200 entries")

                def _run_batch():
                    comps = [
                        arena.compare(
                            str(m.get("prompt") or ""),
                            str(m.get("output_a") or ""),
                            str(m.get("output_b") or ""),
                            candidate_a=str(m.get("candidate_a") or "A"),
                            candidate_b=str(m.get("candidate_b") or "B"),
                            reference=str(m.get("reference") or ""),
                        )
                        for m in matches
                        if isinstance(m, dict)
                    ]
                    return [c.to_dict() for c in comps], arena.rank_tournament(comps)

                comp_dicts, board = await asyncio.to_thread(_run_batch)
                return JSONResponse({
                    "workspace_id": ws_id,
                    "comparisons": comp_dicts,
                    "leaderboard": board,
                })

            comp = await asyncio.to_thread(
                arena.compare,
                str(body.get("prompt") or ""),
                str(body.get("output_a") or ""),
                str(body.get("output_b") or ""),
                candidate_a=str(body.get("candidate_a") or "A"),
                candidate_b=str(body.get("candidate_b") or "B"),
                reference=str(body.get("reference") or ""),
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"workspace_id": ws_id, "comparison": comp.to_dict()})

    @router.post("/api/evals/simulate")
    async def api_evals_simulate(request: Request):
        _, init_err = _guardrail_auth_and_workspace(request, "evals:run", None)
        if init_err is not None:
            return init_err
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:run", body.get("workspace_id"))
        if err is not None:
            return err
        scn_raw = body.get("scenario") if isinstance(body.get("scenario"), dict) else body
        from openprogram.operations.evals_optimizer import get_evals_optimizer
        from openprogram.runtime.evals.simulator import MultiTurnSimulator, SimulationScenario

        try:
            scenario = SimulationScenario.from_dict(scn_raw)
            n_trials = max(1, min(_num_int(body.get("n_trials", 1), "n_trials"), 20))
            k_val = _num_int(body.get("k", n_trials), "k")
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": f"invalid scenario: {exc}"}, status_code=400)

        agent_replies = body.get("agent_replies") if isinstance(body.get("agent_replies"), list) else []
        agent_tools = list(body.get("agent_tools") or ())
        prefix_tpl = str(body.get("agent_template") or "")

        def _inline_agent(messages, ctx):
            turn_i = int(ctx.get("turn", 0))
            if turn_i < len(agent_replies):
                reply = str(agent_replies[turn_i])
            else:
                last_user = messages[-1]["content"] if messages else ""
                reply = f"{prefix_tpl} {last_user}".strip()
            return {"output": reply, "tool_calls": agent_tools, "cost_usd": 0.001}

        sim = MultiTurnSimulator()
        suite = await sim.arun_scenario(scenario, _inline_agent, n_trials=n_trials, k=k_val)
        recorded = await asyncio.to_thread(
            get_evals_optimizer().record_simulation,
            suite,
            workspace_id=ws_id or "default",
        )
        return JSONResponse({"simulation": recorded})

    @router.get("/api/evals/simulations")
    async def api_evals_list_simulations(
        request: Request,
        workspace_id: str | None = None,
        scenario_id: str | None = None,
        limit: int = 50,
    ):
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", workspace_id)
        if err is not None:
            return err
        from openprogram.operations.evals_optimizer import get_evals_optimizer

        items = await asyncio.to_thread(
            get_evals_optimizer().list_simulations,
            workspace_id=ws_id or "default",
            scenario_id=scenario_id.strip() if isinstance(scenario_id, str) and scenario_id.strip() else None,
            limit=max(1, min(int(limit), 200)),
        )
        return JSONResponse({"workspace_id": ws_id, "simulations": items})

    @router.post("/api/evals/optimize")
    async def api_evals_optimize(request: Request):
        _, init_err = _guardrail_auth_and_workspace(request, "evals:write", None)
        if init_err is not None:
            return init_err
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:write", body.get("workspace_id"))
        if err is not None:
            return err
        auto_canary = bool(body.get("auto_start_canary", True))
        if auto_canary:
            _, rollout_err = _guardrail_auth_and_workspace(request, "prompts:manage", body.get("workspace_id"))
            if rollout_err is not None:
                return rollout_err
        actor, _, _ = _require_owner(request, scope="evals:write")
        prompt_name = str(body.get("prompt_name") or "").strip()
        baseline_tpl = str(body.get("baseline_template") or "")
        raw_scenarios = body.get("scenarios")
        if not prompt_name or not isinstance(raw_scenarios, list) or not raw_scenarios:
            return JSONResponse({"error": "prompt_name and non-empty scenarios list are required"}, status_code=400)
        if len(raw_scenarios) > 20:
            return JSONResponse({"error": "scenarios list cannot exceed 20 entries"}, status_code=400)

        from openprogram.operations.evals_optimizer import get_evals_optimizer
        from openprogram.runtime.evals.simulator import SimulationScenario

        try:
            scenarios = [SimulationScenario.from_dict(s) for s in raw_scenarios if isinstance(s, dict)]
            if not scenarios:
                return JSONResponse({"error": "no valid scenarios provided"}, status_code=400)
            base_ver = _num_int(body.get("baseline_version", 1), "baseline_version")
            n_trials = max(1, min(_num_int(body.get("n_trials", 2), "n_trials"), 10))
            rounds = max(1, min(_num_int(body.get("rounds", 2), "rounds"), 5))
            min_imp = _num_float(body.get("min_improvement", 0.05), "min_improvement")
            canary_pct = max(1, min(_num_int(body.get("canary_percent", 10), "canary_percent"), 100))
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        import re as _re

        def _rule_grounded_agent(template: str, messages, _ctx):
            # Models an LLM obeying prompt instructions extracted into template rules.
            last_u = messages[-1]["content"] if messages else ""
            required = _re.findall(r"explicitly includes `([^`]+)`", template)
            tools = _re.findall(r"invoke tool `([^`]+)`", template)
            parts = [last_u, *required]
            return {"output": " ".join(p for p in parts if p).strip(), "tool_calls": tools, "cost_usd": 0.002}

        try:
            report = await get_evals_optimizer().aoptimize_prompt(
                prompt_name,
                baseline_tpl,
                scenarios=scenarios,
                agent_runner=_rule_grounded_agent,
                workspace_id=ws_id or "default",
                baseline_version=base_ver,
                n_trials=n_trials,
                rounds=rounds,
                min_improvement=min_imp,
                auto_start_canary=auto_canary,
                canary_percent=canary_pct,
                actor=actor.get("principal_id") if isinstance(actor, dict) else None,
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"optimization": report})

    @router.get("/api/evals/optimizations")
    async def api_evals_list_optimizations(
        request: Request,
        workspace_id: str | None = None,
        prompt_name: str | None = None,
        limit: int = 50,
    ):
        ws_id, err = _guardrail_auth_and_workspace(request, "evals:read", workspace_id)
        if err is not None:
            return err
        from openprogram.operations.evals_optimizer import get_evals_optimizer

        items = await asyncio.to_thread(
            get_evals_optimizer().list_optimizations,
            workspace_id=ws_id or "default",
            prompt_name=prompt_name.strip() if isinstance(prompt_name, str) and prompt_name.strip() else None,
            limit=max(1, min(int(limit), 200)),
        )
        return JSONResponse({"workspace_id": ws_id, "optimizations": items})

    app.include_router(router)


__all__ = ["register"]
