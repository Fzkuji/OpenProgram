"""Launch overrides for a harness OpenProgram starts for a chat.

The harness's own config files are not touched: Codex gets ``-c key=value``
overrides on its command line, Claude Code gets environment variables. The
gateway key travels in the environment (Codex reads it through ``env_key``),
so it never shows in the process list. Model refs are
``openprogram:<provider>/<model>``.

Codex's HTTP client (reqwest) sends a request to the loopback gateway through
a proxy set in ``HTTP_PROXY``/``ALL_PROXY`` (or the system's) unless
``NO_PROXY`` names the address as an IP, a CIDR or ``*``; "localhost" or
"127.*" there don't keep ``127.0.0.1`` off it, and a proxy that sends it on
answers 502 (magpie ``agent/codex_proxy.go``). A launched Codex gets the
loopback addresses added to its ``NO_PROXY`` and ``no_proxy``.
"""
from __future__ import annotations

import os

from .edit import toml_value
from .agents.codex import PROVIDER_ID, PROVIDER_TABLE
from .agents.engine import strip_ref

#: The variable a launched Codex reads the gateway key from.
KEY_ENV = "OPENPROGRAM_GATEWAY_KEY"


def _context_window(model_ref: str) -> int | None:
    from .conversion import GatewayError, resolve_model
    try:
        return resolve_model(model_ref).context_window or None
    except GatewayError:
        return None


#: What a launched Codex reaches directly, as reqwest reads ``NO_PROXY``.
LOOPBACK = ("127.0.0.1", "::1", "localhost")


def direct_env(base_url: str, environ: dict[str, str] | None = None) -> dict[str, str]:
    """``NO_PROXY`` and ``no_proxy`` naming the loopback addresses beside what
    they held, for a gateway on a loopback address; ``{}`` for another."""
    from urllib.parse import urlsplit
    host = (urlsplit(base_url).hostname or "").strip("[]").lower()
    if host not in LOOPBACK and not host.startswith("127."):
        return {}
    environ = os.environ if environ is None else environ
    held = [part.strip() for part in (environ.get("NO_PROXY") or environ.get("no_proxy") or "").split(",") if part.strip()]
    value = ",".join(dict.fromkeys([*held, *LOOPBACK, host]))
    return {"NO_PROXY": value, "no_proxy": value}


def _no_proxy(host: str, listed: str) -> bool:
    """Whether reqwest's ``NO_PROXY`` value ``listed`` keeps ``host`` off the
    proxy: an address only by IP, CIDR or ``*`` (magpie ``reqwestNoProxy``)."""
    import ipaddress
    host = host.strip("[]")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    for entry in (part.strip() for part in listed.split(",")):
        if not entry:
            continue
        if entry == "*":
            return True
        if address is not None:
            try:
                if address in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
            continue
        domain = entry.lstrip(".").lower()
        if host.lower() == domain or host.lower().endswith("." + domain):
            return True
    return False


def proxy_for(base_url: str, environ: dict[str, str] | None = None) -> tuple[str, str]:
    """The proxy a Codex run with ``environ`` sends a request to ``base_url``
    through, and the variable naming it; ``("", "")`` when it goes direct
    (magpie ``codexProxyFor``, the environment's part)."""
    from urllib.parse import urlsplit
    environ = os.environ if environ is None else environ
    parts = urlsplit(base_url)
    host = parts.hostname or ""
    if not host:
        return "", ""
    keys = ("HTTPS_PROXY", "https_proxy") if parts.scheme == "https" else ("HTTP_PROXY", "http_proxy")
    for key in (*keys, "ALL_PROXY", "all_proxy"):
        value = (environ.get(key) or "").strip()
        if value:
            listed = environ.get("NO_PROXY") or environ.get("no_proxy") or ""
            return ("", "") if _no_proxy(host, listed) else (value, key)
    return "", ""


def codex_launch(model_ref: str, *, base_url: str = "") -> tuple[list[str], dict[str, str]]:
    """Extra ``codex app-server`` arguments and environment for ``model_ref``. ``base_url`` is the
    gateway's address where Codex does not reach it at this computer's own."""
    from .address import openai_base_url
    from .keys import gateway_key
    address = base_url or openai_base_url()
    model = strip_ref(model_ref)
    if "/" not in model:
        raise ValueError(f"not an OpenProgram model ref: {model_ref!r}")
    overrides: list[tuple[str, object]] = [
        ("model_provider", PROVIDER_ID),
        (f"{PROVIDER_TABLE}.name", "OpenProgram"),
        (f"{PROVIDER_TABLE}.base_url", address),
        (f"{PROVIDER_TABLE}.wire_api", "responses"),
        (f"{PROVIDER_TABLE}.env_key", KEY_ENV),
        ("model", model),
    ]
    context_window = _context_window(model)
    if context_window:
        # Codex has no metadata for a model it does not ship; without the
        # window it compacts at its fallback size.
        overrides.append(("model_context_window", int(context_window)))
    args: list[str] = []
    for key, value in overrides:
        args += ["-c", f"{key}={toml_value(value)}"]
    # One on another machine has an environment of its own: its proxy is not this process's.
    return args, {KEY_ENV: gateway_key(), **({} if base_url else direct_env(address))}

