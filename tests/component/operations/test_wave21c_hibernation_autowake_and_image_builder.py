"""Wave 21C tests: Live Memory+FS Hibernation, Sub-Second Auto-Wake Previews & Content-Addressed Image Builder."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend.cloud_sandboxes import FirecrackerMicroVMDriver
from openprogram.host.backend.env_image_builder import (
    ContentAddressedImageBuilder,
    EnvSpec,
    reset_env_image_builder,
)
from openprogram.host.backend.memory_checkpoint import decompress_state_payload
from openprogram.host.backend.sandbox_snapshots import reset_sandbox_snapshot_registry
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.execution import lifecycle as _routes_lifecycle
from openprogram.interfaces.server.routes.execution import sandbox_preview as _routes_sandbox_preview
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
from openprogram.interfaces.server.routes.settings import routing as _routes_routing  # noqa: F401
from openprogram.operations.sandbox_hibernator import (
    get_sandbox_hibernator,
    reset_sandbox_hibernator,
)
from openprogram.operations.sandbox_manager import (
    _MIGRATIONS as _MANAGER_MIGRATIONS,
    get_sandbox_manager,
    reset_sandbox_manager,
)
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.state.abac_policy import reset_abac_policy_engine
from openprogram.state.object_store import open_object_store, reset_default_object_store
from openprogram.state.sandbox.images import (
    _SQL_V1_POSTGRES as _IMAGES_SQL_POSTGRES,
    get_sandbox_image_store,
    reset_sandbox_image_store,
)


def _auth_state(port: int = 18100) -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=frozenset({f"http://127.0.0.1:{port}"}),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(state))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave21c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_sandbox_hibernator()
    reset_sandbox_manager()
    reset_env_image_builder()
    reset_sandbox_image_store()
    reset_sandbox_snapshot_registry()
    reset_default_object_store()
    reset_abac_policy_engine()
    reset_api_key_store()
    yield
    reset_sandbox_hibernator()
    reset_sandbox_manager()
    reset_env_image_builder()
    reset_sandbox_image_store()
    reset_sandbox_snapshot_registry()
    reset_default_object_store()
    reset_abac_policy_engine()
    reset_api_key_store()


def test_wave21c_live_memory_hibernation_resume_fork_live_and_firecracker():
    mgr = get_sandbox_manager()
    sbx = mgr.create_sandbox(driver="local_cow", workspace_id="ws-a", network_enabled=True)
    sid = sbx["sandbox_id"]
    mgr.write_file(sid, "state.txt", b"warm-checkpoint-data", workspace_id="ws-a")

    # 1. Hibernate with env + process manifest -> compresses & stores verified CAS artifact
    hib = mgr.hibernate_sandbox(
        sid,
        workspace_id="ws-a",
        execution_id="exec-1",
        step_index=3,
        env_state={"APP_MODE": "warm", "SESSION_STEP": "3"},
        process_manifest={"workers": ["jupyter:8888"]},
    )
    assert hib["sandbox"]["status"] == "hibernated"
    ckpt = hib["checkpoint"]
    assert ckpt["fs_snapshot_id"] is not None
    assert ckpt["mem_bytes"] > 0

    # Tampered compressed blob MUST fail SHA-256 verification
    blob = open_object_store().get(ckpt["mem_artifact_ref"])
    assert blob is not None
    tampered = bytearray(blob)
    tampered[0] ^= 0xFF
    with pytest.raises(ValueError, match="digest mismatch"):
        decompress_state_payload(bytes(tampered), expected_digest=ckpt["state_digest"])

    # 2. Executing a command on a hibernated sandbox transparently auto-wakes it and preserves env+FS
    out = mgr.exec_command(sid, "cat state.txt && printf '|%s' \"$APP_MODE\"", workspace_id="ws-a")
    assert out["exit_code"] == 0
    assert out["stdout"].strip() == "warm-checkpoint-data|warm"
    assert mgr.get_sandbox(sid, workspace_id="ws-a")["status"] == "ready"

    # 3. fork-live preserves both FS and env_state without mutating parent
    forked = mgr.fork_live_sandbox(sid, checkpoint_id=ckpt["checkpoint_id"], workspace_id="ws-a")
    child_id = forked["sandbox"]["sandbox_id"]
    mgr.write_file(child_id, "state.txt", b"child-branch-data", workspace_id="ws-a")
    child_out = mgr.exec_command(child_id, "cat state.txt && printf '|%s' \"$SESSION_STEP\"", workspace_id="ws-a")
    assert child_out["stdout"].strip() == "child-branch-data|3"
    assert mgr.read_file(sid, "state.txt", workspace_id="ws-a")["text"] == "warm-checkpoint-data"

    # 4. FirecrackerMicroVMDriver PUT /vm/snapshot, PUT /snapshot/load & PATCH /vm Resumed
    fc_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _fc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        fc_calls.append((request.method, request.url.path, body))
        if request.url.path == "/vm/boot":
            return httpx.Response(200, json={"vm_id": "fc-vm-1"})
        if request.url.path == "/vm/snapshot":
            return httpx.Response(200, json={"snapshot_path": body["snapshot_path"], "mem_file_path": body["mem_file_path"], "mem_bytes_b64": "SEVMTE8="})
        if request.url.path == "/snapshot/load":
            return httpx.Response(200, json={"vm_id": "fc-vm-resumed"})
        return httpx.Response(200, json={"ok": True})

    fc = FirecrackerMicroVMDriver(
        "http://127.0.0.1:9999",
        allow_private=True,
        transport=httpx.MockTransport(_fc_handler),
    )
    fc_box = mgr.create_sandbox(
        driver="firecracker",
        workspace_id="ws-a",
        driver_options={"control_url": "http://127.0.0.1:9999", "allow_private": True},
        backend_override=fc,
    )
    fc_hib = mgr.hibernate_sandbox(fc_box["sandbox_id"], workspace_id="ws-a", env_state={"FC_WARM": "yes"})
    assert fc_hib["sandbox"]["status"] == "hibernated"
    fc_res = mgr.resume_sandbox(fc_box["sandbox_id"], workspace_id="ws-a")
    assert fc_res["woke"] is True
    assert any(m == "PUT" and p == "/vm/snapshot" for m, p, _ in fc_calls)
    assert any(m == "PUT" and p == "/snapshot/load" for m, p, _ in fc_calls)
    assert any(m == "PATCH" and "/vm/" in p and (b or {}).get("state") == "Resumed" for m, p, b in fc_calls)


def test_wave21c_idle_autohibernate_and_concurrent_autowake_preview_proxy():
    now_clock = [1_750_000_000.0]
    reset_sandbox_hibernator()
    reset_sandbox_manager()
    from openprogram.operations import sandbox_hibernator as sh_mod
    from openprogram.operations import sandbox_manager as sm_mod

    sm_mod._DEFAULT_MANAGER = sm_mod.SandboxManager(clock=lambda: now_clock[0])
    sh_mod._DEFAULT_HIBERNATOR = sh_mod.SandboxHibernator(clock=lambda: now_clock[0])
    mgr = get_sandbox_manager()

    wake_count = {"n": 0}
    woken_evt = threading.Event()
    port = 18921

    sbx = mgr.create_sandbox(
        driver="local_cow",
        workspace_id="ws-preview",
        idle_hibernate_s=5.0,
        allow_local_loopback=True,
    )
    sid = sbx["sandbox_id"]
    exposed = mgr.expose_port(sid, port, workspace_id="ws-preview", allow_local_loopback=True)
    tok = exposed["token"]

    # ControlPlaneDaemons auto-hibernates once idle_hibernate_s elapses
    now_clock[0] += 10.0
    daemons = ControlPlaneDaemons()
    tick = asyncio.run(daemons.run_once())
    assert tick.sandboxes_hibernated == 1
    assert mgr.get_sandbox(sid)["status"] == "hibernated"

    def _on_wake(_rec: dict[str, Any]) -> None:
        wake_count["n"] += 1
        woken_evt.set()

    hibernator = get_sandbox_hibernator()
    hibernator.register_wake_hook(sid, _on_wake)

    app = FastAPI()
    _routes_sandboxes.register(app)
    _routes_sandbox_preview.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)

    async def _run_preview_e2e():
        async def _handle_tcp(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            # Verify sandbox already woke before preview proxy connects upstream
            assert woken_evt.is_set()
            body = b'{"status":"auto-woke-ok"}'
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + body
            )
            writer.write(resp)
            await writer.drain()
            writer.close()

        tcp_srv = await asyncio.start_server(_handle_tcp, "127.0.0.1", port)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18100",
            ) as client:
                url = f"/api/sandboxes/{sid}/preview/{port}/ping?preview_token={tok}"
                hdrs = {"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"}
                return await asyncio.gather(client.get(url, headers=hdrs), client.get(url, headers=hdrs))
        finally:
            tcp_srv.close()
            await tcp_srv.wait_closed()

    try:
        r1, r2 = asyncio.run(_run_preview_e2e())
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json() == {"status": "auto-woke-ok"}
        assert wake_count["n"] == 1
        assert (r1.headers.get("x-openprogram-auto-woke") == "1") or (r2.headers.get("x-openprogram-auto-woke") == "1")
        assert "sandbox" in (r1.headers.get("content-security-policy") or "")
        assert mgr.get_sandbox(sid)["status"] == "ready"
    finally:
        hibernator.register_wake_hook(sid, None)


def test_wave21c_cas_declarative_image_builder_singleflight_and_sandbox_boot():
    # 1. Reject shell injection in package lists
    with pytest.raises(ValueError, match="unsafe"):
        EnvSpec.from_dict({"pip_packages": ["numpy; rm -rf /"]})

    step_calls = {"n": 0}
    step_started = threading.Event()
    gate = threading.Event()

    def _custom_step(step: dict[str, Any], work_root: Path) -> dict[str, Any]:
        step_calls["n"] += 1
        if step["op"] == "pip":
            step_started.set()
            gate.wait(timeout=5.0)
        d = work_root / ".openprogram_env"
        d.mkdir(parents=True, exist_ok=True, mode=0o750)
        (d / f"{step['op']}.marker").write_text(json.dumps(step), encoding="utf-8")
        return {"ok": True}

    builder = ContentAddressedImageBuilder(step_executor=_custom_step)
    spec = {
        "base": "python:3.12-slim",
        "pip_packages": ["fastapi==0.115.0"],
        "env_vars": {"API_SECRET_TOKEN": "should-never-appear-in-sbom", "ENV": "staging"},
        "setup_commands": ["python3 -m pip check"],
    }

    # 2. Single-flight deduplication under concurrent identical builds via asyncio.to_thread
    async def _concurrent_builds() -> list[dict[str, Any]]:
        t_lead = asyncio.create_task(
            asyncio.to_thread(builder.build, name="py-web", spec=spec, workspace_id="ws-img")
        )
        await asyncio.to_thread(step_started.wait, 2.0)
        t_follow = asyncio.create_task(
            asyncio.to_thread(builder.build, name="py-web", spec=spec, workspace_id="ws-img")
        )
        await asyncio.sleep(0)
        gate.set()
        return list(await asyncio.gather(t_lead, t_follow))

    results = asyncio.run(_concurrent_builds())
    assert len(results) == 2
    res1, res2 = (results[0], results[1]) if not results[0]["deduplicated"] else (results[1], results[0])

    assert res1["image"]["image_id"] == res2["image"]["image_id"]
    assert res1["steps_executed"] == 4
    assert step_calls["n"] == 4  # Leader ran 4 steps ONCE; follower coalesced
    assert res2["deduplicated"] is True

    # SBOM leaks ZERO secret values
    sbom = res1["image"]["sbom"]
    assert "API_SECRET_TOKEN" in sbom["env_var_keys"]
    assert "should-never-appear-in-sbom" not in json.dumps(sbom)

    # 3. Extending base spec with 1 extra setup command hits earlier CAS layers cleanly!
    spec2 = {**spec, "setup_commands": ["python3 -m pip check", "echo extra-step"]}
    res3 = builder.build(name="py-web-v2", spec=spec2, workspace_id="ws-img")
    assert res3["cache_hits"] == 4
    assert res3["steps_executed"] == 1

    # 4. Booting sandbox from image_id materializes overlay files & seeds env vars
    mgr = get_sandbox_manager()
    sbx = mgr.create_sandbox(driver="local_cow", workspace_id="ws-img", image_id=res1["image"]["image_id"])
    assert sbx["image_id"] == res1["image"]["image_id"]
    exec_out = mgr.exec_command(sbx["sandbox_id"], "cat .openprogram_env/base.marker && printf '|%s' \"$ENV\"", workspace_id="ws-img")
    assert exec_out["exit_code"] == 0
    assert "|staging" in exec_out["stdout"]


def test_wave21c_live_fork_execution_security_sdk_v2_and_postgres_ddl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. Verify PostgreSQL DDL compliance (DOUBLE PRECISION/BIGINT, no bare REAL)
    assert "DOUBLE PRECISION" in _IMAGES_SQL_POSTGRES
    assert " REAL " not in _IMAGES_SQL_POSTGRES
    v7_pg = next(m.sql_postgres for m in _MANAGER_MIGRATIONS if m.version == 7)
    assert v7_pg is not None and "DOUBLE PRECISION" in v7_pg and " REAL " not in v7_pg

    # 2. Setup ExecutionStore for /api/executions/{id}/fork-live
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    exec_store.create_revision(manifest={"name": "wf-21c"}, revision_id="rev-21c")
    baseline = exec_store.create_execution(session_id="sess-21c", revision_id="rev-21c")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: exec_store)

    app = FastAPI()
    _routes_sandboxes.register(app)
    _routes_lifecycle.register(app)
    auth = _auth_state()
    wrapped = OwnerAuthMiddleware(app, auth)
    hdrs = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth.token}",
    }

    mgr = get_sandbox_manager()
    scoped_box = mgr.create_sandbox(driver="local_cow", workspace_id="default")
    mgr.write_file(scoped_box["sandbox_id"], "model.txt", b"checkpoint-v1", workspace_id="default")

    # Cross-workspace image isolation check (ws-other cannot read ws-default image)
    key_store = get_api_key_store()
    other_tok, _ = key_store.issue_key(
        name="other-ws-key",
        scopes=["sandboxes:read", "sandboxes:write"],
        workspace_id="ws-other",
    )

    with TestClient(wrapped) as client:
        # Auth-before-JSON: unauthenticated malformed JSON -> 401
        r_unauth = client.post(
            "/api/sandbox-images/build",
            content=b"{bad-json",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
        )
        assert r_unauth.status_code == 401

        # Shell injection -> 400
        r_bad_spec = client.post(
            "/api/sandbox-images/build",
            json={"name": "bad", "spec": {"npm_packages": ["lodash && id"]}},
            headers=hdrs,
        )
        assert r_bad_spec.status_code == 400

        class _Conn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=hdrs)
                    assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                    return res.json()

        async def _verify_async_sdk() -> tuple[str, str]:
            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth.token)
            sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]

            img_res = await sdk.sandboxes.images.build("sdk-env", {"pip_packages": ["httpx"]})
            iid = img_res["image"]["image_id"]
            imgs = await sdk.sandboxes.images.list()
            assert any(i["image_id"] == iid for i in imgs)

            hib_res = await sdk.sandboxes.hibernate(
                scoped_box["sandbox_id"],
                execution_id=baseline.execution_id,
                step_index=1,
                env_state={"LIVE_VAR": "from-ckpt"},
            )
            cp_id = hib_res["checkpoint"]["checkpoint_id"]
            res_wake = await sdk.sandboxes.resume(scoped_box["sandbox_id"])
            assert res_wake["woke"] is True

            fork_res = await sdk.sandboxes.fork_live(scoped_box["sandbox_id"], checkpoint_id=cp_id)
            assert fork_res["sandbox"]["metadata"]["forked_from_checkpoint_id"] == cp_id
            return iid, cp_id

        iid, cp_id = asyncio.run(_verify_async_sdk())

        # Cross-tenant key from ws-other gets 404 (anti-oracle) on ws-default image
        r_cross = client.get(
            f"/api/sandbox-images/{iid}",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100", "Authorization": f"Bearer {other_tok}"},
        )
        assert r_cross.status_code == 404

        # LiveForkRequest with sandbox_checkpoint_id restores both memory checkpoint & FS snapshot
        r_lf = client.post(
            f"/api/executions/{baseline.execution_id}/fork-live",
            json={"fork_at_step": 0, "sandbox_checkpoint_id": cp_id},
            headers=hdrs,
        )
        assert r_lf.status_code == 200
        lf_body = r_lf.json()
        assert lf_body["forked_sandbox"]["metadata"]["forked_from_checkpoint_id"] == cp_id

        # SSE build events endpoint returns event stream
        r_sse = client.get(f"/api/sandbox-images/{iid}/events", headers=hdrs)
        assert r_sse.status_code == 200
        assert "image.ready" in r_sse.text

        # Synchronous OpenProgram parity
        sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=auth.token)
        sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
        try:
            assert any(i["image_id"] == iid for i in sync_sdk.sandboxes.images.list())
            del_res = sync_sdk.sandboxes.images.delete(iid)
            assert del_res["deleted"] is True
            assert get_sandbox_image_store().get_image(iid) is None
        finally:
            sync_sdk.close()
