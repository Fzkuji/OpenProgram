"""Wave 18D tests: persistent sandbox volumes, signed HTTP preview proxy, file watch SSE, sandboxed PTC, and GPU/region fleet placement."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
import shutil
import sys
import tarfile
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host import sandbox
from openprogram.host.backend.docker import DockerBackend
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    get_api_key_store,
    request_usage_scope,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import (
    sandbox_preview as _routes_sandbox_preview,
    sandboxes as _routes_sandboxes,
)
from openprogram.operations.sandbox_manager import get_sandbox_manager, reset_sandbox_manager
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent
from openprogram.runtime.ptc.broker import PTCToolBroker
from openprogram.runtime.ptc.runner import PTCIsolationError, run_ptc_code
from openprogram.state.abac_policy import reset_abac_policy_engine
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from openprogram.state.org_hierarchy import (
    PolicySpec,
    get_org_hierarchy_store,
    reset_org_hierarchy_store,
)
from openprogram.state.sandbox.volumes import get_sandbox_volume_store, reset_sandbox_volume_store
from tests.support.state_backend import own_state_backend  # noqa: F401

_OWNER_RAW = bytes.fromhex("ab" * 32)


def _reset_wave18d_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    reset_sandbox_manager()
    reset_sandbox_volume_store()
    reset_dlp_engine()
    reset_org_hierarchy_store()
    reset_abac_policy_engine()
    reset_api_key_store()


def _make_auth_app() -> tuple[FastAPI, OwnerAuthState, Any]:
    app = FastAPI()

    @app.middleware("http")
    async def _attach_usage(request, call_next):
        with request_usage_scope(request.scope):
            return await call_next(request)

    _routes_sandbox_preview.register(app)
    _routes_sandboxes.register(app)
    auth_state = OwnerAuthState.from_raw_token(
        _OWNER_RAW,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18200,
        allowed_origins=(),
    )
    wrapped = OwnerAuthMiddleware(app, auth_state)
    return app, auth_state, wrapped


def test_persistent_volumes_locking_snapshots_and_cross_sandbox_persistence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave18d_state(monkeypatch, tmp_path)
    store = get_sandbox_volume_store()
    vol = store.create_volume(name="dataset-cache", workspace_id="ws-a", org_id="org-1", max_size_mb=64)
    assert vol.volume_id.startswith("vol-")

    mgr = get_sandbox_manager()
    sb1 = mgr.create_sandbox(
        driver="local_cow",
        workspace_id="ws-a",
        org_id="org-1",
        volumes=[{"volume_id": vol.volume_id, "mount_path": "/mnt/data", "read_only": False}],
    )
    sb1_id = sb1["sandbox_id"]

    # Exclusive RW lock prevents another sandbox from attaching RW at the same time
    with pytest.raises(ValueError, match="conflicting mode"):
        mgr.create_sandbox(
            driver="local_cow",
            workspace_id="ws-a",
            org_id="org-1",
            volumes=[{"volume_id": vol.volume_id, "mount_path": "/mnt/other", "read_only": False}],
        )

    # Write inside sb1 mounted path -> sync & delete -> persist into volume store
    mgr.write_file(sb1_id, "mnt/data/hello.txt", b"persistent-v1", workspace_id="ws-a")
    assert mgr.delete_sandbox(sb1_id, workspace_id="ws-a") is True

    # Delete non-empty or check snapshot + restore
    snap = store.snapshot_volume(vol.volume_id, label="v1")
    assert snap.size_bytes > 0

    # Mount in sb2 (RW) and sb3? First test persistence in sb2 + overwrite -> restore snapshot
    sb2 = mgr.create_sandbox(
        driver="local_cow",
        workspace_id="ws-a",
        org_id="org-1",
        volumes=[{"volume_id": vol.volume_id, "mount_path": "/mnt/data", "read_only": False}],
    )
    sb2_id = sb2["sandbox_id"]
    read1 = mgr.read_file(sb2_id, "mnt/data/hello.txt", workspace_id="ws-a")
    assert base64.b64decode(read1["content_b64"]) == b"persistent-v1"

    # Modify volume directly after detaching sb2 and test snapshot restore
    mgr.write_file(sb2_id, "mnt/data/hello.txt", b"corrupted-v2", workspace_id="ws-a")
    mgr.write_file(sb2_id, "mnt/data/extra.txt", b"extra", workspace_id="ws-a")
    mgr.delete_sandbox(sb2_id, workspace_id="ws-a")

    store.restore_snapshot(vol.volume_id, snap.snapshot_id)
    vol_dir = store.volume_dir(vol.volume_id)
    assert (vol_dir / "hello.txt").read_bytes() == b"persistent-v1"
    assert not (vol_dir / "extra.txt").exists()

    # Path traversal tar member rejection on snapshot restore
    evil_snap_path = Path(snap.archive_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="../escape.txt")
        data = b"pwn"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    evil_snap_path.write_bytes(buf.getvalue())
    with pytest.raises(PermissionError, match="path traversal"):
        store.restore_snapshot(vol.volume_id, snap.snapshot_id)

    # Shared RO attach lock allows multiple sandboxes concurrently
    sb_ro1 = mgr.create_sandbox(
        driver="local_cow",
        workspace_id="ws-a",
        org_id="org-1",
        volumes=[{"volume_id": vol.volume_id, "mount_path": "/mnt/ro", "read_only": True}],
    )
    sb_ro2 = mgr.create_sandbox(
        driver="local_cow",
        workspace_id="ws-a",
        org_id="org-1",
        volumes=[{"volume_id": vol.volume_id, "mount_path": "/mnt/ro", "read_only": True}],
    )
    assert len(store.list_attachments(volume_id=vol.volume_id)) == 2
    with pytest.raises(ValueError, match="currently attached"):
        store.delete_volume(vol.volume_id)
    mgr.delete_sandbox(sb_ro1["sandbox_id"], workspace_id="ws-a")
    mgr.delete_sandbox(sb_ro2["sandbox_id"], workspace_id="ws-a")
    assert store.delete_volume(vol.volume_id) is True


def test_signed_preview_proxy_security_headers_dlp_and_cross_tenant_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave18d_state(monkeypatch, tmp_path)
    seen_requests: list[dict[str, Any]] = []
    upstream_payload = {"body_json": {"secret": "sk-proj-1234567890abcdef12345678"}}

    async def _handle_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            lines = raw_head.decode("latin-1").split("\r\n")
            req_line = lines[0].split(" ", 2)
            req_path = req_line[1] if len(req_line) >= 2 else "/"
            hdrs: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            seen_requests.append({"path": req_path, "headers": hdrs})
            body = json.dumps(upstream_payload["body_json"]).encode("utf-8")
            resp_head = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                "Set-Cookie: upstream_secret=should_strip\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            writer.write(resp_head + body)
            await writer.drain()
        finally:
            writer.close()

    async def _scenario() -> None:
        srv = await asyncio.start_server(_handle_upstream, "127.0.0.1", 0)
        upstream_port = srv.sockets[0].getsockname()[1]
        try:
            _app, auth_state, wrapped = _make_auth_app()
            owner_hdr = {"Authorization": f"Bearer {auth_state.token}"}

            keys = get_api_key_store()
            key_a, _ = keys.issue_key(
                "ws-a-key",
                workspace_id="ws-a",
                scopes=("sandboxes:manage", "sandboxes:read", "sandboxes:write"),
            )
            key_b, _ = keys.issue_key(
                "ws-b-key",
                workspace_id="ws-b",
                scopes=("sandboxes:manage", "sandboxes:read", "sandboxes:write"),
            )
            hdr_a = {"Authorization": f"Bearer {key_a}"}
            hdr_b = {"Authorization": f"Bearer {key_b}"}

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18200",
            ) as client:
                cr = await client.post(
                    "/api/sandboxes",
                    headers=hdr_a,
                    json={"driver": "local_cow", "region": "us-east-1"},
                )
                assert cr.status_code == 200
                sb_id = cr.json()["sandbox"]["sandbox_id"]

                # SSRF non-loopback target host rejected (403)
                ssrf = await client.post(
                    f"/api/sandboxes/{sb_id}/ports",
                    headers=hdr_a,
                    json={"port": 8080, "target_host": "169.254.169.254", "target_port": 80},
                )
                assert ssrf.status_code == 403

                # Cross-tenant key ws-b cannot expose/read ws-a sandbox (returns 403/404 without leaking existence)
                cross = await client.post(
                    f"/api/sandboxes/{sb_id}/ports",
                    headers=hdr_b,
                    json={"port": upstream_port},
                )
                assert cross.status_code in (403, 404)

                # Expose loopback port (owner scope for local_cow host loopback)
                exp_resp = await client.post(
                    f"/api/sandboxes/{sb_id}/ports",
                    headers=owner_hdr,
                    json={"port": 8080, "target_host": "127.0.0.1", "target_port": upstream_port, "label": "api"},
                )
                assert exp_resp.status_code == 200
                preview_token = exp_resp.json()["token"]
                assert preview_token.startswith("opv1.")

                # Enable DLP redaction on ws-a
                get_dlp_engine().set_policy(
                    DLPPolicy.from_dict({
                        "enabled": True,
                        "mode": "redact",
                        "custom_patterns": [["sk_secret", r"sk-proj-[A-Za-z0-9]{12,}"]],
                    }),
                    workspace_id="ws-a",
                )

                # Unauthenticated request using ?preview_token= + foo=bar & Cookie/Token headers
                seen_requests.clear()
                r_qs = await client.get(
                    f"/api/sandboxes/{sb_id}/preview/8080/items?preview_token={preview_token}&foo=bar",
                    headers={"Cookie": "owner_session=leak", "X-OpenProgram-Preview-Token": preview_token},
                )
                assert r_qs.status_code == 200
                assert r_qs.headers.get("content-security-policy") == "sandbox allow-scripts allow-forms"
                assert r_qs.headers.get("x-content-type-options") == "nosniff"
                assert r_qs.headers.get("x-frame-options") == "SAMEORIGIN"
                assert r_qs.headers.get("referrer-policy") == "no-referrer"
                assert "set-cookie" not in {k.lower() for k in r_qs.headers.keys()}
                assert ("[DLP REDACTED]" in r_qs.text) or ("[secret removed]" in r_qs.text)
                assert "sk-proj-" not in r_qs.text

                # Verify query param preview_token & inbound cookie/preview-token were stripped before upstream
                assert len(seen_requests) == 1
                assert seen_requests[0]["path"] == "/items?foo=bar"
                assert "cookie" not in seen_requests[0]["headers"]
                assert "x-openprogram-preview-token" not in seen_requests[0]["headers"]

                # Switch DLP to block mode -> 422 with CSP header intact
                get_dlp_engine().set_policy(
                    DLPPolicy.from_dict({
                        "enabled": True,
                        "mode": "block",
                        "custom_patterns": [["sk_secret", r"sk-proj-[A-Za-z0-9]{12,}"]],
                    }),
                    workspace_id="ws-a",
                )
                r_blk = await client.get(
                    f"/api/sandboxes/{sb_id}/preview/8080/items",
                    headers={"X-OpenProgram-Preview-Token": preview_token},
                )
                assert r_blk.status_code == 422
                assert r_blk.json()["error"] == "dlp_blocked"
                assert "sandbox" in (r_blk.headers.get("content-security-policy") or "")

                # Tampered token rejected (401)
                r_bad = await client.get(
                    f"/api/sandboxes/{sb_id}/preview/8080/items",
                    headers={"X-OpenProgram-Preview-Token": preview_token + "tamper"},
                )
                assert r_bad.status_code == 401

                # Preview token does NOT grant access to non-preview routes
                r_non = await client.get(
                    "/api/sandboxes/volumes",
                    headers={"X-OpenProgram-Preview-Token": preview_token},
                )
                assert r_non.status_code == 401

                # Revoke port -> previous preview token immediately stops working (401)
                rev = await client.delete(f"/api/sandboxes/{sb_id}/ports/8080", headers=owner_hdr)
                assert rev.status_code == 200 and rev.json()["revoked"] is True
                r_after = await client.get(
                    f"/api/sandboxes/{sb_id}/preview/8080/items",
                    headers={"X-OpenProgram-Preview-Token": preview_token},
                )
                assert r_after.status_code == 401
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(_scenario())


def test_file_watch_sse_and_manager_stream(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave18d_state(monkeypatch, tmp_path)
    _app, auth_state, wrapped = _make_auth_app()
    client = TestClient(wrapped, base_url="http://127.0.0.1:18200")
    hdr = {"Authorization": f"Bearer {auth_state.token}"}

    cr = client.post("/api/sandboxes", headers=hdr, json={"driver": "local_cow"})
    assert cr.status_code == 200
    sb_id = cr.json()["sandbox"]["sandbox_id"]

    wr = client.put(
        f"/api/sandboxes/{sb_id}/files",
        headers=hdr,
        json={"path": "src/main.py", "content": "print('hello')\n"},
    )
    assert wr.status_code == 200

    sse_resp = client.get(
        f"/api/sandboxes/{sb_id}/files/watch?once=true&path=.",
        headers=hdr,
    )
    assert sse_resp.status_code == 200
    assert "event: file" in sse_resp.text
    assert "src/main.py" in sse_resp.text

    # Test create -> modify -> delete detection directly using watch_files with poll_interval_s=0
    mgr = get_sandbox_manager()
    rec = mgr.get_sandbox(sb_id)
    assert rec is not None and rec["workdir"]
    workdir = Path(str(rec["workdir"]))

    def _put(path: Path, text: str) -> None:
        # Writing in place empties the file first, which a listing can see as a
        # change of its own.
        whole = tmp_path / "whole.txt"
        whole.write_text(text, encoding="utf-8")
        whole.replace(path)

    async def _collect_changes() -> list[dict[str, Any]]:
        gen = mgr.watch_files(sb_id, poll_interval_s=0.0, max_events=3, once=False)
        target = workdir / "src" / "main.py"
        new_f = workdir / "added.txt"

        t1 = asyncio.create_task(anext(gen))
        # The first listing is made in a thread. A change made before it ends is
        # part of it and never becomes an event.
        while "prev" not in (gen.ag_frame.f_locals if gen.ag_frame else {}):
            assert not t1.done()
            await asyncio.sleep(0.001)
        _put(target, "print('updated')\n")
        first = await t1

        t2 = asyncio.create_task(anext(gen))
        for _ in range(10):
            await asyncio.sleep(0)
        _put(new_f, "added")
        second = await t2

        t3 = asyncio.create_task(anext(gen))
        for _ in range(10):
            await asyncio.sleep(0)
        new_f.unlink()
        third = await t3

        await gen.aclose()
        return [first, second, third]

    events = asyncio.run(_collect_changes())
    kinds = [(e["type"], e["path"]) for e in events]
    assert ("modified", "src/main.py") in kinds
    assert ("created", "added.txt") in kinds
    assert ("deleted", "added.txt") in kinds


def test_ptc_hardened_os_sandbox_isolation_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    monkeypatch.setenv("OPENPROGRAM_PTC_TIMEOUT", "10")
    escape_file = Path("/tmp") / f"op_ptc_escape_{time.time_ns()}.txt"

    async def _echo(_call_id: str, args: dict[str, Any], _signal: Any = None, _on_update: Any = None):
        return AgentToolResult(content=[TextContent(text=str(args.get("msg", "")))], details={})

    echo = AgentTool(name="echo", label="echo", description="echo", parameters={}, execute=_echo)
    broker = PTCToolBroker({"echo": echo}, allow_unscoped=True)
    try:
        if sandbox.code_isolation() == "host":
            # Nothing here limits what a snippet reads and connects to: it runs as it is, and is refused where
            # isolation is required.
            assert sys.platform != "darwin" and not shutil.which("bwrap")
            plain = asyncio.run(run_ptc_code("return await tools.call('echo', msg='hi-ptc')", broker=broker, cwd=str(tmp_path)))
            assert plain.ok is True and plain.isolation_mode == "host" and plain.return_value["text"] == "hi-ptc"
            with pytest.raises(PTCIsolationError):
                asyncio.run(run_ptc_code("return 1", broker=broker, cwd=str(tmp_path), require_isolation=True))
            return
        code = (
            "import json, socket\n"
            "res = await tools.call('echo', msg='hi-ptc')\n"
            "outside_blocked = False\n"
            "try:\n"
            f"    open({str(escape_file)!r}, 'w').write('bad')\n"
            "except Exception:\n"
            "    outside_blocked = True\n"
            "net_blocked = False\n"
            "try:\n"
            "    s = socket.socket()\n"
            "    s.settimeout(0.2)\n"
            "    s.connect(('1.1.1.1', 80))\n"
            "    s.close()\n"
            "except Exception:\n"
            "    net_blocked = True\n"
            "return {'tool': res, 'outside_blocked': outside_blocked, 'net_blocked': net_blocked}\n"
        )
        res = asyncio.run(
            run_ptc_code(
                code,
                broker=broker,
                cwd=str(tmp_path),
            )
        )
        assert res.ok is True, res.stderr or res.error
        assert res.isolation_mode == "os_sandbox"
        payload = res.return_value
        assert isinstance(payload, dict)
        assert payload["tool"]["text"] == "hi-ptc"
        assert payload["outside_blocked"] is True
        assert payload["net_blocked"] is True
        assert not escape_file.exists()

        # Require isolation fails closed when sandbox binary is unavailable
        orig_exists = __import__("os").path.exists
        monkeypatch.setattr(
            "openprogram.runtime.ptc.runner.os.path.exists",
            lambda p: False if p == "/usr/bin/sandbox-exec" else orig_exists(p),
        )
        monkeypatch.setattr("shutil.which", lambda _name: None)
        with pytest.raises(PTCIsolationError):
            asyncio.run(run_ptc_code("return 1", broker=broker, cwd=str(tmp_path), require_isolation=True))
    finally:
        if escape_file.exists():
            escape_file.unlink()


@pytest.mark.usefixtures("own_state_backend")
def test_docker_gpu_ports_and_multi_region_gpu_residency_worker_placement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave18d_state(monkeypatch, tmp_path)

    # Docker backend GPU flags + warm pool config key + published host port lookup
    db = DockerBackend(
        image="python:3.11-slim",
        memory_mb=1024,
        cpus=2.0,
        gpu_count=2,
        gpu_type="h100",
        publish_ports=((8080, 18080),),
    )
    flags = db._resource_flags()
    assert "--gpus" in flags and "count=2" in flags
    assert db.get_published_host_port(8080) == 18080
    db_other = DockerBackend(
        image="python:3.11-slim",
        memory_mb=1024,
        cpus=2.0,
        gpu_count=1,
        gpu_type="t4",
    )
    assert db._warm_pool_config_key != db_other._warm_pool_config_key

    # WorkerFleet + OrgHierarchy residency fail-closed selection
    orgs = get_org_hierarchy_store()
    orgs.create_org("org-eu", name="EU Corp", policy=PolicySpec(data_residency_region="eu-west-1"))
    orgs.create_workspace("ws-eu", org_id="org-eu", name="EU Workspace")

    reg = WorkerRegistry()
    reg.register(
        worker_id="w-us-gpu",
        host="us1.local",
        region="us-east-1",
        zone="us-east-1a",
        gpu_type="a100",
        gpu_count=4,
        labels={"tier": "premium"},
    )
    reg.register(
        worker_id="w-eu-cpu",
        host="eu1.local",
        region="eu-west-1",
        zone="eu-west-1a",
        gpu_type="",
        gpu_count=0,
        labels={"tier": "standard"},
    )
    reg.register(
        worker_id="w-eu-gpu",
        host="eu2.local",
        region="eu-west-1",
        zone="eu-west-1b",
        gpu_type="h100",
        gpu_count=8,
        labels={"tier": "premium"},
    )

    # Disallowed region violates residency fail-closed
    assert reg.select_worker(region="us-east-1", org_id="org-eu", workspace_id="ws-eu") is None

    # Selects matching EU GPU worker
    picked = reg.select_worker(
        require_gpu=True,
        gpu_type="h100",
        min_gpus=4,
        labels={"tier": "premium"},
        org_id="org-eu",
        workspace_id="ws-eu",
    )
    assert picked is not None and picked.worker_id == "w-eu-gpu"

    # ControlPlaneDaemons.register_local_worker picks up env metadata
    monkeypatch.setenv("OPENPROGRAM_WORKER_REGION", "ap-northeast-1")
    monkeypatch.setenv("OPENPROGRAM_WORKER_ZONE", "ap-northeast-1a")
    monkeypatch.setenv("OPENPROGRAM_WORKER_GPU_TYPE", "l40s")
    monkeypatch.setenv("OPENPROGRAM_WORKER_GPU_COUNT", "2")
    monkeypatch.setenv("OPENPROGRAM_WORKER_LABELS", "rack=r7,pool=ml")
    daemon = ControlPlaneDaemons(worker_id="w-local-env")
    info = daemon.register_local_worker(reg)
    assert info.region == "ap-northeast-1"
    assert info.zone == "ap-northeast-1a"
    assert info.gpu_type == "l40s"
    assert info.gpu_count == 2
    assert info.labels == {"rack": "r7", "pool": "ml"}

    # SandboxManager creation enforces residency too
    mgr = get_sandbox_manager()
    with pytest.raises(PermissionError, match="data residency"):
        mgr.create_sandbox(driver="local_cow", workspace_id="ws-eu", org_id="org-eu", region="us-east-1")


def test_sandbox_volumes_and_ports_rest_and_sdk_v2_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _reset_wave18d_state(monkeypatch, tmp_path)
    _app, auth_state, wrapped = _make_auth_app()
    headers = {"Authorization": f"Bearer {auth_state.token}"}

    class _ASGINativeConn:
        def __init__(self) -> None:
            self._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18200",
                headers=headers,
            )

        async def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            resp = await self._client.request(method, path, json=body)
            resp.raise_for_status()
            return resp.json()

        async def close(self) -> None:
            await self._client.aclose()

    conn = _ASGINativeConn()
    sdk = AsyncOpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
    monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=conn))

    async def _run_async_flow() -> tuple[str, str]:
        created = await sdk.sandboxes.volumes.create("weights-vol", region="us-east-1", max_size_mb=512)
        vol = created["volume"]
        vol_id = vol["volume_id"]
        assert vol["name"] == "weights-vol"
        assert vol["region"] == "us-east-1"

        vols = await sdk.sandboxes.volumes.list()
        assert any(v["volume_id"] == vol_id for v in vols)

        snap = await sdk.sandboxes.volumes.snapshot(vol_id, label="baseline")
        snap_id = snap["snapshot"]["snapshot_id"]
        assert snap["snapshot"]["volume_id"] == vol_id

        # Inspect single volume & restore snapshot via REST
        v_detail = await conn.http("GET", f"/api/sandboxes/volumes/{vol_id}")
        assert v_detail["volume"]["volume_id"] == vol_id
        restored = await conn.http("POST", f"/api/sandboxes/volumes/{vol_id}/restore", body={"snapshot_id": snap_id})
        assert restored["restored"] is True

        # Create sandbox with REST, then expose/list/revoke port via SDK
        r_sb = await conn.http(
            "POST",
            "/api/sandboxes",
            body={
                "driver": "local_cow",
                "volumes": [{"volume_id": vol_id, "mount_path": "/mnt/weights"}],
                "gpu_count": 1,
                "gpu_type": "t4",
                "region": "us-east-1",
            },
        )
        sb_id = r_sb["sandbox"]["sandbox_id"]
        assert r_sb["sandbox"]["region"] == "us-east-1"
        assert r_sb["sandbox"]["gpu_spec"] == {"count": 1, "type": "t4"}

        exp = await sdk.sandboxes.expose_port(sb_id, 3000, label="web")
        assert exp["port"] == 3000
        assert exp["token"].startswith("opv1.")

        ports = await sdk.sandboxes.list_ports(sb_id)
        assert [p["port"] for p in ports] == [3000]

        rev = await sdk.sandboxes.revoke_port(sb_id, 3000)
        assert rev["revoked"] is True
        assert await sdk.sandboxes.list_ports(sb_id) == []

        await conn.http("DELETE", f"/api/sandboxes/{sb_id}")
        deleted = await sdk.sandboxes.volumes.delete(vol_id)
        assert deleted["deleted"] is True
        await conn.close()
        return vol_id, sb_id

    asyncio.run(_run_async_flow())

    # Verify sync OpenProgram wrapper parity
    recorded: list[tuple[str, Any]] = []
    sync_client = OpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
    try:
        async def _fake_create_vol(name, *, region=None, max_size_mb=1024, metadata=None):
            recorded.append(("create_volume", (name, region, max_size_mb, metadata)))
            return {"volume": {"volume_id": "vol_sync", "name": name}}

        async def _fake_list_vols(*, workspace_id=None, org_id=None):
            recorded.append(("list_volumes", (workspace_id, org_id)))
            return [{"volume_id": "vol_sync"}]

        async def _fake_snap_vol(volume_id, *, label=""):
            recorded.append(("snapshot_volume", (volume_id, label)))
            return {"snapshot": {"snapshot_id": "vsnap_1"}}

        async def _fake_del_vol(volume_id, *, force=False):
            recorded.append(("delete_volume", (volume_id, force)))
            return {"deleted": True}

        async def _fake_expose(sandbox_id, port, *, ttl_s=3600.0, target_host="127.0.0.1", target_port=None, label=""):
            recorded.append(("expose_port", (sandbox_id, port, ttl_s, target_host, target_port, label)))
            return {"port": port, "preview_token": "opv1.test"}

        async def _fake_list_ports(sandbox_id):
            recorded.append(("list_ports", sandbox_id))
            return [{"port": 8080}]

        async def _fake_revoke(sandbox_id, port):
            recorded.append(("revoke_port", (sandbox_id, port)))
            return {"revoked": True}

        monkeypatch.setattr(sync_client._client.sandboxes.volumes, "create", _fake_create_vol)
        monkeypatch.setattr(sync_client._client.sandboxes.volumes, "list", _fake_list_vols)
        monkeypatch.setattr(sync_client._client.sandboxes.volumes, "snapshot", _fake_snap_vol)
        monkeypatch.setattr(sync_client._client.sandboxes.volumes, "delete", _fake_del_vol)
        monkeypatch.setattr(sync_client._client.sandboxes, "expose_port", _fake_expose)
        monkeypatch.setattr(sync_client._client.sandboxes, "list_ports", _fake_list_ports)
        monkeypatch.setattr(sync_client._client.sandboxes, "revoke_port", _fake_revoke)

        assert sync_client.sandboxes.volumes.create("v", region="us-west-2")["volume"]["volume_id"] == "vol_sync"
        assert len(sync_client.sandboxes.volumes.list(workspace_id="ws-1")) == 1
        assert sync_client.sandboxes.volumes.snapshot("vol_sync", label="s1")["snapshot"]["snapshot_id"] == "vsnap_1"
        assert sync_client.sandboxes.expose_port("sb_1", 8080, label="app")["port"] == 8080
        assert sync_client.sandboxes.list_ports("sb_1") == [{"port": 8080}]
        assert sync_client.sandboxes.revoke_port("sb_1", 8080)["revoked"] is True
        assert sync_client.sandboxes.volumes.delete("vol_sync", force=True)["deleted"] is True
        assert len(recorded) == 7
    finally:
        sync_client.close()
