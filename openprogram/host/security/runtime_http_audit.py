"""Shared Runtime HTTP denial audit and fail-closed source inventory."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import threading
from types import MappingProxyType
from typing import Callable, Mapping

from . import runtime_http_source
from .runtime_http_source import RuntimeHTTPCall, SourceFacts, read_source
from .safe_http import CONSUMER_REGISTRY, SDKDisposition
from .url_policy import URLPolicyError, normalize_origin


RUNTIME_HTTP_AUDIT_CAPACITY = 256


@dataclass(frozen=True)
class RuntimeHTTPAuditEvent:
    consumer: str
    reason: str
    safe_origin: str
    delegated_to_policy_proxy: bool
    timestamp: str


@dataclass(frozen=True)
class BoundaryExclusion:
    path: str
    boundary_owner: str
    reason: str
    kinds: frozenset[str] = frozenset()
    call_counts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class RuntimeHTTPInventory:
    unregistered: tuple[RuntimeHTTPCall, ...]
    active_unmanaged_transports: tuple[str, ...]
    registry_without_consumer: tuple[str, ...]
    stale_exclusions: tuple[str, ...]


_AUDIT_LOCK = threading.Lock()
_AUDIT_EVENTS: deque[RuntimeHTTPAuditEvent] = deque(maxlen=RUNTIME_HTTP_AUDIT_CAPACITY)
_REASON_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z", re.ASCII)


def _safe_origin(url: object) -> str:
    if not isinstance(url, str) or len(url) > 4096:
        return "<invalid-url>"
    try:
        return normalize_origin(url)
    except URLPolicyError as exc:
        return exc.safe_url
    except Exception:
        return "<invalid-url>"


def record_runtime_http_denial(
    *,
    consumer: str,
    reason: str,
    url: object,
    delegated_to_policy_proxy: bool,
) -> None:
    safe_consumer = (
        consumer
        if isinstance(consumer, str) and consumer in CONSUMER_REGISTRY
        else "<unknown-consumer>"
    )
    safe_reason = (
        reason
        if isinstance(reason, str) and _REASON_CODE.fullmatch(reason)
        else "INVALID_REASON"
    )
    event = RuntimeHTTPAuditEvent(
        consumer=safe_consumer,
        reason=safe_reason,
        safe_origin=_safe_origin(url),
        delegated_to_policy_proxy=bool(delegated_to_policy_proxy),
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    with _AUDIT_LOCK:
        _AUDIT_EVENTS.append(event)


def recent_runtime_http_denials() -> tuple[RuntimeHTTPAuditEvent, ...]:
    with _AUDIT_LOCK:
        return tuple(_AUDIT_EVENTS)


def clear_runtime_http_audit() -> None:
    with _AUDIT_LOCK:
        _AUDIT_EVENTS.clear()


BOUNDARY_MANIFEST = (
    BoundaryExclusion(
        path="models/providers/adapters/amazon_bedrock/managed_client.py",
        boundary_owner="runtime-http-managed-transport",
        reason="the boto3 client is returned only after botocore's before-send hands each request to a "
        "managed provider.amazon_bedrock.sdk client; unsigned with a Bedrock API key, else signed with a local "
        "access key, never the credential chain",
        kinds=frozenset({"sdk.boto3.session.Session.client"}),
        call_counts=(("sdk.boto3.session.Session.client", 2),),
    ),
    BoundaryExclusion(
        path="operations/self_update/verification/system_probe.py",
        boundary_owner="owner-control-plane",
        reason="self-update WS probes use an authenticated fixed numeric loopback socket; HTTP remains managed",
        kinds=frozenset({"socket.create_connection"}),
        call_counts=(("socket.create_connection", 1),),
    ),
    BoundaryExclusion(
        path="host/web_preview.py",
        boundary_owner="owner-control-plane",
        reason="asks whether the user's own development server listens on a port of this computer; nothing is sent",
        kinds=frozenset({"socket.create_connection"}),
        call_counts=(("socket.create_connection", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/server/frontend.py",
        boundary_owner="owner-control-plane",
        reason="the development Worker proxies its page to the live UI server, whose address it accepts only on loopback",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="operations/self_update/trial/sandbox.py",
        boundary_owner="owner-control-plane",
        reason="the Linux trial relay joins a fixed loopback port to a Unix socket inside the trial's directory",
        kinds=frozenset({"socket.connect", "socket.create_connection"}),
        call_counts=(("socket.connect", 1), ("socket.create_connection", 1)),
    ),
    BoundaryExclusion(
        path="host/security/safe_http.py",
        boundary_owner="runtime-http-managed-transport",
        reason="the peer-constrained transport implementation owns these httpcore pools",
        kinds=frozenset(
            {
                "httpcore.ConnectionPool",
                "httpcore.AsyncConnectionPool",
                "httpcore.HTTPProxy",
                "httpcore.AsyncHTTPProxy",
                "httpcore.SOCKSProxy",
                "httpcore.AsyncSOCKSProxy",
            }
        ),
        call_counts=(
            ("httpcore.ConnectionPool", 1),
            ("httpcore.AsyncConnectionPool", 1),
            ("httpcore.HTTPProxy", 2),
            ("httpcore.AsyncHTTPProxy", 2),
            ("httpcore.SOCKSProxy", 1),
            ("httpcore.AsyncSOCKSProxy", 1),
        ),
    ),
    BoundaryExclusion(
        path="programs/applications/browser/app_endpoint.py",
        boundary_owner="browser-control",
        reason="the loopback probe of the App's own CDP endpoint is outside Runtime URL fetch policy",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(
            ("urllib.request.build_opener", 1),
        ),
    ),
    BoundaryExclusion(
        path="programs/applications/browser/firefox.py",
        boundary_owner="browser-control",
        reason="the loopback probe of the user's Firefox remote agent port on 127.0.0.1 is outside Runtime URL fetch policy",
        kinds=frozenset({"socket.create_connection"}),
        call_counts=(("socket.create_connection", 1),),
    ),
    BoundaryExclusion(
        path="runtime/scheduler/event_sources/mail.py",
        boundary_owner="owner-control-plane",
        reason="IMAP, not HTTP: only the owner names the mail server, and the connection goes to it over TLS or through the owner's proxy",
        kinds=frozenset({"socket.create_connection"}),
        call_counts=(("socket.create_connection", 2),),
    ),
    BoundaryExclusion(
        path="interfaces/cli/worker_client.py",
        boundary_owner="owner-control-plane",
        reason="owner CLI commands (mcp, execution, providers status) call the authenticated OpenProgram backend",
        kinds=frozenset({"urllib.request.build_opener"}),
    ),
    BoundaryExclusion(
        path="interfaces/cli/commands/background_processes/status.py",
        boundary_owner="owner-control-plane",
        reason="openprogram status probes the local Worker's /healthz on a fixed numeric 127.0.0.1 port, with no proxy",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/cli/commands/conversations/sessions.py",
        boundary_owner="owner-control-plane",
        reason="owner CLI session commands call the authenticated OpenProgram Worker endpoint with no proxy",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/sdk/connection.py",
        boundary_owner="owner-control-plane",
        reason="the client SDK calls the authenticated Worker it was pointed at, and streams its server-sent events, without redirects or proxy inheritance",
        kinds=frozenset({"urllib.request.build_opener", "httpx.AsyncClient"}),
        call_counts=(("urllib.request.build_opener", 1), ("httpx.AsyncClient", 1)),
    ),
    BoundaryExclusion(
        path="interfaces/cli/commands/capabilities/plugins.py",
        boundary_owner="owner-control-plane",
        reason="owner CLI applies plugin changes on the challenge-verified backend without redirects or proxy inheritance",
        kinds=frozenset({"httpx.Client"}),
    ),
    BoundaryExclusion(
        path="programs/_host/framework/client.py",
        boundary_owner="owner-control-plane",
        reason="Approved owner tool uses registered operations on the challenge-verified backend without redirects or proxy inheritance",
        kinds=frozenset({"httpx.Client"}),
    ),
    BoundaryExclusion(
        path="programs/_authoring/application_client.py",
        boundary_owner="owner-control-plane",
        reason="Application clients use the challenge-verified owner backend without redirects or proxy inheritance",
        kinds=frozenset({"httpx.Client"}),
    ),
    BoundaryExclusion(
        path="runtime/events/hook_handlers.py",
        boundary_owner="owner-control-plane",
        reason="an http hook posts the event, without redirects, to the URL the owner wrote in config.json or an enabled plugin's manifest; the model never chooses it",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="operations/telemetry/exporters.py",
        boundary_owner="owner-control-plane",
        reason="OpenTelemetry export (the SDK exporters' requests session or the built-in OTLP/HTTP JSON exporter) posts spans and metrics to the OTLP collector the owner set in settings or OTEL_EXPORTER_OTLP_*; off by default, the model never chooses it",
        kinds=frozenset({"requests.Session", "httpx.Client"}),
        call_counts=(("requests.Session", 1), ("httpx.Client", 1)),
    ),
    BoundaryExclusion(
        path="operations/worker/dev_instance.py",
        boundary_owner="owner-control-plane",
        reason="`openprogram dev` probes the local instances' /healthz on a fixed numeric 127.0.0.1 port, "
               "and the live UI server it started, on loopback and past any proxy",
        kinds=frozenset({"urllib.request.urlopen", "urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1), ("urllib.request.urlopen", 1)),
    ),
    BoundaryExclusion(
        path="interfaces/standalone/server.py",
        boundary_owner="owner-control-plane",
        reason="a standalone application's launcher probes its own server's health on a 127.0.0.1 port it wrote, with no proxy",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="operations/worker/runner.py",
        boundary_owner="owner-control-plane",
        reason="the worker probes its own /healthz on a fixed numeric 127.0.0.1 port, with no proxy",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="host/processes/channel.py",
        boundary_owner="owner-control-plane",
        reason="a command's doorbell: a waiter or writer joins its supervisor's numeric 127.0.0.1 port with a token; no URL is fetched",
        kinds=frozenset({"socket.create_connection"}),
        call_counts=(("socket.create_connection", 2),),
    ),
    BoundaryExclusion(
        path="host/machines/peer.py",
        boundary_owner="owner-control-plane",
        reason="pairing with and probing another OpenProgram the owner linked, on the addresses its own pairing link names, with no proxy or redirects",
        kinds=frozenset({"httpx.post", "httpx.get", "httpx.delete"}),
        call_counts=(("httpx.post", 1), ("httpx.get", 3), ("httpx.delete", 1)),
    ),
    BoundaryExclusion(
        path="host/machines/proof.py",
        boundary_owner="owner-control-plane",
        reason="asks another OpenProgram the owner paired, on the addresses its pairing names, to prove that it is that one; sends no credential, no redirects",
        kinds=frozenset({"httpx.get"}),
        call_counts=(("httpx.get", 1),),
    ),
    BoundaryExclusion(
        path="host/my_devices/join.py",
        boundary_owner="owner-control-plane",
        reason="asks another OpenProgram of the owner's devices, on the addresses of its signed card, for a credential of its own once it has proved its key; no redirects",
        kinds=frozenset({"httpx.post"}),
        call_counts=(("httpx.post", 1),),
    ),
    BoundaryExclusion(
        path="operations/own_computers/computer.py",
        boundary_owner="owner-control-plane",
        reason="the setup and the conversations of the owner's own computers, on the addresses its pairing names, with its device credential, no proxy in the local network and no redirects",
        kinds=frozenset({"httpx.request"}),
        call_counts=(("httpx.request", 1),),
    ),
    BoundaryExclusion(
        path="programs/tools/computer_use/computer_use/providers/paired.py",
        boundary_owner="owner-control-plane",
        reason="a computer_use call forwarded to another OpenProgram the owner paired, on the addresses its pairing names, with its device credential, no proxy and no redirects",
        kinds=frozenset({"httpx.post"}),
        call_counts=(("httpx.post", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/server/remote_machines/http_proxy.py",
        boundary_owner="owner-control-plane",
        reason="a REST call forwarded to another OpenProgram the owner paired, on the routes its own pairing link "
        "names, with its device credential, no redirects; the request carries only the local API path",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/server/remote_machines/passage.py",
        boundary_owner="owner-control-plane",
        reason="a request the owner's client sends to another OpenProgram the owner paired, on the routes its own "
        "pairing link names, with this computer's device credential, no redirects; only path and query are the client's",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/server/web_push.py",
        boundary_owner="owner-control-plane",
        reason="Web Push posts only to a subscription endpoint on a browser push service (Apple, Google, Mozilla, Microsoft), checked by valid_endpoint: https, port 443, one of those hosts",
        kinds=frozenset({"httpx.Client"}),
        call_counts=(("httpx.Client", 1),),
    ),
    BoundaryExclusion(
        path="host/security/remote_access.py",
        boundary_owner="owner-control-plane",
        reason="a UDP socket is pointed at a numeric address to read which LAN or global address this computer sends from; nothing is sent",
        kinds=frozenset({"socket.connect"}),
        call_counts=(("socket.connect", 1),),
    ),
    BoundaryExclusion(
        path="host/_platform/filesystem.py",
        boundary_owner="owner-control-plane",
        reason="on Windows, a UDP socket is pointed at the numeric address in a \\\\server\\share path to read whether it is one of this computer's own; nothing is sent",
        kinds=frozenset({"socket.connect"}),
        call_counts=(("socket.connect", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/cli/ink.py",
        boundary_owner="owner-control-plane",
        reason="loopback worker liveness probe does not fetch a URL",
        kinds=frozenset({"socket.connect"}),
    ),
    BoundaryExclusion(
        path="interfaces/cli/commands/maintenance/rescue.py",
        boundary_owner="owner-control-plane",
        reason="loopback worker liveness probe does not fetch a URL",
        kinds=frozenset({"socket.connect"}),
    ),
    BoundaryExclusion(
        path="runtime/harnesses/antigravity/client.py",
        boundary_owner="owner-control-plane",
        reason="the Antigravity app's own language server on a 127.0.0.1 port its hub file names, with its CSRF token",
        kinds=frozenset({"urllib.request.urlopen"}),
        call_counts=(("urllib.request.urlopen", 1),),
    ),
    BoundaryExclusion(
        path="runtime/harnesses/tools_relay.py",
        boundary_owner="owner-control-plane",
        reason="this Worker's own loopback address, which it gives the agent whose tool calls the process passes on; it takes no other address, uses no proxy and follows no redirect",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="models/gateway/agents/local_api.py",
        boundary_owner="owner-control-plane",
        reason="a Unix socket to a local app's own API (Shelley, Avibe) on this computer, to put the gateway into its settings",
        kinds=frozenset({"socket.connect"}),
        call_counts=(("socket.connect", 1),),
    ),
    BoundaryExclusion(
        path="models/gateway/agents/dim.py",
        boundary_owner="owner-control-plane",
        reason="the Unix socket of Dim's local daemon, its JSON-RPC API for its providers on this computer",
        kinds=frozenset({"socket.connect"}),
        call_counts=(("socket.connect", 1),),
    ),
    BoundaryExclusion(
        path="models/gateway/agents/wsl_net.py",
        boundary_owner="owner-control-plane",
        reason="on Windows, a TCP connect to the Worker's own port at one of Windows' own numeric addresses (on the WSL network or a fallback via) tells whether the Worker listens there; nothing is sent",
        kinds=frozenset({"socket.create_connection"}),
        call_counts=(("socket.create_connection", 1),),
    ),
    BoundaryExclusion(
        path="models/gateway/claude_plan/mcp.py",
        boundary_owner="owner-control-plane",
        reason="the MCP helper the user's own claude runs for a Claude plan turn posts each tool call to the Worker's own loopback callback URL with its per-run token, proxies off; nothing leaves the computer",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/sdk/resources/integrations.py",
        boundary_owner="owner-control-plane",
        reason="the client SDK streams A2A replies from the /a2a endpoint of the authenticated Worker it was pointed at, with that Worker's token and no redirects",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/server/oidc.py",
        boundary_owner="owner-control-plane",
        reason="OIDC sign-in fetches the JWKS from the OPENPROGRAM_OIDC_JWKS_URL the owner set (https on port 443 at public addresses unless OPENPROGRAM_OIDC_ALLOW_PRIVATE), dialling the checked address; the model never chooses it",
        kinds=frozenset({"httpcore.ConnectionPool"}),
        call_counts=(("httpcore.ConnectionPool", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/server/routes/execution/sandbox_preview.py",
        boundary_owner="owner-control-plane",
        reason="a sandbox preview is proxied to 127.0.0.1 (any other host is refused) on the host port the sandbox exposed, without redirects or proxy inheritance",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="host/backend/visual_runtime.py",
        boundary_owner="browser-control",
        reason="the loopback probe of the CDP endpoint of the headless Chromium this runtime launched, on the 127.0.0.1 port it picked, is outside Runtime URL fetch policy",
        kinds=frozenset({"httpx.get"}),
        call_counts=(("httpx.get", 1),),
    ),
    BoundaryExclusion(
        path="host/backend/remote_sandbox.py",
        boundary_owner="owner-control-plane",
        reason="a remote sandbox's control API at the base_url of the machine the owner set up, of an owner's driver options or of OPENPROGRAM_REMOTE_SANDBOX_URL (scoped callers cannot set it), public addresses unless allow_private, dialled at the checked address; or a transport the caller passes in (tests)",
        kinds=frozenset({"httpx.Client", "httpcore.ConnectionPool"}),
        call_counts=(("httpx.Client", 1), ("httpcore.ConnectionPool", 1)),
    ),
    BoundaryExclusion(
        path="host/backend/cloud_sandboxes.py",
        boundary_owner="owner-control-plane",
        reason="E2B's API (https://api.e2b.dev unless OPENPROGRAM_E2B_BASE_URL) or the Firecracker control URL of OPENPROGRAM_FIRECRACKER_CONTROL_URL or of an owner's driver options (scoped callers cannot set them), public addresses unless allow_private, dialled at the checked address; or a transport the caller passes in (tests)",
        kinds=frozenset({"httpx.Client", "httpcore.ConnectionPool"}),
        call_counts=(("httpx.Client", 1), ("httpcore.ConnectionPool", 1)),
    ),
    BoundaryExclusion(
        path="host/backend/mesh.py",
        boundary_owner="owner-control-plane",
        reason="a run on a mesh machine goes to that paired node's own routes, or the route the machine's connection names, with its token and no redirects",
        kinds=frozenset({"httpx.Client"}),
        call_counts=(("httpx.Client", 1),),
    ),
    BoundaryExclusion(
        path="operations/mesh/coordinator.py",
        boundary_owner="owner-control-plane",
        reason="mesh pairing and sync with OpenProgram nodes the owner paired: the origins a pairing link names, or that a paired node announces for itself or for a node it introduces; metadata and link-local addresses refused, that node's token, no redirects",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="operations/mesh/port_tunnel.py",
        boundary_owner="owner-control-plane",
        reason="a port tunnel forwards to 127.0.0.1 on the port its opener chose (the owner, or a paired node the owner gave port_tunnel), Docker, Postgres, Redis and OpenProgram's own ports refused; or a transport a test registers",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 3),),
    ),
    BoundaryExclusion(
        path="operations/mesh/llm_mesh_bridge.py",
        boundary_owner="owner-control-plane",
        reason="a paired node's inference request runs against this computer's own Ollama or vLLM server, at the loopback base URL this node's telemetry recorded for that model; only Content-Type and Accept are forwarded",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 1),),
    ),
    BoundaryExclusion(
        path="operations/mesh/telemetry.py",
        boundary_owner="owner-control-plane",
        reason="mesh telemetry lists this computer's local models on fixed numeric 127.0.0.1 ports (Ollama 11434, OpenAI-compatible 8000)",
        kinds=frozenset({"urllib.request.urlopen"}),
        call_counts=(("urllib.request.urlopen", 2),),
    ),
    BoundaryExclusion(
        path="operations/mesh/p2p_nat.py",
        boundary_owner="owner-control-plane",
        reason="UDP sockets are pointed at fixed numeric addresses to read this computer's LAN and global IPv6 addresses, nothing sent; UPnP port mapping GETs the router's description and POSTs one AddPortMapping, only to http URLs on the RFC1918 address the LAN's SSDP answer names, no proxy or redirects (OPENPROGRAM_P2P_DISABLE_UPNP turns it off)",
        kinds=frozenset({"socket.connect", "httpx.AsyncClient"}),
        call_counts=(("socket.connect", 2), ("httpx.AsyncClient", 1)),
    ),
    BoundaryExclusion(
        path="operations/mesh/p2p_rendezvous.py",
        boundary_owner="owner-control-plane",
        reason="end-to-end encrypted candidate envelopes go to and from the mailbox URLs the owner listed in OPENPROGRAM_P2P_RENDEZVOUS_URLS (none by default): https at public addresses unless OPENPROGRAM_ALLOW_PRIVATE_RELAYS, checked before use, no redirects",
        kinds=frozenset({"httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncClient", 2),),
    ),
    BoundaryExclusion(
        path="operations/mesh/capability_proxy.py",
        boundary_owner="owner-control-plane",
        reason="credential egress for a paired node's remote run, only to hosts the local caller listed in the lease, at global addresses dialled as checked, with no redirect followed (a 3xx goes back to the node); the node picks method, path and body",
        kinds=frozenset({"httpx.AsyncHTTPTransport", "httpx.AsyncClient"}),
        call_counts=(("httpx.AsyncHTTPTransport", 1), ("httpx.AsyncClient", 1)),
    ),
    BoundaryExclusion(
        path="operations/billing.py",
        boundary_owner="owner-control-plane",
        reason="Stripe usage export posts meter events only to the fixed https://api.stripe.com origin on port 443, dialled at the checked address, with the owner's STRIPE_API_KEY; or a transport the caller passes in (tests)",
        kinds=frozenset({"httpcore.ConnectionPool", "httpx.Client"}),
        call_counts=(("httpcore.ConnectionPool", 1), ("httpx.Client", 1)),
    ),
    BoundaryExclusion(
        path="state/object_store.py",
        boundary_owner="owner-control-plane",
        reason="the S3-compatible object store (S3, R2, GCS, MinIO) at the bucket, endpoint and keys the owner set in OPENPROGRAM_OBJECT_STORE_* (else boto3's own credential chain); off by default (local files), the model never chooses it",
        kinds=frozenset({"sdk.boto3.client"}),
        call_counts=(("sdk.boto3.client", 1),),
    ),
    BoundaryExclusion(
        path="state/secrets/envelope.py",
        boundary_owner="owner-control-plane",
        reason="data keys are wrapped by AWS KMS (boto3 with the owner's region and credential chain) or by the Vault Transit server at the vault_addr or VAULT_ADDR the owner gave, with its token and no redirects; only when the owner constructs these providers (the default is the local KMS)",
        kinds=frozenset({"sdk.boto3.client", "urllib.request.build_opener"}),
        call_counts=(("sdk.boto3.client", 1), ("urllib.request.build_opener", 1)),
    ),
    BoundaryExclusion(
        path="state/code_index.py",
        boundary_owner="owner-control-plane",
        reason="dense code embeddings are posted, without redirects, to the endpoint the owner set in OPENPROGRAM_EMBEDDING_URL or chose with OPENPROGRAM_EMBEDDING_PROVIDER (OpenAI at OPENAI_BASE_URL, Gemini's API, Ollama at OLLAMA_HOST); off by default, the model never chooses it",
        kinds=frozenset({"urllib.request.build_opener"}),
        call_counts=(("urllib.request.build_opener", 1),),
    ),
    BoundaryExclusion(
        path="interfaces/a2a/client.py",
        boundary_owner="caller-opt-in",
        reason="only for code that passes its own transport (tests) or sets allow_private, which evaluate_a2a_url limits to one numeric loopback address that the pinned pool dials; the server's /api/a2a/remote routes do neither and use the managed a2a.remote_agent client",
        kinds=frozenset({"httpcore.AsyncConnectionPool", "httpx.AsyncClient"}),
        call_counts=(("httpcore.AsyncConnectionPool", 1), ("httpx.AsyncClient", 1)),
    ),
    BoundaryExclusion(
        path="runtime/events/webhooks.py",
        boundary_owner="caller-opt-in",
        reason="only for code that builds a WebhookDispatcher with allow_private_urls=True, which the server and worker never do; their deliveries use the managed runtime.webhooks.outbound client",
        kinds=frozenset({"httpx.Client"}),
        call_counts=(("httpx.Client", 1),),
    ),
    BoundaryExclusion(
        path="extensions/mcp/token_storage.py",
        boundary_owner="caller-opt-in",
        reason="only with a transport the caller passes in (tests); without one the proactive OAuth refresh uses the managed mcp.oauth.refresh client",
        kinds=frozenset({"httpx.Client"}),
        call_counts=(("httpx.Client", 1),),
    ),
    BoundaryExclusion(
        path="operations/forge/common.py",
        boundary_owner="caller-opt-in",
        reason="only with a transport the caller passes in (tests); without one every forge API call uses the managed forge.api client",
        kinds=frozenset({"httpx.Client"}),
        call_counts=(("httpx.Client", 1),),
    ),
)


# Registry entries intentionally shipped without a current production caller.
# Their declarations remain immutable compatibility contracts rather than
# pretending that a non-existent implementation was detected by the scanner.
EXPLICIT_CONSUMER_DECLARATIONS: Mapping[str, str] = MappingProxyType(
    {
        "channel.feishu.api": "channel adapter is not shipped",
        "channel.matrix.configured": "channel adapter is not shipped",
        "channel.generated_asset.download": "legacy registry compatibility key",
        "channel.attachment.download": "attachment helper selects the channel consumer dynamically",
        "channel.slack.attachment": "attachment helper selects the channel consumer dynamically",
        "channel.telegram.attachment": "attachment helper selects the channel consumer dynamically",
        "mcp.configured.http": "MCP transport selects the registered key dynamically",
        "mcp.configured.sse": "MCP transport selects the registered key dynamically",
        "mcp.loopback.callback": "MCP callback transport is selected dynamically",
        "tool.image_api.configured": "image provider selects fixed or configured API key dynamically",
    }
)


_SDK_CONSUMERS: Mapping[str, str] = MappingProxyType(
    {
        "openai.OpenAI": "provider.openai.sdk",
        "openai.AsyncOpenAI": "provider.openai.sdk",
        "openai.AzureOpenAI": "provider.openai.sdk",
        "openai.AsyncAzureOpenAI": "provider.openai.sdk",
        "anthropic.Anthropic": "provider.anthropic.sdk",
        "anthropic.AsyncAnthropic": "provider.anthropic.sdk",
        "genai.Client": "provider.google.sdk",
        "google.genai.Client": "provider.google.sdk",
        "slack_sdk.web.WebClient": "channel.slack.gateway_sdk",
        "slack_sdk.socket_mode.SocketModeClient": "channel.slack.gateway_sdk",
        "discord.Client": "channel.discord.gateway_sdk",
        "mcp.client.streamable_http.streamable_http_client": "mcp.configured.http",
        "mcp.client.streamable_http.streamablehttp_client": "mcp.configured.http",
        "mcp.client.sse.sse_client": "mcp.configured.sse",
        "boto3.client": "provider.amazon_bedrock.sdk",
        "boto3.session.Session.client": "provider.amazon_bedrock.sdk",
    }
)


def _source_files(root: Path) -> tuple[Path, ...]:
    files: list[Path] = []
    for directory, names, filenames in os.walk(root):
        current = Path(directory)
        if current != root and (current / ".git").exists():
            names.clear()
            continue
        names[:] = [
            name
            for name in names
            if name != "__pycache__"
            and not name.startswith(".venv")
            and name != ".git"
        ]
        files.extend(
            current / name
            for name in filenames
            if name.endswith(".py") and not re.search(r" \d+\.py\Z", name)
        )
    return tuple(sorted(files))


def _expected_exclusion_counts(
    exclusion: BoundaryExclusion | None,
) -> dict[str, int]:
    if exclusion is None:
        return {}
    if exclusion.call_counts:
        counts = dict(exclusion.call_counts)
        if (
            len(counts) != len(exclusion.call_counts)
            or set(counts) != set(exclusion.kinds)
            or any(type(count) is not int or count < 1 for count in counts.values())
        ):
            return {}
        return counts
    return {kind: 1 for kind in exclusion.kinds}


def _read_facts(relative: str, source: Path) -> SourceFacts:
    return read_source(relative, source.read_text(encoding="utf-8"))


def scan_runtime_http(
    root: Path,
    *,
    additional_roots: Mapping[str, Path] | None = None,
    exclusions: tuple[BoundaryExclusion, ...] = BOUNDARY_MANIFEST,
    registry: Mapping[str, object] = CONSUMER_REGISTRY,
    facts: Callable[[str, Path], SourceFacts] = _read_facts,
) -> RuntimeHTTPInventory:
    """The inventory of the sources under ``root``; ``facts`` says what one of them holds."""
    root = Path(root)
    excluded = {item.path: item for item in exclusions}
    observed_exclusions: dict[tuple[str, str], int] = {}
    unregistered: list[RuntimeHTTPCall] = []
    consumers: set[str] = set()
    unmanaged: set[str] = set()
    observed_paths: set[str] = set()

    source_roots = [("", root)]
    source_roots.extend(
        (prefix.strip("/") + "/", Path(path))
        for prefix, path in (additional_roots or {}).items()
    )
    sources = (
        (prefix, source_root, source_path)
        for prefix, source_root in source_roots
        for source_path in _source_files(source_root)
    )
    for prefix, source_root, source_path in sources:
        relative = prefix + source_path.relative_to(source_root).as_posix()
        observed_paths.add(relative)
        try:
            found = facts(relative, source_path)
        except OSError:
            found = SourceFacts(parsed=False)
        if not found.parsed:
            unregistered.append(RuntimeHTTPCall(relative, 0, "source.parse"))
            continue
        consumers.update(found.consumers)
        boundary = excluded.get(relative)
        expected = _expected_exclusion_counts(boundary)
        for issue in found.calls:
            exclusion_key = (relative, issue.kind)
            observed = observed_exclusions.get(exclusion_key, 0)
            observed_exclusions[exclusion_key] = observed + 1
            if issue.kind in expected and observed < expected[issue.kind]:
                continue
            unregistered.append(issue)
        for issue, injected_consumers, active_guards in found.sdk_calls:
            exclusion_key = (relative, issue.kind)
            observed = observed_exclusions.get(exclusion_key, 0)
            observed_exclusions[exclusion_key] = observed + 1
            if issue.kind in expected and observed < expected[issue.kind]:
                continue
            sdk_name = issue.kind.removeprefix("sdk.")
            consumer = _SDK_CONSUMERS.get(sdk_name)
            spec = registry.get(consumer) if consumer is not None else None
            disabled = bool(
                spec is not None
                and getattr(spec, "sdk_disposition", None) == SDKDisposition.DISABLED
                and consumer in active_guards
            )
            injected = bool(
                spec is not None
                and getattr(spec, "sdk_disposition", None)
                == SDKDisposition.INJECTED_TRANSPORT
                and injected_consumers == (consumer,)
            )
            if not disabled and not injected:
                unregistered.append(issue)
                unmanaged.add(
                    consumer
                    if consumer is not None and consumer in registry
                    else issue.kind
                )

    declared = set(EXPLICIT_CONSUMER_DECLARATIONS)
    missing = tuple(sorted(set(registry) - consumers - declared))
    for consumer, spec in registry.items():
        disposition = getattr(spec, "sdk_disposition", None)
        if disposition is not None and disposition not in {
            SDKDisposition.INJECTED_TRANSPORT,
            SDKDisposition.EXACT_ORIGIN,
            SDKDisposition.POLICY_PROXY,
            SDKDisposition.DISABLED,
        }:
            unmanaged.add(consumer)
    stale_items: list[str] = []
    for path, boundary in excluded.items():
        if path not in observed_paths:
            stale_items.append(path)
            continue
        expected = _expected_exclusion_counts(boundary)
        if not expected:
            stale_items.append(path)
            continue
        for kind, count in expected.items():
            actual = observed_exclusions.get((path, kind), 0)
            if actual < count:
                stale_items.append(f"{path}:{kind} expected={count} actual={actual}")
    stale = tuple(sorted(stale_items))
    return RuntimeHTTPInventory(
        unregistered=tuple(
            sorted(unregistered, key=lambda item: (item.path, item.line, item.kind))
        ),
        active_unmanaged_transports=tuple(sorted(unmanaged)),
        registry_without_consumer=missing,
        stale_exclusions=stale,
    )


def stored_scan_runtime_http(root: Path, directory: Path) -> RuntimeHTTPInventory:
    """:func:`scan_runtime_http` of ``root``, with what each source holds read back from ``directory``.

    Parsing every source takes seconds, and an update changes some of them. A source is
    parsed again when its text changed; its size and modification time, which say so
    without reading it, count only for the tree they were taken in, because an update can
    put its files in another folder, all with one time.
    """
    import hashlib
    import json
    import sys

    root = Path(root).resolve()
    stored = Path(directory) / "sources.json"
    reader = f"{sys.version_info[0]}.{sys.version_info[1]} " + hashlib.sha256(
        Path(runtime_http_source.__file__).read_bytes()).hexdigest()
    try:
        data = json.loads(stored.read_text(encoding="utf-8"))
        known = data["sources"] if data["reader"] == reader else {}
        same_tree = data["root"] == str(root)
    except (OSError, ValueError, KeyError, TypeError):
        known, same_tree = {}, False
    now: dict[str, list] = {}

    def facts(relative: str, source: Path) -> SourceFacts:
        row = known.get(relative)
        stat = source.stat()
        stamp = [stat.st_size, stat.st_mtime_ns]
        if row is None or not same_tree or row[:2] != stamp:
            text = source.read_bytes()
            digest = hashlib.blake2b(text, digest_size=16).hexdigest()
            if row is None or row[2] != digest:
                row = [*stamp, digest, *_facts_row(read_source(relative, text.decode("utf-8")))]
        now[relative] = [*stamp, *row[2:]]
        return _row_facts(relative, row)

    try:
        inventory = scan_runtime_http(root, facts=facts)
    except (KeyError, IndexError, TypeError, ValueError):
        known = {}  # not a file this function wrote: every source is read
        inventory = scan_runtime_http(root, facts=facts)
    if now != known or not same_tree:
        _keep_sources(stored, {"reader": reader, "root": str(root), "sources": now})
    return inventory


def _facts_row(facts: SourceFacts) -> list:
    """``facts`` as the end of a stored row, empty for the many sources with no HTTP."""
    if facts == SourceFacts(parsed=True):
        return []
    return [{
        "parsed": facts.parsed,
        "consumers": list(facts.consumers),
        "calls": [[call.line, call.kind] for call in facts.calls],
        "sdk_calls": [[call.line, call.kind, list(injected), list(guards)]
                      for call, injected, guards in facts.sdk_calls],
    }]


def _row_facts(relative: str, row: list) -> SourceFacts:
    if len(row) == 3:
        return SourceFacts(parsed=True)
    held = row[3]
    return SourceFacts(
        parsed=bool(held["parsed"]),
        consumers=tuple(held["consumers"]),
        calls=tuple(RuntimeHTTPCall(relative, line, kind) for line, kind in held["calls"]),
        sdk_calls=tuple((RuntimeHTTPCall(relative, line, kind), tuple(injected), tuple(guards))
                        for line, kind, injected, guards in held["sdk_calls"]),
    )


def _keep_sources(stored: Path, data: dict) -> None:
    import json

    from openprogram.host._platform.atomic_file import atomic_write_text

    try:
        stored.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(stored, json.dumps(data, separators=(",", ":")))
        for old in stored.parent.glob("*.json"):
            if old != stored:  # an earlier version kept one inventory for each state of the tree
                old.unlink(missing_ok=True)
    except OSError:
        pass  # The answer stands; the next run reads the sources again.


__all__ = [
    "BOUNDARY_MANIFEST",
    "BoundaryExclusion",
    "EXPLICIT_CONSUMER_DECLARATIONS",
    "RUNTIME_HTTP_AUDIT_CAPACITY",
    "RuntimeHTTPAuditEvent",
    "RuntimeHTTPCall",
    "RuntimeHTTPInventory",
    "clear_runtime_http_audit",
    "recent_runtime_http_denials",
    "record_runtime_http_denial",
    "scan_runtime_http",
    "stored_scan_runtime_http",
]
