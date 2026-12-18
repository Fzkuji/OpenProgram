"""Zero-cost peer GPU local-LLM inference pool discovery & TenantProviderPoolStore bridge."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import re
import threading
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import quote, urlsplit, urlunsplit

from openprogram.operations.mesh.coordinator import MeshCoordinatorError, validate_mesh_route
from openprogram.state.secrets import vault as _secret_vault
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store, register_mesh_store
from openprogram.state.paths import get_state_dir
from openprogram.state.provider_pools import TenantProviderPoolStore, get_tenant_provider_pool_store
from openprogram.state.relational import configured_relational_dialect
from openprogram.state.secrets.vault import SecretVaultStore, get_secret_vault
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MESH_DEP_PREFIX = "mesh_inf_"
_MESH_TOK_SECRET_PREFIX = "MESH_INF_TOK_"
VALID_INFERENCE_BACKENDS = frozenset({"ollama", "vllm", "lmstudio", "llamacpp", "openai-completions", "sglang"})
MAX_INFERENCE_PROXY_BODY_BYTES = 4 * 1024 * 1024
_TEST_TRANSPORT_LOCK = threading.Lock()
_TEST_INFERENCE_TRANSPORT: httpx.AsyncBaseTransport | None = None


def register_mesh_inference_test_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Register or clear an in-memory httpx AsyncBaseTransport for unit-testing local LLM endpoints."""
    global _TEST_INFERENCE_TRANSPORT
    with _TEST_TRANSPORT_LOCK:
        _TEST_INFERENCE_TRANSPORT = transport


def get_mesh_inference_test_transport() -> httpx.AsyncBaseTransport | None:
    with _TEST_TRANSPORT_LOCK:
        return _TEST_INFERENCE_TRANSPORT


def mesh_inference_secret_name(node_id: str) -> str:
    """Return a deterministic ``[A-Z0-9_]`` SecretVault key name for a mesh inference node."""
    raw = str(node_id or "").strip()
    slug = re.sub(r"[^A-Za-z0-9]+", "_", raw).strip("_").upper()[:24] or "NODE"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8].upper()
    return f"{_MESH_TOK_SECRET_PREFIX}{slug}_{digest}"


def _is_loopback_hostname(raw_host: str) -> bool:
    host = str(raw_host or "").strip().strip("[]").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    v4 = getattr(addr, "ipv4_mapped", None)
    return bool(v4 is not None and v4.is_loopback)

_BRIDGE_LOCK = threading.Lock()
_DEFAULT_BRIDGE: MeshInferencePoolBridge | None = None


def _deployment_id_for(node_id: str, backend: str, model: str) -> str:
    raw_slug = _SAFE_SLUG_RE.sub("-", model).strip("-.")[:40] or "model"
    digest = hashlib.sha256(f"{node_id}:{backend}:{model}".encode("utf-8")).hexdigest()[:8]
    nid_slug = _SAFE_SLUG_RE.sub("-", node_id).strip("-.")[:28] or "node"
    b_slug = _SAFE_SLUG_RE.sub("-", backend).strip("-.")[:16] or "llm"
    return f"{_MESH_DEP_PREFIX}{nid_slug}_{b_slug}_{raw_slug}_{digest}"[:120]


def _resolve_inference_base_url(
    raw_url: str,
    *,
    is_local: bool,
    peer_active_route: str | None,
    backend: str,
    model: str,
    node_id: str = "",
    local_bridge_origin: str | None = None,
) -> str | None:
    """Validate and rewrite peer inference URLs securely without loopback leaks."""
    text = str(raw_url or "").strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        return None

    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    try:
        clean_origin = validate_mesh_route(origin)
    except MeshCoordinatorError:
        return None

    host = (parsed.hostname or "").lower()
    is_loopback = _is_loopback_hostname(host)
    if not is_local:
        if is_loopback:
            if not peer_active_route:
                eff_bridge = str(local_bridge_origin or "").strip().rstrip("/")
                nid_clean = str(node_id or "").strip()
                if eff_bridge and nid_clean:
                    try:
                        parsed_br = urlsplit(eff_bridge)
                    except ValueError:
                        return None
                    if (
                        parsed_br.scheme in {"http", "https"}
                        and parsed_br.netloc
                        and not parsed_br.username
                        and not parsed_br.password
                        and _is_loopback_hostname(parsed_br.hostname or "")
                    ):
                        clean_br = urlunsplit((parsed_br.scheme, parsed_br.netloc, "", "", ""))
                        return (
                            f"{clean_br}/api/mesh/nodes/{quote(nid_clean, safe='')}"
                            f"/inference/proxy/{quote(backend, safe='')}/{quote(model, safe='')}"
                        )
                return None
            try:
                clean_peer = validate_mesh_route(peer_active_route)
            except MeshCoordinatorError:
                return None
            return f"{clean_peer}/api/mesh/inference/proxy/{quote(backend, safe='')}/{quote(model, safe='')}"
        if not peer_active_route:
            return None
        try:
            clean_peer = validate_mesh_route(peer_active_route)
            peer_parsed = urlsplit(clean_peer)
        except (MeshCoordinatorError, ValueError):
            return None
        # Strictly reject third-party/LAN URLs that do not share the peer's verified origin.
        if (parsed.scheme, host, parsed.port) != (
            peer_parsed.scheme,
            (peer_parsed.hostname or "").lower(),
            peer_parsed.port,
        ):
            return None

    path = parsed.path.rstrip("/")
    return f"{clean_origin}{path}" if path else clean_origin


class MeshInferencePoolBridge:
    """Publishes healthy local/peer GPU Ollama/vLLM endpoints into ``TenantProviderPoolStore``."""

    def __init__(self, store: MeshStateStore | None = None) -> None:
        self._store = store

    def store(self) -> MeshStateStore:
        return self._store if self._store is not None else get_mesh_state_store()

    def list_inference_nodes(
        self,
        *,
        max_age_s: float = 600.0,
        now: float | None = None,
        local_bridge_origin: str | None = None,
    ) -> list[dict[str, Any]]:
        """List local and explicitly ``inference_host``-permitted online peer inference endpoints."""
        eff_local_origin = (
            local_bridge_origin
            if local_bridge_origin is not None
            else (os.environ.get("OPENPROGRAM_LOCAL_ORIGIN", "").strip() or None)
        )
        st = self.store()
        ident = st.get_identity()
        peers = {p.node_id: p for p in st.list_peers()}
        tele_rows = st.list_node_telemetry(max_age_s=max_age_s, now=now)

        discovered: list[dict[str, Any]] = []
        for tele in tele_rows:
            nid = str(tele.get("node_id") or "")
            is_local = nid == ident.node_id
            peer = peers.get(nid)
            if not is_local:
                if peer is None or peer.status in {"offline", "revoked"} or st.is_revoked(nid):
                    continue
                if "inference_host" not in peer.permissions:
                    continue

            active_route = (
                (peer.active_route or (peer.routes[0] if peer.routes else None))
                if peer is not None
                else None
            )
            models_out: list[dict[str, Any]] = []
            for m in tele.get("local_llm_models") or ():
                if not isinstance(m, dict):
                    continue
                backend = str(m.get("backend") or "ollama").strip().lower()
                model_name = str(m.get("model") or "").strip()
                resolved_url = _resolve_inference_base_url(
                    str(m.get("base_url") or ""),
                    is_local=is_local,
                    peer_active_route=active_route,
                    backend=backend,
                    model=model_name,
                    node_id=nid,
                    local_bridge_origin=eff_local_origin,
                )
                if not resolved_url or not model_name:
                    continue
                models_out.append({
                    "backend": backend,
                    "model": model_name,
                    "base_url": resolved_url,
                    "context_len": int(m.get("context_len") or 8192),
                    "quantized": bool(m.get("quantized", False)),
                })

            if not models_out:
                continue

            discovered.append({
                "node_id": nid,
                "is_local": is_local,
                "display_name": ident.display_name if is_local else (peer.display_name if peer else nid),
                "peer_rtt_ms": float(tele.get("peer_rtt_ms") or 0.0),
                "models": models_out,
            })
        return discovered

    def sync_to_provider_pool(
        self,
        pool_store: TenantProviderPoolStore | None = None,
        *,
        secret_vault: SecretVaultStore | None = None,
        scope_type: str = "workspace",
        scope_id: str = "default",
        priority: int = 10,
        max_age_s: float = 600.0,
        now: float | None = None,
        local_bridge_origin: str | None = None,
    ) -> dict[str, Any]:
        """Register eligible mesh GPU LLM models into ``TenantProviderPoolStore`` & prune stale ones."""
        st = self.store()
        register_mesh_store(st)
        ident_owner = str(st.get_identity().node_id or "").strip()
        ps = pool_store or get_tenant_provider_pool_store()
        vault = secret_vault if secret_vault is not None else get_secret_vault()
        nodes = self.list_inference_nodes(
            max_age_s=max_age_s,
            now=now,
            local_bridge_origin=local_bridge_origin,
        )
        expected_ids: set[str] = set()
        active_secret_names: set[str] = set()
        upserted: list[str] = []

        for node in nodes:
            nid = str(node["node_id"])
            is_local = bool(node.get("is_local"))
            if not is_local:
                peer = st.get_peer(nid)
                if (
                    peer is None
                    or not peer.outbound_token
                    or peer.status in {"offline", "revoked"}
                    or st.is_revoked(nid)
                ):
                    continue
            sec_name = mesh_inference_secret_name(nid)
            # Master opm1.* mesh tokens must NEVER be written into tenant-readable SecretVaultStore;
            # tenant_resolver resolves live mesh credentials directly from MeshStateStore.
            if vault is not None:
                try:
                    vault.delete_secret(scope_type, scope_id, sec_name)
                except Exception:
                    _log.debug("failed purging legacy mesh secret %s from vault", sec_name, exc_info=True)
            active_secret_names.add(sec_name)

            for model in node["models"]:
                backend = str(model["backend"])
                model_name = str(model["model"])
                dep_id = _deployment_id_for(nid, backend, model_name)
                expected_ids.add(dep_id)
                ps.upsert_deployment(
                    deployment_id=dep_id,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    provider="openai-completions" if backend in {"ollama", "vllm", "openai-completions"} else backend,
                    label=f"Mesh GPU ({node['display_name']}: {model_name})",
                    secret_name=sec_name,
                    secret_scope_type=scope_type,
                    secret_scope_id=scope_id,
                    base_url=str(model["base_url"]),
                    model_alias=model_name,
                    headers={
                        "X-OpenProgram-Mesh-Node": nid,
                        "X-OpenProgram-Mesh-Owner": ident_owner,
                        "X-OpenProgram-Mesh-Inference": "1",
                    },
                    weight=100,
                    billing_mode="byok",
                    markup_bps=0,
                    priority=max(0, min(10000, int(priority))),
                    enabled=True,
                )
                upserted.append(dep_id)

        removed: list[str] = []
        existing = ps.list_deployments(scope_type=scope_type, scope_id=scope_id, enabled_only=False)
        for dep in existing:
            if dep.deployment_id.startswith(_MESH_DEP_PREFIX) and dep.deployment_id not in expected_ids:
                if ps.delete_deployment(dep.deployment_id):
                    removed.append(dep.deployment_id)
                if (
                    dep.secret_name.startswith(_MESH_TOK_SECRET_PREFIX)
                    and dep.secret_name not in active_secret_names
                ):
                    vault.delete_secret(dep.secret_scope_type, dep.secret_scope_id, dep.secret_name)

        return {
            "nodes_count": len(nodes),
            "upserted": upserted,
            "removed": removed,
        }

    def deregister_node(
        self,
        node_id: str,
        pool_store: TenantProviderPoolStore | None = None,
        *,
        secret_vault: SecretVaultStore | None = None,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> int:
        """Immediately delete all mesh inference deployments and vault tokens tied to *node_id*."""
        nid_slug = _SAFE_SLUG_RE.sub("-", str(node_id or "").strip()).strip("-.")[:28]
        if not nid_slug:
            return 0
        prefix = f"{_MESH_DEP_PREFIX}{nid_slug}_"
        ps = pool_store or get_tenant_provider_pool_store()
        sec_name = mesh_inference_secret_name(node_id)
        removed = 0
        vault = secret_vault
        if vault is None and (
            _secret_vault._DEFAULT_VAULT is not None
            or (get_state_dir() / "secrets" / "secrets.db").exists()
            or configured_relational_dialect() == "postgres"
        ):
            vault = get_secret_vault()
        for dep in ps.list_deployments(scope_type=scope_type, scope_id=scope_id, enabled_only=False):
            hdr_node = str((dep.headers or {}).get("X-OpenProgram-Mesh-Node") or "")
            if hdr_node == str(node_id) or (dep.secret_name == sec_name and dep.deployment_id.startswith(_MESH_DEP_PREFIX)):
                if ps.delete_deployment(dep.deployment_id):
                    removed += 1
                if vault is not None and dep.secret_name.startswith(_MESH_TOK_SECRET_PREFIX):
                    vault.delete_secret(dep.secret_scope_type, dep.secret_scope_id, dep.secret_name)
        if vault is not None:
            vault.delete_secret(scope_type, scope_id, sec_name)
        return removed

    def deregister_node_best_effort(self, node_id: str) -> int:
        """Remove *node_id* inference deployments across all active scopes if pool store exists."""
        from openprogram.state import provider_pools

        has_pool = (
            provider_pools._DEFAULT_POOL_STORE is not None
            or (get_state_dir() / "identity" / "provider_pools.sqlite").exists()
            or configured_relational_dialect() == "postgres"
        )
        has_vault = (
            _secret_vault._DEFAULT_VAULT is not None
            or (get_state_dir() / "secrets" / "secrets.db").exists()
            or configured_relational_dialect() == "postgres"
        )
        vault = get_secret_vault() if has_vault else None
        removed = 0
        try:
            if has_pool:
                ps = provider_pools.get_tenant_provider_pool_store()
                sec_name = mesh_inference_secret_name(node_id)
                for dep in ps.list_deployments(enabled_only=False):
                    hdr_node = str((dep.headers or {}).get("X-OpenProgram-Mesh-Node") or "")
                    if hdr_node == str(node_id) or (
                        dep.secret_name == sec_name and dep.deployment_id.startswith(_MESH_DEP_PREFIX)
                    ):
                        if ps.delete_deployment(dep.deployment_id):
                            removed += 1
                        if vault is not None and dep.secret_name.startswith(_MESH_TOK_SECRET_PREFIX):
                            vault.delete_secret(dep.secret_scope_type, dep.secret_scope_id, dep.secret_name)
            if vault is not None and str(node_id or "").strip():
                vault.delete_secret("workspace", "default", mesh_inference_secret_name(node_id))
            return removed
        except Exception:
            _log.debug("best-effort mesh inference deregistration failed for %s", node_id, exc_info=True)
            return removed


async def execute_local_inference_proxy(
    coord: Any,
    *,
    backend: str,
    model: str,
    subpath: str = "v1/chat/completions",
    query: str = "",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    test_transport: httpx.AsyncBaseTransport | None = None,
    on_stream_chunk: Callable[[bytes, str, int], Awaitable[None]] | None = None,
) -> tuple[int, str, bytes]:
    """Execute a sandboxed HTTP request against a local peer's loopback Ollama/vLLM endpoint."""
    clean_backend = str(backend or "").strip().lower()
    clean_model = str(model or "").strip()
    if clean_backend not in VALID_INFERENCE_BACKENDS or not clean_model:
        return 400, "application/json", b'{"error":"unsupported_backend_or_model"}'
    if len(body) > MAX_INFERENCE_PROXY_BODY_BYTES:
        return 413, "application/json", b'{"error":"request_body_too_large"}'

    clean_sub = str(subpath or "v1/chat/completions").lstrip("/")
    if (
        not clean_sub
        or "\x00" in clean_sub
        or "\r" in clean_sub
        or "\n" in clean_sub
        or "\\" in clean_sub
        or ".." in clean_sub.split("/")
    ):
        return 400, "application/json", b'{"error":"invalid_subpath"}'

    st = coord.store()
    ident = await asyncio.to_thread(st.get_identity)
    tele = await asyncio.to_thread(st.get_node_telemetry, ident.node_id)
    target_base = ""
    if isinstance(tele, dict):
        for m in tele.get("local_llm_models") or ():
            if not isinstance(m, dict):
                continue
            if (
                str(m.get("backend") or "ollama").strip().lower() == clean_backend
                and str(m.get("model") or "").strip() == clean_model
            ):
                raw_url = str(m.get("base_url") or "").strip()
                try:
                    parsed = urlsplit(raw_url)
                except ValueError:
                    continue
                if (
                    parsed.scheme in {"http", "https"}
                    and _is_loopback_hostname(parsed.hostname or "")
                    and not parsed.username
                    and not parsed.password
                ):
                    target_base = raw_url.rstrip("/")
                    break
    if not target_base:
        return 404, "application/json", b'{"error":"advertised_local_model_not_found"}'

    target_url = f"{target_base}/{clean_sub}"
    clean_query = str(query or "").lstrip("?")
    if clean_query and "\r" not in clean_query and "\n" not in clean_query:
        target_url += f"?{clean_query}"
    fwd_hdrs = {
        str(k): str(v)
        for k, v in (headers or {}).items()
        if (
            isinstance(k, str)
            and k.lower() in {"content-type", "accept"}
            and "\r" not in str(v)
            and "\n" not in str(v)
            and "\x00" not in str(v)
        )
    }
    eff_transport = test_transport or get_mesh_inference_test_transport()
    try:
        async with httpx.AsyncClient(transport=eff_transport, timeout=60.0) as cli:
            if on_stream_chunk is not None:
                async with cli.stream("POST", target_url, headers=fwd_hdrs, content=body) as resp:
                    ct = resp.headers.get("content-type", "text/event-stream")
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        if total + len(chunk) > MAX_INFERENCE_PROXY_BODY_BYTES:
                            rem = MAX_INFERENCE_PROXY_BODY_BYTES - total
                            if rem > 0:
                                await on_stream_chunk(chunk[:rem], ct, resp.status_code)
                            break
                        total += len(chunk)
                        await on_stream_chunk(chunk, ct, resp.status_code)
                    return resp.status_code, ct, b""
            async with cli.stream("POST", target_url, headers=fwd_hdrs, content=body) as resp:
                ct = resp.headers.get("content-type", "application/json")
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    if total + len(chunk) > MAX_INFERENCE_PROXY_BODY_BYTES:
                        rem = MAX_INFERENCE_PROXY_BODY_BYTES - total
                        if rem > 0:
                            chunks.append(chunk[:rem])
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                return resp.status_code, ct, b"".join(chunks)
    except Exception:
        _log.debug("local inference proxy request failed for %s/%s", clean_backend, clean_model, exc_info=True)
        return 502, "application/json", b'{"error":"local_inference_backend_unreachable"}'


def get_mesh_inference_bridge(store: MeshStateStore | None = None) -> MeshInferencePoolBridge:
    global _DEFAULT_BRIDGE
    if store is not None:
        return MeshInferencePoolBridge(store=store)
    with _BRIDGE_LOCK:
        if _DEFAULT_BRIDGE is None:
            _DEFAULT_BRIDGE = MeshInferencePoolBridge()
        return _DEFAULT_BRIDGE


def reset_mesh_inference_bridge() -> None:
    global _DEFAULT_BRIDGE
    with _BRIDGE_LOCK:
        _DEFAULT_BRIDGE = None


__all__ = [
    "MAX_INFERENCE_PROXY_BODY_BYTES",
    "MeshInferencePoolBridge",
    "VALID_INFERENCE_BACKENDS",
    "execute_local_inference_proxy",
    "get_mesh_inference_bridge",
    "get_mesh_inference_test_transport",
    "mesh_inference_secret_name",
    "register_mesh_inference_test_transport",
    "reset_mesh_inference_bridge",
]
