"""Another computer's OpenProgram as a provider: its models, quotas, Library and agents' picks.

After yetone/magpie ``internal/provider/remote_magpie.go``,
``remote_follow.go``, ``remote_hub.go``, ``remote_agent_models.go``,
``remote_quotas.go``, ``remote_library.go``, ``remote_self.go``,
``internal/netproxy/failover.go``, ``internal/catalog/magpie_via.go``,
``internal/library/bridge_mcp.go`` and ``internal/agent/remote_picks.go``
(MIT License, Copyright (c) yetone).

A custom provider whose address answers as an OpenProgram gateway (``GET
<address>/gateway/openai/v1`` names itself ``openprogram``, ``self_proof.py``)
is of the kind :data:`KIND`: the address of that computer's Worker (on the
same Wi-Fi, or its https address from Anywhere) and a key its gateway takes
(its gateway key, or the device credential this computer was given when
the two were paired, which is put in as the provider's key when the
provider is added). Every API is at that address: a model is asked on the
API its own provider speaks there (``anthropic-messages`` at
``/gateway/anthropic``, ``openai-responses`` or ``openai-completions`` at
``/gateway/openai/v1``), so a request is turned into another API at most
once, here, never on both computers (magpie ``native_endpoints``). Its
other addresses (``addresses``, at most :data:`MAX_ADDRESSES`) are tried in
turn: each request, a model's turn as much as a read of the list, goes
first to the address that last answered, and on to the next only when the
connection was never made (magpie ``netproxy.WithFailover``; a model's turn
through ``providers/catalog/remote_port.py``).

The other OpenProgram answers on ``/gateway/openprogram/…`` to its gateway
key or a paired device, never to an agent's own key (``remote_share.py``):

* its enabled models (:data:`MODELS_PATH`), each with the API its provider
  speaks, its price there and the OpenPrograms it passes through on its way
  to its vendor (``via``); every enabled model is taken here, but one turned
  off here. The list is followed: a request waits there (``X-OpenProgram-List-Wait``,
  up to 50 seconds) until it differs from the one this computer has, and
  it is read again the moment it does; every ten minutes besides (magpie
  ``KeepRemoteListsFollowed``, ``RemoteMagpieEvery``);
* its quota cards as it last read them (:data:`QUOTAS_PATH`), named here
  after it ("Codex · Studio", ``studio/openai-codex``), kept 30 seconds;
* its Library's skills (:data:`LIBRARY_PATH`, with an ETag), taken in while
  the provider's ``library`` switch is on;
* the models its agents are on (:data:`AGENT_MODELS_PATH`), which agents
  here follow (``agents/remote_picks.py``);
* its MCP hub (``mcp_hub.py``): with the provider's ``mcp`` switch on and
  the list saying it has servers to give (``mcp_hub``), a server of
  OpenProgram's MCP page is made at that hub with the provider's key
  (``extensions/mcp/remote_hub.py``), so its servers' tools are this hub's
  too, as ``<provider>__<server>__<tool>`` (magpie's Remote magpie router).

Two OpenPrograms can each be the other's provider. Each model and card says
the gateways it came through (``via``, each by :func:`self_id`, a name made
from this gateway's self-proof secret): one that leaves here and comes back,
or passes more than :data:`MAX_VIA`, is not taken (magpie ``catalog.Loops``).
A provider whose address is this OpenProgram itself (the list's last ``via``
is this one, or the address proves itself as this gateway) is recorded in
``<state>/gateway/remote-self.json`` and left out of the models unless its
``keep_self`` is on (magpie ``SelfLeftOut``, ``KeepSelf``).
"""
from __future__ import annotations
from .edit import Explained

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlparse

from openprogram.host._platform.language import chinese_of, said, tr
from openprogram.models.providers.catalog import remote_port

_log = logging.getLogger(__name__)

#: A custom provider's ``kind`` when it is another OpenProgram.
KIND = remote_port.KIND
#: The gateway's info, which names it and proves it (``self_proof.py``).
INFO_PATH = "/gateway/openai/v1"
#: Where one OpenProgram tells another what it shares.
SHARE_PATH = "/gateway/openprogram"
MODELS_PATH = SHARE_PATH + "/models"
AGENT_MODELS_PATH = SHARE_PATH + "/agent-models"
LIBRARY_PATH = SHARE_PATH + "/library"
QUOTAS_PATH = SHARE_PATH + "/quotas"
QUOTAS_REFRESH_PATH = SHARE_PATH + "/quotas/refresh"

#: How many other addresses a remote takes (magpie ``maxAddresses``).
MAX_ADDRESSES = 8
#: Allowed model scopes for a remote OpenProgram provider:
#: ``"local"`` (only local GPU/inference models on that computer),
#: ``"smart"`` (all local models plus cloud models not already enabled here),
#: ``"all"`` (every enabled model on that computer).
MODEL_SCOPES = ("local", "smart", "all")

#: The most gateways a model's way may pass through (magpie ``MaxVia``).
MAX_VIA = 8
#: How often a remote's model list is read again (magpie ``RemoteMagpieEvery``).
LIST_EVERY = 600.0
#: How often its agents' picks are asked (magpie ``FollowRemoteEvery``).
PICKS_EVERY = 300.0
#: How long its cards are kept before they are asked again (magpie ``remoteCardsFor``).
CARDS_FOR = 30.0
#: How often its Library is read while taken in (magpie's minute, with an ETag).
LIBRARY_EVERY = 60.0
#: Waits (magpie ``remoteWait``, ``remoteRefreshWait``, ``RemoteLibraryWait``,
#: ``RemoteAgentModelsWait``).
WAIT = 8.0
REFRESH_WAIT = 25.0
LIBRARY_WAIT = 90.0
#: The most a Library answer is read to (magpie ``maxRemoteLibrary``).
MAX_LIBRARY = 48 << 20

#: Header carrying an optional pinned credential id on the remote computer.
CREDENTIAL_HEADER = "X-OpenProgram-Credential"

#: Asks the list to be answered once it differs from the one ``If-None-Match``
#: names, waiting up to the seconds it says; 304 at the end of the wait
#: (magpie ``ListWaitHeader``).
LIST_WAIT_HEADER = "X-OpenProgram-List-Wait"
#: How long a follower asks the other to wait, and the longest it is held:
#: under the minute a proxy in front of it lets an answer take (magpie
#: ``listWaitAsk``, ``listWaitMost``).
LIST_WAIT_ASK = 50
#: Follow paces (magpie ``followGap``, ``followFailWait``, ``followFailMost``,
#: ``followOldAgain``, ``followQuick``): the shortest time between two asks of
#: one remote, the first wait after a failure (doubled up to the most), how
#: long one that doesn't wait is left to the schedule, and how soon a 304
#: that doesn't say it waited is from one that didn't.
FOLLOW_GAP = 1.0
FOLLOW_FAIL_WAIT = 5.0
FOLLOW_FAIL_MOST = 300.0
FOLLOW_OLD_AGAIN = 3600.0
FOLLOW_QUICK = 5.0

ERR_UNREACHABLE = "couldn't reach the other OpenProgram"
ERR_UNREACHABLE_ZH = "无法连接另一台电脑上的 OpenProgram"
ERR_KEY = "the other OpenProgram didn't take this key; use its gateway key, or pair the two computers"
ERR_KEY_ZH = "另一台电脑上的 OpenProgram 不接受这个密钥；请使用它的网关密钥，或将两台电脑配对"
ERR_HELD = "the other OpenProgram tells an agent's own key none of this; use its gateway key"
ERR_HELD_ZH = "另一台电脑上的 OpenProgram 不向 Agent 自己的密钥提供这些信息；请使用它的网关密钥"
ERR_OLD = "the other OpenProgram doesn't share this; update OpenProgram on that computer"
ERR_OLD_ZH = "另一台电脑上的 OpenProgram 不共享这项内容；请更新那台电脑上的 OpenProgram"
ERR_NOT_OPENPROGRAM = "that address doesn't answer as an OpenProgram"
ERR_NOT_OPENPROGRAM_ZH = "这个地址不是 OpenProgram"
ERR_SELF = ("this address is this OpenProgram itself: its models are already here; "
            "it is left out unless kept anyway")
ERR_SELF_ZH = "这个地址就是本机的 OpenProgram：它的模型已在这里；除非选择保留，否则不会加入"
ERR_NO_KEY = "the other OpenProgram's key is needed: its gateway key, or pair the two computers"
ERR_NO_KEY_ZH = "需要另一台电脑上 OpenProgram 的密钥：它的网关密钥，或将两台电脑配对"
ERR_NOTHING_READ = "nothing read on that OpenProgram yet; refresh to have it read"
ERR_NOTHING_READ_ZH = "尚未从该 OpenProgram 读取内容；请刷新以读取"

#: The APIs a remote's model is asked on here, by the API its provider
#: speaks there; any other is asked as Chat Completions.
_WIRES = {
    "anthropic-messages": "anthropic-messages",
    "openai-responses": "openai-responses",
    "openai-codex": "openai-responses",
    "azure-openai-responses": "openai-responses",
}
_WIRE_PATHS = {"anthropic-messages": "/gateway/anthropic"}


class RemoteError(Explained):
    """A remote OpenProgram that couldn't be asked, said as the user reads it."""


# Addresses

def root(address: str) -> str:
    """The root of another OpenProgram's address however it was typed: a bare
    host and port is plain http, and a gateway or API path is taken off
    (magpie ``magpieRoot``)."""
    text = str(address or "").strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    parsed = urlparse(text)
    path = parsed.path or ""
    cut = path.find("/gateway")
    if cut >= 0 and (len(path) == cut + 8 or path[cut + 8] == "/"):
        path = path[:cut]
    for suffix in ("/v1/chat/completions", "/v1/responses", "/v1/messages", "/v1/models", "/v1"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")


def wire(api: str) -> str:
    """The API a remote's model whose provider speaks ``api`` is asked on here."""
    return _WIRES.get(str(api or ""), "openai-completions")


def base_for(address: str, api: str) -> str:
    """The base URL a model asked on ``api`` is sent to at ``address``."""
    return root(address) + _WIRE_PATHS.get(wire(api), INFO_PATH)


def gateway_base(address: str) -> str:
    """The provider's ``base_url``: the gateway's OpenAI root at ``address``."""
    return root(address) + INFO_PATH


def check_address(address: str) -> str:
    """Why ``address`` can't be one of a remote's addresses; ``""`` when it can
    (magpie ``checkAddresses``: http or https, a host, no query)."""
    parsed = urlparse(root(address))
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.query or parsed.fragment:
        return tr(f"{address!r} is not an address (http://host:port)", f"{address!r} 不是地址（http://主机:端口）")
    return ""


def _is_lan_route(address: str) -> bool:
    """True when ``address`` points at a loopback, RFC1918 LAN, or ``.local``
    host — preferred ahead of public / Tailscale Funnel routes for low-latency
    GPU inference."""
    import ipaddress
    host = (urlparse(root(address)).hostname or "").strip("[]").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_link_local:
        return True
    # Tailscale CGNAT (100.64.0.0/10) is private in Python's ipaddress, but LAN
    # RFC1918 addresses are faster when on the same Wi-Fi.
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return ip.is_private


def sort_routes_lan_first(routes: list[str]) -> list[str]:
    """Deduplicate ``routes`` and place LAN/private routes ahead of public /
    Tailscale routes while preserving relative order within each group."""
    lan: list[str] = []
    other: list[str] = []
    seen: set[str] = set()
    for route in routes:
        found = root(str(route or ""))
        if not found or found.lower() in seen:
            continue
        seen.add(found.lower())
        (lan if _is_lan_route(found) else other).append(found)
    return [*lan, *other]


def model_scope(pcfg: Optional[dict[str, Any]]) -> str:
    """Which models from a remote OpenProgram are synced here (default ``"all"``
    for backward compatibility with pre-existing remote providers)."""
    if not isinstance(pcfg, dict):
        return "all"
    scope = str(pcfg.get("model_scope") or "").strip().lower()
    return scope if scope in MODEL_SCOPES else "all"


def _paired_machine_routes(pcfg: dict[str, Any]) -> list[str]:
    """Live routes of the paired machine linked to ``pcfg``, LAN-first."""
    mid = str(pcfg.get("machine_id") or "").strip()
    if not mid:
        return []
    try:
        from openprogram.host.machines import get_machine, peer
        machine = get_machine(mid)
        if not peer.is_paired(machine):
            return []
        return sort_routes_lan_first(peer.routes_of(machine.connection.settings))
    except Exception:  # noqa: BLE001 - registry unavailable
        return []


def addresses(pcfg: dict[str, Any]) -> list[str]:
    """Every address of a remote, its own first, each once (magpie
    ``remoteMagpieEndpoints``). Linked paired computers merge their live routes
    automatically so Wi-Fi/IP changes and Tailscale failover stay in sync."""
    out: list[str] = []
    for address in [pcfg.get("base_url") or "", *list(pcfg.get("addresses") or []), *_paired_machine_routes(pcfg)]:
        found = root(str(address or ""))
        if found and found.lower() not in (seen.lower() for seen in out):
            out.append(found)
    return out[: MAX_ADDRESSES + 1]


def reached(pcfg: dict[str, Any]) -> str:
    """The address the models are sent to: the one that answered the last
    read of the list, while it is still one of the remote's, else its own."""
    every = addresses(pcfg)
    last = root(str(pcfg.get("reached") or ""))
    return last if last and last in every else (every[0] if every else "")


def row_base(pcfg: dict[str, Any], row: dict[str, Any]) -> str:
    """The base URL a remote's model row is sent to."""
    at = reached(pcfg)
    return base_for(at, str(row.get("api") or "")) if at else ""


# Which address a request goes to (magpie netproxy/failover.go)

#: The address of each remote that last took a connection, by provider id
#: (magpie ``lastAnswered``); the list's read keeps it in the config too.
_last: dict[str, str] = {}
_last_lock = threading.Lock()


def order(pid: str, pcfg: dict[str, Any]) -> list[str]:
    """The addresses a request to the remote goes to in turn: the one that
    last answered, then the rest in the order given (magpie ``order``)."""
    every = addresses(pcfg)
    with _last_lock:
        first = _last.get(pid, "")
    if first not in every:
        first = reached(pcfg)
    return [first, *[a for a in every if a != first]] if first else every


def pinned_credential(model: Any, opts: Any = None) -> str:
    """Return the pinned credential id on the remote computer for ``model`` in
    the active conversation, or ``""`` when automatic."""
    provider = str(getattr(model, "provider", "") or "")
    model_id = str(getattr(model, "id", "") or "")
    if not provider or "/" not in model_id or not is_remote_id(provider):
        return ""
    orig_provider, _, _ = model_id.partition("/")
    if not orig_provider:
        return ""
    sid = str(getattr(opts, "session_id", "") or "")
    if not sid:
        try:
            from openprogram.state.facts.execution import current_session_id
            sid = str(current_session_id() or "")
        except Exception:  # noqa: BLE001
            sid = ""
    if not sid:
        return ""
    try:
        from openprogram.models.auth.selection import session_credentials
        pins = session_credentials(sid).get("pin") or {}
        return str(pins.get(f"{provider}/{orig_provider}") or "")
    except Exception:  # noqa: BLE001
        return ""


def _answered_at(pid: str, at: str) -> None:
    with _last_lock:
        if len(_last) >= 256:
            _last.clear()
        _last[pid] = at


def bases(provider_id: str, api: str) -> list[str]:
    """The base URLs a model of the remote ``provider_id`` asked on ``api`` is
    tried at, in turn; empty for a remote with one address (the model's own
    base URL is the only one)."""
    pcfg = remotes().get(provider_id)
    if pcfg is None:
        return []
    every = order(provider_id, pcfg)
    return [base_for(at, api) for at in every] if len(every) > 1 else []


def answered(provider_id: str, base_url: str) -> None:
    """A model's turn was answered at ``base_url``: its address is the one
    the next request goes to first (magpie ``answered``)."""
    pcfg = remotes().get(provider_id)
    if pcfg is None:
        return
    for at in addresses(pcfg):
        if base_url == at or base_url.startswith(at + "/"):
            _answered_at(provider_id, at)
            return


# Which providers are remotes

def is_remote(pcfg: Any) -> bool:
    return remote_port.is_remote(pcfg)


def _providers_cfg() -> dict[str, Any]:
    from openprogram.models.providers.settings.config_read import read_providers_config
    try:
        return read_providers_config() or {}
    except Exception:  # noqa: BLE001 - an unreadable config has no remotes
        return {}


def remotes() -> dict[str, dict[str, Any]]:
    """Every remote OpenProgram provider, by id, in the order they were added."""
    return {pid: pcfg for pid, pcfg in _providers_cfg().items() if is_remote(pcfg)}


def is_remote_id(provider_id: str) -> bool:
    return is_remote(_providers_cfg().get(provider_id))


def name(pid: str, pcfg: Optional[dict[str, Any]] = None) -> str:
    """A remote as cards and labels name it (magpie ``remoteName``)."""
    pcfg = pcfg if pcfg is not None else remotes().get(pid) or {}
    return str(pcfg.get("label") or pid)


def key_of(pid: str) -> str:
    from openprogram.models.auth.env_api_keys import resolve_api_key_with_auth_store
    return resolve_api_key_with_auth_store(pid) or ""


def _in_use(pid: str, pcfg: dict[str, Any]) -> bool:
    """On, with an address, and not this OpenProgram itself (magpie ``remoteMagpies``)."""
    return pcfg.get("enabled", True) is not False and bool(addresses(pcfg)) and not left_out(pid, pcfg)


# The way a model came by (magpie catalog/magpie_via.go)

_self_lock = threading.Lock()
_self_name: list[str] = []


def self_id() -> str:
    """This gateway's name in ``via``: made from its self-proof secret, so
    every process of the profile and every run names it alike; a random one
    for the run when the secret can't be had (magpie ``Self``)."""
    from . import self_proof
    key = self_proof.secret()
    if key is not None:
        return hmac.new(key, b"openprogram-via", hashlib.sha256).hexdigest()[:16]
    with _self_lock:
        if not _self_name:
            _self_name.append(secrets.token_hex(8))
        return _self_name[0]


def loops(via: Any) -> bool:
    """A model or card another OpenProgram passes on by way of ``via`` leaves
    here and comes back, or passed more than :data:`MAX_VIA` gateways
    (magpie ``loops``)."""
    if not isinstance(via, list):
        return False
    if len(via) > MAX_VIA:
        return True
    if len(via) > 1 and self_id() in via:
        return True
    return len(set(via)) != len(via)


def via_here(came: Any) -> list[str]:
    """The ``via`` a model or card goes out with to another OpenProgram: the
    way it came here by, then this one (magpie ``ViaHere``)."""
    return [str(v) for v in (came if isinstance(came, list) else [])] + [self_id()]


# A remote that is this OpenProgram (magpie remote_self.go)

_record_lock = threading.Lock()


def _self_path() -> Path:
    from .keys import gateway_dir
    return gateway_dir() / "remote-self.json"


def _self_record() -> dict[str, str]:
    try:
        data = json.loads(_self_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def self_answered(pid: str, pcfg: dict[str, Any]) -> bool:
    """The remote was found to be this OpenProgram, at the address it has now."""
    at = _self_record().get(pid)
    return bool(at) and at == reached(pcfg)


def left_out(pid: str, pcfg: dict[str, Any]) -> bool:
    """Left out of the models as this OpenProgram itself, not kept by the user."""
    return not pcfg.get("keep_self") and self_answered(pid, pcfg)


def note_self(pid: str, at: str, is_self: bool) -> None:
    """Keep what a read of the remote at ``at`` said of whether it is this
    OpenProgram (magpie ``noteSelf``); the file is this computer's own."""
    with _record_lock:
        record = _self_record()
        if (record.get(pid) == at) == is_self:
            return
        if is_self:
            record[pid] = at
        else:
            record.pop(pid, None)
        path = _self_path()
        try:
            from openprogram.host._platform.filesystem import write_json_atomic
            write_json_atomic(path, record)
        except OSError as exc:
            _log.warning("%s: %s", path, exc)
            return
    # its models leave the registry, or come back to it
    from openprogram.models.providers.catalog import enabled_models
    enabled_models.reload()
    if is_self:
        _log.info("%s: this remote OpenProgram is this one itself; left out unless kept anyway", pid)


# Asking a remote

Http = Callable[[str, str, dict[str, str], float, int], tuple[int, bytes, dict[str, str]]]


def _http(method: str, url: str, headers: dict[str, str], timeout: float,
          max_bytes: int) -> tuple[int, bytes, dict[str, str]]:
    """One request to a remote, frozen to its origin as a configured
    provider's model list is read (``fetchers/openai_compat.py``). Raises
    ``OSError`` when it couldn't be reached."""
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    consumer = "webui.model_listing.configured"
    try:
        with safe_http.configured_safe_client(
            consumer, url, timeout=timeout, overall_timeout=timeout + 5.0,
            owner_exception=OwnerURLException(consumer=consumer, origin=normalize_origin(url)),
        ) as client:
            reply = client.request(method, url, headers=headers)
            body = reply.content[:max_bytes]
            return reply.status_code, body, {k.lower(): v for k, v in reply.headers.items()}
    except Exception as exc:  # noqa: BLE001 - refused by policy or unreachable
        raise OSError(f"{type(exc).__name__}") from exc


#: How a remote is asked; tests stand in a fake.
http: Http = _http


def _said(body: bytes) -> str:
    try:
        data = json.loads(body or b"null")
    except ValueError:
        text = (body or b"").decode("utf-8", "replace").strip()
        return "" if text.startswith("<") or len(text) > 600 else text
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "")
        if isinstance(error, str):
            return error
    return ""


def _code(body: bytes) -> str:
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    return str(error.get("code") or "") if isinstance(error, dict) else ""


def _send(pid: str, method: str, path: str, *, wait: float, max_bytes: int,
          extra: Optional[dict[str, str]] = None, pcfg: dict[str, Any]
          ) -> tuple[int, bytes, dict[str, str], str]:
    """One request to the remote ``pid``'s ``path`` with its key: first at the
    address that last answered, then at each other in turn while none takes
    the connection (magpie ``netproxy.WithFailover``). ``(status, body,
    headers, address)``; raises :class:`RemoteError` when none answers."""
    key = key_of(pid)
    if not key:
        raise RemoteError(ERR_NO_KEY, zh=ERR_NO_KEY_ZH)
    headers = {"Accept": "application/json", "Authorization": f"Bearer {key}", "x-api-key": key,
               "User-Agent": "openprogram", **(extra or {})}
    unreachable: list[str] = []
    for at in order(pid, pcfg):
        try:
            status, body, got = http(method, at + path, headers, wait, max_bytes)
        except OSError as exc:
            unreachable.append(f"{at}: {exc}")
            continue
        _answered_at(pid, at)
        return status, body, got, at
    raise RemoteError(f"{ERR_UNREACHABLE} {name(pid, pcfg)}: {'; '.join(unreachable) or 'no address'}",
                      zh=f"{ERR_UNREACHABLE_ZH} {name(pid, pcfg)}：{'；'.join(unreachable) or '没有地址'}")


def _refusal(pid: str, pcfg: dict[str, Any], status: int, body: bytes, missing: tuple[str, str]) -> Optional[RemoteError]:
    """What a remote's answer other than 2xx says, as the user reads it."""
    if 200 <= status < 300:
        return None
    if status in (404, 405):
        return RemoteError(missing[0], zh=missing[1])
    if status == 401:
        return RemoteError(ERR_KEY, zh=ERR_KEY_ZH)
    why = _said(body)
    if status == 403:
        if _code(body) == "gateway_key_held":
            return RemoteError(ERR_HELD, zh=ERR_HELD_ZH)
        return RemoteError(f"{name(pid, pcfg)} refused OpenProgram's request ({status})"
                           + (f": {why}" if why else "; a proxy or a check in front of it may have"),
                           zh=f"{name(pid, pcfg)} 拒绝了 OpenProgram 的请求（{status}）"
                           + (f"：{why}" if why else "；也可能是它前面的代理或检查拒绝的"))
    return RemoteError(f"{name(pid, pcfg)}: {why}" if why else f"{name(pid, pcfg)} answered {status}",
                       zh=f"{name(pid, pcfg)}：{why}" if why else f"{name(pid, pcfg)} 返回 {status}")


def ask(pid: str, method: str, path: str, *, wait: float = WAIT, max_bytes: int = 1 << 20,
        tag: str = "", missing: tuple[str, str] = (ERR_OLD, ERR_OLD_ZH), pcfg: Optional[dict[str, Any]] = None
        ) -> tuple[Optional[bytes], str, str]:
    """Ask the remote ``pid`` its ``path`` with its key, at each address in
    turn until one answers (magpie ``remoteBodyTagged`` through
    ``WithFailover``). ``(body, etag, address)``; a 304 to ``tag`` is a
    ``None`` body. Raises :class:`RemoteError` as the user reads it."""
    pcfg = pcfg if pcfg is not None else remotes().get(pid)
    if not isinstance(pcfg, dict):
        raise RemoteError(f"{pid} is no remote OpenProgram", zh=f"{pid} 不是另一台电脑上的 OpenProgram")
    status, body, got, at = _send(pid, method, path, wait=wait, max_bytes=max_bytes,
                                  extra={"If-None-Match": tag} if tag else None, pcfg=pcfg)
    if status == 304 and tag:
        return None, tag, at
    refused = _refusal(pid, pcfg, status, body, missing)
    if refused is not None:
        raise refused
    return body, got.get("etag", ""), at


def ask_json(pid: str, method: str, path: str, **kwargs: Any) -> tuple[Any, str]:
    body, _tag, at = ask(pid, method, path, **kwargs)
    try:
        return json.loads(body or b"null"), at
    except ValueError as exc:
        raise RemoteError(f"{name(pid)} answered in a form OpenProgram doesn't read",
                          zh=f"{name(pid)} 的回答不是 OpenProgram 可以读取的格式") from exc


# Is an address another OpenProgram?

def _probe(address: str, timeout: float) -> tuple[int, bytes, str]:
    from . import self_proof
    url, nonce = self_proof.ask(gateway_base(address))
    try:
        status, body, _ = http("GET", url, {"Accept": "application/json", "User-Agent": "openprogram"},
                               timeout, 64 << 10)
    except OSError:
        return 0, b"", nonce
    return status, body, nonce


def detect(address: str, *, timeout: float = 3.0) -> str:
    """``"self"`` when ``address`` is this OpenProgram's gateway, ``"openprogram"``
    when it is another's, ``""`` when it isn't one or doesn't answer: its
    keyless info, asked with a self-proof nonce (magpie ``magpieProbe``)."""
    from . import self_proof
    if check_address(address):
        return ""
    status, body, nonce = _probe(address, timeout)
    if status != 200:
        return ""
    if self_proof.answers_as_self(status, body, nonce):
        return "self"
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    return KIND if isinstance(data, dict) and data.get("name") == self_proof.NAME else ""


def worth_probing(base_url: str) -> bool:
    """A custom provider's address that may be an OpenProgram's: a bare host
    or a gateway path (an OpenAI-compatible base ends in ``/v1`` and is never
    asked)."""
    parsed = urlparse(str(base_url or "").strip() if "://" in str(base_url or "") else "http://" + str(base_url or "").strip())
    path = (parsed.path or "").rstrip("/")
    return bool(parsed.hostname) and (path == "" or path.startswith("/gateway"))


def _paired_machine_for_address(address: str):
    """Return ``(machine, routes, token)`` for the paired computer matching
    ``address``, or ``(None, [], "")``."""
    want = root(address).lower()
    if not want:
        return None, [], ""
    try:
        from openprogram.host.machines import list_machines
        from openprogram.host.machines import peer
        for machine in list_machines():
            routes, token = peer.credential(machine)
            if token and want in (root(route).lower() for route in routes):
                return machine, sort_routes_lan_first(routes), token
    except Exception:  # noqa: BLE001 - no registry: nothing paired
        return None, [], ""
    return None, [], ""


def paired_key(address: str) -> str:
    """The device credential of the paired computer ``address`` is one of the
    addresses of, or ``""``: a remote added at a paired computer's address
    needs no key copied (``host/machines/peer.py``)."""
    _machine, _routes, token = _paired_machine_for_address(address)
    return token


def describe(base_url: str) -> dict[str, Any]:
    """What a custom provider added at ``base_url`` is: ``{"kind"}`` with the
    gateway's base URL when it is another OpenProgram, ``{"error"}`` when it
    is this one, ``{}`` for anything else (``storage.create_custom_provider``)."""
    if not worth_probing(base_url):
        return {}
    found = detect(base_url)
    if found == "self":
        return {"error": tr("that address is this OpenProgram itself; add another computer's", "这个地址就是本机的 OpenProgram；请添加另一台电脑的地址")}
    if found == KIND:
        machine, routes, _token = _paired_machine_for_address(base_url)
        primary = root(base_url)
        extras = [r for r in routes if r.lower() != primary.lower()][:MAX_ADDRESSES]
        out: dict[str, Any] = {"kind": KIND, "base_url": gateway_base(base_url), "key": paired_key(base_url)}
        if machine is not None:
            out["machine_id"] = machine.id
        if extras:
            out["addresses"] = extras
        return out
    return {}


def added(provider_id: str, found: dict[str, Any]) -> None:
    """A remote was added at a paired computer's address: its device
    credential opens that computer's gateway, and any linked machine id /
    backup routes are saved alongside it."""
    if found.get("machine_id") or found.get("addresses"):
        from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg

        def attach(cfg: dict[str, Any]) -> None:
            current = cfg.get(provider_id)
            if not is_remote(current):
                return
            if found.get("machine_id"):
                current["machine_id"] = str(found["machine_id"])
            if found.get("addresses"):
                own = root(str(current.get("base_url") or "")).lower()
                existing = [root(str(a)) for a in (current.get("addresses") or []) if root(str(a))]
                merged = list(existing)
                for route in found["addresses"]:
                    r = root(str(route))
                    if r and r.lower() != own and r.lower() not in (k.lower() for k in merged):
                        merged.append(r)
                if merged:
                    current["addresses"] = merged[:MAX_ADDRESSES]

        with _cache_lock:
            _update_providers_cfg(attach)
    if not found.get("key"):
        return
    from openprogram.models.listing.manage import add_api_key
    try:
        add_api_key(provider_id, found["key"], label="Paired computer", validate=False)
    except Exception:  # noqa: BLE001 - the key is added by hand then
        _log.warning("the paired computer's credential was not added to %s", provider_id, exc_info=True)


def renewed(old: str, new: str, routes: list[str]) -> None:
    """A paired computer's device credential was replaced and the old one ends: the remotes ``added`` with it
    get the new one. One just paired at ``routes`` gives it also to the remotes at these addresses that have no
    key, or the credential of a pairing that is gone: that computer was removed and added again."""
    from openprogram.host.machines import list_machines, peer, proof
    from openprogram.models.auth.store import get_store
    from openprogram.models.listing.manage import replace
    from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg
    held = {row for machine in list_machines() for row in peer.rows_of(machine)}
    sorted_routes = sort_routes_lan_first(routes)
    at = {r.lower() for r in sorted_routes}
    for pid, pcfg in remotes().items():
        here = not at.isdisjoint(address.lower() for address in addresses(pcfg))
        if here and sorted_routes:
            def sync_routes(cfg: dict[str, Any], _pid: str = pid) -> None:
                cur = cfg.get(_pid)
                if not is_remote(cur):
                    return
                own = root(str(cur.get("base_url") or "")).lower()
                kept = [root(str(a)) for a in (cur.get("addresses") or []) if root(str(a))]
                for r in sorted_routes:
                    if r.lower() != own and r.lower() not in (k.lower() for k in kept):
                        kept.append(r)
                if kept:
                    cur["addresses"] = kept[:MAX_ADDRESSES]
            with _cache_lock:
                _update_providers_cfg(sync_routes)
        if here and not key_of(pid):
            added(pid, {"key": new})
        for cred in get_store().get(pid).credentials:
            key = cred.payload.auth_value if cred.kind == "api_key" else ""
            row = proof.row_of(key or "")
            if key and (key == old or (here and row and row not in held and key != new)):
                replace(pid, cred.id, new, validate=False)


# Models (magpie remote_magpie.go)

def fetch_models(provider_id: str, timeout: float = 15.0) -> Any:
    """The remote's enabled models as model-list rows (``fetchers``), each on
    the API its provider speaks there, priced as it is there; ``{"error"}``
    when it can't be read or is this OpenProgram itself."""
    pcfg = remotes().get(provider_id)
    if pcfg is None:
        return {"error": tr(f"{provider_id} is no remote OpenProgram", f"{provider_id} 不是另一台电脑上的 OpenProgram")}
    # one left out as this OpenProgram is asked all the same: a list from
    # another takes the record away (magpie ``noteSelf``)
    try:
        data, at = ask_json(provider_id, "GET", MODELS_PATH, wait=timeout, max_bytes=16 << 20, pcfg=pcfg)
    except RemoteError as exc:
        return {"error": said(exc)}
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {"error": tr(f"{name(provider_id, pcfg)} answered its models in a form OpenProgram doesn't read",
                            f"{name(provider_id, pcfg)} 返回的模型不是 OpenProgram 可以读取的格式")}
    lister = next((m["via"][-1] for m in items if isinstance(m, dict) and isinstance(m.get("via"), list)
                   and m["via"]), "")
    if lister:
        is_self = lister == self_id()
    else:
        # an empty list names no lister: the address is asked to prove
        # itself, as magpie's probe asks a magpie (self_proof.py)
        is_self = detect(at) == "self"
    note_self(provider_id, at, is_self)
    _note_reached(provider_id, pcfg, at)
    if is_self and not pcfg.get("keep_self"):
        return {"error": tr(ERR_SELF, ERR_SELF_ZH)}
    if not is_self and isinstance(data, dict) and data.get("mcp_hub"):
        _hub_found(provider_id, pcfg)
    scope = model_scope(pcfg)
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("id") or loops(item.get("via")):
            continue
        row = _row(item, at)
        if scope == "local" and not row.get("remote_local"):
            continue
        rows.append(row)
    return rows


def _row(item: dict[str, Any], at: str) -> dict[str, Any]:
    from openprogram.models.providers.catalog.local import is_local_provider
    api = wire(str(item.get("api") or ""))
    orig_id = str(item["id"])
    orig_provider, _, orig_model_id = orig_id.partition("/")
    if "local" in item:
        is_local = bool(item.get("local"))
    else:
        is_local = is_local_provider(orig_provider)
    raw_creds = item.get("credentials")
    creds: list[dict[str, Any]] = []
    if isinstance(raw_creds, list):
        for c in raw_creds:
            if isinstance(c, dict) and c.get("id"):
                creds.append({
                    "id": str(c["id"]),
                    "label": str(c.get("label") or c["id"]),
                    "email": str(c.get("email") or ""),
                    "key_tail": str(c.get("key_tail") or ""),
                    "usable": bool(c.get("usable", True)),
                })
    row: dict[str, Any] = {
        "id": orig_id,
        "name": str(item.get("name") or item["id"]),
        "api": api,
        "base_url": base_for(at, api),
        "remote_via": [str(v) for v in item.get("via") or []],
        "remote_local": is_local,
        "remote_provider": orig_provider,
        "remote_provider_label": str(item.get("provider_label") or orig_provider),
        "remote_model_id": orig_model_id or orig_id,
        "remote_credentials": creds,
        "remote_credential_strategy": str(item.get("credential_strategy") or "in_order"),
    }
    for key in ("context_window", "max_tokens", "thinking_levels", "default_thinking_level"):
        if item.get(key):
            row[key] = item[key]
    if item.get("reasoning"):
        row["reasoning"] = True
    if "image" in (item.get("input") or []):
        row["vision"] = True
    price = item.get("price")
    if isinstance(price, dict) and price.get("input") is not None and price.get("output") is not None:
        # what it costs there is its list price here (magpie ``remotePrice``)
        row["input_cost"], row["output_cost"] = float(price["input"]), float(price["output"])
        row["cache_read_cost"] = float(price.get("cache_read") or 0)
        row["cache_write_cost"] = float(price.get("cache_write") or 0)
    return row


def _note_reached(pid: str, pcfg: dict[str, Any], at: str) -> None:
    """Send the models to the address that answered (magpie's failover)."""
    if not at or root(str(pcfg.get("reached") or "")) == at:
        return
    from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg

    def note(cfg: dict[str, Any]) -> None:
        current = cfg.get(pid)
        if is_remote(current):
            current["reached"] = at
    with _cache_lock:
        _update_providers_cfg(note)


# The remote's switches

def set_options(pid: str, *, keep_self: Optional[bool] = None, library: Optional[bool] = None,
                connect_agents: Optional[bool] = None, mcp: Optional[bool] = None,
                other: Optional[list[str]] = None, model_scope: Optional[str] = None) -> dict[str, Any]:
    """Set a remote's switches: keep it though it is this OpenProgram (magpie
    ``SetKeepSelf``), take in its Library (``BorrowedOn``), connect the agents
    it has connected (``SetConnectAgents``), give its MCP hub a server here
    (``SetRemoteMCP``), its other addresses, and its ``model_scope``."""
    if model_scope is not None and model_scope not in MODEL_SCOPES:
        return {"ok": False, "error": tr("model_scope must be local, smart, or all", "model_scope 必须是 local、smart 或 all")}
    if other is not None:
        if len(other) > MAX_ADDRESSES:
            return {"ok": False, "error": tr(f"at most {MAX_ADDRESSES} other addresses", f"最多 {MAX_ADDRESSES} 个其他地址")}
        for address in other:
            why = check_address(address)
            if why:
                return {"ok": False, "error": why}
    from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg

    def change(cfg: dict[str, Any]) -> dict[str, Any]:
        current = cfg.get(pid)
        if not is_remote(current):
            return {"ok": False, "error": tr(f"{pid} is no remote OpenProgram", f"{pid} 不是另一台电脑上的 OpenProgram")}
        for key, value in (("keep_self", keep_self), ("library", library), ("connect_agents", connect_agents),
                           ("mcp", mcp)):
            if value is not None:
                current[key] = bool(value)
        if model_scope is not None:
            current["model_scope"] = model_scope
        if mcp is not None:
            # offered once each time it is switched on (magpie ``BridgesOffered``)
            current.pop("mcp_offered", None)
        if other is not None:
            own = root(str(current.get("base_url") or "")).lower()
            kept: list[str] = []
            for address in other:
                found = root(address)
                if found and found.lower() != own and found.lower() not in (k.lower() for k in kept):
                    kept.append(found)
            current["addresses"] = kept
        return {"ok": True}
    with _cache_lock:
        result = _update_providers_cfg(change)
    if result.get("ok") and connect_agents:
        _picks.update(at=0.0)
        _followed.update(at=float("-inf"))
    if result.get("ok") and mcp is not None:
        if mcp:
            # asked at once whether it serves its hub (magpie ``AskRemoteHub``)
            _lists.pop(pid, None)
        sync_hubs(force=True)
    return result


def status(pid: str) -> dict[str, Any]:
    """A remote as its settings read it."""
    pcfg = remotes().get(pid)
    if pcfg is None:
        return {"ok": False, "error": tr(f"{pid} is no remote OpenProgram", f"{pid} 不是另一台电脑上的 OpenProgram")}
    return {"ok": True, "id": pid, "name": name(pid, pcfg), "addresses": addresses(pcfg),
            "reached": reached(pcfg), "self": self_answered(pid, pcfg), "keep_self": bool(pcfg.get("keep_self")),
            "library": bool(pcfg.get("library")), "library_note": library_note(pid),
            "connect_agents": bool(pcfg.get("connect_agents")), "mcp": bool(pcfg.get("mcp")),
            "mcp_server": hub_name(pid) if pcfg.get("mcp_offered") and pcfg.get("mcp") else "",
            "model_scope": model_scope(pcfg), "machine_id": str(pcfg.get("machine_id") or ""),
            "following": following(pid), "quotas": cards(pid)}


def provider_for_machine(machine_id: str, routes: Optional[list[str]] = None) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """Find an existing remote OpenProgram provider linked to ``machine_id`` (by
    stored ``machine_id`` or matching route)."""
    mid = str(machine_id or "").strip()
    if not mid:
        return None, None
    all_remotes = remotes()
    for pid, pcfg in all_remotes.items():
        if str(pcfg.get("machine_id") or "").strip() == mid:
            return pid, pcfg
    if routes is None:
        try:
            from openprogram.host.machines import get_machine, peer
            machine = get_machine(mid)
            routes = peer.routes_of(machine.connection.settings) if peer.is_paired(machine) else []
        except Exception:  # noqa: BLE001
            routes = []
    want = {root(r).lower() for r in (routes or []) if root(r)}
    if want:
        for pid, pcfg in all_remotes.items():
            if not want.isdisjoint(a.lower() for a in addresses(pcfg)):
                return pid, pcfg
    return None, None


def paired_computers() -> list[dict[str, Any]]:
    """Enabled paired OpenProgram computers eligible to serve models here."""
    try:
        from openprogram.host.machines import list_machines, peer
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    for machine in list_machines():
        if not peer.is_paired(machine) or machine.enabled is False:
            continue
        routes, token = peer.credential(machine)
        ordered = sort_routes_lan_first(routes)
        if not ordered or not token:
            continue
        pid, pcfg = provider_for_machine(machine.id, ordered)
        st = getattr(getattr(machine, "status", None), "state", "")
        out.append({
            "machine_id": machine.id,
            "label": machine.name,
            "address": ordered[0],
            "online": st == "connected",
            "provider_id": pid,
            "enabled": bool((pcfg or {}).get("enabled")),
            "model_scope": model_scope(pcfg) if pcfg else "smart",
        })
    return out


def connect_paired_machine(machine_id: str, *, scope: Optional[str] = None) -> dict[str, Any]:
    """One-click connect a paired OpenProgram computer as a model provider.

    Creates (or re-enables) a ``kind: "openprogram"`` provider linked to
    ``machine_id`` with its LAN-first routes, stores its paired device
    credential, and fetches its models immediately.
    """
    chosen_scope = (scope or "").strip().lower() if scope is not None else ""
    if chosen_scope and chosen_scope not in MODEL_SCOPES:
        return {"ok": False, "error": tr("model_scope must be local, smart, or all", "model_scope 必须是 local、smart 或 all")}
    try:
        from openprogram.host.machines import get_machine, peer
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    machine = get_machine(str(machine_id or "").strip())
    if not peer.is_paired(machine):
        return {"ok": False, "error": tr("paired computer not found", "未找到已配对的电脑")}
    if machine.enabled is False:
        return {"ok": False, "error": tr("that computer is switched off in Devices", "这台电脑已在“设备”中关闭")}
    routes, token = peer.credential(machine)
    ordered = sort_routes_lan_first(routes)
    if not ordered or not token:
        return {"ok": False, "error": tr("that computer has no paired address or credential", "这台电脑缺少配对地址或凭据")}

    from openprogram.models.providers.settings import storage as provider_storage
    from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg

    existing_pid, _existing_cfg = provider_for_machine(machine.id, ordered)
    created = existing_pid is None

    if existing_pid is not None:
        pid = existing_pid
        def update_existing(cfg: dict[str, Any]) -> None:
            cur = cfg.get(pid)
            if not is_remote(cur):
                return
            cur["enabled"] = True
            cur["machine_id"] = machine.id
            if chosen_scope:
                cur["model_scope"] = chosen_scope
            elif not cur.get("model_scope"):
                cur["model_scope"] = "smart"
            own = root(str(cur.get("base_url") or "")).lower()
            kept = [root(str(a)) for a in (cur.get("addresses") or []) if root(str(a))]
            for r in ordered:
                if r.lower() != own and r.lower() not in (k.lower() for k in kept):
                    kept.append(r)
            if kept:
                cur["addresses"] = kept[:MAX_ADDRESSES]
        with _cache_lock:
            _update_providers_cfg(update_existing)
        if not key_of(pid):
            added(pid, {"key": token})
    else:
        default_scope = chosen_scope or "smart"
        def create_remote(cfg: dict[str, Any]) -> str:
            base_slug = provider_storage._slugify(machine.name) or provider_storage._slugify(machine.id) or "remote-computer"
            cand = base_slug
            n = 2
            while provider_storage._id_taken(cand, cfg):
                cand = f"{base_slug}-{n}"
                n += 1
            cfg[cand] = {
                "enabled": True,
                "source": "custom",
                "kind": KIND,
                "local": False,
                "api": "openai-completions",
                "label": machine.name,
                "base_url": gateway_base(ordered[0]),
                "addresses": ordered[1 : MAX_ADDRESSES + 1],
                "machine_id": machine.id,
                "model_scope": default_scope,
                "models": [],
            }
            return cand
        with _cache_lock:
            pid = _update_providers_cfg(create_remote)
        added(pid, {"key": token})

    from openprogram.models.listing.fetchers import fetch_models_remote
    fetch_res = fetch_models_remote(pid)
    pcfg = remotes().get(pid) or {}
    out: dict[str, Any] = {
        "ok": True,
        "id": pid,
        "label": name(pid, pcfg),
        "created": created,
        "machine_id": machine.id,
        "model_scope": model_scope(pcfg),
        "fetched": int(fetch_res.get("fetched") or 0),
        "added": int(fetch_res.get("added") or 0),
    }
    if fetch_res.get("error"):
        out["fetch_error"] = fetch_res["error"]
    return out


# Agents' picks (magpie remote_agent_models.go)

_picks: dict[str, Any] = {"at": 0.0, "picks": []}
_picks_lock = threading.Lock()


def _picked() -> list[str]:
    """The remotes whose agents' picks are followed (magpie ``pickedMagpies``)."""
    return [pid for pid, pcfg in remotes().items() if _in_use(pid, pcfg) and key_of(pid)]


def has_picked() -> bool:
    return bool(_picked())


def agent_picks(fresh: float = PICKS_EVERY) -> list[tuple[str, dict[str, dict[str, str]]]]:
    """Each remote's agents' model picks, ``(provider id, {agent: {field: ref}})``,
    in the order they were added, asked again when older than ``fresh`` (0:
    always); one that can't tell is left out (magpie ``RemoteAgentPicks``)."""
    ids = _picked()
    if not ids:
        return []
    with _picks_lock:
        if fresh > 0 and _picks["at"] and time.monotonic() - _picks["at"] < fresh:
            return list(_picks["picks"])
    out = []
    for pid in ids:
        try:
            data, _at = ask_json(pid, "GET", AGENT_MODELS_PATH,
                                 missing=("the other OpenProgram doesn't tell its agents' models; "
                                          "update OpenProgram on that computer",
                                          "另一台电脑上的 OpenProgram 不提供其 Agent 使用的模型；请更新那台电脑上的 OpenProgram"))
        except RemoteError as exc:
            _log.info("the models %s's agents are on: %s", pid, exc)
            continue
        agents = data.get("agents") if isinstance(data, dict) else None
        if isinstance(agents, dict):
            out.append((pid, {str(a): {str(k): str(v) for k, v in (f or {}).items()}
                              for a, f in agents.items() if isinstance(f, dict)}))
    with _picks_lock:
        _picks.update(at=time.monotonic(), picks=out)
    return out


def pick_for(agent_id: str, key: str, picks: list[tuple[str, dict[str, dict[str, str]]]],
             served: set[str]) -> str:
    """The model here a remote's agent ``agent_id`` has its field ``key`` on:
    the first remote whose pick is served here (magpie ``remotePickFor``)."""
    for pid, agents in picks:
        ref = (agents.get(agent_id) or {}).get(key) or ""
        if ref and f"{pid}/{ref}" in served:
            return f"{pid}/{ref}"
    return ""


# Quotas (magpie remote_quotas.go)

_cards: dict[str, dict[str, Any]] = {}
_cards_lock = threading.Lock()


def _card_id(pid: str) -> str:
    """Cards are kept by the provider and its key: one read with one key is
    never shown under another (magpie ``remoteCardsID``)."""
    return pid + "\x00" + hashlib.sha256(key_of(pid).encode("utf-8")).hexdigest()[:16]


def _keep_cards(cid: str, asked: float, cards_read: Optional[list[dict[str, Any]]], error: str,
                zh: str = "") -> dict[str, Any]:
    """Keep what a read asked at ``asked`` got: a failed one keeps the cards
    read before, with its error; one older than the last kept is dropped
    (magpie ``keepRemoteCards``)."""
    with _cards_lock:
        kept = dict(_cards.get(cid) or {"at": 0.0, "cards": [], "error": ""})
        if asked < kept["at"]:
            return kept
        kept["at"] = asked
        if error:
            kept.update(error=error, error_zh=zh)
        else:
            kept["cards"] = [c for c in cards_read or [] if isinstance(c, dict) and not loops(c.get("via"))]
            kept["error"] = ""
        _cards[cid] = kept
        return kept


def _read_cards(pid: str, method: str = "GET", path: str = QUOTAS_PATH, wait: float = WAIT) -> dict[str, Any]:
    cid = _card_id(pid)
    asked = time.time()
    try:
        data, _at = ask_json(pid, method, path, wait=wait, max_bytes=4 << 20,
                             missing=("the other OpenProgram doesn't share its quotas; update OpenProgram on that computer",
                                      "另一台电脑上的 OpenProgram 不共享额度信息；请更新那台电脑上的 OpenProgram"))
    except RemoteError as exc:
        return _keep_cards(cid, asked, None, str(exc), exc.zh)
    found = data.get("data") if isinstance(data, dict) else None
    return _keep_cards(cid, asked, found if isinstance(found, list) else [], "")


def cards(pid: Optional[str] = None, *, fresh: bool = False) -> list[dict[str, Any]]:
    """Every remote's cards (or ``pid``'s), named for this computer, kept
    :data:`CARDS_FOR` unless ``fresh``. A remote that can't be asked shows
    its last cards; with none, one card says why (magpie ``RemoteCards``)."""
    out: list[dict[str, Any]] = []
    for rid, pcfg in remotes().items():
        if (pid is not None and rid != pid) or not _in_use(rid, pcfg) or not key_of(rid):
            continue
        with _cards_lock:
            kept = _cards.get(_card_id(rid))
        if kept is None or fresh or time.time() - kept["at"] >= CARDS_FOR:
            kept = _read_cards(rid)
        out.extend(_named(rid, pcfg, kept))
    return out


def _named(pid: str, pcfg: dict[str, Any], kept: dict[str, Any]) -> list[dict[str, Any]]:
    """Cards as the remote told them, named for this computer: ``Codex ·
    Studio``, ``studio/openai-codex`` (magpie ``namedRemoteCards``)."""
    remote = name(pid, pcfg)
    if not kept.get("cards"):
        return [{"provider": pid, "label": remote, "from": remote, "kind": "none", "limits": [],
                 "error": kept.get("error") or ERR_NOTHING_READ,
                 "error_zh": (kept.get("error_zh") or kept["error"]) if kept.get("error") else ERR_NOTHING_READ_ZH}]
    out = []
    for card in kept["cards"]:
        provider = str(card.get("provider") or "")
        if not provider:
            continue
        named = {**card, "provider": f"{pid}/{provider}",
                 "label": f"{card.get('label') or provider} · {remote}", "from": remote}
        if kept.get("error"):
            named.update(error=kept["error"], error_zh=kept.get("error_zh") or kept["error"])
        out.append(named)
    return out


def passed_on_cards() -> list[dict[str, Any]]:
    """The cards of each remote this OpenProgram uses, as last read from it,
    for another that uses this one: no remote is asked, so a chain of them,
    or two that are each the other's, never asks along itself (magpie
    ``passedOnCards``)."""
    out = []
    for pid, pcfg in remotes().items():
        if not _in_use(pid, pcfg):
            continue
        with _cards_lock:
            kept = _cards.get(_card_id(pid))
        for card in (kept or {}).get("cards") or []:
            named = _named(pid, pcfg, {"cards": [card]})[0]
            out.append({**named, "via": via_here(card.get("via"))})
    return out


def refresh_cards(pid: str, provider: str = "") -> list[dict[str, Any]]:
    """Have the remote read its card of ``provider`` again (every card with
    none), then keep what it now has (magpie ``refreshRemote``)."""
    path = QUOTAS_REFRESH_PATH + (f"?{urlencode({'provider': provider})}" if provider else "")
    kept = _read_cards(pid, "POST", path, REFRESH_WAIT)
    pcfg = remotes().get(pid) or {}
    return _named(pid, pcfg, kept)


# Library (magpie remote_library.go, library/borrow.go UseRemoteLibrary)

#: Takes in a remote's Library: ``(provider id, its name, the answer's body)``
#: → what was taken. The skills live above this layer
#: (``extensions/skills/remote_library.py``), which fills it as it loads.
take_library: Optional[Callable[[str, str, bytes], dict[str, Any]]] = None
#: Drops what was taken in of a remote no longer read (its id).
drop_library: Optional[Callable[[str], None]] = None

_notes: dict[str, tuple[str, str]] = {}  # in English and in Chinese
_tags: dict[str, str] = {}


def library_note(pid: str) -> str:
    """What the last read of the remote's Library said went wrong; ``""`` when
    it went well (magpie ``BorrowNote``)."""
    return tr(*_notes.get(pid, ("", "")))


def library(pid: str, tag: str = "") -> tuple[Optional[bytes], str, str]:
    """The body of the remote's Library, its name and the answer's ETag; a
    ``None`` body when it is still what ``tag`` names (magpie ``RemoteLibrary``)."""
    pcfg = remotes().get(pid)
    if pcfg is None:
        raise RemoteError(f"{pid} is no remote OpenProgram", zh=f"{pid} 不是另一台电脑上的 OpenProgram")
    body, etag, _at = ask(pid, "GET", LIBRARY_PATH, wait=LIBRARY_WAIT, max_bytes=MAX_LIBRARY, tag=tag,
                          missing=("the other OpenProgram doesn't share its Library; update OpenProgram on that computer",
                                   "另一台电脑上的 OpenProgram 不共享它的 Library；请更新那台电脑上的 OpenProgram"),
                          pcfg=pcfg)
    return body, name(pid, pcfg), etag


def use_library(pid: str) -> dict[str, Any]:
    """Read the remote's Library and take it in, unless it is what was taken
    in last (magpie ``UseRemoteLibrary``)."""
    taker = take_library
    if taker is None:
        return {"ok": False, "error": tr("skills aren't loaded in this process", "这个进程没有加载技能")}
    seen = _tags.get(pid, "")
    try:
        body, label, etag = library(pid, "" if seen.startswith("sum:") else seen)
    except RemoteError as exc:
        _notes[pid] = str(exc), exc.zh or str(exc)
        return {"ok": False, "error": said(exc)}
    if body is None:
        return {"ok": True, "unchanged": True}
    now = etag or "sum:" + hashlib.sha256(body).hexdigest()[:32]
    if now == seen:
        return {"ok": True, "unchanged": True}
    try:
        result = taker(pid, label, body)
    except (OSError, ValueError) as exc:
        _tags.pop(pid, None)
        _notes[pid] = (f"the other OpenProgram's Library isn't readable: {exc}",
                       f"无法读取另一台电脑上 OpenProgram 的 Library：{chinese_of(exc) or exc}")
        return {"ok": False, "error": library_note(pid)}
    _tags[pid] = now
    notes = (("kept as yours: ", "保留你自己的：", result.get("kept")),
             ("left out, this computer cannot store a name in them: ", "未加入，因为这台电脑不能存储其中的名称：", result.get("left_out")),
             ("not offered until you trust them on the Skills page: ", "在技能页信任后才会提供：", result.get("held")))
    _notes[pid] = ("; ".join(en + ", ".join(names) for en, _zh, names in notes if names),
                   "；".join(zh + "、".join(names) for _en, zh, names in notes if names))
    return {"ok": True, **result}


# Following its list (magpie remote_follow.go)

class _NotWaited(Exception):
    """A remote that answered its list at once: one from before
    :data:`LIST_WAIT_HEADER`, or behind a proxy that dropped it (magpie
    ``errListNotWaited``)."""


def tag_named(if_none_match: str, tag: str) -> bool:
    """Whether an ``If-None-Match`` value names ``tag``, weak or strong (RFC
    9110's weak comparison), or is ``*`` (magpie ``tagNamed``): a proxy that
    compresses the list makes its tag weak."""
    want = tag[2:] if tag.startswith("W/") else tag
    for one in str(if_none_match or "").split(","):
        one = one.strip()
        if one == "*" or (one and (one[2:] if one.startswith("W/") else one) == want):
            return True
    return False


def wait_list(pid: str, pcfg: dict[str, Any], tag: str) -> str:
    """Ask the remote's list to be answered once it differs from the one
    ``tag`` names, and the tag of the list it has now (magpie
    ``waitRemoteList``). Raises :class:`RemoteError`, or :class:`_NotWaited`
    for one that doesn't wait."""
    extra = {LIST_WAIT_HEADER: str(LIST_WAIT_ASK)}
    if tag:
        extra["If-None-Match"] = tag
    asked = time.monotonic()
    status, body, got, _at = _send(pid, "GET", MODELS_PATH, wait=LIST_WAIT_ASK + 20.0, max_bytes=16 << 20,
                                   extra=extra, pcfg=pcfg)
    quick = time.monotonic() - asked < FOLLOW_QUICK
    if status == 304:
        # a 304 at once that doesn't say it waited is a list not waited for
        if not got.get(LIST_WAIT_HEADER.lower()) and quick:
            raise _NotWaited()
        return tag
    refused = _refusal(pid, pcfg, status, body, ERR_OLD)
    if refused is not None:
        raise refused
    now = got.get("etag", "")
    if not now:
        raise _NotWaited()
    if tag and tag_named(tag, now):
        # the list it has, answered at once: a wait not held (a proxy that
        # made the tags weak); asked again it would be each second
        if quick:
            raise _NotWaited()
        return tag
    return now


#: Each remote's follower: ``(what it asks with, its stop, its thread)``.
_followers: dict[str, tuple[str, threading.Event, threading.Thread]] = {}
_followers_lock = threading.Lock()
#: How many times each remote's list was read again because it changed (tests, status).
followed_reads: dict[str, int] = {}


def _follow_key(pid: str, pcfg: dict[str, Any]) -> str:
    """A follower starts again when what it asks with changes: its
    addresses or its key (magpie ``followKey``)."""
    return "\x00".join([pid, *addresses(pcfg), hashlib.sha256(key_of(pid).encode("utf-8")).hexdigest()])


def following(pid: str) -> bool:
    with _followers_lock:
        found = _followers.get(pid)
    return bool(found) and found[2].is_alive()


def follow_list(pid: str, stop: threading.Event) -> None:
    """Wait at the remote's list for its change, and read it again each time
    it changed, until ``stop`` (magpie ``followList``). The list it has first
    is read once too: it may have changed since."""
    from openprogram.models.listing.fetchers import fetch_models_remote
    tag = ""
    fail_wait = FOLLOW_FAIL_WAIT
    while not stop.is_set():
        asked = time.monotonic()
        pcfg = remotes().get(pid)
        if pcfg is None or not _in_use(pid, pcfg):
            return
        try:
            now = wait_list(pid, pcfg, tag)
        except _NotWaited:
            _log.info("%s: its OpenProgram doesn't wait for its list to change; read on its schedule", pid)
            tag = ""
            if stop.wait(FOLLOW_OLD_AGAIN):
                return
            continue
        except RemoteError:
            if stop.wait(fail_wait):
                return
            fail_wait = min(fail_wait * 2, FOLLOW_FAIL_MOST)
            continue
        if stop.is_set():
            return
        fail_wait = FOLLOW_FAIL_WAIT
        if now != tag:
            result = fetch_models_remote(pid)
            if isinstance(result, dict) and result.get("error"):
                # the tag isn't kept, so the next answer reads it again
                _log.info("%s: its list changed there, and reading it failed: %s", pid, result["error"])
                if stop.wait(fail_wait):
                    return
                continue
            if tag:
                _log.info("%s: its list changed there, read again", pid)
            followed_reads[pid] = followed_reads.get(pid, 0) + 1
            _lists[pid] = time.monotonic()
            tag = now
        gap = FOLLOW_GAP - (time.monotonic() - asked)
        if gap > 0 and stop.wait(gap):
            return


def keep_followed() -> None:
    """Follow the list of each remote in use, and stop following one no longer
    in use or asked with something else now (magpie ``KeepRemoteListsFollowed``)."""
    want = {pid: _follow_key(pid, pcfg) for pid, pcfg in remotes().items()
            if _in_use(pid, pcfg) and key_of(pid)}
    with _followers_lock:
        for pid, (key, stop, thread) in list(_followers.items()):
            if want.get(pid) != key or not thread.is_alive():
                stop.set()
                _followers.pop(pid)
        for pid, key in want.items():
            if pid in _followers:
                continue
            stop = threading.Event()
            thread = threading.Thread(target=follow_list, args=(pid, stop), name=f"remote-list-{pid}", daemon=True)
            _followers[pid] = (key, stop, thread)
            thread.start()


def stop_following() -> None:
    with _followers_lock:
        for _key, stop, _thread in _followers.values():
            stop.set()
        _followers.clear()


# Its MCP hub (magpie remote_hub.go, library/bridge_mcp.go)

#: Brings OpenProgram's MCP page in line with the servers the remotes' hubs
#: are given here (``{provider id: {"name", "url", "headers"}}``). The MCP
#: client lives above this layer (``extensions/mcp/remote_hub.py``), which
#: fills it as the Worker loads.
sync_hub: Optional[Callable[[dict[str, dict[str, Any]]], None]] = None
_hubs_told: list[Any] = [None]


def hub_name(pid: str) -> str:
    """The server a remote's hub is given in the MCP page: named for its provider."""
    return pid


def hub_url(at: str) -> str:
    from .mcp import hub as mcp_hub
    return root(at) + mcp_hub.path()


def hub_of(url: str) -> str:
    """The remote whose hub ``url`` is, or ``""``: a server of the MCP page
    at another OpenProgram's hub is that remote's, never this hub reaching
    itself (``mcp_hub.servers``)."""
    from .mcp import hub as mcp_hub
    text = str(url or "").rstrip("/")
    for pid, pcfg in remotes().items():
        for at in addresses(pcfg):
            if text.lower() == (at + mcp_hub.path()).lower() and not self_answered(pid, pcfg):
                return pid
    return ""


def wanted_hubs() -> dict[str, dict[str, Any]]:
    """The servers the remotes' hubs are given here: each switched on whose
    hub said it has servers to give, not this OpenProgram itself, with a key
    (magpie ``RemoteHubs``, ``adoptBridge``). A remote turned off keeps its."""
    from .mcp import hub as mcp_hub
    out: dict[str, dict[str, Any]] = {}
    for pid, pcfg in remotes().items():
        key = key_of(pid)
        at = reached(pcfg)
        if not (pcfg.get("mcp") and pcfg.get("mcp_offered")) or not key or not at or self_answered(pid, pcfg):
            continue
        # a router asks another's with its name, and is given none of the
        # remotes' hubs back (magpie ``RouterHeader``, ``FromRouter``)
        out[pid] = {"name": hub_name(pid), "url": hub_url(at),
                    "headers": {"Authorization": f"Bearer {key}", mcp_hub.ROUTER_HEADER: mcp_hub.self_id()}}
    return out


def sync_hubs(*, force: bool = False) -> None:
    """Tell the MCP page the servers the remotes' hubs are given, when they
    changed since last told."""
    syncer = sync_hub
    if syncer is None:
        return
    want = wanted_hubs()
    if not force and _hubs_told[0] == want:
        return
    try:
        syncer(want)
    except Exception:  # noqa: BLE001 - told again on the next round
        _log.warning("the remotes' MCP hubs weren't given to OpenProgram's MCP page", exc_info=True)
        return
    _hubs_told[0] = want


def _hub_found(pid: str, pcfg: dict[str, Any]) -> None:
    """The remote, its models just listed, has servers at its hub: one is
    given here once, its switch on (magpie ``noteRemoteHub``)."""
    if not pcfg.get("mcp") or pcfg.get("mcp_offered"):
        return
    from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg

    def offered(cfg: dict[str, Any]) -> None:
        current = cfg.get(pid)
        if is_remote(current) and current.get("mcp"):
            current["mcp_offered"] = True
    with _cache_lock:
        _update_providers_cfg(offered)
    sync_hubs(force=True)


# Kept in step, from the gateway agents' keeper (agents/lifecycle.py)

_lists: dict[str, float] = {}
_library_at: dict[str, float] = {}
_followed: dict[str, float] = {"at": float("-inf")}
_busy = threading.Lock()


def keep_due(now: Optional[float] = None) -> bool:
    """Start, on a thread of its own, what is due of the remotes: each list
    read again every :data:`LIST_EVERY`, each Library taken in every
    :data:`LIBRARY_EVERY`, the agents' picks followed every
    :data:`PICKS_EVERY`. Whether there is any: nothing is asked while no
    remote is here."""
    every = remotes()
    if not every and not _lists and not _library_at:
        if _followers:
            stop_following()
        return False
    keep_followed()
    if _busy.acquire(blocking=False):
        threading.Thread(target=_keep, args=(every, now), name="remote-openprogram", daemon=True).start()
    return True


def _keep(every: dict[str, dict[str, Any]], now: Optional[float]) -> None:
    try:
        keep_once(every, now)
    except Exception:  # noqa: BLE001 - logged, tried again next round
        _log.exception("keeping the remote OpenPrograms in step failed")
    finally:
        _busy.release()


def keep_once(every: Optional[dict[str, dict[str, Any]]] = None, now: Optional[float] = None) -> None:
    every = remotes() if every is None else every
    now = time.monotonic() if now is None else now
    for pid, pcfg in every.items():
        if not _in_use(pid, pcfg) or not key_of(pid):
            continue
        if now - _lists.get(pid, float("-inf")) >= LIST_EVERY:
            _lists[pid] = now
            from openprogram.models.listing.fetchers import fetch_models_remote
            result = fetch_models_remote(pid)
            if result.get("error"):
                _log.info("%s: its models: %s", pid, result["error"])
        if pcfg.get("library") and now - _library_at.get(pid, float("-inf")) >= LIBRARY_EVERY:
            _library_at[pid] = now
            result = use_library(pid)
            if not result.get("ok"):
                _log.info("%s: its Library: %s", pid, result.get("error"))
    for pid in list(_library_at):
        pcfg = every.get(pid)
        if pcfg is None or not pcfg.get("library") or not _in_use(pid, pcfg):
            _library_at.pop(pid, None)
            _tags.pop(pid, None)
            if drop_library is not None:
                drop_library(pid)
    for pid in list(_lists):
        if pid not in every:
            _lists.pop(pid, None)
    if has_picked() and now - _followed["at"] >= PICKS_EVERY:
        _followed["at"] = now
        from .agents import remote_picks
        remote_picks.follow()
    sync_hubs()


def forget() -> None:
    """Forget what is kept in memory (tests)."""
    with _picks_lock:
        _picks.update(at=0.0, picks=[])
    with _cards_lock:
        _cards.clear()
    _notes.clear()
    _tags.clear()
    _lists.clear()
    _library_at.clear()
    _followed["at"] = float("-inf")
    stop_following()
    followed_reads.clear()
    with _last_lock:
        _last.clear()
    _hubs_told[0] = None
