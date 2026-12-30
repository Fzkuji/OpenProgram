"""Transparent N-Computer MeshExecutionBackend & mesh:// URI parser for unified remote execution."""
from __future__ import annotations

import atexit
import base64
from collections import OrderedDict
import contextlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as _wait_futures
from dataclasses import dataclass
import hashlib
import ipaddress
import logging
import re
import secrets
import shlex
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Iterator
from urllib.parse import quote, urlsplit
import uuid

from openprogram.host.backend.base import Backend, RunResult, running_on, spawned_on
from openprogram.host.backend.mesh_transfer import MARKER, PIECE, Transfer
from openprogram.host.security.url_policy import URLPolicyError, normalize_url, resolve_all
from openprogram.state.files.text_encoding import UNKNOWN
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store
from openprogram.state.paths import get_state_dir
from openprogram.state.trace_context import current_traceparent

if TYPE_CHECKING:
    # Loaded on a mesh request: the Programs load this module and must not load an HTTP client.
    import httpx

_MAX_MESH_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB response cap
_METADATA_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::/32"),
)

_SAFE_MESH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_log = logging.getLogger(__name__)
_ROUTE_HEALTH_LOCK = threading.Lock()
_ROUTE_HEALTH: dict[str, dict[str, tuple[float, int]]] = {}

@dataclass
class _PooledMeshClientEntry:
    client: Any
    in_use: int = 0
    retired: bool = False


_POOLED_CLIENTS_LOCK = threading.Lock()
_POOLED_CLIENTS: OrderedDict[tuple[str, str], _PooledMeshClientEntry] = OrderedDict()
_MAX_POOLED_CLIENTS = 32

_RACE_EXECUTOR_LOCK = threading.Lock()
_RACE_EXECUTOR: ThreadPoolExecutor | None = None
_MAX_RACE_WORKERS = 8


def _build_mesh_http_client(
    route: str,
    *,
    transport: Any | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> Any:
    """Single ``httpx.Client`` constructor for pooled and injected-transport mesh calls."""
    import httpx

    kwargs: dict[str, Any] = {
        "base_url": route,
        "follow_redirects": False,
    }
    if transport is not None:
        kwargs["transport"] = transport
        if headers is not None:
            kwargs["headers"] = headers
        if timeout is not None:
            kwargs["timeout"] = timeout
    else:
        kwargs["limits"] = httpx.Limits(
            max_connections=16,
            max_keepalive_connections=8,
            keepalive_expiry=30.0,
        )
    return httpx.Client(**kwargs)


def _make_pooled_mesh_client(route: str) -> Any:
    return _build_mesh_http_client(route)


def _close_client_quietly(client: Any) -> None:
    try:
        client.close()
    except Exception:  # noqa: BLE001 - best-effort pooled client cleanup
        _log.debug("mesh pooled http client close failed", exc_info=True)


@contextlib.contextmanager
def _lease_mesh_client(route: str, token: str) -> Iterator[Any]:
    """Lease a pooled keepalive HTTP client with refcounted safe eviction/shutdown."""
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    key = (route, token_hash)
    to_close: list[Any] = []
    with _POOLED_CLIENTS_LOCK:
        entry = _POOLED_CLIENTS.get(key)
        if entry is None or entry.retired or getattr(entry.client, "is_closed", False):
            new_client = _make_pooled_mesh_client(route)
            if entry is not None:
                entry.retired = True
                if entry.in_use == 0:
                    to_close.append(entry.client)
            entry = _PooledMeshClientEntry(client=new_client)
            _POOLED_CLIENTS[key] = entry
            if len(_POOLED_CLIENTS) > _MAX_POOLED_CLIENTS:
                _, evicted = _POOLED_CLIENTS.popitem(last=False)
                evicted.retired = True
                if evicted.in_use == 0:
                    to_close.append(evicted.client)
        else:
            _POOLED_CLIENTS.move_to_end(key)
        entry.in_use += 1
    for client in to_close:
        _close_client_quietly(client)
    try:
        yield entry.client
    finally:
        should_close = False
        with _POOLED_CLIENTS_LOCK:
            entry.in_use = max(0, entry.in_use - 1)
            if entry.retired and entry.in_use == 0:
                should_close = True
        if should_close:
            _close_client_quietly(entry.client)


def _get_race_executor() -> ThreadPoolExecutor:
    global _RACE_EXECUTOR
    with _RACE_EXECUTOR_LOCK:
        if _RACE_EXECUTOR is None or getattr(_RACE_EXECUTOR, "_shutdown", False):
            _RACE_EXECUTOR = ThreadPoolExecutor(
                max_workers=_MAX_RACE_WORKERS,
                thread_name_prefix="mesh-route-race",
            )
        return _RACE_EXECUTOR


def close_mesh_http_clients(*, wait: bool = False) -> None:
    """Close idle pooled mesh HTTP clients, retire active leases, and shut down the race executor."""
    global _RACE_EXECUTOR
    to_close: list[Any] = []
    with _POOLED_CLIENTS_LOCK:
        entries = list(_POOLED_CLIENTS.values())
        _POOLED_CLIENTS.clear()
        for entry in entries:
            entry.retired = True
            if entry.in_use == 0:
                to_close.append(entry.client)
    for client in to_close:
        _close_client_quietly(client)
    with _RACE_EXECUTOR_LOCK:
        executor = _RACE_EXECUTOR
        _RACE_EXECUTOR = None
    if executor is not None:
        try:
            executor.shutdown(wait=wait, cancel_futures=True)
        except Exception:  # noqa: BLE001 - best-effort shutdown cleanup
            _log.debug("mesh route executor shutdown failed", exc_info=True)


atexit.register(close_mesh_http_clients)


def _record_route_health(node_id: str, route: str, ok: bool, rtt_ms: float) -> None:
    with _ROUTE_HEALTH_LOCK:
        table = _ROUTE_HEALTH.setdefault(node_id, {})
        prev_score, prev_fails = table.get(route, (100.0, 0))
        if ok:
            table[route] = ((prev_score * 0.7) + (max(1.0, rtt_ms) * 0.3), 0)
        else:
            fails = min(prev_fails + 1, 10)
            table[route] = (min(30000.0, (prev_score * 0.7) + 400.0 * fails), fails)
_BLOCKED_HOSTS = frozenset({
    "metadata",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data",
    "instance-data.ec2.internal",
    "metadata.goog",
})
_BLOCKED_IPS = frozenset({
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("fd00:ec2::254"),
})

# Signature: (node_id, method, path, body, timeout_s) -> (status_code, json_dict) | None
MeshRelayRpcHook = Callable[
    [str, str, str, dict[str, Any] | None, float],
    tuple[int, dict[str, Any]] | None,
]
# Signature: (node_id, prompt, session_id, project_id, agent_name[, *, timeout_s, on_frame]) -> dict
MeshSubagentRunnerHook = Callable[..., dict[str, Any]]
# Signature: async (node_id, code, broker, timeout_s) -> dict | None
MeshPtcRpcHook = Callable[..., Any]

_RPC_HOOK_LOCK = threading.Lock()
_RELAY_RPC_HOOK: MeshRelayRpcHook | None = None
_SUBAGENT_RUNNER_HOOK: MeshSubagentRunnerHook | None = None
_MESH_PTC_RPC_HOOK: MeshPtcRpcHook | None = None


def register_mesh_relay_rpc_hook(hook: MeshRelayRpcHook | None) -> None:
    """Register (or clear) an optional E2EE NAT relay RPC fallback hook for offline/NAT peers."""
    global _RELAY_RPC_HOOK
    with _RPC_HOOK_LOCK:
        _RELAY_RPC_HOOK = hook


def get_mesh_relay_rpc_hook() -> MeshRelayRpcHook | None:
    """Return the process-wide E2EE NAT relay RPC fallback hook, if configured."""
    with _RPC_HOOK_LOCK:
        return _RELAY_RPC_HOOK


def register_mesh_subagent_runner(hook: MeshSubagentRunnerHook | None) -> None:
    """Register (or clear) the cross-computer subagent turn runner hook."""
    global _SUBAGENT_RUNNER_HOOK
    with _RPC_HOOK_LOCK:
        _SUBAGENT_RUNNER_HOOK = hook


def get_mesh_subagent_runner() -> MeshSubagentRunnerHook | None:
    """Return the registered cross-computer subagent runner hook, if any."""
    with _RPC_HOOK_LOCK:
        return _SUBAGENT_RUNNER_HOOK


def register_mesh_ptc_rpc_hook(hook: MeshPtcRpcHook | None) -> None:
    """Register (or clear) the bidirectional remote mesh PTC RPC runner hook."""
    global _MESH_PTC_RPC_HOOK
    with _RPC_HOOK_LOCK:
        _MESH_PTC_RPC_HOOK = hook


def get_mesh_ptc_rpc_hook() -> MeshPtcRpcHook | None:
    """Return the registered bidirectional remote mesh PTC RPC runner hook, if any."""
    with _RPC_HOOK_LOCK:
        return _MESH_PTC_RPC_HOOK


_MESH_SYNC_TRIGGER: Callable[[str], None] | None = None


def register_mesh_sync_trigger(hook: Callable[[str], None] | None) -> None:
    """Register an operation-layer callback notified when local workspace files are mutated."""
    global _MESH_SYNC_TRIGGER
    with _RPC_HOOK_LOCK:
        _MESH_SYNC_TRIGGER = hook


def notify_local_workspace_mutated(file_path: str) -> bool:
    """Notify the registered mesh workspace watcher about a local file edit (non-throwing)."""
    with _RPC_HOOK_LOCK:
        hook = _MESH_SYNC_TRIGGER
    if hook is None:
        return False
    try:
        hook(str(file_path))
        return True
    except Exception:
        return False


@dataclass(frozen=True)
class MeshTarget:
    """Parsed ``mesh://<node_id>/<project_id>[/<rel_path>]`` target descriptor."""

    node_id: str
    project_id: str
    rel_path: str = ""


def _validate_mesh_segment(val: str, name: str) -> str:
    clean = str(val or "").strip()
    if not clean or ".." in clean or not _SAFE_MESH_SEGMENT_RE.fullmatch(clean):
        raise ValueError(f"invalid mesh {name}: {val!r}")
    return clean


def _validate_rel_path(rel_path: str) -> str:
    raw = str(rel_path or "").strip()
    if not raw or raw == ".":
        return ""
    if "\x00" in raw or "\\" in raw or raw.startswith("/"):
        raise ValueError(f"forbidden mesh relative path: {rel_path!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"path traversal forbidden in mesh URI: {rel_path!r}")
    return "/".join(parts)


def parse_mesh_uri(uri: str) -> MeshTarget:
    """Parse ``mesh://<node_id>/<project_id>[/<rel_path>]`` with strict path safety."""
    raw = str(uri or "").strip()
    if not raw.startswith("mesh://"):
        raise ValueError(f"URI must start with mesh://: {uri!r}")
    parsed = urlsplit(raw)
    if parsed.scheme != "mesh" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"invalid mesh URI authority: {uri!r}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"query and fragment are forbidden in mesh URI: {uri!r}")
    node_id = _validate_mesh_segment(parsed.netloc, "node_id")
    raw_path = parsed.path.lstrip("/")
    if not raw_path:
        return MeshTarget(node_id=node_id, project_id="default", rel_path="")
    if "/" in raw_path:
        proj_part, rel_part = raw_path.split("/", 1)
    else:
        proj_part, rel_part = raw_path, ""
    project_id = _validate_mesh_segment(proj_part, "project_id")
    rel_path = _validate_rel_path(rel_part)
    return MeshTarget(node_id=node_id, project_id=project_id, rel_path=rel_path)


def format_mesh_uri(node_id: str, project_id: str, rel_path: str = "") -> str:
    """Build a canonical, validated ``mesh://<node_id>/<project_id>[/<rel_path>]`` URI."""
    nid = _validate_mesh_segment(node_id, "node_id")
    pid = _validate_mesh_segment(project_id, "project_id")
    clean_rel = _validate_rel_path(rel_path)
    return f"mesh://{nid}/{pid}/{clean_rel}" if clean_rel else f"mesh://{nid}/{pid}"


def _validate_peer_origin(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty peer route")
    parsed_raw = urlsplit(text)
    if parsed_raw.query or parsed_raw.fragment or parsed_raw.path not in ("", "/"):
        raise ValueError(f"mesh peer route must be bare origin: {raw!r}")
    try:
        norm = normalize_url(text)
    except URLPolicyError as exc:
        raise ValueError(f"invalid mesh peer route ({exc.reason}): {raw!r}") from exc
    if norm.hostname in _BLOCKED_HOSTS or norm.hostname.startswith("metadata."):
        raise ValueError(f"metadata host forbidden in mesh route: {norm.hostname!r}")
    try:
        addr = ipaddress.ip_address(norm.hostname)
    except ValueError:
        addr = None
    if addr is not None:
        canon = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None else addr
        if canon in _BLOCKED_IPS or canon.is_link_local or canon.is_multicast or canon.is_unspecified:
            raise ValueError(f"forbidden IP in mesh route: {raw!r}")
    else:
        try:
            port = norm.port or (443 if norm.scheme == "https" else 80)
            for item in resolve_all(norm.hostname, port):
                raw_addr = str(item[4][0]) if isinstance(item, (tuple, list)) else str(item)
                r_ip = ipaddress.ip_address(raw_addr.split("%", 1)[0])
                canon = r_ip.ipv4_mapped if isinstance(r_ip, ipaddress.IPv6Address) and r_ip.ipv4_mapped is not None else r_ip
                if canon in _BLOCKED_IPS or any(canon in net for net in _METADATA_NETS):
                    raise ValueError(f"metadata-resolved IP forbidden in mesh route: {raw!r}")
        except (URLPolicyError, OSError, ValueError) as exc:
            if isinstance(exc, ValueError) and "metadata-resolved" in str(exc):
                raise
    return norm.origin


class MeshExecutionBackend(Backend):
    """Unified N-computer execution backend speaking mesh HTTP APIs with E2EE relay RPC fallback."""

    backend_id = "mesh"
    max_run_seconds = 120.0  # The peer's own limit for one request.
    answer_bytes = PIECE - 100  # What tells the size and the range of the bytes goes with them.

    def __init__(
        self,
        node_id: str,
        project_id: str = "default",
        *,
        route: str | None = None,
        token: str | None = None,
        timeout_s: float = 30.0,
        store: MeshStateStore | None = None,
        transport: httpx.BaseTransport | None = None,
        rpc_fallback: MeshRelayRpcHook | None = None,
        machine_id: str | None = None,
    ) -> None:
        self.node_id = _validate_mesh_segment(node_id, "node_id")
        self.project_id = _validate_mesh_segment(project_id or "default", "project_id")
        self._explicit_route = _validate_peer_origin(route) if route else None
        self._explicit_token = str(token or "").strip() or None
        self.timeout_s = max(1.0, float(timeout_s))
        self._store = store
        self._transport = transport
        self._rpc_fallback = rpc_fallback
        self.machine_id = str(machine_id or f"mesh:{self.node_id}")

    def _get_store(self) -> MeshStateStore:
        return self._store if self._store is not None else get_mesh_state_store()

    def _resolve_routes_and_token(self) -> tuple[list[str], str]:
        from openprogram.state import mesh_state as _mesh_state
        from openprogram.state.relational import configured_relational_dialect

        if (
            self._store is not None
            or _mesh_state._DEFAULT_STORE is not None
            or configured_relational_dialect() == "postgres"
            or (get_state_dir() / "agents" / "mesh_federation.db").exists()
        ):
            st_check = self._get_store()
            if st_check.is_revoked(self.node_id):
                raise PermissionError(f"mesh node {self.node_id!r} is revoked")
            peer_check = st_check.get_peer(self.node_id)
            if peer_check is not None and peer_check.status == "revoked":
                raise PermissionError(f"mesh peer {self.node_id!r} is revoked")
        if self._explicit_route and self._explicit_token:
            return [self._explicit_route], self._explicit_token
        st = self._get_store()
        if st.is_revoked(self.node_id):
            raise PermissionError(f"mesh node {self.node_id!r} is revoked")
        peer = st.get_peer(self.node_id)
        if peer is None:
            raise ConnectionError(f"mesh peer {self.node_id!r} is not paired")
        if peer.status == "revoked":
            raise PermissionError(f"mesh peer {self.node_id!r} is revoked")
        token = self._explicit_token or str(peer.outbound_token or "").strip()
        if not token:
            raise PermissionError(f"mesh peer {self.node_id!r} has no outbound credential")
        raw_routes = [self._explicit_route] if self._explicit_route else [peer.active_route, *peer.routes]
        clean_routes: list[str] = []
        for r in raw_routes:
            if not r:
                continue
            try:
                canon = _validate_peer_origin(r)
            except ValueError:
                continue
            if canon not in clean_routes:
                clean_routes.append(canon)
        return clean_routes, token

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        routes, token = self._resolve_routes_and_token()
        eff_timeout = max(1.0, float(timeout_s if timeout_s is not None else self.timeout_s))
        hook = self._rpc_fallback if self._rpc_fallback is not None else get_mesh_relay_rpc_hook()

        req_idemp_key = uuid.uuid4().hex if hasattr(uuid, "uuid4") else secrets.token_hex(12)
        upper_method = method.upper()
        is_idempotent = upper_method in {"GET", "HEAD", "OPTIONS"}

        def _try_http(route: str) -> tuple[int, dict[str, Any]]:
            hdrs = {"Authorization": f"Bearer {token}", "X-Mesh-Idempotency-Key": req_idemp_key}
            if tp := current_traceparent():
                hdrs["traceparent"] = tp
            if self._transport is not None:
                import httpx

                class _BorrowedTransport(httpx.BaseTransport):
                    def __init__(self, inner: httpx.BaseTransport) -> None:
                        self._inner = inner

                    def handle_request(self, request: httpx.Request) -> httpx.Response:
                        return self._inner.handle_request(request)

                    def close(self) -> None:
                        return None

                with _build_mesh_http_client(
                    route,
                    transport=_BorrowedTransport(self._transport),
                    headers=hdrs,
                    timeout=eff_timeout,
                ) as client:
                    resp = client.request(upper_method, path, json=body)
            else:
                with _lease_mesh_client(route, token) as client:
                    resp = client.request(
                        upper_method,
                        path,
                        json=body,
                        headers=hdrs,
                        timeout=eff_timeout,
                    )
            data: dict[str, Any] = {}
            if resp.content:
                if len(resp.content) > _MAX_MESH_RESPONSE_BYTES:
                    raise ConnectionError(f"mesh response exceeds {_MAX_MESH_RESPONSE_BYTES} byte limit")
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        data = parsed
                except ValueError:
                    data = {"raw": resp.text[:512]}
            return int(resp.status_code), data

        attempts: list[tuple[str, Callable[[], tuple[int, dict[str, Any]] | None]]] = [
            (r, lambda rt=r: _try_http(rt)) for r in routes
        ]
        if hook is not None:
            attempts.append(
                ("rpc_fallback", lambda: hook(self.node_id, upper_method, path, body, eff_timeout))
            )

        if not attempts:
            raise ConnectionError(f"mesh node {self.node_id!r} has no routes or relay RPC fallback")

        with _ROUTE_HEALTH_LOCK:
            node_health = dict(_ROUTE_HEALTH.get(self.node_id, {}))
        if node_health and len(attempts) > 1:
            attempts.sort(key=lambda item: (node_health.get(item[0], (100.0, 0))[1] > 0, node_health.get(item[0], (100.0, 0))[0]))

        last_exc: Exception | None = None
        if len(attempts) == 1 or not is_idempotent:
            # Non-idempotent mutations run sequentially in EWMA-health order so slow execs never double-execute.
            for label, fn in attempts:
                t0 = time.monotonic()
                try:
                    res = fn()
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    if res is not None:
                        _record_route_health(self.node_id, label, True, elapsed_ms)
                        return int(res[0]), dict(res[1] or {})
                    _record_route_health(self.node_id, label, False, elapsed_ms)
                except Exception as exc:
                    last_exc = exc
                    _record_route_health(self.node_id, label, False, (time.monotonic() - t0) * 1000.0)
            detail = f": {last_exc}" if last_exc is not None else ""
            raise ConnectionError(f"mesh node {self.node_id!r} unreachable across direct & relay routes{detail}")

        # Staggered concurrent Happy-Eyeballs race (200ms stagger) for idempotent reads across routes.
        pool = _get_race_executor()
        in_flight: dict[Any, tuple[str, float]] = {}
        try:
            idx = 0
            stagger_s = 0.20

            def _submit_next() -> None:
                nonlocal idx
                if idx < len(attempts):
                    lbl, call = attempts[idx]
                    idx += 1
                    fut = pool.submit(call)
                    in_flight[fut] = (lbl, time.monotonic())

            _submit_next()
            while in_flight or idx < len(attempts):
                if not in_flight:
                    _submit_next()
                done, _ = _wait_futures(
                    list(in_flight.keys()),
                    timeout=stagger_s if idx < len(attempts) else None,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done:
                    lbl, ts = in_flight.pop(fut)
                    elapsed_ms = (time.monotonic() - ts) * 1000.0
                    try:
                        res = fut.result()
                        if res is not None:
                            _record_route_health(self.node_id, lbl, True, elapsed_ms)
                            return int(res[0]), dict(res[1] or {})
                        _record_route_health(self.node_id, lbl, False, elapsed_ms)
                    except Exception as exc:
                        last_exc = exc
                        _record_route_health(self.node_id, lbl, False, elapsed_ms)
                if idx < len(attempts):
                    _submit_next()
        finally:
            for rem in in_flight:
                rem.cancel()

        detail = f": {last_exc}" if last_exc is not None else ""
        raise ConnectionError(f"mesh node {self.node_id!r} unreachable across direct & relay routes{detail}")

    def run(self, command: str, timeout: float = 30.0, cwd: str | None = None) -> RunResult:
        """Execute shell *command* inside ``project_id`` on ``self.node_id`` without falling back locally."""
        eff_cmd = str(command or "")
        if cwd:
            try:
                rel_cwd = _validate_rel_path(cwd)
            except ValueError as exc:
                return RunResult(exit_code=1, stdout="", stderr=str(exc))
            if rel_cwd:
                eff_cmd = f"cd -- {shlex.quote(rel_cwd)} && {eff_cmd}"

        eff_timeout = min(self.max_run_seconds, max(1.0, float(timeout)))
        path = f"/api/mesh/nodes/{quote(self.node_id, safe='')}/exec"
        payload = {
            "project_id": self.project_id,
            "command": ["/bin/sh", "-lc", eff_cmd],
            "timeout_s": eff_timeout,
        }
        # The peer keeps what an agent's command deletes in its own trash. A
        # byte transfer is no agent's command and removes its temporary file.
        if MARKER not in eff_cmd:
            from openprogram.host.sandbox.recoverable_delete import current_trash_scope

            if scope := current_trash_scope():
                payload["trash"] = {"owner": scope.owner, "run": scope.run, "origin": scope.origin}
        with running_on(self.machine_id):
            try:
                status, data = self._request_json("POST", path, payload, timeout_s=eff_timeout + 5.0)
            except Exception as exc:
                return RunResult(exit_code=1, stdout="", stderr=f"mesh exec error: {exc}")

        if status >= 400:
            return RunResult(
                exit_code=1,
                stdout="",
                stderr=str(data.get("error") or f"mesh exec HTTP {status}"),
            )
        job = data.get("job") if isinstance(data.get("job"), dict) else data
        return RunResult(
            exit_code=int(job.get("exit_code") if job.get("exit_code") is not None else (0 if job.get("status") == "completed" else 1)),
            stdout=str(job.get("stdout") or ""),
            stderr=str(job.get("stderr") or ""),
            timed_out=str(job.get("status") or "") == "timed_out",
        )

    def run_bytes(
        self,
        command: str,
        data: bytes | None = None,
        timeout: float = 60.0,
    ) -> tuple[int, bytes, bytes]:
        """Binary-safe command shim enabling ``RemoteFS`` to operate transparently on paired peers.

        Bytes of any number, in pieces (``host.backend.mesh_transfer``). Exit code 255 means that the
        command did not run there, -1 that it took too long.
        """
        transfer = Transfer(self.run, str(command or ""), timeout)
        with contextlib.suppress(OSError):  # communicate says why
            transfer.write(data or b"")
        out, err = transfer.communicate()
        return transfer.returncode or 0, out, err

    def feed(self, command: str) -> Transfer:
        return spawned_on(self.machine_id, Transfer(self.run, str(command or "")))

    def _file_op(
        self,
        action: str,
        rel_path: str = "",
        *,
        content: str | None = None,
        pattern: str | None = None,
        max_bytes: int | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_rel = _validate_rel_path(rel_path) if rel_path else ""
        body: dict[str, Any] = {"project_id": self.project_id, "path": clean_rel}
        if content is not None:
            body["content"] = content
        if pattern is not None:
            body["pattern"] = pattern
        if max_bytes is not None:
            body["max_bytes"] = int(max_bytes)
        if options := {key: value for key, value in (options or {}).items() if value is not None}:
            body["options"] = options
        path = f"/api/mesh/nodes/{quote(self.node_id, safe='')}/files/{quote(action, safe='')}"
        status, data = self._request_json("POST", path, body)
        if status == 403:
            raise PermissionError(str(data.get("error") or "forbidden"))
        if status == 409:
            raise PermissionError(str(data.get("error") or "resource write lease conflict"))
        if status == 404:
            raise FileNotFoundError(str(data.get("error") or f"not found: {clean_rel}"))
        if status >= 400:
            raise RuntimeError(str(data.get("error") or f"mesh file {action} HTTP {status}"))
        return data

    def read_file_result(self, rel_path: str, *, max_bytes: int = 262_144) -> dict[str, Any]:
        return self._file_op("read", rel_path, max_bytes=max_bytes)

    def read_file(self, rel_path: str, *, max_bytes: int = 262_144) -> str:
        res = self.read_file_result(rel_path, max_bytes=max_bytes)
        return str(res.get("content") or "")

    def write_file(self, rel_path: str, content: str, *, expected: str | None = None,
                   fencing_token: int | None = None) -> dict[str, Any]:
        """Give the file ``content`` as its text; the peer keeps its encoding and mode. ``expected`` is the
        SHA-256 of the text in UTF-8 that is replaced, or ``absent``: the peer refuses another one."""
        return self._file_op("write", rel_path, content=content,
                             options={"expected": expected, "fencing_token": fencing_token})

    def delete_file(self, rel_path: str, *, expected: str | None = None, fencing_token: int | None = None) -> dict[str, Any]:
        return self._file_op("delete", rel_path, options={"expected": expected, "fencing_token": fencing_token})

    def list_files(self, rel_path: str = "") -> list[dict[str, Any]]:
        res = self._file_op("list", rel_path)
        entries = res.get("entries")
        return list(entries) if isinstance(entries, list) else []

    def find_files(self, rel_path: str, pattern: str, *, include_ignored: bool = False) -> list[str] | None:
        """The files under ``rel_path`` that a glob matches, newest first, as paths from the project folder.

        ``None`` from a computer whose version does not search by glob.
        """
        res = self._file_op("list", rel_path, pattern=pattern, options={"find": True, "include_ignored": include_ignored})
        files = res.get("files")
        return [str(name) for name in files] if isinstance(files, list) else None

    def stat_file(self, rel_path: str) -> dict[str, Any]:
        return self._file_op("stat", rel_path)

    def grep_result(self, pattern: str, rel_path: str = "", **options: Any) -> dict[str, Any]:
        """The answer to a search: ``matches``, and under ``incomplete`` why files were left out."""
        return self._file_op("grep", rel_path, pattern=pattern, options=options or None)

    def grep_files(
        self,
        pattern: str,
        rel_path: str = "",
        **options: Any,
    ) -> list[dict[str, Any]]:
        matches = self.grep_result(pattern, rel_path, **options).get("matches")
        return list(matches) if isinstance(matches, list) else []

    def code_graph(
        self,
        cg_action: str,
        query: str = "",
        *,
        rel_path: str = "",
        kind: str | None = None,
        depth: int = 2,
        limit: int = 50,
        changed_files: list[str] | None = None,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "cg_action": cg_action,
            "query": query,
            "depth": int(depth),
            "limit": int(limit),
        }
        if kind is not None:
            opts["kind"] = kind
        if changed_files is not None:
            opts["changed_files"] = list(changed_files)
        return self._file_op("code-graph", rel_path, pattern=query, options=opts)

    def lsp_query(
        self,
        lsp_action: str,
        rel_path: str,
        *,
        line: int = 1,
        column: int = 1,
        query: str = "",
    ) -> dict[str, Any]:
        return self._file_op(
            "lsp",
            rel_path,
            pattern=query,
            options={"lsp_action": lsp_action, "line": int(line), "column": int(column), "query": query},
        )

    def diff(self) -> list[dict[str, str]]:
        res = self._file_op("diff", "")
        raw_patch = str(res.get("patch") or res.get("diff") or "")
        if not raw_patch.strip():
            return []
        return [{"path": self.project_id, "patch": raw_patch}]

    def pty_stream_spec(
        self,
        command: str = "/bin/sh",
        *,
        cols: int = 120,
        rows: int = 36,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        del cwd
        argv = shlex.split(command) if command else ["/bin/sh"]
        path = f"/api/mesh/nodes/{quote(self.node_id, safe='')}/pty"
        status, data = self._request_json(
            "POST",
            path,
            {"project_id": self.project_id, "cols": int(cols), "rows": int(rows), "command": argv},
        )
        if status >= 400:
            raise RuntimeError(str(data.get("error") or f"mesh pty spawn HTTP {status}"))
        return data

    def forward_port(self, container_port: int, host_port: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "target_node_id": self.node_id,
            "remote_port": int(container_port),
        }
        if host_port is not None:
            body["local_port"] = int(host_port)
        status, data = self._request_json("POST", "/api/mesh/tunnels", body)
        if status >= 400:
            raise RuntimeError(str(data.get("error") or f"mesh port tunnel HTTP {status}"))
        return data


def text_there(answer: dict[str, Any]) -> tuple[str, str]:
    """The text in a peer's answer to a read, and why it is not all of the file's text, or ``""``.

    ``bytes`` is the size of the text in UTF-8 before the peer masked anything. A peer of version 1.16.1
    names no encoding and puts U+FFFD for what is not UTF-8.
    """
    text = str(answer.get("content") or "")
    size = answer.get("bytes")
    missing = ""
    if answer.get("truncated"):
        missing = "it is larger than one read may be, and only its start was sent"
    elif (answer.get("encoding") or (UNKNOWN if "\ufffd" in text else "")) == UNKNOWN:
        missing = "no encoding is known for it on that computer"
    elif isinstance(size, int) and size != len(text.encode("utf-8", "replace")):
        missing = "that computer masked a part of it as sensitive"
    return text, missing


def _checkpoint_inspect_mesh(uri: str) -> dict[str, Any]:
    target = parse_mesh_uri(uri)
    if not target.rel_path:
        return {"kind": "unavailable"}
    backend = MeshExecutionBackend(target.node_id, target.project_id)
    try:
        st = backend.stat_file(target.rel_path)
    except FileNotFoundError:
        return {"kind": "mesh_absent"}
    if not st.get("exists", False):
        return {"kind": "mesh_absent"}
    if st.get("is_dir"):
        return {"kind": "unavailable"}
    text, missing = text_there(backend.read_file_result(target.rel_path))
    if missing:
        return {"kind": "unavailable"}
    raw_bytes = text.encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return {
        "kind": "mesh_file",
        "digest": f"sha256:{digest}",
        "size": len(raw_bytes),
        "raw_bytes": raw_bytes,
    }


def _checkpoint_apply_mesh(uri: str, payload: bytes | None) -> None:
    target = parse_mesh_uri(uri)
    if not target.rel_path:
        raise OSError(f"mesh URI missing file path: {uri!r}")
    backend = MeshExecutionBackend(target.node_id, target.project_id)
    if payload is None:
        backend.delete_file(target.rel_path)
        return
    backend.write_file(target.rel_path, payload.decode("utf-8"))


def _install_checkpoint_mesh_io() -> None:
    try:
        from openprogram.state.store.snapshot.checkpoint.store import register_checkpoint_mesh_io

        register_checkpoint_mesh_io({"inspect": _checkpoint_inspect_mesh, "apply": _checkpoint_apply_mesh})
    except Exception:
        _log.debug("checkpoint mesh IO registration skipped", exc_info=True)


_install_checkpoint_mesh_io()


__all__ = [
    "MeshExecutionBackend",
    "MeshRelayRpcHook",
    "MeshSubagentRunnerHook",
    "MeshTarget",
    "close_mesh_http_clients",
    "format_mesh_uri",
    "get_mesh_relay_rpc_hook",
    "get_mesh_subagent_runner",
    "notify_local_workspace_mutated",
    "parse_mesh_uri",
    "register_mesh_relay_rpc_hook",
    "register_mesh_subagent_runner",
    "register_mesh_sync_trigger",
    "text_there",
]
