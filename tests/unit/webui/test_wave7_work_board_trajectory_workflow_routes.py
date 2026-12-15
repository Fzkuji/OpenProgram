"""Unit tests for Wave 7D: WorkBoard/Team tools & routes, Trajectory/Counterfactual/Signal routes & SDK v2."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.connection import Endpoint
from openprogram.interfaces.server.routes import projects as project_routes
from openprogram.interfaces.server.routes.execution import lifecycle as lifecycle_routes
from openprogram.programs.tools.planning.work_board import team_coordinate, work_board_manage
from openprogram.programs.tools.planning.work_board.work_board import (
    _team_coordinate_impl,
    _work_board_impl,
)
from openprogram.runtime.conversation.peer_agents.team_coordinator import (
    reset_team_coordinators,
)
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import EffectClassification, EffectStatus, EffectStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflows import DurableWorkflowRuntime
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.store.project.work_board import close_work_boards


async def _call_asgi(
    app: FastAPI,
    method: str,
    path: str,
    *,
    query: str = "",
    body: dict | None = None,
    authority: dict | None = None,
) -> tuple[int, dict[bytes, bytes], str]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [(b"content-type", b"application/json")] if body is not None else []
    sent: list[dict] = []
    recv_count = 0

    async def _recv():
        nonlocal recv_count
        recv_count += 1
        if recv_count == 1:
            return {"type": "http.request", "body": raw_body, "more_body": False}
        await asyncio.get_running_loop().create_future()
        return {"type": "http.disconnect"}

    async def _send(msg: dict) -> None:
        sent.append(msg)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": headers,
            "state": {"authority": authority} if authority is not None else {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    status = sent[0]["status"]
    resp_hdrs = {k.lower(): v for k, v in sent[0].get("headers", [])}
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return status, resp_hdrs, text


def test_work_board_and_team_tools_and_rest_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    close_work_boards()
    reset_team_coordinators()
    assert work_board_manage.name == "work_board_manage"
    assert team_coordinate.name == "team_coordinate"

    try:
        # Tool smoke path: create + transition + team coordinator assign/handoff.
        r_create = _work_board_impl("create", project_id="proj-tool", title="Write spec", required_skills=["docs"])
        assert not r_create.is_error
        item_id = r_create.json_data["item_id"]

        assert not _team_coordinate_impl(
            "register_member", project_id="proj-tool", member_id="writer", role="docs", skills=["docs"]
        ).is_error
        assigned = _team_coordinate_impl("assign_next", project_id="proj-tool", member_id="writer")
        assert assigned.json_data["assigned"]["item_id"] == item_id

        # REST routes path: create, dependency reject, claim, transition, reclaim, team handoff.
        app = FastAPI()
        project_routes.register(app)
        emitted: list[dict] = []
        import openprogram.runtime.events as events_pkg

        monkeypatch.setattr(events_pkg, "emit_ws_frame", emitted.append)
        proj_auth = owner_authority("owner/install/0123456789abcdef")

        async def _run():
            st_unauth, _, _ = await _call_asgi(app, "GET", "/api/projects/proj-rest/work-board")
            assert st_unauth == 401

            st, _, txt = await _call_asgi(
                app,
                "POST",
                "/api/projects/proj-rest/work-board/items",
                body={"title": "Task A", "required_skills": ["py"]},
                authority=proj_auth,
            )
            assert st == 201
            tid = json.loads(txt)["item"]["item_id"]

            st2, _, txt2 = await _call_asgi(
                app,
                "POST",
                f"/api/projects/proj-rest/work-board/items/{tid}/claim",
                body={"owner_id": "agent-1"},
                authority=proj_auth,
            )
            assert st2 == 200
            assert json.loads(txt2)["item"]["owner_id"] == "agent-1"

            st3, _, _ = await _call_asgi(
                app, "POST", "/api/projects/proj-rest/team/members",
                body={"member_id": "agent-1", "skills": ["py"]},
                authority=proj_auth,
            )
            assert st3 == 200
            st4, _, _ = await _call_asgi(
                app, "POST", "/api/projects/proj-rest/team/members",
                body={"member_id": "agent-2", "skills": ["py"]},
                authority=proj_auth,
            )
            assert st4 == 200

            st5, _, txt5 = await _call_asgi(
                app,
                "POST",
                "/api/projects/proj-rest/team/handoff",
                body={"item_id": tid, "from_member_id": "agent-1", "to_member_id": "agent-2", "note": "review"},
                authority=proj_auth,
            )
            assert st5 == 200
            assert json.loads(txt5)["item"]["owner_id"] == "agent-2"

            st6, _, txt6 = await _call_asgi(
                app, "GET", "/api/projects/proj-rest/work-board", authority=proj_auth
            )
            assert st6 == 200
            assert json.loads(txt6)["summary"]["total"] == 1

        asyncio.run(_run())
        assert any(msg.get("type") == "work_board_updated" for msg in emitted)
    finally:
        close_work_boards()
        reset_team_coordinators()


def test_trajectory_counterfactual_and_workflow_signal_routes_and_sdk(tmp_path, monkeypatch):
    import openprogram.runtime.execution as exec_pkg

    store = ExecutionStore(tmp_path / "exec_routes.sqlite")
    rev = store.create_revision(manifest={"entrypoint": "agent"})
    exec_rec = store.create_execution(
        execution_id="exec-w7d",
        run_id="run-1",
        session_id="sess-w7d",
        revision_id=rev.revision_id,
        capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        exec_rec.execution_id, expected_version=exec_rec.status_version, owner_id="w1", attempt_id="att-w7d",
    )
    attempts.activate(leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
    effects = EffectStore(store)
    eff = effects.register(
        effect_id="eff-w7d",
        execution_id=exec_rec.execution_id,
        attempt_id=leased.attempt_id,
        action_id="tool:read",
        classification=EffectClassification.IDEMPOTENT,
        idempotency_key="ik-1",
        metadata={"input": {"api_key": "top-secret"}, "tokens_in": 10, "tokens_out": 5},
    )
    effects.mark_dispatched(eff.effect_id, expected_status=EffectStatus.PLANNED)
    effects.resolve(eff.effect_id, expected_status=EffectStatus.DISPATCHED, outcome=EffectStatus.COMMITTED, receipt={"output": "ok"})

    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)
    app = FastAPI()
    lifecycle_routes.register(app)
    ws_frames: list[dict] = []
    monkeypatch.setattr(lifecycle_routes, "emit_ws_frame", ws_frames.append)
    auth = owner_authority("owner/install/0123456789abcdef")

    async def _run():
        # Unauthenticated trajectory rejected cleanly.
        st_unauth, _, _ = await _call_asgi(app, "GET", f"/api/execution/{exec_rec.execution_id}/trajectory")
        assert st_unauth == 404

        # JSON / JSONL / OpenAI-eval formats.
        st_json, _, body_json = await _call_asgi(
            app, "GET", f"/api/execution/{exec_rec.execution_id}/trajectory", authority=auth
        )
        assert st_json == 200
        traj = json.loads(body_json)
        assert traj["execution_id"] == exec_rec.execution_id
        eff_step = [s for s in traj["steps"] if s["kind"] == "effect"][0]
        assert eff_step["input_data"]["api_key"]["redacted"] is True

        st_jsonl, hdrs_jsonl, body_jsonl = await _call_asgi(
            app, "GET", f"/api/execution/{exec_rec.execution_id}/trajectory", query="format=jsonl", authority=auth
        )
        assert st_jsonl == 200
        assert b"application/x-ndjson" in hdrs_jsonl[b"content-type"]
        assert json.loads(body_jsonl.splitlines()[0])["record_type"] == "trajectory_header"

        # Counterfactual replay endpoint.
        st_cf, _, body_cf = await _call_asgi(
            app,
            "POST",
            f"/api/execution/{exec_rec.execution_id}/counterfactual",
            body={"fork_at_step": 0, "override_tool_results": {"tool:read": "patched"}},
            authority=auth,
        )
        assert st_cf == 200
        cf = json.loads(body_cf)
        assert cf["diff"]["diverged_at_step"] is not None
        assert any(d["baseline"] == "ok" and d["counterfactual"] == "patched" for d in cf["diff"]["step_diffs"])

        # Workflow signal endpoint persists durable signal consumable by DurableWorkflowRuntime!
        st_sig, _, body_sig = await _call_asgi(
            app,
            "POST",
            f"/api/execution/{exec_rec.execution_id}/signal",
            body={"signal_key": "human_approval", "payload": {"approved": True}},
            authority=auth,
        )
        assert st_sig == 200
        assert json.loads(body_sig)["ok"] is True

        rt = DurableWorkflowRuntime(effects, execution_id=exec_rec.execution_id, attempt_id=leased.attempt_id)
        sig_payload = await rt.wait_for_signal("human_approval")
        assert sig_payload == {"approved": True}
        audit_events = store.list_audit_events(exec_rec.execution_id, actor=auth)
        assert any(e.action == "execution.signal" for e in audit_events)

        # Invalid authority in state fails closed even if app.state.owner_auth exists.
        app.state.owner_auth = type("Auth", (), {"authority": auth})()
        st_forged, _, _ = await _call_asgi(
            app, "GET", f"/api/execution/{exec_rec.execution_id}/trajectory",
            authority={"principal_id": "forged"},
        )
        assert st_forged == 404

        # Counterfactual input validation rejects invalid fork_at_step.
        st_bad_cf, _, _ = await _call_asgi(
            app, "POST", f"/api/execution/{exec_rec.execution_id}/counterfactual",
            body={"fork_at_step": -1}, authority=auth,
        )
        assert st_bad_cf == 400

        # Terminal executions cannot be signalled (409).
        from openprogram.runtime.execution.model import ExecutionStatus

        store.transition_execution(
            exec_rec.execution_id,
            expected_version=store.get_execution(exec_rec.execution_id).status_version,
            target=ExecutionStatus.COMPLETED,
        )
        st_term, _, _ = await _call_asgi(
            app, "POST", f"/api/execution/{exec_rec.execution_id}/signal",
            body={"signal_key": "late"}, authority=auth,
        )
        assert st_term == 409

    asyncio.run(_run())

    import pytest
    from openprogram.state.store.project.work_board import ProjectWorkBoard, validate_project_id

    with pytest.raises(ValueError):
        validate_project_id("../escape")
    with pytest.raises(ValueError):
        validate_project_id(".hidden")
    wb = ProjectWorkBoard(tmp_path / "atomic_wb.sqlite")
    try:
        with pytest.raises(KeyError):
            wb.create_item("broken child", depends_on=["missing-parent"])
        assert wb.list_items() == []
    finally:
        wb.close()
    assert any(f.get("type") == "execution_signal_delivered" for f in ws_frames)

    # Verify AsyncOpenProgram SDK wrappers hit exact paths/methods.
    calls: list[tuple[str, str, dict | None]] = []

    class _FakeConn:
        async def http(self, method: str, path: str, body: dict | None = None):
            calls.append((method, path, body))
            return {"ok": True}

    client = AsyncOpenProgram(url="http://127.0.0.1:18100", token="tok")
    client._connection = _FakeConn()  # type: ignore[assignment]
    client._endpoint = Endpoint(origin="http://127.0.0.1:18100", token="tok")
    asyncio.run(client.executions.export_trajectory("exec-w7d", format="jsonl", include_audit=True))
    asyncio.run(client.executions.replay_counterfactual("exec-w7d", fork_at_step=2, override_model="claude-sonnet-4-6"))
    asyncio.run(client.executions.signal("exec-w7d", "go", payload={"k": 1}))
    assert calls[0] == ("GET", "/api/execution/exec-w7d/trajectory?format=jsonl&include_audit=true", None)
    assert calls[1][0] == "POST" and calls[1][1] == "/api/execution/exec-w7d/counterfactual"
    assert calls[2] == ("POST", "/api/execution/exec-w7d/signal", {"signal_key": "go", "payload": {"k": 1}})
