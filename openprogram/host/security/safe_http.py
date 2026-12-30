"""Consumer declarations and peer-constrained Runtime HTTP clients."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import math
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
from http import HTTPStatus
from pathlib import Path
from time import monotonic
from types import MappingProxyType
from typing import Any, Iterator, NoReturn, Protocol
from urllib.parse import urljoin

import httpcore
import httpx

from .url_policy import (
    OwnerURLException,
    Resolver,
    URLDecision,
    URLPolicyError,
    URLTrustClass,
    evaluate_url,
    normalize_origin,
    normalize_url,
    resolve_all,
)
from openprogram.host._platform.filesystem import replace_file
from openprogram.host.security.safe_http_network import AsyncDecisionNetworkBackend, DecisionNetworkBackend


_MAX_RESPONSE_HEADERS = 100
_MAX_ENCODED_HEADER_BYTES = 65_536
_CONNECT_TIMEOUT = 10.0
_READ_TIMEOUT = 30.0
_WRITE_TIMEOUT = 30.0
_POOL_TIMEOUT = 5.0
_OVERALL_TIMEOUT = 120.0
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SUPPORTED_ENCODINGS = frozenset({"identity", "gzip", "deflate"})
_ASCII_DECIMAL = re.compile(r"[0-9]+", re.ASCII)
AUDIT_EVENT_CAPACITY = 256
_HTTP2_AVAILABLE = importlib.util.find_spec("h2") is not None
_MAX_CACHED_POOLS = 16
#: Requests at one host at a time. A model stream holds a connection over
#: HTTP/1.1 for as long as its reply takes.
MAX_CONNECTIONS_PER_HOST = 100
#: The same for a direct connection and one through a proxy.
_POOL_LIMITS: dict[str, Any] = {
    "max_connections": MAX_CONNECTIONS_PER_HOST, "max_keepalive_connections": 8, "keepalive_expiry": 30.0,
}


class SDKDisposition(str, Enum):
    INJECTED_TRANSPORT = "injected_transport"
    EXACT_ORIGIN = "exact_origin"
    POLICY_PROXY = "policy_proxy"
    DISABLED = "disabled"


@dataclass(frozen=True)
class ConsumerSpec:
    consumer: str
    trust_class: URLTrustClass
    allowed_schemes: frozenset[str]
    allowed_methods: frozenset[str]
    allowed_ports: frozenset[int] | None
    fixed_origins: frozenset[str]
    redirect_policy: str
    max_redirects: int
    max_decoded_body_bytes: int
    accepted_mime_prefixes: tuple[str, ...]
    credential_origin_policy: str
    credential_headers: frozenset[str]
    allow_owner_exceptions: bool
    sdk_disposition: SDKDisposition | None = None
    # False for a large asset whose body may take long on a slow link: the
    # overall deadline then covers reaching the response only, and the body
    # ends only when it goes silent for the read timeout, never while its
    # bytes are still coming (after magpie's stall, yetone/magpie, MIT).
    deadline_covers_body: bool = True


_HTTP_SCHEMES = frozenset({"http", "https"})
_HTTPS_SCHEME = frozenset({"https"})
_PUBLIC_PORTS = frozenset({80, 443})
_READ_METHODS = frozenset({"GET", "HEAD"})
_API_METHODS = frozenset({"GET", "HEAD", "POST"})
_ALL_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_ANY_MIME = ("application/", "audio/", "image/", "text/", "video/")
_CREDENTIAL_HEADERS = frozenset(
    {"authorization", "cookie", "proxy-authorization", "x-api-key"}
)
_NO_FIXED_ORIGINS: frozenset[str] = frozenset()
_AUDITED_FIXED_ORIGINS = MappingProxyType(
    {
        "tool.web_search.fixed_api": frozenset(
            {
                "https://api.exa.ai",
                "https://api.firecrawl.dev",
                "https://api.minimax.io",
                "https://api.minimaxi.com",
                "https://api.moonshot.ai",
                "https://api.moonshot.cn",
                "https://api.perplexity.ai",
                "https://api.search.brave.com",
                "https://api.tavily.com",
                "https://chat-api.you.com",
                "https://export.arxiv.org",
                "https://google.serper.dev",
                "https://html.duckduckgo.com",
                "https://kagi.com",
                "https://ollama.com",
                "https://s.jina.ai",
                "https://www.googleapis.com",
            }
        ),
        "tool.image_api.fixed": frozenset(
            {
                "https://api.anthropic.com",
                "https://api.openai.com",
                "https://generativelanguage.googleapis.com",
                "https://queue.fal.run",
            }
        ),
        "tool.voice_api.fixed": frozenset(
            {"https://api.groq.com", "https://api.openai.com"}
        ),
        "channel.telegram.api": frozenset({"https://api.telegram.org"}),
        "channel.discord.api": frozenset({"https://discord.com"}),
        "channel.discord.gateway_sdk": frozenset({"https://discord.com"}),
        "channel.slack.api": frozenset({"https://slack.com"}),
        "channel.slack.gateway_sdk": frozenset({"https://slack.com"}),
        "channel.slack.attachment": frozenset(
            {"https://files.slack.com", "https://slack.com"}
        ),
        "channel.slack.generated_asset.upload": frozenset({"https://files.slack.com"}),
        "channel.telegram.attachment": frozenset({"https://api.telegram.org"}),
        "channel.wechat.cdn": frozenset({"https://novac2c.cdn.weixin.qq.com"}),
        "channel.feishu.api": frozenset(
            {"https://open.feishu.cn", "https://open.larksuite.com"}
        ),
        "channel.dingtalk.api": frozenset(
            {"https://api.dingtalk.com", "https://oapi.dingtalk.com"}
        ),
        "skills.github.catalog": frozenset(
            {
                "https://clawhub.ai",
                "https://codeload.github.com",
                "https://github.com",
            }
        ),
        "plugins.autoupdate": frozenset({"https://registry.npmjs.org"}),
        "updater.github": frozenset({"https://api.github.com"}),
        "harness.codex.release": frozenset(
            {"https://raw.githubusercontent.com", "https://registry.npmjs.org", "https://releases.openai.com"}
        ),
        "office.assets": frozenset({"https://github.com", "https://release-assets.githubusercontent.com"}),
        "self_update.electron": frozenset(
            {"https://github.com", "https://release-assets.githubusercontent.com"}
        ),
        "provider.fixed_api": frozenset(
            {
                "https://ai-gateway.vercel.sh",
                "https://api.anthropic.com",
                "https://api.cerebras.ai",
                "https://api.deepseek.com",
                "https://api.github.com",
                "https://api.githubcopilot.com",
                "https://api.groq.com",
                "https://api.individual.githubcopilot.com",
                "https://api.kimi.com",
                "https://api.minimax.io",
                "https://api.minimaxi.com",
                "https://api.mistral.ai",
                "https://api.openai.com",
                "https://api.x.ai",
                "https://cli-chat-proxy.grok.com",
                "https://api.z.ai",
                "https://bedrock-runtime.us-east-1.amazonaws.com",
                "https://chatgpt.com",
                "https://cloudcode-pa.googleapis.com",
                "https://generativelanguage.googleapis.com",
                "https://opencode.ai",
                "https://openrouter.ai",
                "https://router.huggingface.co",
                "https://token-plan.cn-beijing.maas.aliyuncs.com",
            }
        ),
        "provider.oauth.fixed": frozenset(
            {
                "https://accounts.google.com",
                "https://api.github.com",
                "https://auth.openai.com",
                "https://auth.x.ai",
                "https://accounts.x.ai",
                "https://claude.ai",
                "https://console.anthropic.com",
                "https://github.com",
                "https://oauth2.googleapis.com",
            }
        ),
        "tts.fixed_api": frozenset(
            {"https://api.elevenlabs.io", "https://api.openai.com"}
        ),
        "webui.model_listing.fixed": frozenset(
            {
                "https://api.anthropic.com",
                "https://generativelanguage.googleapis.com",
                "https://models.dev",
            }
        ),
    }
)


def _download(consumer: str, trust_class: URLTrustClass) -> ConsumerSpec:
    configured = trust_class == URLTrustClass.CONFIGURED_SERVICE
    fixed = trust_class == URLTrustClass.FIXED_PUBLIC_SERVICE
    return ConsumerSpec(
        consumer=consumer,
        trust_class=trust_class,
        allowed_schemes=_HTTPS_SCHEME if fixed else _HTTP_SCHEMES,
        allowed_methods=_READ_METHODS,
        allowed_ports=None if configured else _PUBLIC_PORTS,
        fixed_origins=(
            _AUDITED_FIXED_ORIGINS[consumer] if fixed else _NO_FIXED_ORIGINS
        ),
        redirect_policy="same_origin" if configured else "public",
        max_redirects=5,
        max_decoded_body_bytes=32 * 1024 * 1024,
        accepted_mime_prefixes=_ANY_MIME,
        credential_origin_policy="same_origin" if configured else "none",
        credential_headers=_CREDENTIAL_HEADERS,
        allow_owner_exceptions=configured,
    )


def _api(
    consumer: str,
    trust_class: URLTrustClass,
    *,
    sdk_disposition: SDKDisposition | None = None,
) -> ConsumerSpec:
    configured = trust_class == URLTrustClass.CONFIGURED_SERVICE
    fixed = trust_class == URLTrustClass.FIXED_PUBLIC_SERVICE
    return ConsumerSpec(
        consumer=consumer,
        trust_class=trust_class,
        allowed_schemes=_HTTPS_SCHEME if fixed else _HTTP_SCHEMES,
        allowed_methods=_API_METHODS,
        allowed_ports=None if configured else _PUBLIC_PORTS,
        fixed_origins=(
            _AUDITED_FIXED_ORIGINS[consumer] if fixed else _NO_FIXED_ORIGINS
        ),
        redirect_policy="same_origin",
        max_redirects=5,
        max_decoded_body_bytes=16 * 1024 * 1024,
        accepted_mime_prefixes=("application/", "text/"),
        credential_origin_policy="same_origin",
        credential_headers=_CREDENTIAL_HEADERS,
        allow_owner_exceptions=configured,
        sdk_disposition=sdk_disposition,
    )


def _callback(consumer: str) -> ConsumerSpec:
    return ConsumerSpec(
        consumer=consumer,
        trust_class=URLTrustClass.LOOPBACK_CALLBACK,
        allowed_schemes=frozenset({"http"}),
        allowed_methods=_READ_METHODS,
        allowed_ports=None,
        fixed_origins=_NO_FIXED_ORIGINS,
        redirect_policy="deny",
        max_redirects=1,
        max_decoded_body_bytes=1024 * 1024,
        accepted_mime_prefixes=("application/", "text/"),
        credential_origin_policy="none",
        credential_headers=_CREDENTIAL_HEADERS,
        allow_owner_exceptions=False,
    )


def _owner_download(consumer: str) -> ConsumerSpec:
    """A model tool's fetch in the owner's own turn: the address is the owner's call."""
    return replace(_download(consumer, URLTrustClass.OWNER_TOOL), allowed_ports=None, allowed_methods=_ALL_METHODS)


_SPECS = (
    replace(
        _download("tool.web_fetch", URLTrustClass.UNTRUSTED_PUBLIC),
        max_decoded_body_bytes=5 * 1024 * 1024 + 1,
    ),
    replace(_owner_download("tool.web_fetch.owner"), max_decoded_body_bytes=5 * 1024 * 1024 + 1),
    _api("tool.web_search.fixed_api", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _api("tool.web_search.configured_api", URLTrustClass.CONFIGURED_SERVICE),
    _api("tool.image_api.fixed", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _api("tool.image_api.configured", URLTrustClass.CONFIGURED_SERVICE),
    _api("tool.voice_api.fixed", URLTrustClass.FIXED_PUBLIC_SERVICE),
    replace(
        _download("tool.image_result.download", URLTrustClass.UNTRUSTED_PUBLIC),
        accepted_mime_prefixes=("image/", "application/octet-stream"),
    ),
    replace(
        _owner_download("tool.image_result.download.owner"),
        accepted_mime_prefixes=("image/", "application/octet-stream"),
    ),
    replace(
        _download("channel.attachment.download", URLTrustClass.UNTRUSTED_PUBLIC),
        max_decoded_body_bytes=20 * 1024 * 1024,
    ),
    _api(
        "channel.telegram.api",
        URLTrustClass.FIXED_PUBLIC_SERVICE,
        sdk_disposition=SDKDisposition.EXACT_ORIGIN,
    ),
    replace(
        _api(
            "channel.discord.api",
            URLTrustClass.FIXED_PUBLIC_SERVICE,
            sdk_disposition=SDKDisposition.EXACT_ORIGIN,
        ),
        allowed_methods=_API_METHODS | {"PATCH", "PUT"},
    ),
    _api(
        "channel.discord.gateway_sdk",
        URLTrustClass.FIXED_PUBLIC_SERVICE,
        sdk_disposition=SDKDisposition.DISABLED,
    ),
    _api(
        "channel.slack.api",
        URLTrustClass.FIXED_PUBLIC_SERVICE,
        sdk_disposition=SDKDisposition.EXACT_ORIGIN,
    ),
    _api(
        "channel.slack.gateway_sdk",
        URLTrustClass.FIXED_PUBLIC_SERVICE,
        sdk_disposition=SDKDisposition.DISABLED,
    ),
    replace(
        _download("channel.slack.attachment", URLTrustClass.FIXED_PUBLIC_SERVICE),
        redirect_policy="same_origin",
        max_decoded_body_bytes=20 * 1024 * 1024,
        credential_origin_policy="same_origin",
    ),
    replace(
        _api(
            "channel.slack.generated_asset.upload",
            URLTrustClass.FIXED_PUBLIC_SERVICE,
        ),
        allowed_methods=frozenset({"POST"}),
        credential_origin_policy="none",
    ),
    replace(
        _download("channel.telegram.attachment", URLTrustClass.FIXED_PUBLIC_SERVICE),
        redirect_policy="same_origin",
        max_decoded_body_bytes=20 * 1024 * 1024,
    ),
    _api(
        "channel.wechat.api",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.EXACT_ORIGIN,
    ),
    # iLink 媒体: 下载加密的入站媒体 (GET), 上传加密的出站文件 (POST).
    # 内容本身是 AES 密文, 不带凭据.
    replace(
        _download("channel.wechat.cdn", URLTrustClass.FIXED_PUBLIC_SERVICE),
        allowed_methods=_API_METHODS,
        redirect_policy="same_origin",
    ),
    replace(
        _api(
            "channel.feishu.api",
            URLTrustClass.FIXED_PUBLIC_SERVICE,
            sdk_disposition=SDKDisposition.EXACT_ORIGIN,
        ),
        allowed_methods=_API_METHODS | {"PATCH", "PUT"},
    ),
    _api(
        "channel.dingtalk.api",
        URLTrustClass.FIXED_PUBLIC_SERVICE,
        sdk_disposition=SDKDisposition.EXACT_ORIGIN,
    ),
    _api(
        "channel.matrix.configured",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.EXACT_ORIGIN,
    ),
    _download("channel.generated_asset.download", URLTrustClass.UNTRUSTED_PUBLIC),
    _download("skills.github.catalog", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _download("skills.configured.catalog", URLTrustClass.CONFIGURED_SERVICE),
    _download("plugins.marketplace", URLTrustClass.CONFIGURED_SERVICE),
    _download("plugins.autoupdate", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _download("updater.github", URLTrustClass.FIXED_PUBLIC_SERVICE),
    # The newest Codex and the models it offers, for the user's own Codex.
    _download("harness.codex.release", URLTrustClass.FIXED_PUBLIC_SERVICE),
    # The Office pack is about 700 MB: on a slow link it takes longer than
    # any fixed deadline, so it runs while bytes keep coming.
    replace(_download("office.assets", URLTrustClass.FIXED_PUBLIC_SERVICE),
            max_decoded_body_bytes=732695641, deadline_covers_body=False),
    # The pinned Electron archive a complete self-update build packages.
    replace(_download("self_update.electron", URLTrustClass.FIXED_PUBLIC_SERVICE),
            max_decoded_body_bytes=512 * 1024 * 1024),
    _api("provider.fixed_api", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _api("provider.configured_api", URLTrustClass.CONFIGURED_SERVICE),
    # The gateway's native route: any request in a provider's own API at its
    # configured host (models/gateway/native.py), its answer of any media
    # kind streamed back while bytes keep coming.
    replace(_api("provider.native_api", URLTrustClass.CONFIGURED_SERVICE),
            allowed_methods=_ALL_METHODS - {"OPTIONS"}, accepted_mime_prefixes=_ANY_MIME,
            max_decoded_body_bytes=128 * 1024 * 1024, deadline_covers_body=False),
    _api("provider.oauth.fixed", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _api(
        "provider.google.sdk",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.INJECTED_TRANSPORT,
    ),
    _api(
        "provider.openai.sdk",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.INJECTED_TRANSPORT,
    ),
    _api(
        "provider.anthropic.sdk",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.INJECTED_TRANSPORT,
    ),
    _api(
        "provider.amazon_bedrock.sdk",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.INJECTED_TRANSPORT,
    ),
    _api(
        "mcp.configured.http",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.INJECTED_TRANSPORT,
    ),
    _api(
        "mcp.configured.sse",
        URLTrustClass.CONFIGURED_SERVICE,
        sdk_disposition=SDKDisposition.INJECTED_TRANSPORT,
    ),
    _callback("mcp.loopback.callback"),
    replace(
        _api(
            "tts.fixed_api",
            URLTrustClass.FIXED_PUBLIC_SERVICE,
            sdk_disposition=SDKDisposition.EXACT_ORIGIN,
        ),
        accepted_mime_prefixes=("audio/", "application/octet-stream"),
    ),
    replace(
        _api(
            "tts.configured_api",
            URLTrustClass.CONFIGURED_SERVICE,
            sdk_disposition=SDKDisposition.EXACT_ORIGIN,
        ),
        accepted_mime_prefixes=("audio/", "application/octet-stream"),
    ),
    _api("webui.mcp.catalog", URLTrustClass.CONFIGURED_SERVICE),
    _api("webui.model_listing.fixed", URLTrustClass.FIXED_PUBLIC_SERVICE),
    _api("webui.model_listing.configured", URLTrustClass.CONFIGURED_SERVICE),
    _api("runtime.local_probe", URLTrustClass.CONFIGURED_SERVICE),
    # computer_use on a machine whose screen kind is "osworld": the OSWorld server at its address.
    replace(_api("computer_use.osworld", URLTrustClass.CONFIGURED_SERVICE),
            accepted_mime_prefixes=("image/", "application/", "text/")),
    # URLs that an API caller, a remote agent or a remote server chooses:
    # public addresses only, and no redirects, as their callers always had.
    # A remote A2A agent an a2a:invoke caller names: card discovery and RPC.
    # The client caps cards and RPC replies itself; this cap bounds SSE streams.
    replace(_api("a2a.remote_agent", URLTrustClass.UNTRUSTED_PUBLIC), redirect_policy="deny",
            max_decoded_body_bytes=128 * 1024 * 1024),
    # The push-notification URL an A2A client set for its task; the reply is not read.
    replace(_api("a2a.push_notification", URLTrustClass.UNTRUSTED_PUBLIC),
            allowed_methods=frozenset({"POST"}), redirect_policy="deny",
            accepted_mime_prefixes=_ANY_MIME),
    # The token endpoint an MCP server's OAuth metadata names, for a proactive refresh.
    replace(_api("mcp.oauth.refresh", URLTrustClass.UNTRUSTED_PUBLIC),
            allowed_schemes=_HTTPS_SCHEME, allowed_methods=frozenset({"POST"}),
            allowed_ports=frozenset({443}), redirect_policy="deny",
            max_decoded_body_bytes=1024 * 1024),
    # An MCP server's authorization server on another host: its metadata, client
    # registration and token endpoint, for a sign-in and its renewal.
    replace(_api("mcp.oauth.sign_in", URLTrustClass.UNTRUSTED_PUBLIC),
            allowed_schemes=_HTTPS_SCHEME, allowed_methods=frozenset({"GET", "POST"}),
            allowed_ports=frozenset({443}), max_decoded_body_bytes=1024 * 1024),
    # The Client ID Metadata Document at the URL an OAuth client gives as its client_id.
    replace(_api("mcp.oauth21.cimd", URLTrustClass.UNTRUSTED_PUBLIC),
            allowed_schemes=_HTTPS_SCHEME, allowed_methods=frozenset({"GET"}),
            redirect_policy="deny", max_decoded_body_bytes=1024 * 1024,
            credential_origin_policy="none"),
    # A webhook subscription's URL, set by a webhooks:write caller; the reply is not read.
    replace(_api("runtime.webhooks.outbound", URLTrustClass.UNTRUSTED_PUBLIC),
            allowed_methods=frozenset({"POST"}), redirect_policy="deny",
            accepted_mime_prefixes=_ANY_MIME, credential_origin_policy="none"),
    # What a task started by events looks at, at an address the owner gave: a web page or a
    # calendar's iCalendar address, and the API of GitHub or a GitLab server with the owner's token.
    replace(_download("runtime.event_source.page", URLTrustClass.OWNER_TOOL),
            allowed_ports=None, max_decoded_body_bytes=16 * 1024 * 1024),
    replace(_api("runtime.event_source.repository", URLTrustClass.OWNER_TOOL),
            allowed_ports=None, allowed_methods=_READ_METHODS),
    # A Git forge's API at the base URL of an installation, which scoped callers may register.
    # The caller stops reading at its own byte cap, so a large declared body (a CI log)
    # must not be refused before it reads.
    replace(_api("forge.api", URLTrustClass.UNTRUSTED_PUBLIC),
            allowed_schemes=_HTTPS_SCHEME, allowed_methods=_ALL_METHODS - {"OPTIONS"},
            redirect_policy="deny", max_decoded_body_bytes=128 * 1024 * 1024,
            accepted_mime_prefixes=_ANY_MIME),
    # The GitLab server of a folder's repository: gitlab.com, or one the owner's
    # settings or remote name, which is often in their private network.
    replace(_api("forge.gitlab.owner", URLTrustClass.OWNER_TOOL),
            allowed_schemes=_HTTPS_SCHEME, allowed_methods=_ALL_METHODS - {"OPTIONS"}, allowed_ports=None,
            max_decoded_body_bytes=64 * 1024 * 1024, accepted_mime_prefixes=_ANY_MIME),
)

if len({spec.consumer for spec in _SPECS}) != len(_SPECS):
    raise RuntimeError("duplicate safe HTTP consumer key")
if any(
    bool(spec.fixed_origins) != (spec.trust_class == URLTrustClass.FIXED_PUBLIC_SERVICE)
    for spec in _SPECS
):
    raise RuntimeError("fixed service must declare audited origins")

CONSUMER_REGISTRY = MappingProxyType({spec.consumer: spec for spec in _SPECS})

_AMBIENT_PROXY_TRUST = frozenset(
    {URLTrustClass.UNTRUSTED_PUBLIC, URLTrustClass.FIXED_PUBLIC_SERVICE, URLTrustClass.OWNER_TOOL}
)
_PROVIDER_PROXY_PREFIXES = ("provider.", "webui.model_listing.")


def uses_ambient_proxy(consumer: str) -> bool:
    """Whether ``consumer`` follows the user's ordinary proxy routes.

    Public consumers (arbitrary public URLs and fixed audited services) and
    the provider consumers do. Configured custom origins and loopback
    callbacks keep direct, peer-pinned connections: they routinely name
    private services that an owner exception authorizes by address.
    """
    spec = CONSUMER_REGISTRY[consumer]
    return spec.trust_class in _AMBIENT_PROXY_TRUST or consumer.startswith(
        _PROVIDER_PROXY_PREFIXES
    )


def require_active_sdk_transport(consumer: str, origin: str) -> None:
    """Fail closed before starting an SDK whose network path is unmanaged."""
    spec = CONSUMER_REGISTRY[consumer]
    if spec.sdk_disposition is SDKDisposition.DISABLED:
        raise URLPolicyError("UNMANAGED_TRANSPORT", normalize_origin(origin))


_HTTPCORE_EXCEPTIONS: dict[type[Exception], type[httpx.HTTPError]] = {
    httpcore.TimeoutException: httpx.TimeoutException,
    httpcore.ConnectTimeout: httpx.ConnectTimeout,
    httpcore.ReadTimeout: httpx.ReadTimeout,
    httpcore.WriteTimeout: httpx.WriteTimeout,
    httpcore.PoolTimeout: httpx.PoolTimeout,
    httpcore.NetworkError: httpx.NetworkError,
    httpcore.ConnectError: httpx.ConnectError,
    httpcore.ReadError: httpx.ReadError,
    httpcore.WriteError: httpx.WriteError,
    httpcore.ProxyError: httpx.ProxyError,
    httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol,
    httpcore.ProtocolError: httpx.ProtocolError,
    httpcore.LocalProtocolError: httpx.LocalProtocolError,
    httpcore.RemoteProtocolError: httpx.RemoteProtocolError,
}


@contextmanager
def _map_httpcore_exceptions() -> Iterator[None]:
    try:
        yield
    except URLPolicyError:
        raise
    except Exception as exc:
        mapped_type = None
        for core_type, httpx_type in _HTTPCORE_EXCEPTIONS.items():
            if isinstance(exc, core_type) and (
                mapped_type is None or issubclass(httpx_type, mapped_type)
            ):
                mapped_type = httpx_type
        if mapped_type is None:
            raise
        raise mapped_type(str(exc)) from exc


@dataclass(frozen=True)
class PolicyProxyConfig:
    url: str
    enforces_target_policy: bool


@dataclass(frozen=True)
class AuditEvent:
    consumer: str
    reason: str
    safe_origin: str
    delegated_to_policy_proxy: bool
    timestamp: str


@dataclass(frozen=True)
class OutboundSecurityConfig:
    resolver: Resolver = resolve_all
    owner_exceptions: tuple[OwnerURLException, ...] = ()
    ca_bundle: str | None = None
    # Trust the operating system's certificates and the ones shipped here beside
    # ``ca_bundle``: a company's server is often signed with one its computers have.
    system_certificates: bool = False
    retries: int = 0
    local_address: str | None = None
    socket_options: tuple[tuple[int, int, int], ...] = ()
    policy_proxy_identity: str | None = None
    policy_proxy: PolicyProxyConfig | None = None
    # Routing snapshot for audited HTTPS provider services only. Arbitrary URL
    # consumers keep peer-constrained direct/policy-proxy transports.
    service_proxy_mounts: tuple[tuple[str, str | None], ...] = ()

    def __post_init__(self) -> None:
        if self.ca_bundle is not None and not isinstance(self.ca_bundle, str):
            raise TypeError("ca_bundle must be a CA bundle path")
        if self.retries < 0:
            raise ValueError("retries must be non-negative")
        if self.local_address not in (None, "0.0.0.0"):
            raise ValueError("local_address must be the IPv4 wildcard or None")
        if (
            self.policy_proxy is not None
            and not self.policy_proxy.enforces_target_policy
        ):
            try:
                safe_origin = normalize_origin(self.policy_proxy.url)
            except URLPolicyError as exc:
                safe_origin = exc.safe_url
            raise URLPolicyError("POLICY_PROXY_ENFORCEMENT_REQUIRED", safe_origin)


class SafeHTTPStatusError(RuntimeError):
    """HTTP status failure without request paths, queries, or peer text."""

    def __init__(self, status_code: int, origin: str):
        self.status_code = status_code
        self.origin = origin
        try:
            reason = HTTPStatus(status_code).phrase
        except ValueError:
            reason = ""
        super().__init__(
            f"HTTP {status_code}{f' {reason}' if reason else ''} for {origin}"
        )


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, stream, close_pool=None):
        self._stream = stream
        self._close_pool = close_pool
        self._closed = False

    def __iter__(self):
        try:
            with _map_httpcore_exceptions():
                yield from self._stream
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            with _map_httpcore_exceptions():
                self._stream.close()
        finally:
            if self._close_pool is not None:
                self._close_pool()


class _AsyncResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream, close_pool=None):
        self._stream = stream
        self._close_pool = close_pool
        self._closed = False

    async def __aiter__(self):
        try:
            with _map_httpcore_exceptions():
                async for chunk in self._stream:
                    yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            with _map_httpcore_exceptions():
                await self._stream.aclose()
        finally:
            if self._close_pool is not None:
                await self._close_pool()


def _validate_response_headers(
    headers: list[tuple[bytes, bytes]], spec: ConsumerSpec, safe_origin: str
) -> None:
    if len(headers) > _MAX_RESPONSE_HEADERS:
        raise URLPolicyError("TOO_MANY_HEADERS", safe_origin)
    encoded_size = sum(len(name) + len(value) + 4 for name, value in headers)
    if encoded_size > _MAX_ENCODED_HEADER_BYTES:
        raise URLPolicyError("HEADERS_TOO_LARGE", safe_origin)
    values = httpx.Headers(headers)
    encodings = {
        item.strip().lower()
        for item in values.get_list("content-encoding", split_commas=True)
        if item.strip()
    } or {"identity"}
    if not encodings <= _SUPPORTED_ENCODINGS:
        raise URLPolicyError("CONTENT_ENCODING_FORBIDDEN", safe_origin)
    content_type = values.get("content-type")
    if content_type is not None:
        mime = content_type.split(";", 1)[0].strip().lower()
        if not any(mime.startswith(prefix) for prefix in spec.accepted_mime_prefixes):
            raise URLPolicyError("MIME_TYPE_FORBIDDEN", safe_origin)
    content_lengths = values.get_list("content-length", split_commas=True)
    if len(content_lengths) > 1:
        raise URLPolicyError("CONTENT_LENGTH_INVALID", safe_origin)
    if content_lengths:
        content_length = content_lengths[0].strip(" \t")
        if _ASCII_DECIMAL.fullmatch(content_length) is None:
            raise URLPolicyError("CONTENT_LENGTH_INVALID", safe_origin)
        significant = content_length.lstrip("0") or "0"
        maximum = str(spec.max_decoded_body_bytes)
        if len(significant) > len(maximum) or (
            len(significant) == len(maximum) and significant > maximum
        ):
            raise URLPolicyError("BODY_TOO_LARGE", safe_origin)


class _LimitedResponse(httpx.Response):
    def __init__(
        self,
        *args,
        max_decoded_body_bytes: int,
        deadline: float,
        safe_origin: str,
        on_error,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._max_decoded_body_bytes = max_decoded_body_bytes
        self._safe_origin = safe_origin
        self._deadline = deadline
        self._on_limit_error = on_error

    def _check(self, size: int) -> None:
        reason = None
        if monotonic() > self._deadline:
            reason = "OVERALL_TIMEOUT"
        elif size > self._max_decoded_body_bytes:
            reason = "BODY_TOO_LARGE"
        if reason is not None:
            error = URLPolicyError(reason, self._safe_origin)
            self._on_limit_error(error)
            raise error

    def iter_bytes(self, chunk_size: int | None = None):
        if hasattr(self, "_content"):
            yield from super().iter_bytes(chunk_size)
            return
        size = 0
        try:
            for chunk in super().iter_bytes(chunk_size):
                size += len(chunk)
                self._check(size)
                yield chunk
        except BaseException:
            self.close()
            raise

    def iter_raw(self, chunk_size: int | None = None):
        size = 0
        try:
            for chunk in super().iter_raw(chunk_size):
                size += len(chunk)
                self._check(size)
                yield chunk
        except BaseException:
            self.close()
            raise

    async def aiter_bytes(self, chunk_size: int | None = None):
        if hasattr(self, "_content"):
            async for chunk in super().aiter_bytes(chunk_size):
                yield chunk
            return
        size = 0
        try:
            async for chunk in super().aiter_bytes(chunk_size):
                size += len(chunk)
                self._check(size)
                yield chunk
        except BaseException:
            await self.aclose()
            raise

    async def aiter_raw(self, chunk_size: int | None = None):
        size = 0
        try:
            async for chunk in super().aiter_raw(chunk_size):
                size += len(chunk)
                self._check(size)
                yield chunk
        except BaseException:
            await self.aclose()
            raise


@dataclass(frozen=True)
class ObservedRequest:
    """One request a managed transport sent, as an observer sees it.

    ``url`` is the origin and path only: a query can carry a key. A request
    that got an answer has its ``status``; one that did not has ``error``,
    the exception's type name.
    """

    consumer: str
    method: str
    url: str
    elapsed_ms: int
    status: int | None = None
    error: str | None = None


RequestObserver = Callable[[ObservedRequest], None]
_request_observer: ContextVar[RequestObserver | None] = ContextVar(
    "safe_http_request_observer", default=None
)


@contextmanager
def observing_requests(observer: RequestObserver) -> Iterator[None]:
    """Tell ``observer`` of every request a managed transport sends in this
    context (and in tasks and threads started from it with its context)."""
    token = _request_observer.set(observer)
    try:
        yield
    finally:
        _request_observer.reset(token)


def _observe(
    observer: RequestObserver,
    consumer: str,
    request: httpx.Request,
    started: float,
    *,
    status: int | None = None,
    error: BaseException | None = None,
) -> None:
    url = request.url
    with contextlib.suppress(Exception):  # an observer never fails the request it watches
        observer(ObservedRequest(
            consumer=consumer,
            method=request.method,
            url=f"{url.scheme}://{url.netloc.decode('ascii', 'replace')}{url.path}",
            elapsed_ms=int((monotonic() - started) * 1000),
            status=status,
            error=type(error).__name__ if error is not None else None,
        ))


@dataclass
class NetTiming:
    """Where one request's time went up to its reply's headers, as a managed
    transport saw it (ms, to a tenth; ``None`` for a part not seen).

    ``dns`` is the policy check's name resolution, which the connection then
    uses (no second lookup); none for an address or a name a forward proxy
    resolves. ``connect`` and ``tls`` are the new connection's (``proxied``:
    to the proxy, the tunnel's TLS after it); ``reused``: no connection was
    made. ``send`` is writing the request, ``wait`` from the request written
    to the reply's headers, ``head`` from the request's start to them.
    ``pool`` is the wait for a connection beyond its dial (magpie
    ``TryNet.Pool``): a WebSocket's handshake round trip, the socket being
    the connection. ``started`` is the wall-clock time it began going out.
    A request sent some other way than a managed transport (a WebSocket's
    turn, botocore's) is timed by its sender and told with
    :func:`tell_network`.
    """

    consumer: str
    started: float
    dns: float | None = None
    connect: float | None = None
    tls: float | None = None
    pool: float | None = None
    send: float | None = None
    wait: float | None = None
    head: float | None = None
    reused: bool = False
    proxied: bool = False


NetObserver = Callable[[NetTiming], None]
_net_observer: ContextVar[NetObserver | None] = ContextVar("safe_http_net_observer", default=None)


@contextmanager
def observing_network(observer: NetObserver) -> Iterator[None]:
    """Tell ``observer`` where each request a managed transport, sync or
    async, sends in this context (and the tasks and threads started from it
    with its context) spent its time."""
    token = _net_observer.set(observer)
    try:
        yield
    finally:
        _net_observer.reset(token)


class _NetClock:
    """The times httpcore's ``trace`` extension tells of one request."""

    def __init__(self, consumer: str) -> None:
        from time import time as wall
        self.consumer = consumer
        self.began = monotonic()
        self.wall = wall()
        self.dns: float | None = None
        self.proxied = False
        self.first: dict[str, float] = {}
        self.last: dict[str, float] = {}

    def trace(self, name: str, info: dict[str, Any]) -> None:
        """httpcore's sync ``trace`` callback."""
        now = monotonic()
        self.first.setdefault(name, now)
        self.last[name] = now

    async def atrace(self, name: str, info: dict[str, Any]) -> None:
        """httpcore's async ``trace`` callback."""
        self.trace(name, info)

    def checked(self, request: httpx.Request, decision: Any, since: float, policy_proxy: Any) -> None:
        """The policy check that began at ``since`` is done: its name
        resolution is the connection's (the socket opens to the addresses
        it found), none for an address or a name a forward proxy resolves."""
        host = (request.url.host or "").strip("[]")
        literal = bool(re.fullmatch(r"[0-9.]+|[0-9a-fA-F:]+", host))
        if not literal and not decision.requires_proxy:
            self.dns = round((monotonic() - since) * 1000, 1)
        self.proxied = bool(decision.requires_proxy or policy_proxy is not None)

    def _span(self, start: str, end: str, *, first: bool = True) -> float | None:
        a = (self.first if first else self.last).get(start)
        b = self.last.get(end)
        if a is None or b is None or b < a:
            return None
        return round((b - a) * 1000, 1)

    def _at(self, suffix: str) -> str | None:
        return next((n for n in self.last if n.endswith(suffix)), None)

    def timing(self) -> NetTiming:
        timing = NetTiming(consumer=self.consumer, started=self.wall, dns=self.dns, proxied=self.proxied,
                           head=round((monotonic() - self.began) * 1000, 1))
        timing.connect = self._span("connection.connect_tcp.started", "connection.connect_tcp.complete")
        tls = sorted(n for n in self.last if n.endswith("start_tls.complete"))
        if tls:
            name = tls[-1].removesuffix(".complete")
            timing.tls = self._span(name + ".started", name + ".complete", first=False)
        timing.reused = "connection.connect_tcp.started" not in self.first
        sent, wrote = self._at("send_request_headers.started"), self._at("send_request_body.complete")
        heard = self._at("receive_response_headers.complete")
        if sent and wrote:
            timing.send = self._span(sent, wrote, first=False)
        if wrote and heard:
            timing.wait = self._span(wrote, heard, first=False)
        return timing


def _tell_network(observer: NetObserver, clock: _NetClock) -> None:
    with contextlib.suppress(Exception):  # an observer never fails the request it watches
        observer(clock.timing())


def tell_network(timing: NetTiming) -> None:
    """Tell this context's observer (:func:`observing_network`) of a request
    its own sender timed: a Codex WebSocket's turn. None listening, nothing
    happens."""
    observer = _net_observer.get()
    if observer is not None:
        with contextlib.suppress(Exception):  # an observer never fails the request it watches
            observer(timing)


def _ambient_proxy_route(
    consumer: str, security: OutboundSecurityConfig, normalized_url: str
) -> str | None:
    """The user's ordinary proxy route for a target, or None for direct.

    Uses the immutable routing snapshot and HTTPX's own pattern
    precedence, so NO_PROXY bypasses behave as in any HTTPX client.
    """
    if (
        security.policy_proxy is not None
        or not security.service_proxy_mounts
        or not uses_ambient_proxy(consumer)
    ):
        return None
    from httpx._utils import URLPattern

    target = httpx.URL(normalized_url)
    mounts = sorted(
        (URLPattern(pattern), proxy_url)
        for pattern, proxy_url in security.service_proxy_mounts
    )
    return next((value for pattern, value in mounts if pattern.matches(target)), None)


def _proxy_resolves(consumer: str, security: OutboundSecurityConfig, url: str) -> bool:
    if CONSUMER_REGISTRY[consumer].trust_class not in _AMBIENT_PROXY_TRUST:
        return False
    try:
        target = normalize_url(url).normalized_url
    except URLPolicyError:
        return False
    return _ambient_proxy_route(consumer, security, target) is not None


def proxy_resolves(consumer: str, url: str) -> bool:
    """Whether a managed client of ``consumer`` sends ``url`` through the
    user's forward proxy by hostname, so that the proxy resolves it.

    The route is chosen before the policy runs so both agree. A check made
    ahead of the request passes this to ``evaluate_url`` and so decides a
    fake-IP proxy's DNS answer as the request will. An unreadable outbound
    setting answers False, the stricter check.
    """
    from openprogram.host.security.outbound_settings import load_outbound_security_config

    try:
        security = load_outbound_security_config(consumer)
    except (OSError, ValueError):
        return False
    return _proxy_resolves(consumer, security, url)


#: A request's or a reply's headers as they are on the wire.
OutboundHeaders = Sequence[tuple[bytes, bytes]]


@dataclass(frozen=True)
class ConnectionRoute:
    """How one request reaches its server, as far as its connection goes.

    ``way`` and ``origin`` say which connections can carry it; the addresses
    its names resolved to do not, since a kept connection already has one.
    """

    origin: str
    way: tuple
    #: What the socket opens to: the server, or the proxy in front of it.
    first_hop: URLDecision
    proxied: bool
    answers: Mapping[tuple[str, int], tuple[Any, ...]]
    #: Whether the names were resolved for this request, not taken from an open connection's answers.
    fresh: bool
    build: Callable[[httpcore.AsyncNetworkBackend], httpcore.AsyncConnectionPool]
    #: A backend that connects to the addresses of a decision and no others.
    network: Callable[[URLDecision], httpcore.AsyncNetworkBackend]
    #: The same decision with every name resolved anew. Blocks.
    again: Callable[[], ConnectionRoute]


class OwnedReply(Protocol):
    status: int
    headers: OutboundHeaders
    extensions: Mapping[str, Any]

    def __aiter__(self) -> AsyncIterator[bytes]: ...

    async def aclose(self) -> None: ...


class ConnectionOwner(Protocol):
    """Keeps connections beyond the event loop that sends a request."""

    def known(self, origin: str, way: tuple, headers: OutboundHeaders) -> Mapping[tuple[str, int], tuple[Any, ...]] | None: ...

    async def send(self, route: ConnectionRoute, *, method: str, url: str, headers: OutboundHeaders,
                   content: bytes, extensions: dict[str, Any]) -> Any: ...


class _Lookups:
    """The names resolved for one request, so that they are not resolved again
    while the connection they led to is open."""

    def __init__(self, resolver: Resolver, answers: Mapping[tuple[str, int], tuple[Any, ...]] | None) -> None:
        self._resolver = resolver
        self.answers = dict(answers or {})

    def __call__(self, hostname: str, port: int) -> tuple[Any, ...]:
        if (hostname, port) not in self.answers:
            self.answers[hostname, port] = tuple(self._resolver(hostname, port))
        return self.answers[hostname, port]


def _tls_context(
    ca_bundle: str | os.PathLike[str] | None, *, http2: bool, system: bool = False,
) -> ssl.SSLContext:
    """The TLS context of every transport that trusts the same certificates.

    One holds the whole certificate bundle (0.6 MB) and takes 10 ms of processor
    time to make, and channels make a client for each request. A bundle whose
    file changed is read again. ``http2`` keeps those that offer it apart: a
    connection pool writes the protocols it offers into the context. ``system``
    is ``OutboundSecurityConfig.system_certificates``.
    """
    if ca_bundle is None:
        return _shared_tls_context(None, None, http2, system)
    found = os.stat(ca_bundle)
    return _shared_tls_context(
        os.fspath(ca_bundle), (found.st_ino, found.st_size, found.st_mtime_ns), http2, system)


@lru_cache(maxsize=8)
def _shared_tls_context(
    ca_bundle: str | None, file: tuple[int, int, int] | None, http2: bool, system: bool,
) -> ssl.SSLContext:
    if system:
        verify = _system_tls_context(ca_bundle)
    else:
        verify = True if ca_bundle is None else ssl.create_default_context(cafile=ca_bundle)
    return httpx.create_ssl_context(verify=verify, trust_env=False)


def _system_tls_context(ca_bundle: str | None) -> ssl.SSLContext:
    """One that trusts the operating system's certificates, the ones shipped here and those of ``ca_bundle``."""
    import certifi

    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    found = ssl.get_default_verify_paths()
    if sys.platform.startswith("linux") and not (found.cafile or os.path.isfile("/etc/ssl/certs/ca-certificates.crt")):
        # A Python that was built elsewhere looks where Debian keeps them; these are Fedora's and SUSE's.
        for place in ("/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/ca-bundle.pem"):
            if os.path.isfile(place):
                context.load_verify_locations(cafile=place)
    # As Git and the browsers check: the certificates of older private authorities
    # lack fields that Python 3.13 asks for.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    if ca_bundle is not None:
        context.load_verify_locations(cafile=ca_bundle)
        # The file may have the server's own certificate and not its authority's.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


class _ManagedTransportBase:
    def __init__(
        self,
        consumer: str,
        *,
        configured_origin: str | None,
        callback_origin: str | None,
        security: OutboundSecurityConfig | None,
    ):
        if consumer not in CONSUMER_REGISTRY:
            raise KeyError(consumer)
        self._consumer = consumer
        self._configured_origin = configured_origin
        self._callback_origin = callback_origin
        self._security = security or OutboundSecurityConfig()
        self._audit_events: deque[AuditEvent] = deque(maxlen=AUDIT_EVENT_CAPACITY)
        security = self._security
        #: For HTTP/1.1, and for the direct connections that offer HTTP/2 where it is installed.
        self._ssl_context = _tls_context(security.ca_bundle, http2=False, system=security.system_certificates)
        self._direct_ssl_context = _tls_context(
            security.ca_bundle, http2=_HTTP2_AVAILABLE, system=security.system_certificates)

    @property
    def audit_events(self) -> tuple[AuditEvent, ...]:
        return tuple(self._audit_events)

    def _record(self, reason: str, safe_origin: str) -> None:
        event = AuditEvent(
            consumer=self._consumer,
            reason=reason,
            safe_origin=safe_origin,
            delegated_to_policy_proxy=self._security.policy_proxy is not None,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._audit_events.append(event)
        if reason not in {"ALLOWED", "PROXY_DELEGATED", "SERVICE_PROXY"}:
            from .runtime_http_audit import record_runtime_http_denial

            record_runtime_http_denial(
                consumer=event.consumer,
                reason=event.reason,
                url=event.safe_origin,
                delegated_to_policy_proxy=event.delegated_to_policy_proxy,
            )

    def _evaluate(self, method: str, url: str, resolver: Resolver | None = None) -> URLDecision:
        spec = CONSUMER_REGISTRY[self._consumer]
        exceptions = (
            tuple(
                exception
                for exception in self._security.owner_exceptions
                if exception.consumer == self._consumer
            )
            if spec.allow_owner_exceptions
            else ()
        )
        # The route is chosen before the policy runs so both agree: a public
        # target sent through the user's forward proxy is resolved there.
        proxy_resolves = _proxy_resolves(self._consumer, self._security, url)
        try:
            decision = evaluate_url(
                self._consumer,
                method,
                url,
                trust_class=spec.trust_class,
                allowed_schemes=spec.allowed_schemes,
                allowed_methods=spec.allowed_methods,
                allowed_ports=spec.allowed_ports,
                fixed_origins=spec.fixed_origins,
                configured_origin=self._configured_origin,
                callback_origin=self._callback_origin,
                exceptions=exceptions,
                resolver=resolver or self._security.resolver,
                proxy_resolves=proxy_resolves,
            )
        except URLPolicyError as exc:
            self._record(exc.reason, exc.safe_url)
            if exc.reason == "DNS_ERROR" and isinstance(exc.__cause__, socket.gaierror):
                raise httpx.ConnectError(f"DNS resolution failed: {exc.safe_url}") from exc
            raise
        self._record("ALLOWED", decision.origin)
        return decision

    def _evaluate_proxy(self, resolver: Resolver | None = None) -> URLDecision:
        proxy = self._security.policy_proxy
        if proxy is None:
            raise RuntimeError("policy proxy is not configured")
        exceptions = tuple(
            exception
            for exception in self._security.owner_exceptions
            if exception.consumer == "runtime.local_probe"
        )
        try:
            decision = evaluate_url(
                "runtime.local_probe",
                "GET",
                proxy.url,
                trust_class=URLTrustClass.CONFIGURED_SERVICE,
                allowed_schemes=_HTTP_SCHEMES,
                allowed_methods=_READ_METHODS,
                allowed_ports=None,
                configured_origin=proxy.url,
                exceptions=exceptions,
                resolver=resolver or self._security.resolver,
                enforce_egress_policy=False,
            )
        except URLPolicyError as exc:
            self._record(exc.reason, exc.safe_url)
            if exc.reason == "DNS_ERROR" and isinstance(exc.__cause__, socket.gaierror):
                raise httpx.ConnectError(f"DNS resolution failed: {exc.safe_url}") from exc
            raise
        self._record("PROXY_DELEGATED", decision.origin)
        return decision

    def _ambient_proxy_url(self, normalized_url: str) -> str | None:
        """The user's ordinary proxy route for a target, or None for direct."""
        return _ambient_proxy_route(self._consumer, self._security, normalized_url)

    def _service_proxy(
        self, target: URLDecision, resolver: Resolver | None = None
    ) -> tuple[httpx.Proxy, URLDecision] | None:
        if self._security.policy_proxy is not None:
            return None
        if not uses_ambient_proxy(self._consumer):
            return None
        spec = CONSUMER_REGISTRY[self._consumer]
        if spec.trust_class not in _AMBIENT_PROXY_TRUST:
            # Provider consumers with configured origins follow ordinary
            # proxies only for the audited provider API and OAuth services.
            audited_origins = (
                _AUDITED_FIXED_ORIGINS["provider.fixed_api"]
                | _AUDITED_FIXED_ORIGINS["provider.oauth.fixed"]
            )
            if target.origin not in audited_origins:
                return None
        proxy_url = self._ambient_proxy_url(target.normalized_url)
        if proxy_url is None:
            return None
        try:
            proxy = httpx.Proxy(proxy_url)
            if proxy.url.scheme not in {"http", "https", "socks5", "socks5h"}:
                raise ValueError("unsupported proxy scheme")
            # Proxy URL credentials are consumed by the proxy handshake only.
            # Evaluate its authority with HTTP policy, including SOCKS sockets.
            proxy_port = proxy.url.port or {
                "http": 80, "https": 443, "socks5": 1080, "socks5h": 1080,
            }[proxy.url.scheme]
            authority = str(proxy.url.copy_with(scheme="http", port=proxy_port, path="/", query=None, fragment=None))
            proxy_origin = normalize_origin(authority)
            decision = evaluate_url(
                "runtime.local_probe", "GET", authority,
                trust_class=URLTrustClass.CONFIGURED_SERVICE,
                allowed_schemes=_HTTP_SCHEMES,
                allowed_methods=_READ_METHODS,
                allowed_ports=None,
                configured_origin=proxy_origin,
                exceptions=(OwnerURLException(consumer="runtime.local_probe", origin=proxy_origin),),
                resolver=resolver or self._security.resolver,
                enforce_egress_policy=False,
            )
        except URLPolicyError as exc:
            self._record(exc.reason, exc.safe_url)
            if exc.reason == "DNS_ERROR" and isinstance(exc.__cause__, socket.gaierror):
                raise httpx.ConnectError(f"DNS resolution failed: {exc.safe_url}") from exc
            raise
        except (ValueError, TypeError):
            raise URLPolicyError("INVALID_SERVICE_PROXY", target.origin) from None
        self._record("SERVICE_PROXY", target.origin)
        return proxy, decision

    def _require_proxy_route(self, decision: URLDecision) -> NoReturn:
        """Fail closed: a proxy-resolved target never falls back to direct."""
        error = URLPolicyError("PROXY_ROUTE_REQUIRED", decision.origin)
        self._record(error.reason, error.safe_url)
        raise error

    @staticmethod
    def _request_metadata(request: httpx.Request, decision: URLDecision):
        headers = [
            (name, value)
            for name, value in request.headers.raw
            if name.lower() not in {b"host", b"proxy-authorization", b"accept-encoding"}
        ]
        headers.append((b"Host", decision.origin.split("://", 1)[1].encode("ascii")))
        headers.append((b"Accept-Encoding", b"gzip, deflate"))
        extensions = dict(request.extensions)
        # The core URL retains the validated hostname. Let httpcore derive
        # each TLS layer's SNI from its own origin (proxy, then service),
        # rather than forwarding a target override to an HTTPS proxy.
        extensions.pop("sni_hostname", None)
        return headers, extensions

    def _pool_cache_key(self, decision: URLDecision, route_tag: str, extra: Any = None) -> tuple:
        return (
            route_tag,
            decision.origin,
            tuple(sorted(str(ip) for ip in decision.resolved_ips)),
            _HTTP2_AVAILABLE,
            self._security.local_address,
            bool(self._ssl_context),
            extra,
        )


class ManagedHTTPTransport(_ManagedTransportBase, httpx.BaseTransport):
    def __init__(
        self,
        consumer: str,
        *,
        configured_origin: str | None = None,
        callback_origin: str | None = None,
        security: OutboundSecurityConfig | None = None,
    ):
        super().__init__(
            consumer,
            configured_origin=configured_origin,
            callback_origin=callback_origin,
            security=security,
        )
        self._active_pools: set[httpcore.ConnectionPool] = set()
        self._pool_cache: OrderedDict[tuple, httpcore.ConnectionPool] = OrderedDict()
        self._pool_keys: dict[httpcore.ConnectionPool, tuple] = {}
        self._pool_leases: dict[httpcore.ConnectionPool, int] = {}
        self._evicted_pools: set[httpcore.ConnectionPool] = set()
        self._pools_lock = threading.Lock()
        # A page of a GitLab server is about ten requests.
        self._reuse_pools = self._consumer.startswith(("provider.", "forge.gitlab."))

    def _checkout_cached(self, cache_key: tuple) -> httpcore.ConnectionPool | None:
        if not self._reuse_pools:
            return None
        with self._pools_lock:
            cached = self._pool_cache.get(cache_key)
            if cached is not None:
                self._pool_cache.move_to_end(cache_key)
                self._pool_leases[cached] = self._pool_leases.get(cached, 0) + 1
                return cached
        return None

    def _pool(self, decision: URLDecision) -> httpcore.ConnectionPool:
        service_proxy = self._service_proxy(decision)
        evicted: list[httpcore.ConnectionPool] = []
        cache_key: tuple | None = None
        if service_proxy is not None:
            proxy, proxy_decision = service_proxy
            cache_key = self._pool_cache_key(
                decision,
                "service_proxy",
                (
                    str(proxy.url),
                    proxy_decision.origin,
                    tuple(sorted(str(ip) for ip in proxy_decision.resolved_ips)),
                ),
            )
            if (cached := self._checkout_cached(cache_key)) is not None:
                return cached
            kwargs = dict(
                proxy_url=str(proxy.url),
                proxy_auth=proxy.raw_auth,
                ssl_context=self._ssl_context,
                retries=self._security.retries,
                network_backend=DecisionNetworkBackend(proxy_decision),
                **_POOL_LIMITS,
            )
            if proxy.url.scheme in {"socks5", "socks5h"}:
                pool = httpcore.SOCKSProxy(**kwargs)
            else:
                pool = httpcore.HTTPProxy(
                    **kwargs,
                    proxy_ssl_context=self._ssl_context if proxy.url.scheme == "https" else None,
                    local_address=self._security.local_address,
                    socket_options=self._security.socket_options or None,
                )
        elif decision.requires_proxy:
            self._require_proxy_route(decision)
        elif self._security.policy_proxy is None:
            cache_key = self._pool_cache_key(decision, "direct")
            if (cached := self._checkout_cached(cache_key)) is not None:
                return cached
            pool = httpcore.ConnectionPool(
                ssl_context=self._direct_ssl_context,
                retries=self._security.retries,
                network_backend=DecisionNetworkBackend(decision),
                local_address=self._security.local_address,
                socket_options=self._security.socket_options or None,
                http1=True,
                http2=_HTTP2_AVAILABLE,
                **_POOL_LIMITS,
            )
        else:
            proxy = self._evaluate_proxy()
            cache_key = self._pool_cache_key(
                decision,
                "policy_proxy",
                (
                    proxy.normalized_url,
                    proxy.origin,
                    tuple(sorted(str(ip) for ip in proxy.resolved_ips)),
                ),
            )
            if (cached := self._checkout_cached(cache_key)) is not None:
                return cached
            pool = httpcore.HTTPProxy(
                proxy_url=proxy.normalized_url,
                ssl_context=self._ssl_context,
                proxy_ssl_context=(
                    self._ssl_context if proxy.origin.startswith("https://") else None
                ),
                retries=self._security.retries,
                network_backend=DecisionNetworkBackend(proxy),
                local_address=self._security.local_address,
                socket_options=self._security.socket_options or None,
                **_POOL_LIMITS,
            )
        with self._pools_lock:
            self._active_pools.add(pool)
            self._pool_leases[pool] = self._pool_leases.get(pool, 0) + 1
            if self._reuse_pools and cache_key is not None:
                self._pool_cache[cache_key] = pool
                self._pool_keys[pool] = cache_key
                self._pool_cache.move_to_end(cache_key)
                while len(self._pool_cache) > _MAX_CACHED_POOLS:
                    _, old_pool = self._pool_cache.popitem(last=False)
                    self._pool_keys.pop(old_pool, None)
                    if self._pool_leases.get(old_pool, 0) <= 0:
                        self._pool_leases.pop(old_pool, None)
                        self._evicted_pools.discard(old_pool)
                        self._active_pools.discard(old_pool)
                        evicted.append(old_pool)
                    else:
                        self._evicted_pools.add(old_pool)
        for old_pool in evicted:
            old_pool.close()
        return pool

    def _release_pool(self, pool: httpcore.ConnectionPool) -> None:
        close_now = False
        with self._pools_lock:
            remaining = max(0, self._pool_leases.get(pool, 0) - 1)
            if remaining > 0:
                self._pool_leases[pool] = remaining
                return
            self._pool_leases.pop(pool, None)
            if self._reuse_pools and pool in self._pool_keys and pool not in self._evicted_pools:
                return
            self._evicted_pools.discard(pool)
            cache_key = self._pool_keys.pop(pool, None)
            if cache_key is not None and self._pool_cache.get(cache_key) is pool:
                self._pool_cache.pop(cache_key, None)
            if pool in self._active_pools:
                self._active_pools.remove(pool)
                close_now = True
        if close_now:
            pool.close()

    def _release_on_error(self, pool: httpcore.ConnectionPool) -> None:
        close_now = False
        with self._pools_lock:
            cache_key = self._pool_keys.pop(pool, None)
            if cache_key is not None and self._pool_cache.get(cache_key) is pool:
                self._pool_cache.pop(cache_key, None)
            remaining = max(0, self._pool_leases.get(pool, 0) - 1)
            if remaining > 0:
                self._pool_leases[pool] = remaining
                self._evicted_pools.add(pool)
                return
            self._pool_leases.pop(pool, None)
            self._evicted_pools.discard(pool)
            if pool in self._active_pools:
                self._active_pools.remove(pool)
                close_now = True
        if close_now:
            pool.close()

    def _close_pool(self, pool: httpcore.ConnectionPool) -> None:
        with self._pools_lock:
            cache_key = self._pool_keys.pop(pool, None)
            if cache_key is not None and self._pool_cache.get(cache_key) is pool:
                self._pool_cache.pop(cache_key, None)
            self._pool_leases.pop(pool, None)
            self._evicted_pools.discard(pool)
            if pool not in self._active_pools:
                return
            self._active_pools.remove(pool)
        pool.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        observer = _request_observer.get()
        net = _net_observer.get()
        clock = _NetClock(self._consumer) if net is not None else None
        if observer is None:
            response = self._send(request, clock)
            if net is not None and clock is not None:
                _tell_network(net, clock)
            return response
        started = monotonic()
        try:
            response = self._send(request, clock)
        except BaseException as exc:
            _observe(observer, self._consumer, request, started, error=exc)
            raise
        _observe(observer, self._consumer, request, started, status=response.status_code)
        if net is not None and clock is not None:
            _tell_network(net, clock)
        return response

    def _send(self, request: httpx.Request, clock: _NetClock | None = None) -> httpx.Response:
        checked = monotonic()
        decision = self._evaluate(request.method, str(request.url))
        headers, extensions = self._request_metadata(request, decision)
        if clock is not None:
            clock.checked(request, decision, checked, self._security.policy_proxy)
            extensions["trace"] = clock.trace
        core_request = httpcore.Request(
            method=request.method,
            url=decision.normalized_url,
            headers=headers,
            content=request.stream,
            extensions=extensions,
        )
        pool = self._pool(decision)
        if clock is not None and type(pool).__name__ in ("HTTPProxy", "SOCKSProxy"):
            clock.proxied = True
        try:
            with _map_httpcore_exceptions():
                response = pool.handle_request(core_request)
        except BaseException:
            self._release_on_error(pool)
            raise
        extensions = dict(response.extensions)
        extensions["url_decision"] = decision
        spec = CONSUMER_REGISTRY[self._consumer]
        try:
            _validate_response_headers(response.headers, spec, decision.origin)
            deadline = _body_deadline(request, spec)
            return _LimitedResponse(
                status_code=response.status,
                headers=response.headers,
                stream=_ResponseStream(response.stream, lambda: self._release_pool(pool)),
                extensions=extensions,
                max_decoded_body_bytes=spec.max_decoded_body_bytes,
                deadline=deadline,
                safe_origin=decision.origin,
                on_error=lambda error: self._record(error.reason, error.safe_url),
            )
        except BaseException as exc:
            if isinstance(exc, URLPolicyError):
                self._record(exc.reason, exc.safe_url)
            with _map_httpcore_exceptions():
                response.stream.close()
            self._release_on_error(pool)
            raise

    def close(self) -> None:
        with self._pools_lock:
            pools = tuple(self._active_pools)
            self._active_pools.clear()
            self._pool_cache.clear()
            self._pool_keys.clear()
            self._pool_leases.clear()
            self._evicted_pools.clear()
        for pool in pools:
            pool.close()


class AsyncManagedHTTPTransport(_ManagedTransportBase, httpx.AsyncBaseTransport):
    def __init__(
        self,
        consumer: str,
        *,
        configured_origin: str | None = None,
        callback_origin: str | None = None,
        security: OutboundSecurityConfig | None = None,
        connections: Callable[[], ConnectionOwner] | None = None,
    ):
        super().__init__(
            consumer,
            configured_origin=configured_origin,
            callback_origin=callback_origin,
            security=security,
        )
        self._connections = connections
        self._active_pools: set[httpcore.AsyncConnectionPool] = set()
        self._pool_cache: OrderedDict[tuple, httpcore.AsyncConnectionPool] = OrderedDict()
        self._pool_keys: dict[httpcore.AsyncConnectionPool, tuple] = {}
        self._pool_leases: dict[httpcore.AsyncConnectionPool, int] = {}
        self._evicted_pools: set[httpcore.AsyncConnectionPool] = set()
        self._retired_pools: list[httpcore.AsyncConnectionPool] = []
        self._reuse_pools = self._consumer.startswith("provider.")

    def _checkout_cached(self, cache_key: tuple) -> httpcore.AsyncConnectionPool | None:
        if not self._reuse_pools:
            return None
        cached = self._pool_cache.get(cache_key)
        if cached is not None:
            self._pool_cache.move_to_end(cache_key)
            self._pool_leases[cached] = self._pool_leases.get(cached, 0) + 1
            return cached
        return None

    def _first_hop(
        self, decision: URLDecision, resolver: Resolver | None = None
    ) -> tuple[tuple, URLDecision, Callable[..., httpcore.AsyncConnectionPool]]:
        """How ``decision``'s target is reached: the route's identity, the
        decision about the address the socket opens to (the target's or its
        proxy's), and what makes a pool of such connections."""
        service_proxy = self._service_proxy(decision, resolver)
        if service_proxy is not None:
            proxy, proxy_decision = service_proxy
            cache_key = self._pool_cache_key(
                decision,
                "service_proxy",
                (
                    str(proxy.url),
                    proxy_decision.origin,
                    tuple(sorted(str(ip) for ip in proxy_decision.resolved_ips)),
                ),
            )
            options: dict[str, Any] = dict(
                proxy_url=str(proxy.url),
                proxy_auth=proxy.raw_auth,
                ssl_context=self._ssl_context,
                retries=self._security.retries,
            )
            if proxy.url.scheme in {"socks5", "socks5h"}:
                return cache_key, proxy_decision, lambda **pool: httpcore.AsyncSOCKSProxy(**options, **pool)
            return cache_key, proxy_decision, lambda **pool: httpcore.AsyncHTTPProxy(
                **options,
                proxy_ssl_context=self._ssl_context if proxy.url.scheme == "https" else None,
                local_address=self._security.local_address,
                socket_options=self._security.socket_options or None,
                **pool,
            )
        if decision.requires_proxy:
            self._require_proxy_route(decision)
        if self._security.policy_proxy is None:
            return self._pool_cache_key(decision, "direct"), decision, lambda **pool: httpcore.AsyncConnectionPool(
                retries=self._security.retries,
                local_address=self._security.local_address,
                socket_options=self._security.socket_options or None,
                http1=True,
                ssl_context=self._ssl_context if pool.get("http2") is False else self._direct_ssl_context,
                **{"http2": _HTTP2_AVAILABLE, **pool},
            )
        policy_proxy = self._evaluate_proxy(resolver)
        cache_key = self._pool_cache_key(
            decision,
            "policy_proxy",
            (
                policy_proxy.normalized_url,
                policy_proxy.origin,
                tuple(sorted(str(ip) for ip in policy_proxy.resolved_ips)),
            ),
        )
        return cache_key, policy_proxy, lambda **pool: httpcore.AsyncHTTPProxy(
            proxy_url=policy_proxy.normalized_url,
            ssl_context=self._ssl_context,
            proxy_ssl_context=self._ssl_context if policy_proxy.origin.startswith("https://") else None,
            retries=self._security.retries,
            local_address=self._security.local_address,
            socket_options=self._security.socket_options or None,
            **pool,
        )

    def _pool(self, decision: URLDecision) -> httpcore.AsyncConnectionPool:
        cache_key, first_hop, build = self._first_hop(decision)
        if (cached := self._checkout_cached(cache_key)) is not None:
            return cached
        pool = build(network_backend=AsyncDecisionNetworkBackend(first_hop), **_POOL_LIMITS)
        self._active_pools.add(pool)
        self._pool_leases[pool] = self._pool_leases.get(pool, 0) + 1
        if self._reuse_pools:
            self._pool_cache[cache_key] = pool
            self._pool_keys[pool] = cache_key
            self._pool_cache.move_to_end(cache_key)
            while len(self._pool_cache) > _MAX_CACHED_POOLS:
                _, old_pool = self._pool_cache.popitem(last=False)
                self._pool_keys.pop(old_pool, None)
                if self._pool_leases.get(old_pool, 0) <= 0:
                    self._pool_leases.pop(old_pool, None)
                    self._evicted_pools.discard(old_pool)
                    self._active_pools.discard(old_pool)
                    self._retired_pools.append(old_pool)
                else:
                    self._evicted_pools.add(old_pool)
        return pool

    async def _release_pool(self, pool: httpcore.AsyncConnectionPool) -> None:
        remaining = max(0, self._pool_leases.get(pool, 0) - 1)
        if remaining > 0:
            self._pool_leases[pool] = remaining
            return
        self._pool_leases.pop(pool, None)
        if self._reuse_pools and pool in self._pool_keys and pool not in self._evicted_pools:
            return
        self._evicted_pools.discard(pool)
        await self._close_pool(pool)

    async def _release_on_error(self, pool: httpcore.AsyncConnectionPool) -> None:
        cache_key = self._pool_keys.pop(pool, None)
        if cache_key is not None and self._pool_cache.get(cache_key) is pool:
            self._pool_cache.pop(cache_key, None)
        remaining = max(0, self._pool_leases.get(pool, 0) - 1)
        if remaining > 0:
            self._pool_leases[pool] = remaining
            self._evicted_pools.add(pool)
            return
        self._pool_leases.pop(pool, None)
        self._evicted_pools.discard(pool)
        if pool in self._active_pools:
            self._active_pools.remove(pool)
            await pool.aclose()

    async def _close_pool(self, pool: httpcore.AsyncConnectionPool) -> None:
        cache_key = self._pool_keys.pop(pool, None)
        if cache_key is not None and self._pool_cache.get(cache_key) is pool:
            self._pool_cache.pop(cache_key, None)
        self._pool_leases.pop(pool, None)
        self._evicted_pools.discard(pool)
        if pool not in self._active_pools:
            return
        self._active_pools.remove(pool)
        await pool.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        observer = _request_observer.get()
        net = _net_observer.get()
        clock = _NetClock(self._consumer) if net is not None else None
        if observer is None:
            response = await self._send(request, clock)
            if net is not None and clock is not None:
                _tell_network(net, clock)
            return response
        started = monotonic()
        try:
            response = await self._send(request, clock)
        except BaseException as exc:
            _observe(observer, self._consumer, request, started, error=exc)
            raise
        _observe(observer, self._consumer, request, started, status=response.status_code)
        if net is not None and clock is not None:
            _tell_network(net, clock)
        return response

    async def _send_owned(
        self, owner: ConnectionOwner, request: httpx.Request, clock: _NetClock | None
    ) -> httpx.Response:
        """Send ``request`` on a connection of ``owner``. What is decided about
        it is decided here; name resolution, which may take seconds, on a thread."""
        checked = monotonic()
        url = str(request.url)
        security = self._security
        way = (
            self._ambient_proxy_url(normalize_url(url).normalized_url),
            security.policy_proxy, security.local_address, security.socket_options, security.ca_bundle,
        )

        def decide(answers: Mapping[tuple[str, int], tuple[Any, ...]] | None = None) -> tuple[URLDecision, ConnectionRoute]:
            lookups = _Lookups(security.resolver, answers)
            decision = self._evaluate(request.method, url, lookups)
            _, first_hop, build = self._first_hop(decision, lookups)
            return decision, ConnectionRoute(
                origin=decision.origin,
                way=way,
                first_hop=first_hop,
                proxied=first_hop is not decision,
                answers=lookups.answers,
                fresh=answers is None,
                # One request at a time on a connection: over HTTP/2 the end of
                # one would be a guess about the others on it.
                build=lambda network: build(network_backend=network, http2=False,
                                            **{**_POOL_LIMITS, "keepalive_expiry": None}),
                network=AsyncDecisionNetworkBackend,
                again=lambda: decide()[1],
            )

        known = owner.known(normalize_origin(url), way, request.headers.raw)
        decision, route = await asyncio.to_thread(decide) if known is None else decide(known)
        headers, extensions = self._request_metadata(request, decision)
        if clock is not None:
            clock.checked(request, decision, checked, security.policy_proxy)
            if known is not None:
                clock.dns = None  # an open connection was found: no name was resolved
            clock.proxied = clock.proxied or route.proxied
            extensions["trace"] = clock.atrace
        content = b"".join([part async for part in request.stream])  # type: ignore[union-attr]
        with _map_httpcore_exceptions():
            reply = await owner.send(route, method=request.method, url=decision.normalized_url,
                                     headers=headers, content=content, extensions=extensions)
        try:
            return self._limited(request, reply.status, reply.headers, reply, reply.extensions, decision)
        except BaseException:
            await reply.aclose()
            raise

    def _limited(self, request: httpx.Request, status: int, headers: OutboundHeaders,
                 stream: httpx.AsyncByteStream, extensions: Mapping[str, Any],
                 decision: URLDecision) -> _LimitedResponse:
        """The response as its reader gets it, within the consumer's limits."""
        spec = CONSUMER_REGISTRY[self._consumer]
        try:
            _validate_response_headers(headers, spec, decision.origin)
        except URLPolicyError as exc:
            self._record(exc.reason, exc.safe_url)
            raise
        return _LimitedResponse(
            status_code=status,
            headers=headers,
            stream=stream,
            extensions={**extensions, "url_decision": decision},
            max_decoded_body_bytes=spec.max_decoded_body_bytes,
            deadline=_body_deadline(request, spec),
            safe_origin=decision.origin,
            on_error=lambda error: self._record(error.reason, error.safe_url),
        )

    async def _send(self, request: httpx.Request, clock: _NetClock | None = None) -> httpx.Response:
        if self._connections is not None:
            return await self._send_owned(self._connections(), request, clock)
        if self._retired_pools:
            drain: list[httpcore.AsyncConnectionPool] = []
            keep: list[httpcore.AsyncConnectionPool] = []
            for retired in self._retired_pools:
                if self._pool_leases.get(retired, 0) <= 0:
                    drain.append(retired)
                else:
                    keep.append(retired)
            self._retired_pools = keep
            for retired in drain:
                await retired.aclose()
        checked = monotonic()
        decision = self._evaluate(request.method, str(request.url))
        headers, extensions = self._request_metadata(request, decision)
        if clock is not None:
            clock.checked(request, decision, checked, self._security.policy_proxy)
            extensions["trace"] = clock.atrace
        core_request = httpcore.Request(
            method=request.method,
            url=decision.normalized_url,
            headers=headers,
            content=request.stream,
            extensions=extensions,
        )
        pool = self._pool(decision)
        if clock is not None and type(pool).__name__ in ("AsyncHTTPProxy", "AsyncSOCKSProxy"):
            clock.proxied = True
        try:
            with _map_httpcore_exceptions():
                response = await pool.handle_async_request(core_request)
        except BaseException:
            await self._release_on_error(pool)
            raise
        try:
            return self._limited(
                request, response.status, response.headers,
                _AsyncResponseStream(response.stream, lambda: self._release_pool(pool)),
                response.extensions, decision,
            )
        except BaseException:
            with _map_httpcore_exceptions():
                await response.stream.aclose()
            await self._release_on_error(pool)
            raise

    async def aclose(self) -> None:
        pools = list(dict.fromkeys([*self._active_pools, *self._retired_pools]))
        self._active_pools.clear()
        self._pool_cache.clear()
        self._pool_keys.clear()
        self._pool_leases.clear()
        self._evicted_pools.clear()
        self._retired_pools.clear()
        for pool in pools:
            await pool.aclose()


def _body_deadline(request: httpx.Request, spec: ConsumerSpec) -> float:
    """When reading ``request``'s response body has to stop."""
    if not spec.deadline_covers_body:
        return math.inf
    deadline = request.extensions.get("safe_overall_deadline")
    return monotonic() + _OVERALL_TIMEOUT if deadline is None else deadline


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(
        _READ_TIMEOUT,
        connect=_CONNECT_TIMEOUT,
        write=_WRITE_TIMEOUT,
        pool=_POOL_TIMEOUT,
    )


def _redirect_request(
    client: httpx.Client | httpx.AsyncClient,
    request: httpx.Request,
    response: httpx.Response,
    target_url: str,
) -> httpx.Request:
    method = request.method
    content = None
    headers = httpx.Headers(request.headers)
    if response.status_code == 303 or (
        response.status_code in {301, 302} and method != "HEAD"
    ):
        method = "GET"
        for name in ("content-length", "content-type", "transfer-encoding"):
            headers.pop(name, None)
    elif response.status_code in {307, 308}:
        try:
            content = request.content
        except (httpx.RequestNotRead, httpx.StreamConsumed) as exc:
            raise URLPolicyError(
                "NON_REWINDABLE_BODY", normalize_origin(str(request.url))
            ) from exc
    extensions = dict(request.extensions)
    return client.build_request(
        method,
        target_url,
        content=content,
        headers=headers,
        extensions=extensions,
    )


def _redirect_target(request_url: str, location: str):
    try:
        target_url = urljoin(request_url, location)
    except ValueError as exc:
        raise URLPolicyError("INVALID_URL", "<invalid-url>") from exc
    return normalize_url(target_url)


def _sanitize_credentials(request: httpx.Request, spec: ConsumerSpec) -> None:
    request.headers.pop("proxy-authorization", None)
    if spec.credential_origin_policy == "none":
        for name in spec.credential_headers:
            request.headers.pop(name, None)


class SafeClient(httpx.Client):
    def __init__(
        self,
        transport: ManagedHTTPTransport,
        *,
        timeout: httpx.Timeout | float | None = None,
        overall_timeout: float = _OVERALL_TIMEOUT,
    ):
        if type(transport) is not ManagedHTTPTransport:
            raise TypeError("SafeClient requires ManagedHTTPTransport")
        super().__init__(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=timeout if timeout is not None else _timeout(),
        )
        self._overall_timeout = overall_timeout

    @property
    def audit_events(self) -> tuple[AuditEvent, ...]:
        return self._transport.audit_events

    def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: Any = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: Any = None,
    ) -> httpx.Response:
        spec = CONSUMER_REGISTRY[self._transport._consumer]
        deadline = request.extensions.setdefault(
            "safe_overall_deadline", monotonic() + self._overall_timeout
        )
        try:
            seen = {normalize_url(str(request.url)).normalized_url}
        except URLPolicyError as exc:
            self._transport._record(exc.reason, exc.safe_url)
            raise
        history: list[httpx.Response] = []
        current = request
        while True:
            if monotonic() > deadline:
                error = URLPolicyError(
                    "OVERALL_TIMEOUT", normalize_origin(str(current.url))
                )
                self._transport._record(error.reason, error.safe_url)
                raise error
            _sanitize_credentials(current, spec)
            try:
                response = super().send(
                    current,
                    stream=True,
                    auth=None if spec.credential_origin_policy == "none" else auth,
                    follow_redirects=False,
                )
            except URLPolicyError:
                raise
            if (
                response.status_code not in _REDIRECT_STATUSES
                or "location" not in response.headers
            ):
                response.history = history
                if not stream:
                    response.read()
                return response
            # A caller may restrict redirects, never relax the consumer policy.
            if spec.redirect_policy == "deny" or follow_redirects is False:
                response.close()
                error = URLPolicyError(
                    "REDIRECT_FORBIDDEN", normalize_origin(str(current.url))
                )
                self._transport._record(error.reason, error.safe_url)
                raise error
            if len(history) >= spec.max_redirects:
                response.close()
                error = URLPolicyError(
                    "TOO_MANY_REDIRECTS", normalize_origin(str(current.url))
                )
                self._transport._record(error.reason, error.safe_url)
                raise error
            try:
                target = _redirect_target(
                    str(current.url), response.headers["location"]
                )
            except URLPolicyError as exc:
                response.close()
                self._transport._record(exc.reason, exc.safe_url)
                raise
            current_origin = normalize_origin(str(current.url))
            if current.url.scheme == "https" and target.scheme == "http":
                response.close()
                error = URLPolicyError("HTTPS_DOWNGRADE", target.origin)
                self._transport._record(error.reason, error.safe_url)
                raise error
            if (
                spec.redirect_policy == "same_origin"
                and target.origin != current_origin
            ):
                response.close()
                error = URLPolicyError("REDIRECT_ORIGIN_FORBIDDEN", target.origin)
                self._transport._record(error.reason, error.safe_url)
                raise error
            if target.normalized_url in seen:
                response.close()
                error = URLPolicyError("REDIRECT_LOOP", target.origin)
                self._transport._record(error.reason, error.safe_url)
                raise error
            seen.add(target.normalized_url)
            try:
                next_request = _redirect_request(
                    self, current, response, target.normalized_url
                )
            except URLPolicyError as exc:
                response.close()
                self._transport._record(exc.reason, exc.safe_url)
                raise
            history.append(response)
            current = next_request
            current.extensions["safe_overall_deadline"] = deadline
            response.close()

    def download(self, url: str, destination: str | os.PathLike[str]) -> Path:
        target = Path(destination)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{target.name}.", dir=target.parent
        )
        try:
            try:
                output = os.fdopen(descriptor, "wb")
            except BaseException:
                os.close(descriptor)
                raise
            with output:
                with self.stream("GET", url) as response:
                    response.raise_for_status()
                    for chunk in response.iter_bytes():
                        output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            replace_file(temporary, target)
            return target
        finally:
            Path(temporary).unlink(missing_ok=True)


class SafeAsyncClient(httpx.AsyncClient):
    def __init__(
        self,
        transport: AsyncManagedHTTPTransport,
        *,
        timeout: httpx.Timeout | float | None = None,
        overall_timeout: float = _OVERALL_TIMEOUT,
    ):
        if type(transport) is not AsyncManagedHTTPTransport:
            raise TypeError("SafeAsyncClient requires AsyncManagedHTTPTransport")
        super().__init__(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=timeout if timeout is not None else _timeout(),
        )
        self._overall_timeout = overall_timeout

    @property
    def audit_events(self) -> tuple[AuditEvent, ...]:
        return self._transport.audit_events

    async def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: Any = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: Any = None,
    ) -> httpx.Response:
        spec = CONSUMER_REGISTRY[self._transport._consumer]
        deadline = request.extensions.setdefault(
            "safe_overall_deadline", monotonic() + self._overall_timeout
        )
        try:
            seen = {normalize_url(str(request.url)).normalized_url}
        except URLPolicyError as exc:
            self._transport._record(exc.reason, exc.safe_url)
            raise
        history: list[httpx.Response] = []
        current = request
        while True:
            if monotonic() > deadline:
                error = URLPolicyError(
                    "OVERALL_TIMEOUT", normalize_origin(str(current.url))
                )
                self._transport._record(error.reason, error.safe_url)
                raise error
            _sanitize_credentials(current, spec)
            response = await super().send(
                current,
                stream=True,
                auth=None if spec.credential_origin_policy == "none" else auth,
                follow_redirects=False,
            )
            if (
                response.status_code not in _REDIRECT_STATUSES
                or "location" not in response.headers
            ):
                response.history = history
                if not stream:
                    await response.aread()
                return response
            # Keep the same stricter per-request boundary as the sync client.
            if spec.redirect_policy == "deny" or follow_redirects is False:
                await response.aclose()
                error = URLPolicyError(
                    "REDIRECT_FORBIDDEN", normalize_origin(str(current.url))
                )
                self._transport._record(error.reason, error.safe_url)
                raise error
            if len(history) >= spec.max_redirects:
                await response.aclose()
                error = URLPolicyError(
                    "TOO_MANY_REDIRECTS", normalize_origin(str(current.url))
                )
                self._transport._record(error.reason, error.safe_url)
                raise error
            try:
                target = _redirect_target(
                    str(current.url), response.headers["location"]
                )
            except URLPolicyError as exc:
                await response.aclose()
                self._transport._record(exc.reason, exc.safe_url)
                raise
            current_origin = normalize_origin(str(current.url))
            if current.url.scheme == "https" and target.scheme == "http":
                await response.aclose()
                error = URLPolicyError("HTTPS_DOWNGRADE", target.origin)
                self._transport._record(error.reason, error.safe_url)
                raise error
            if (
                spec.redirect_policy == "same_origin"
                and target.origin != current_origin
            ):
                await response.aclose()
                error = URLPolicyError("REDIRECT_ORIGIN_FORBIDDEN", target.origin)
                self._transport._record(error.reason, error.safe_url)
                raise error
            if target.normalized_url in seen:
                await response.aclose()
                error = URLPolicyError("REDIRECT_LOOP", target.origin)
                self._transport._record(error.reason, error.safe_url)
                raise error
            seen.add(target.normalized_url)
            try:
                next_request = _redirect_request(
                    self, current, response, target.normalized_url
                )
            except URLPolicyError as exc:
                await response.aclose()
                self._transport._record(exc.reason, exc.safe_url)
                raise
            history.append(response)
            current = next_request
            current.extensions["safe_overall_deadline"] = deadline
            await response.aclose()

    async def download(self, url: str, destination: str | os.PathLike[str]) -> Path:
        target = Path(destination)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{target.name}.", dir=target.parent
        )
        try:
            try:
                output = os.fdopen(descriptor, "wb")
            except BaseException:
                os.close(descriptor)
                raise
            with output:
                async with self.stream("GET", url) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes():
                        output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            replace_file(temporary, target)
            return target
        finally:
            Path(temporary).unlink(missing_ok=True)  # noqa: ASYNC240 - removes a local temporary file


def safe_client(
    consumer: str,
    *,
    configured_origin: str | None = None,
    callback_origin: str | None = None,
    security: OutboundSecurityConfig | None = None,
    timeout: httpx.Timeout | float | None = None,
    overall_timeout: float = _OVERALL_TIMEOUT,
) -> SafeClient:
    if security is None:
        from openprogram.host.security.outbound_settings import load_outbound_security_config

        security = load_outbound_security_config(consumer)
    return SafeClient(
        ManagedHTTPTransport(
            consumer,
            configured_origin=configured_origin,
            callback_origin=callback_origin,
            security=security,
        ),
        timeout=timeout,
        overall_timeout=overall_timeout,
    )


def safe_async_client(
    consumer: str,
    *,
    configured_origin: str | None = None,
    callback_origin: str | None = None,
    security: OutboundSecurityConfig | None = None,
    timeout: httpx.Timeout | float | None = None,
    overall_timeout: float = _OVERALL_TIMEOUT,
    connections: Callable[[], ConnectionOwner] | None = None,
) -> SafeAsyncClient:
    """An async managed client. With ``connections`` its requests go out on
    connections that owner keeps; without, on the client's own, which belong
    to the event loop it is used on and close with it."""
    if security is None:
        from openprogram.host.security.outbound_settings import load_outbound_security_config

        security = load_outbound_security_config(consumer)
    return SafeAsyncClient(
        AsyncManagedHTTPTransport(
            consumer,
            configured_origin=configured_origin,
            callback_origin=callback_origin,
            security=security,
            connections=connections,
        ),
        timeout=timeout,
        overall_timeout=overall_timeout,
    )


def _configured_security(
    consumer: str,
    origin: str,
    owner_exception: OwnerURLException | None,
    *,
    local_address: str | None = None,
    socket_options: tuple[tuple[int, int, int], ...] = (),
) -> OutboundSecurityConfig:
    from openprogram.host.security.outbound_settings import load_outbound_security_config

    security = load_outbound_security_config(consumer)
    exceptions = security.owner_exceptions
    if owner_exception is not None:
        if type(owner_exception) is not OwnerURLException:
            raise TypeError("owner_exception must be an OwnerURLException")
        if (
            owner_exception.consumer != consumer
            or owner_exception.origin is None
            or owner_exception.network is not None
        ):
            raise URLPolicyError("OWNER_EXCEPTION_MISMATCH", origin)
        try:
            authorized_origin = normalize_origin(owner_exception.origin)
        except URLPolicyError:
            raise URLPolicyError("OWNER_EXCEPTION_MISMATCH", origin) from None
        if authorized_origin != origin:
            raise URLPolicyError("OWNER_EXCEPTION_MISMATCH", origin)
        if owner_exception not in exceptions:
            exceptions += (owner_exception,)
    return replace(
        security,
        owner_exceptions=exceptions,
        local_address=local_address,
        socket_options=socket_options,
    )


def configured_safe_client(
    consumer: str,
    configured_url: str,
    *,
    owner_exception: OwnerURLException | None = None,
    timeout: httpx.Timeout | float | None = None,
    overall_timeout: float = _OVERALL_TIMEOUT,
    local_address: str | None = None,
    socket_options: tuple[tuple[int, int, int], ...] = (),
) -> SafeClient:
    """Freeze an exact origin; private access needs explicit owner authorization."""
    origin = normalize_origin(configured_url)
    return safe_client(
        consumer,
        configured_origin=origin,
        security=_configured_security(
            consumer,
            origin,
            owner_exception,
            local_address=local_address,
            socket_options=socket_options,
        ),
        timeout=timeout,
        overall_timeout=overall_timeout,
    )


def configured_safe_async_client(
    consumer: str,
    configured_url: str,
    *,
    owner_exception: OwnerURLException | None = None,
    timeout: httpx.Timeout | float | None = None,
    overall_timeout: float = _OVERALL_TIMEOUT,
    local_address: str | None = None,
    socket_options: tuple[tuple[int, int, int], ...] = (),
    connections: Callable[[], ConnectionOwner] | None = None,
) -> SafeAsyncClient:
    """Async exact-origin counterpart to :func:`configured_safe_client`."""
    origin = normalize_origin(configured_url)
    return safe_async_client(
        consumer,
        configured_origin=origin,
        security=_configured_security(
            consumer,
            origin,
            owner_exception,
            local_address=local_address,
            socket_options=socket_options,
        ),
        timeout=timeout,
        overall_timeout=overall_timeout,
        connections=connections,
    )


def require_json_mime(response: httpx.Response) -> None:
    """Reject catalog metadata not explicitly served as JSON."""
    content_type = response.headers.get("content-type", "")
    mime = content_type.split(";", 1)[0].strip().lower()
    subtype = (
        mime.removeprefix("application/") if mime.startswith("application/") else ""
    )
    if mime != "application/json" and not (
        len(subtype) > len("+json") and subtype.endswith("+json")
    ):
        raise URLPolicyError("MIME_TYPE_FORBIDDEN", normalize_origin(str(response.url)))


def raise_for_status_sanitized(response: httpx.Response) -> None:
    """Raise an origin-only status error using the standard HTTP reason."""
    if not 200 <= response.status_code < 300:
        raise SafeHTTPStatusError(
            response.status_code, normalize_origin(str(response.url))
        ) from None


__all__ = [
    "ObservedRequest",
    "RequestObserver",
    "observing_requests",
    "AuditEvent",
    "AsyncDecisionNetworkBackend",
    "AsyncManagedHTTPTransport",
    "CONSUMER_REGISTRY",
    "ConsumerSpec",
    "DecisionNetworkBackend",
    "ManagedHTTPTransport",
    "OutboundSecurityConfig",
    "PolicyProxyConfig",
    "SDKDisposition",
    "SafeAsyncClient",
    "SafeClient",
    "SafeHTTPStatusError",
    "configured_safe_async_client",
    "configured_safe_client",
    "proxy_resolves",
    "require_json_mime",
    "raise_for_status_sanitized",
    "require_active_sdk_transport",
    "safe_async_client",
    "safe_client",
    "tell_network",
]
