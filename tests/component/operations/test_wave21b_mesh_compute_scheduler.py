"""Wave 21B tests: Hardware-Aware Mesh Compute Scheduler, Heterogeneous Swarm Placement & Mesh GPU Inference."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import reset_api_key_store
from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
from openprogram.interfaces.server.routes.identity import mesh_compute as _routes_mesh_compute
from openprogram.interfaces.server.routes.settings import routing as _routes_routing  # noqa: F401
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.llm_mesh_bridge import (
    MeshInferencePoolBridge,
    reset_mesh_inference_bridge,
)
from openprogram.operations.mesh.scheduler import (
    MeshComputeScheduler,
    MeshSchedulingError,
    PlacementSpec,
    reset_mesh_compute_scheduler,
)
from openprogram.operations.mesh.telemetry import probe_local_hardware, publish_local_telemetry
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskOutcome,
    SwarmTaskSpec,
)
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.mesh_state import (
    _SQL_V4_POSTGRES,
    MeshStateStore,
    get_mesh_state_store,
    reset_mesh_state_store,
)
from openprogram.state.provider_pools import (
    get_tenant_provider_pool_store,
    reset_tenant_provider_pool_store,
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
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    return state


@pytest.fixture(autouse=True)
def _clean_wave21b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_mesh_compute_scheduler()
    reset_mesh_inference_bridge()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_tenant_provider_pool_store()
    reset_api_key_store()
    yield
    reset_mesh_compute_scheduler()
    reset_mesh_inference_bridge()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_tenant_provider_pool_store()
    reset_api_key_store()


def _seed_4node_cluster(store: MeshStateStore, *, now: float | None = None) -> dict[str, str]:
    ts = now if now is not None else time.time()
    ident = store.get_identity()
    node_a = ident.node_id  # Local MacBook Pro on battery
    node_b = "node-linux-gpu"
    node_c = "node-mac-studio"
    node_d = "node-cloud-eu"

    def _register_peer(nid: str, name: str, route: str, perms: list[str]) -> None:
        tok = f"opm1.{nid}.secret_token_material_0123456789abcdef"
        store.upsert_peer(
            node_id=nid,
            mesh_id=ident.mesh_id,
            display_name=name,
            routes=[route],
            active_route=route,
            outbound_token=tok,
            inbound_token=tok,
            permissions=perms,
            status="online",
        )

    _register_peer(
        node_b,
        "Linux RTX-4090 Rig",
        "http://10.0.0.12:18100",
        ["read_projects", "remote_exec", "sync_memory", "inference_host"],
    )
    _register_peer(
        node_c,
        "Mac Studio M2 Ultra",
        "http://10.0.0.13:18100",
        ["read_projects", "remote_exec", "sync_memory"],
    )

    store.upsert_projects(node_b, [{"project_id": "ml_repo", "name": "ml_repo", "repo_fingerprint": "fp_ml"}])
    store.upsert_projects(node_c, [{"project_id": "ios_repo", "name": "ios_repo", "repo_fingerprint": "fp_ios"}])

    store.upsert_node_telemetry(
        node_a,
        {
            "os": "darwin",
            "arch": "arm64",
            "cpu_cores": 8,
            "cpu_load_1m": 1.2,
            "ram_total_mb": 16384,
            "ram_free_mb": 10000,
            "gpu_devices": [],
            "disk_free_gb": 120.0,
            "has_docker": False,
            "has_xcode": False,
            "installed_runtimes": ["python3"],
            "region": "us-west-1",
            "on_battery": True,
            "peer_rtt_ms": 0.0,
        },
        now=ts,
    )
    store.upsert_node_telemetry(
        node_b,
        {
            "os": "linux",
            "arch": "x86_64",
            "cpu_cores": 32,
            "cpu_load_1m": 0.5,
            "ram_total_mb": 65536,
            "ram_free_mb": 56000,
            "gpu_devices": [{"index": 0, "name": "NVIDIA RTX 4090", "vram_total_gb": 24.0, "vram_free_gb": 23.0, "vendor": "nvidia"}],
            "disk_free_gb": 800.0,
            "has_docker": True,
            "has_xcode": False,
            "installed_runtimes": ["docker", "python3", "uv"],
            "local_llm_models": [
                {"backend": "ollama", "model": "qwen2.5-coder:32b", "base_url": "http://127.0.0.1:11434/v1", "context_len": 32768},
            ],
            "region": "us-west-1",
            "on_battery": False,
            "peer_rtt_ms": 4.0,
        },
        now=ts,
    )
    store.upsert_node_telemetry(
        node_c,
        {
            "os": "darwin",
            "arch": "arm64",
            "cpu_cores": 24,
            "cpu_load_1m": 0.4,
            "ram_total_mb": 65536,
            "ram_free_mb": 58000,
            "gpu_devices": [],
            "disk_free_gb": 1024.0,
            "has_docker": False,
            "has_xcode": True,
            "installed_runtimes": ["xcode", "python3", "node"],
            "local_llm_models": [
                {"backend": "ollama", "model": "llama3.3:70b", "base_url": "http://127.0.0.1:11434/v1", "context_len": 16384},
            ],
            "region": "us-west-1",
            "on_battery": False,
            "peer_rtt_ms": 6.0,
        },
        now=ts,
    )
    store.upsert_node_telemetry(
        node_d,
        {
            "os": "linux",
            "arch": "x86_64",
            "cpu_cores": 16,
            "cpu_load_1m": 0.1,
            "ram_total_mb": 32768,
            "ram_free_mb": 30000,
            "gpu_devices": [],
            "disk_free_gb": 500.0,
            "has_docker": True,
            "has_xcode": False,
            "installed_runtimes": ["docker", "python3"],
            "region": "eu-west-1",
            "on_battery": False,
            "peer_rtt_ms": 95.0,
            "is_cloud_burst": True,
            "cloud_burst_cost_per_hr": 0.80,
            "labels": {"tier": "firecracker"},
        },
        now=ts,
    )
    return {"local": node_a, "gpu": node_b, "studio": node_c, "cloud": node_d}


def test_wave21b_heterogeneous_4node_placement_and_exclusive_gpu_leases(tmp_path: Path):
    store = MeshStateStore(tmp_path / "mesh.db")
    nodes = _seed_4node_cluster(store)
    sched = MeshComputeScheduler(store)

    # 1. Local hardware prober sanity check (runs cleanly on current host OS)
    local_snap = probe_local_hardware(node_id=nodes["local"], probe_local_llms=False)
    assert local_snap.cpu_cores >= 1
    assert local_snap.os in {"darwin", "linux", "windows"}
    assert local_snap.ram_total_mb > local_snap.ram_free_mb > 0

    # 2. GPU training job lands exclusively on Linux RTX 4090 rig (GPU #0)
    gpu_dec = sched.schedule(
        PlacementSpec.from_dict({"min_gpu_vram_gb": 16.0, "exclusive_gpu": True, "requires_local_repo_fingerprint": "fp_ml"}),
        job_id="job-gpu-1",
    )
    assert gpu_dec.node_id == nodes["gpu"]
    assert gpu_dec.selected_gpu_indices == (0,)
    assert gpu_dec.lease is not None
    lease_id = gpu_dec.lease["lease_id"]

    # 3. Second concurrent exclusive GPU job on same 1-GPU cluster MUST fail cleanly (no double-book!)
    with pytest.raises(MeshSchedulingError) as exc_info:
        sched.schedule(
            {"min_gpu_vram_gb": 8.0, "exclusive_gpu": True},
            job_id="job-gpu-2",
        )
    assert "gpu" in str(exc_info.value).lower()

    # Release lease -> 2nd GPU job now schedules cleanly
    sched.release(lease_id)
    gpu_dec2 = sched.schedule({"min_gpu_vram_gb": 8.0, "exclusive_gpu": True}, job_id="job-gpu-2")
    assert gpu_dec2.node_id == nodes["gpu"]
    sched.release(gpu_dec2.lease["lease_id"])

    # 4. iOS/Xcode build lands on plugged-in Mac Studio (NOT MacBook on battery, NOT Linux)
    ios_dec = sched.schedule(
        {"os": "darwin", "required_tools": ["xcode"], "requires_local_repo_fingerprint": "fp_ios"},
        job_id="job-ios-1",
        reserve=False,
    )
    assert ios_dec.node_id == nodes["studio"]

    # 5. EU data residency Docker task lands on Firecracker Cloud Burst EU node
    eu_dec = sched.schedule(
        {"data_residency_region": "eu-west-1", "required_tools": ["docker"]},
        job_id="job-eu-1",
        reserve=False,
    )
    assert eu_dec.node_id == nodes["cloud"]
    assert eu_dec.is_cloud_burst is True

    # 6. Disallowing cloud burst rejects EU residency when only EU node is cloud burst
    with pytest.raises(MeshSchedulingError):
        sched.schedule(
            {"data_residency_region": "eu-west-1", "allow_cloud_burst": False},
            job_id="job-eu-fail",
        )

    # 7. General CPU job avoids battery-powered local MacBook & avoids paid cloud burst
    cpu_dec = sched.schedule({"min_cpu_cores": 4, "min_ram_gb": 4.0}, job_id="job-cpu-1", reserve=False)
    assert cpu_dec.node_id in {nodes["studio"], nodes["gpu"]}
    assert cpu_dec.node_id != nodes["local"]
    assert cpu_dec.node_id != nodes["cloud"]


def test_wave21b_crash_lease_reclamation_and_revocation_cleanup(tmp_path: Path):
    store = MeshStateStore(tmp_path / "mesh.db")
    base_now = 1_750_000_000.0
    nodes = _seed_4node_cluster(store, now=base_now)
    sched = MeshComputeScheduler(store)

    # Acquire GPU lease at t=base_now with ttl=10s
    dec = sched.schedule(
        {"min_gpu_vram_gb": 12.0, "exclusive_gpu": True, "lease_ttl_s": 10.0},
        job_id="job-crash",
        now=base_now,
    )
    assert dec.lease is not None

    # Before expiry, second GPU schedule fails
    with pytest.raises(MeshSchedulingError):
        sched.schedule({"min_gpu_vram_gb": 12.0, "exclusive_gpu": True}, job_id="job-2", now=base_now + 5.0)

    # After TTL passes, reap via ControlPlaneDaemons or expire_stale_compute_leases
    reaped = store.expire_stale_compute_leases(now=base_now + 15.0)
    assert reaped == 1
    assert store.get_compute_lease(dec.lease["lease_id"])["status"] == "expired"

    # Re-acquiring GPU succeeds, and revoking the peer immediately revokes lease & deletes telemetry
    dec2 = sched.schedule({"min_gpu_vram_gb": 12.0, "exclusive_gpu": True}, job_id="job-3", now=base_now + 20.0)
    assert dec2.lease is not None
    store.revoke_peer(nodes["gpu"], reason="compromised")
    assert store.get_compute_lease(dec2.lease["lease_id"])["status"] == "revoked"
    assert store.get_node_telemetry(nodes["gpu"]) is None


def test_wave21b_control_plane_daemon_mesh_lease_reap_and_swarm_heterogeneous_dag(tmp_path: Path):
    store = MeshStateStore(tmp_path / "mesh.db")
    nodes = _seed_4node_cluster(store)
    sched = MeshComputeScheduler(store)

    # Insert an already-expired active lease directly and verify ControlPlaneDaemons reaps it
    store.acquire_compute_lease(
        node_id=nodes["gpu"],
        owner_node_id=nodes["local"],
        job_id="stale-job",
        gpu_indices=[0],
        exclusive_gpu=True,
        ttl_s=1.0,
        now=time.time() - 60.0,
    )

    class _StubCoord:
        def store(self) -> MeshStateStore:
            return store

        async def sync_all_peers(self) -> dict[str, Any]:
            return {}

    daemons = ControlPlaneDaemons(
        mesh_coordinator=_StubCoord(),
        mesh_sync_interval_s=0.2,
    )
    report = asyncio.run(daemons.run_once())
    assert report.mesh_leases_reaped >= 1

    adapter = LocalSQLiteStateAdapter(tmp_path / "swarm.db")
    # DistributedSwarmOrchestrator routes DAG task 1 -> Linux GPU rig, task 2 -> Mac Studio Xcode
    orch = DistributedSwarmOrchestrator(
        adapter=adapter,
        state_dir=tmp_path / "state",
        placement_resolver=sched.make_swarm_placement_resolver(),
        placement_releaser=sched.release,
    )
    rec = orch.create_swarm(
        tasks=[
            SwarmTaskSpec(
                task_id="train",
                title="GPU Fine-Tune",
                prompt="Run training",
                placement={"min_gpu_vram_gb": 16.0, "exclusive_gpu": True, "requires_local_repo_fingerprint": "fp_ml"},
            ),
            SwarmTaskSpec(
                task_id="ios_build",
                title="Build iOS Client",
                prompt="Compile app",
                depends_on=("train",),
                placement={"os": "darwin", "required_tools": ["xcode"], "requires_local_repo_fingerprint": "fp_ios"},
            ),
        ],
    )

    seen_nodes: dict[str, str] = {}

    async def _exec(spec: SwarmTaskSpec, ctx: dict[str, Any]) -> SwarmTaskOutcome:
        seen_nodes[spec.task_id] = str(ctx["placement_decision"]["node_id"])
        assert ctx["compute_lease"] is not None
        assert ctx["compute_lease"]["status"] == "active"
        if spec.task_id == "ios_build":
            # Confirm train's exclusive GPU lease was released even before downstream runs
            assert store.list_compute_leases(node_id=nodes["gpu"], status="active") == []
        return SwarmTaskOutcome(task_id=spec.task_id, status="completed", output={"ran_on": seen_nodes[spec.task_id]})

    final = asyncio.run(orch.run_swarm(rec.swarm_id, executor=_exec))
    assert final.status == "completed"
    assert seen_nodes["train"] == nodes["gpu"]
    assert seen_nodes["ios_build"] == nodes["studio"]
    assert store.list_compute_leases(status="active") == []

    # Verify compute lease is released even when a placed swarm task fails via exception
    fail_rec = orch.create_swarm(
        tasks=[
            SwarmTaskSpec(
                task_id="boom",
                title="GPU Boom",
                prompt="Raise",
                placement={"min_gpu_vram_gb": 16.0, "exclusive_gpu": True},
            ),
        ],
    )

    async def _fail_exec(spec: SwarmTaskSpec, ctx: dict[str, Any]) -> SwarmTaskOutcome:
        assert ctx["compute_lease"] is not None
        assert ctx["compute_lease"]["status"] == "active"
        raise RuntimeError("boom on GPU")

    fail_final = asyncio.run(orch.run_swarm(fail_rec.swarm_id, executor=_fail_exec))
    adapter.close()
    assert fail_final.status == "failed"
    assert store.list_compute_leases(status="active") == []


def test_wave21b_mesh_gpu_inference_pool_bridge_and_postgres_ddl(tmp_path: Path):
    # Verify PostgreSQL v4 DDL compatibility (DOUBLE PRECISION, no bare REAL)
    assert "DOUBLE PRECISION" in _SQL_V4_POSTGRES
    assert " REAL " not in _SQL_V4_POSTGRES
    assert "mesh_node_telemetry" in _SQL_V4_POSTGRES
    assert "mesh_compute_leases" in _SQL_V4_POSTGRES

    store = MeshStateStore(tmp_path / "mesh.db")
    nodes = _seed_4node_cluster(store)
    pool_store = get_tenant_provider_pool_store()

    # Add baseline cloud deployment at priority 100
    pool_store.upsert_deployment(
        deployment_id="cloud_default",
        scope_type="workspace",
        scope_id="default",
        provider="openai-completions",
        secret_name="OPENAI_KEY",
        base_url="https://api.openai.com/v1",
        priority=100,
    )

    bridge = MeshInferencePoolBridge(store)
    # Note: node-linux-gpu HAS "inference_host", node-mac-studio DOES NOT!
    inf_nodes = bridge.list_inference_nodes()
    inf_ids = {n["node_id"] for n in inf_nodes}
    assert nodes["gpu"] in inf_ids
    assert nodes["studio"] not in inf_ids

    # Loopback Ollama URL on remote GPU node must be rewritten to peer's active route proxy
    gpu_model = inf_nodes[0]["models"][0]
    assert gpu_model["base_url"].startswith("http://10.0.0.12:18100/api/mesh/inference/proxy/")

    sync_res = bridge.sync_to_provider_pool(pool_store, scope_type="workspace", scope_id="default", priority=10)
    assert len(sync_res["upserted"]) == 1
    mesh_dep = pool_store.get_deployment(sync_res["upserted"][0])
    assert mesh_dep is not None
    assert mesh_dep.priority == 10
    assert mesh_dep.billing_mode == "byok"
    assert mesh_dep.markup_bps == 0
    assert mesh_dep.headers["X-OpenProgram-Mesh-Node"] == nodes["gpu"]

    # Revoking node-linux-gpu via MeshCoordinator immediately removes its inference deployments
    coord = MeshCoordinator(store=store)
    asyncio.run(coord.revoke_node(nodes["gpu"], reason="unpaired"))
    assert pool_store.get_deployment(mesh_dep.deployment_id) is None
    assert pool_store.get_deployment("cloud_default") is not None


def test_wave21b_rest_security_and_sdk_v2_parity(tmp_path: Path):
    store = get_mesh_state_store()
    nodes = _seed_4node_cluster(store)
    pool_store = get_tenant_provider_pool_store()
    publish_local_telemetry(store)

    app = FastAPI()

    @app.get("/healthz")
    async def _hz():
        return JSONResponse({"ok": True})

    coord = MeshCoordinator(store=store)
    _routes_mesh.register(app, coordinator=coord)
    _routes_mesh_compute.register(app, coordinator=coord)

    auth_state = _auth_state()
    wrapped_app = OwnerAuthMiddleware(app, auth_state, mesh_store=store)

    owner_hdr = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {auth_state.token}",
    }
    peer_tok = f"opm1.{nodes['gpu']}.secret_token_material_0123456789abcdef"
    peer_hdr = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {peer_tok}",
    }

    with TestClient(wrapped_app) as client:
        # 1. Auth-before-JSON: unauthenticated request with malformed JSON returns 401
        r_unauth = client.post(
            "/api/mesh/compute/schedule",
            content=b"{not-valid-json",
            headers={"Host": "127.0.0.1:18100", "Origin": "http://127.0.0.1:18100"},
        )
        assert r_unauth.status_code == 401

        # 2. Peer cannot impersonate another node when publishing telemetry
        r_imp = client.post(
            "/api/mesh/compute/telemetry",
            json={"node_id": nodes["studio"], "cpu_cores": 999},
            headers=peer_hdr,
        )
        assert r_imp.status_code == 403

        # 3. Unsatisfiable constraint returns HTTP 409 with rejection diagnostics
        r_409 = client.post(
            "/api/mesh/compute/schedule",
            json={"min_gpu_vram_gb": 512.0},
            headers=owner_hdr,
        )
        assert r_409.status_code == 409
        assert r_409.json()["error"] == "no_eligible_compute_node"

        # 4. AsyncOpenProgram SDK v2 parity
        class _Conn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=wrapped_app),
                    base_url="http://127.0.0.1:18100",
                ) as hx:
                    res = await hx.request(method, path, json=body, headers=owner_hdr)
                    assert 200 <= res.status_code < 300, f"{method} {path} -> {res.status_code}: {res.text}"
                    return res.json()

        async def _run_async_sdk() -> str:
            sdk = AsyncOpenProgram(url="http://127.0.0.1:18100", token=auth_state.token)
            sdk._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
            inv = await sdk.mesh_compute_inventory()
            assert len(inv) >= 4
            sched_res = await sdk.mesh_compute_schedule(
                {"min_gpu_vram_gb": 16.0, "exclusive_gpu": True},
                job_id="sdk-async-gpu",
            )
            dec = sched_res["decision"]
            assert dec["node_id"] == nodes["gpu"]
            lid = dec["lease"]["lease_id"]
            hb = await sdk.mesh_compute_lease_heartbeat(lid, ttl_s=600.0)
            assert hb["lease"]["status"] == "active"
            rel = await sdk.mesh_compute_lease_release(lid, reason="done")
            assert rel["lease"]["status"] == "released"

            inf_nodes = await sdk.mesh_inference_nodes()
            assert any(n["node_id"] == nodes["gpu"] for n in inf_nodes)
            sync_out = await sdk.mesh_inference_sync(scope_type="workspace", scope_id="default", priority=12)
            assert len(sync_out["sync"]["upserted"]) == 1
            return lid

        lid = asyncio.run(_run_async_sdk())
        assert store.get_compute_lease(lid)["status"] == "released"
        assert any(d.priority == 12 for d in pool_store.list_deployments(scope_type="workspace", scope_id="default"))

        # 5. Synchronous OpenProgram wrapper parity
        sync_sdk = OpenProgram(url="http://127.0.0.1:18100", token=auth_state.token)
        sync_sdk._client._connected = lambda: asyncio.sleep(0, result=_Conn())  # type: ignore[method-assign]
        try:
            assert len(sync_sdk.mesh.compute.get_inventory()) >= 4
            sdec = sync_sdk.mesh.compute.schedule({"os": "darwin", "required_tools": ["xcode"]}, reserve=False)
            assert sdec["decision"]["node_id"] == nodes["studio"]
            assert any(n["node_id"] == nodes["gpu"] for n in sync_sdk.mesh.inference.list_nodes())
        finally:
            sync_sdk.close()
