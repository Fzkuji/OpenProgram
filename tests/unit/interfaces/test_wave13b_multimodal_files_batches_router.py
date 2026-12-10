"""Comprehensive tests for Wave 13B: /v1/files, /v1/batches, multimodal /v1 endpoints,
and shared cross-worker SLA + prompt-cache telemetry in AdaptiveModelRouter.
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import reset_default_rate_limiter
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import anthropic_compatible as _routes_anthropic
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes import openai_files_batches as _routes_files_batches
from openprogram.interfaces.server.routes.settings import routing as _routes_routing
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.operations.telemetry import shutdown_runtime_metrics
from openprogram.operations.telemetry.metrics_export import reset_metrics_registry
from openprogram.state.api_batches import get_batch_job_store, reset_batch_job_store
from openprogram.state.api_files import get_api_file_store, reset_api_file_store
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


def _multipart_payload(filename: str, content: bytes, purpose: str, *, boundary: str = "opboundary13b") -> tuple[str, bytes]:
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="purpose"\r\n\r\n'
        f"{purpose}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", body


def test_v1_files_crud_mime_detection_and_workspace_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_api_file_store()
    reset_batch_job_store()
    reset_api_key_store()
    try:
        state = _auth_state()
        raw_app = FastAPI()
        _routes_files_batches.register(raw_app)
        _routes_openai.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)

        keys = get_api_key_store()
        key_ws_a, _ = keys.issue_key("ws-a", scopes=("chat:read", "chat:write"), workspace_id="ws-a")
        key_ws_b, _ = keys.issue_key("ws-b", scopes=("chat:read", "chat:write"), workspace_id="ws-b")

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            # Multipart PNG upload in ws-a detects image/png via magic bytes
            ctype, mp_body = _multipart_payload("diagram.png", _TINY_PNG, "vision")
            up = client.post(
                "/v1/files",
                headers={"Authorization": f"Bearer {key_ws_a}", "Content-Type": ctype},
                content=mp_body,
            )
            assert up.status_code == 200, up.text
            fmeta = up.json()
            assert fmeta["object"] == "file"
            assert fmeta["mime_type"] == "image/png"
            assert fmeta["purpose"] == "vision"
            assert fmeta["bytes"] == len(_TINY_PNG)
            file_id = fmeta["id"]

            # Download content back byte-for-byte in ws-a
            dl = client.get(f"/v1/files/{file_id}/content", headers={"Authorization": f"Bearer {key_ws_a}"})
            assert dl.status_code == 200
            assert dl.content == _TINY_PNG
            assert dl.headers["content-type"].startswith("image/png")

            # Workspace isolation: ws-b cannot list, retrieve, read, or delete ws-a's file
            assert client.get(f"/v1/files/{file_id}", headers={"Authorization": f"Bearer {key_ws_b}"}).status_code == 404
            assert client.get(f"/v1/files/{file_id}/content", headers={"Authorization": f"Bearer {key_ws_b}"}).status_code == 404
            assert client.delete(f"/v1/files/{file_id}", headers={"Authorization": f"Bearer {key_ws_b}"}).status_code == 404
            ws_b_list = client.get("/v1/files", headers={"Authorization": f"Bearer {key_ws_b}"}).json()["data"]
            assert ws_b_list == []

            # Bad purpose returns 400
            bad_up = client.post(
                "/v1/files",
                headers={"Authorization": f"Bearer {key_ws_a}"},
                json={"filename": "bad.txt", "purpose": "not_a_real_purpose", "content": "hi"},
            )
            assert bad_up.status_code == 400

            # Delete in ws-a succeeds and subsequent GET returns 404
            rm = client.delete(f"/v1/files/{file_id}", headers={"Authorization": f"Bearer {key_ws_a}"})
            assert rm.status_code == 200 and rm.json()["deleted"] is True
            assert client.get(f"/v1/files/{file_id}", headers={"Authorization": f"Bearer {key_ws_a}"}).status_code == 404
    finally:
        reset_api_file_store()
        reset_batch_job_store()
        reset_api_key_store()


def test_v1_batches_validation_execution_cancel_and_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_api_file_store()
    reset_batch_job_store()
    reset_api_key_store()
    try:
        state = _auth_state()
        raw_app = FastAPI()
        _routes_files_batches.register(raw_app)
        _routes_openai.register(raw_app)

        async def _fake_batch_executor(item: dict) -> tuple[int, dict]:
            if item["custom_id"] == "req-fail":
                return 400, {"error": "simulated item failure"}
            return 200, {"echo": item["body"]["input"], "custom_id": item["custom_id"]}

        raw_app.state.batch_item_executor = _fake_batch_executor
        app = OwnerAuthMiddleware(raw_app, auth_state=state)
        keys = get_api_key_store()
        key_a, _ = keys.issue_key("batch-a", scopes=("chat:read", "chat:write"), workspace_id="ws-a")
        key_b, _ = keys.issue_key("batch-b", scopes=("chat:read", "chat:write"), workspace_id="ws-b")

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            # Reject bad JSONL upfront
            bad_jsonl = '{"custom_id":"c1","method":"POST","url":"/v1/chat/completions","body":{}}\n'
            bad_up = client.post(
                "/v1/files",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"filename": "bad.jsonl", "purpose": "batch", "content": bad_jsonl},
            ).json()
            bad_batch = client.post(
                "/v1/batches",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"input_file_id": bad_up["id"], "endpoint": "/v1/responses"},
            )
            assert bad_batch.status_code == 400

            # Valid batch with one success and one item failure
            good_jsonl = (
                json.dumps({"custom_id": "req-ok", "method": "POST", "url": "/v1/responses", "body": {"model": "main", "input": "hello"}}) + "\n"
                + json.dumps({"custom_id": "req-fail", "method": "POST", "url": "/v1/responses", "body": {"model": "main", "input": "boom"}}) + "\n"
            )
            up = client.post(
                "/v1/files",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"filename": "jobs.jsonl", "purpose": "batch", "content": good_jsonl},
            ).json()

            res = client.post(
                "/v1/batches",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"input_file_id": up["id"], "endpoint": "/v1/responses", "metadata": {"team": "infra"}},
            )
            assert res.status_code == 200, res.text
            batch = res.json()
            assert batch["status"] == "completed"
            assert batch["discount_percent"] == 50
            assert batch["request_counts"] == {"total": 2, "completed": 1, "failed": 1}
            out_id = batch["output_file_id"]
            err_id = batch["error_file_id"]
            assert out_id and err_id

            # Download output & error JSONL via /v1/files/{id}/content
            out_lines = [
                json.loads(line)
                for line in client.get(f"/v1/files/{out_id}/content", headers={"Authorization": f"Bearer {key_a}"}).text.splitlines()
                if line.strip()
            ]
            err_lines = [
                json.loads(line)
                for line in client.get(f"/v1/files/{err_id}/content", headers={"Authorization": f"Bearer {key_a}"}).text.splitlines()
                if line.strip()
            ]
            assert out_lines[0]["custom_id"] == "req-ok"
            assert out_lines[0]["response"]["body"]["echo"] == "hello"
            assert err_lines[0]["custom_id"] == "req-fail"
            assert err_lines[0]["error"]["message"] == "simulated item failure"

            # Workspace isolation on batch retrieval & cancel
            assert client.get(f"/v1/batches/{batch['id']}", headers={"Authorization": f"Bearer {key_b}"}).status_code == 404
            assert client.post(f"/v1/batches/{batch['id']}/cancel", headers={"Authorization": f"Bearer {key_b}"}).status_code == 404

            # Deferred batch created without immediate execution can be cancelled
            defer_res = client.post(
                "/v1/batches",
                headers={"Authorization": f"Bearer {key_a}"},
                json={"input_file_id": up["id"], "endpoint": "/v1/responses", "execute_immediately": False},
            )
            assert defer_res.status_code == 200 and defer_res.json()["status"] == "validating"
            cancelled = client.post(
                f"/v1/batches/{defer_res.json()['id']}/cancel",
                headers={"Authorization": f"Bearer {key_a}"},
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelled"

        # Verify sync execute_batch works cleanly as well
        store = get_batch_job_store()
        up_sync = get_api_file_store().create_file(
            "sync.jsonl",
            (json.dumps({"custom_id": "s1", "method": "POST", "url": "/v1/responses", "body": {"input": "x"}}) + "\n").encode(),
            purpose="batch",
            workspace_id="ws-a",
        )
        sync_job = store.create_batch(input_file_id=up_sync["id"], endpoint="/v1/responses", workspace_id="ws-a")
        done_sync = store.execute_batch(sync_job["id"], lambda item: (200, {"ok": item["custom_id"]}))
        assert done_sync["status"] == "completed" and done_sync["request_counts"]["completed"] == 1
    finally:
        reset_api_file_store()
        reset_batch_job_store()
        reset_api_key_store()


def test_multimodal_attachments_threaded_through_v1_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_api_file_store()
    reset_api_key_store()
    try:
        from openprogram.runtime.agent_registry import manager
        import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
        import openprogram.state.store.session.conversation_work as conv_work_mod

        spec = manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0)
        monkeypatch.setattr(manager, "list_ids", lambda: ["main"])
        monkeypatch.setattr(manager, "get", lambda agent_id: spec if agent_id == "main" else None)
        monkeypatch.setattr(manager, "get_default", lambda: spec)

        captured_calls: list[dict] = []

        async def _passthrough_run_for_conv(conv_id, fn, *args, **kwargs):
            return fn(*args, **kwargs)

        def _fake_start_owner_turn(session_id, agent_id, text, **kwargs):
            captured_calls.append({"session_id": session_id, "agent_id": agent_id, "text": text, **kwargs})
            on_done = kwargs.get("on_done")
            if callable(on_done):
                fake_res = type(
                    "Res",
                    (),
                    {
                        "final_text": "vision ok",
                        "error_message": None,
                        "stop_reason": "stop",
                        "usage": {"input_tokens": 5, "output_tokens": 3},
                    },
                )()
                on_done(fake_res)
            return "exec-mm-1"

        monkeypatch.setattr(conv_work_mod, "run_for_conversation", _passthrough_run_for_conv)
        monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start_owner_turn)
        monkeypatch.setattr(_routes_openai, "_new_conversation", lambda agent_id, authority=None: "api_mm_sess")

        state = _auth_state()
        raw_app = FastAPI()
        _routes_anthropic.register(raw_app)
        _routes_files_batches.register(raw_app)
        _routes_openai.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)

        files = get_api_file_store()
        img_file = files.create_file("cat.png", _TINY_PNG, purpose="vision", workspace_id="default")
        pdf_file = files.create_file("spec.pdf", b"%PDF-1.4\n%%EOF\n", purpose="assistants", workspace_id="default")
        txt_file = files.create_file("notes.txt", b"hello notes", purpose="assistants", workspace_id="default")

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            hdr = {"Authorization": f"Bearer {state.token}"}

            # 1) SSRF loopback URL must be blocked with 400
            ssrf_res = client.post(
                "/v1/chat/completions",
                headers=hdr,
                json={
                    "model": "main",
                    "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://127.0.0.1:9000/a.png"}}]}],
                },
            )
            assert ssrf_res.status_code == 400

            # 2) Valid /v1/chat/completions with base64 data URI, external IP literal URL, audio, and file_id
            b64_png = base64.b64encode(_TINY_PNG).decode("ascii")
            b64_wav = base64.b64encode(b"RIFF\x00\x00\x00\x00WAVE").decode("ascii")
            chat_res = client.post(
                "/v1/chat/completions",
                headers=hdr,
                json={
                    "model": "main",
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Inspect these"},
                            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_png}"}},
                            {"type": "image_url", "image_url": {"url": "https://1.1.1.1/public.png"}},
                            {"type": "file", "file": {"file_id": pdf_file["id"]}},
                            {"type": "input_audio", "input_audio": {"data": b64_wav, "format": "wav"}},
                        ],
                    }],
                },
            )
            assert chat_res.status_code == 200, chat_res.text
            atts_chat = captured_calls[-1]["attachments"]
            assert [a["type"] for a in atts_chat] == ["image", "image_url", "document", "audio"]
            assert atts_chat[2]["filename"] == "spec.pdf"

            # 3) /v1/responses with input_image file_id + text input_file inlined
            resp_res = client.post(
                "/v1/responses",
                headers=hdr,
                json={
                    "model": "main",
                    "input": [
                        {"type": "input_image", "file_id": img_file["id"]},
                        {"type": "input_file", "file_id": txt_file["id"]},
                    ],
                },
            )
            assert resp_res.status_code == 200, resp_res.text
            assert "hello notes" in captured_calls[-1]["text"]
            assert captured_calls[-1]["attachments"][0]["type"] == "image"
            assert captured_calls[-1]["attachments"][0]["media_type"] == "image/png"

            # 4) /v1/messages (Anthropic) with image + document blocks
            ant_res = client.post(
                "/v1/messages",
                headers=hdr,
                json={
                    "model": "main",
                    "max_tokens": 64,
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64_png}},
                            {"type": "document", "title": "Spec", "source": {"type": "file", "file_id": pdf_file["id"]}},
                            {"type": "document", "title": "Readme", "source": {"type": "text", "data": "inline doc body"}},
                        ],
                    }],
                },
            )
            assert ant_res.status_code == 200, ant_res.text
            assert "inline doc body" in captured_calls[-1]["text"]
            assert [a["type"] for a in captured_calls[-1]["attachments"]] == ["image", "document"]
    finally:
        reset_api_file_store()
        reset_api_key_store()


def test_shared_router_sla_prompt_cache_telemetry_and_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_metrics_registry()
    shutdown_runtime_metrics()
    reset_default_rate_limiter()
    reset_api_key_store()
    reset_adaptive_model_router()

    adapter = LocalSQLiteStateAdapter(tmp_path / "shared_router.sqlite")
    now_box = [1_700_000_000.0]
    try:
        r1 = AdaptiveModelRouter(adapter=adapter, clock=lambda: now_box[0], error_cooldown_s=30.0)
        r2 = AdaptiveModelRouter(adapter=adapter, clock=lambda: now_box[0], error_cooldown_s=30.0)

        # Worker 1 records high cache hit rate + low latency on anthropic, slow + errors on openai
        r1.record_outcome("anthropic", "claude-4", latency_ms=40.0, ok=True, cache_read_tokens=850, input_tokens=1000)
        r1.record_outcome("openai", "gpt-5", latency_ms=450.0, ok=False, cache_read_tokens=0, input_tokens=500)
        r1.record_prefix_affinity("sess-cache-1", "anthropic", "claude-4", ttl_s=60.0)

        # Worker 2 reads shared prefix affinity and SLA telemetry immediately
        assert r2.get_pinned_route("sess-cache-1") == ("anthropic", "claude-4")
        assert r2.sync_from_shared() == 2

        c_fast = ModelRouteCandidate(provider="anthropic", model_id="claude-4", cost_per_1k=1.0, priority=1)
        c_bad = ModelRouteCandidate(provider="openai", model_id="gpt-5", cost_per_1k=1.0, priority=0)
        best = r2.select_best([c_bad, c_fast], prefix_key="sess-cache-1", sla_budget_ms=100.0)
        assert best == c_fast
        assert r2.sla_summary()["avg_cache_hit_rate"] > 0.4

        # Advancing clock past prefix TTL (60s) & error cooldown expires them cleanly
        now_box[0] += 70.0
        assert r2.get_pinned_route("sess-cache-1") is None
        openai_row = [r for r in r2.snapshot() if r["provider"] == "openai"][0]
        assert openai_row["in_cooldown"] is False
        assert openai_row["cooldown_remaining_s"] == 0.0
        # Subsequent successful recoveries bring EWMA error rate below 0.5
        for _ in range(3):
            r2.record_outcome("openai", "gpt-5", latency_ms=80.0, ok=True)
        assert not r2.is_degraded("openai", "gpt-5", min_samples=1)

        # HTTP /api/routing/health + /metrics gauges
        global_router = get_adaptive_model_router()
        global_router.record_outcome("anthropic", "claude-4", latency_ms=55.0, ok=True, cache_read_tokens=600, input_tokens=1000)

        state = _auth_state()
        raw_app = FastAPI()
        _routes_routing.register(raw_app)
        _routes_system.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)
        read_key, _ = get_api_key_store().issue_key("ops-read", scopes=("read:*",))
        write_key, _ = get_api_key_store().issue_key("ops-write", scopes=("chat:write",))

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            assert client.get("/api/routing/health", headers={"Authorization": f"Bearer {write_key}"}).status_code == 403
            health_res = client.get("/api/routing/health", headers={"Authorization": f"Bearer {read_key}"})
            assert health_res.status_code == 200
            payload = health_res.json()
            assert payload["summary"]["total_routes"] >= 1
            assert payload["routes"][0]["p95_latency_ms"] >= 55.0
            assert payload["routes"][0]["ewma_cache_hit_rate"] == pytest.approx(0.6)

            metrics_res = client.get("/metrics", headers={"Authorization": f"Bearer {read_key}"})
            assert metrics_res.status_code == 200
            assert "openprogram_provider_p95_latency_ms" in metrics_res.text
            assert "openprogram_provider_cache_hit_rate" in metrics_res.text
    finally:
        adapter.close()
        shutdown_runtime_metrics()
        reset_default_rate_limiter()
        reset_metrics_registry()
        reset_api_key_store()
        reset_adaptive_model_router()
        assert asyncio.run(asyncio.sleep(0, result=True))
