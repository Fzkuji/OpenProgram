"""Proxy configuration diagnostics for explicit policy-proxy setup.

Resolution order (design record: docs/reference/design/providers/requests/network-proxy.html):

1. ``OPENPROGRAM_PROXY_URL`` — explicit first-party override. All traffic
   routes through it (``http://``, ``https://`` or ``socks5://``);
   ``NO_PROXY`` bypasses still apply.
2. Standard environment variables, parsed by httpx's own
   ``get_environment_proxies()`` — ``http(s)_proxy`` / ``all_proxy`` /
   ``no_proxy`` in both cases, lowercase winning. Reusing httpx's parser
   (instead of a reimplementation) keeps the hardened clients byte-for-byte
   consistent with every plain ``httpx.AsyncClient()`` and SDK-built client
   in the process.

Managed clients for public URLs, fixed audited services and audited provider
API / OAuth origins snapshot this routing map. They still validate target
policy (with the proxy as the resolver of public hostnames) and pin the proxy
socket; configured custom origins stay direct unless an explicit enforcing
policy proxy is configured.
"""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import os
import urllib.request


# Loopback never goes through a proxy, NO_PROXY or not: local services
# (the worker, a localhost ollama, the provider "test" button against a
# local endpoint) break behind forward proxies like Clash, which refuse
# or misroute loopback CONNECTs.
_LOOPBACK_BYPASS: dict[str, None] = {
    "all://localhost": None,
    "all://127.0.0.1": None,
    "all://[::1]": None,
}
_PRIVATE_DIRECT_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale / CGNAT
    ipaddress.ip_network("fc00::/7"),       # IPv6 ULA
)
_METADATA_BYPASS_EXCLUDE = frozenset({
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("fd00:ec2::254"),
})
_LOCAL_DOMAIN_SUFFIXES = (
    ".localhost",
    ".local",
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".intranet",
    ".corp",
)


def is_private_or_local_host(hostname: str | None) -> bool:
    """Whether ``hostname`` targets loopback, a local domain, LAN, or Tailscale.

    These addresses should never traverse an ambient forward proxy such as
    Clash or Surge; cloud metadata addresses and proxy fake-IP ranges
    (198.18.0.0/15) are deliberately excluded.
    """
    raw = (hostname or "").strip().lower().rstrip(".")
    if not raw:
        return False
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if raw == "localhost" or raw.endswith(_LOCAL_DOMAIN_SUFFIXES):
        return True
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        # Bare single-label hostname (e.g. ``ollama``, ``nas``, ``legion``).
        return "." not in raw
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr in _METADATA_BYPASS_EXCLUDE:
        return False
    if addr.is_loopback:
        return True
    return any(addr.version == net.version and addr in net for net in _PRIVATE_DIRECT_NETWORKS)
_PROXY_ROUTE_KEYS = (
    "HTTPS_PROXY", "https_proxy",
    "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy",
)
PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "OPENPROGRAM_PROXY_URL",
)
_LOOPBACK_NO_PROXY = ("localhost", "127.0.0.1", "::1")


def _normalize_proxy_url(url: str, *, socks_slot: bool = False) -> str:
    """Normalize proxy URLs so ``httpx.Proxy`` accepts them (e.g. ``socks://`` -> ``socks5://``).

    macOS ``_scproxy`` populates its ``socks`` slot with an ``http://`` prefix (or bare
    ``host:port``); when ``socks_slot=True`` normalize those to ``socks5://``.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        scheme = "socks5" if socks_slot else "http"
        return f"{scheme}://{raw}"
    scheme, _, rest = raw.partition("://")
    low = scheme.lower()
    if low == "socks" or (socks_slot and low == "http"):
        return f"socks5://{rest}"
    return f"{low}://{rest}"


def has_explicit_override() -> bool:
    """Return True when ``OPENPROGRAM_PROXY_URL`` is explicitly set in the environment."""
    return bool((os.environ.get("OPENPROGRAM_PROXY_URL") or "").strip())


def _system_proxies() -> dict[str, str]:
    """Read macOS/Windows OS proxy settings directly without urllib's NO_PROXY bug."""
    system_reader = getattr(urllib.request, "getproxies_macosx_sysconf", None)
    if system_reader is None:
        system_reader = getattr(urllib.request, "getproxies_registry", None)
    if system_reader is None:
        return {}
    try:
        raw = system_reader()
    except Exception:  # noqa: BLE001 - unreadable OS settings behave as no proxy
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(v, str) or not v:
            continue
        key = str(k).lower()
        if key == "no":
            out[key] = v
        elif key == "socks":
            normalized = _normalize_proxy_url(v, socks_slot=True)
            if normalized:
                out[key] = normalized
        else:
            normalized = _normalize_proxy_url(v)
            if normalized:
                out[key] = normalized
    return out


def _merge_no_proxy(existing: str, extra: tuple[str, ...]) -> str:
    seen: list[str] = []
    for item in (*existing.split(","), *extra):
        entry = item.strip()
        if entry and entry not in seen:
            seen.append(entry)
    return ",".join(seen)


def subprocess_proxy_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Subprocess environment following OPENPROGRAM_PROXY_URL > env > OS system proxy.

    Subprocesses (``curl``, Go sidecars, ``gh``) read proxy variables rather than OS settings,
    while Python's ``urllib.request.getproxies()`` skips OS settings whenever ``NO_PROXY`` is set
    to protect ``localhost``. Resolving routes here keeps subprocesses aligned with ``get_proxy_mounts()``.
    """
    env = dict(os.environ if base is None else base)
    bypasses = env.get("no_proxy") or env.get("NO_PROXY") or ""
    if "*" in (value.strip() for value in bypasses.split(",")):
        for key in _PROXY_ROUTE_KEYS:
            env.pop(key, None)
        return env

    override = _normalize_proxy_url(env.get("OPENPROGRAM_PROXY_URL") or "")
    if override:
        for key in _PROXY_ROUTE_KEYS:
            env.pop(key, None)
        env["HTTPS_PROXY"] = override
        env["HTTP_PROXY"] = override
        env["ALL_PROXY"] = override
        merged = _merge_no_proxy(bypasses, _LOOPBACK_NO_PROXY)
        env.pop("no_proxy", None)
        env["NO_PROXY"] = merged
        return env

    if any(env.get(key) for key in _PROXY_ROUTE_KEYS):
        for key in _PROXY_ROUTE_KEYS:
            if env.get(key):
                env[key] = _normalize_proxy_url(env[key])
        return env

    proxies = _system_proxies()
    if proxies.get("https"):
        env["HTTPS_PROXY"] = _normalize_proxy_url(proxies["https"])
    if proxies.get("http"):
        env["HTTP_PROXY"] = _normalize_proxy_url(proxies["http"])
    if not (proxies.get("https") or proxies.get("http")):
        if proxies.get("all"):
            env["ALL_PROXY"] = _normalize_proxy_url(proxies["all"])
        elif proxies.get("socks"):
            env["ALL_PROXY"] = _normalize_proxy_url(proxies["socks"], socks_slot=True)
    if proxies.get("no") and not (env.get("NO_PROXY") or env.get("no_proxy")):
        env["NO_PROXY"] = proxies["no"]
    return env


def get_proxy_mounts() -> dict[str, str | None] | None:
    """httpx mount map: URL pattern -> proxy URL (``None`` = bypass).

    Returns ``None`` when no proxy is configured at all, so callers can
    skip building mounts entirely.
    """
    # httpx's parser is private but stable across our supported range
    # (>=0.27); invariant #3 in the design doc says mirror it, never
    # invent different semantics, if it ever moves.
    from httpx._utils import get_environment_proxies

    # HTTPX represents NO_PROXY=* as an empty map; keep that explicit bypass
    # distinct from "no routes" before merging system settings or an override.
    bypasses = urllib.request.getproxies_environment().get("no", "")
    if "*" in (value.strip() for value in bypasses.split(",")):
        return None
    env_map: dict[str, str | None] = {
        pattern: (_normalize_proxy_url(url) if isinstance(url, str) else None)
        for pattern, url in get_environment_proxies().items()
    }
    # urllib's getproxies() suppresses system fallback even when the only
    # environment entry is NO_PROXY. Worker launchers commonly set that entry
    # to protect localhost, so merge the system routes in this one case.
    if not any(value is not None for value in env_map.values()):
        system = _system_proxies()
        system_map = {
            f"{scheme}://": _normalize_proxy_url(value)
            for scheme, value in system.items()
            if scheme in {"http", "https", "all"}
        }
        if not system_map and system.get("socks"):
            system_map["all://"] = _normalize_proxy_url(system["socks"], socks_slot=True)
        env_map = {**system_map, **env_map}

    override = _normalize_proxy_url(os.environ.get("OPENPROGRAM_PROXY_URL", ""))
    if override:
        # Keep the NO_PROXY bypass entries (value None), replace the rest.
        mounts: dict[str, str | None] = {
            pattern: None for pattern, url in env_map.items() if url is None
        }
        mounts["all://"] = override
        return {**_LOOPBACK_BYPASS, **mounts}

    if not env_map:
        return None
    return {**_LOOPBACK_BYPASS, **env_map}


def proxy_for_url(url: str) -> str | None:
    """The proxy :func:`get_proxy_mounts` routes ``url`` through, or ``None``.

    For a transport that is not an httpx client (the Codex WebSocket), so it
    goes the way an httpx request to the same URL would: the most specific
    matching pattern wins, as httpx orders its mounts. A ``ws(s)://`` URL is
    matched as the ``http(s)://`` URL of its handshake.
    """
    from httpx import URL
    from httpx._utils import URLPattern

    mounts = get_proxy_mounts()
    if not mounts:
        return None
    if url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    target = URL(url)
    if is_private_or_local_host(target.host):
        return None
    for pattern in sorted(URLPattern(key) for key in mounts):
        if pattern.matches(target):
            return mounts[pattern.pattern]
    return None
