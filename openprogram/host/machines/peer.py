"""Another OpenProgram: a machine reached through its own Worker.

The connection method ``openprogram`` holds where the other computer's
Worker answers and the device credential it gave this computer when the two
were paired. Its conversations, files and accounts stay there; this computer
lists them and forwards what is done to them
(``openprogram.interfaces.server.remote_machines``), and ``computer_use``
forwards its calls there whole, to run on that computer
(``computer_use/providers/paired.py``).

A pairing link is what the other computer's Settings → Devices → Add device shows:
``http://192.168.1.20:18100/#pair=<code>``, with ``&via=<origin>`` once for
each other address it answers at (its public ts.net address, say). The first
address that answers redeems the code, and every address is kept: each
connection tries them in order, so a laptop that leaves the home network
reaches the same computer at that address.

One computer is one entry here and one row in that computer's list. Pairing
again renews both (``pair_link``), removing it ends both (``leave``), and a
credential goes only to an address that is not known to be another
computer's (``proof``). The permanent id a computer names is only what it
says: an entry is renewed or merged once the computer has also proved that it
gave the entry's credential.

A computer in the list of the owner's own devices needs no link
(``host/my_devices/join.py``).

Design: docs/reference/design/integrations/remote-openprogram.html
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from openprogram.host._platform.language import Both
from openprogram.host.machines import here
from openprogram.host.machines.kinds import Kind, KindError, register

_log = logging.getLogger(__name__)

#: Seconds one local/LAN address may take to answer before the next is tried.
TIMEOUT_SECONDS = 6.0
#: Seconds one remote/public address (e.g. ``*.ts.net``) may take to answer before the next is tried.
REMOTE_TIMEOUT_SECONDS = 12.0
#: Seconds removing a computer waits for it in all.
LEAVE_SECONDS = 6.0
#: The connection method of a paired OpenProgram.
METHOD = "openprogram"


class PairingError(ValueError):
    """A link that is not a pairing link, or a code no address accepted."""


@dataclass(frozen=True)
class PairingLink:
    routes: tuple[str, ...]
    code: str


def _origin(text: str) -> str:
    parts = urlsplit(str(text or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


def parse_link(link: str) -> PairingLink:
    """The addresses and the code in a pairing link."""
    text = str(link or "").strip()
    first = _origin(text)
    fragment = urlsplit(text).fragment
    params = parse_qs(fragment, keep_blank_values=False)
    code = (params.get("pair") or [""])[0].strip()
    if not first or not code:
        raise PairingError(Both("Paste the whole link the other computer shows in Settings → Devices → Add device.",
                                "请粘贴另一台电脑在“设置 → 设备 → 添加设备”中显示的完整链接。"))
    routes = [first]
    for extra in params.get("via") or []:
        origin = _origin(extra)
        if origin and origin not in routes:
            routes.append(origin)
    return PairingLink(tuple(routes), code)


def build_link(routes: list[str], code: str) -> str:
    """The link another device opens: the first address, the code, then each other address."""
    first, *rest = routes
    return f"{first}/#pair={code}" + "".join(f"&via={quote(route, safe='')}" for route in rest)


def computer_name(routes: list[str]) -> str:
    """The computer's name read off its addresses, until it says its own: the first address that is a name,
    up to its first dot, without the ``openprogram-`` every tailnet name of a Worker starts with
    (``remote_access.node_name``). A numeric address is no name to cut, so it stays whole."""
    import ipaddress

    numeric = ""
    for route in routes:
        host = (urlsplit(route).hostname or "").strip("[]")
        if not host:
            continue
        try:
            ipaddress.ip_address(host)
        except ValueError:
            name = host.split(".", 1)[0].removeprefix("openprogram-")
            # A name in an address is always in small letters.
            return name[:1].upper() + name[1:]
        numeric = numeric or host
    return numeric or "OpenProgram"


def named_by_address(machine) -> bool:
    """The machine's name was read off its address, not typed by a person: its own name may replace it."""
    hosts = [(urlsplit(route).hostname or "").strip("[]").lower() for route in routes_of(machine.connection.settings)]
    name = machine.name.strip().lower()
    return any(name in (host, host.split(".", 1)[0], host.split(".", 1)[0].removeprefix("openprogram-"))
               for host in hosts if host)


def system_of(route: str, token: str) -> str:
    """The system the other computer runs, from a Worker too old to say it when it connects; "" unknown."""
    import httpx

    from openprogram.host.machines import proof

    try:
        if not proof.trusted(route, token):
            return ""
        response = httpx.get(f"{route}/api/system/features", headers={"Authorization": f"Bearer {token}"},
                             **httpx_options(route))
        return here.system_name(response.json().get("platform")) if response.status_code == 200 else ""
    except (httpx.HTTPError, ValueError, AttributeError):
        return ""


def device_label() -> str:
    """How the other computer lists this one: with the profile when it is not the usual one, as
    ``handshake.host_identity`` names it."""
    from openprogram.state.paths import get_active_profile

    name, profile = here.own_name(), get_active_profile()
    if name and profile:
        name = f"{name} ({'Dev' if profile.lower() == 'dev' else profile})"
    return f"OpenProgram on {name}" if name else "OpenProgram"


def routes_of(settings: dict) -> list[str]:
    """Every address of a connection, the main one first."""
    found = [str(settings.get("url") or "")]
    found += [str(route) for route in settings.get("routes") or []]
    seen: list[str] = []
    for route in found:
        origin = _origin(route)
        if origin and origin not in seen:
            seen.append(origin)
    return seen


def _is_self(route: str, own_port: int | None) -> bool:
    """The address is this very OpenProgram: this computer, at the port this Worker listens on.

    Another OpenProgram on this computer (a second profile) answers at another port and may be paired.
    """
    parts = urlsplit(route)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return here.is_this_computer(parts.hostname) and (own_port is None or port == own_port)


def is_local_route(route: str) -> bool:
    """True for loopback, RFC1918 LAN, Tailscale CGNAT (``100.64.0.0/10``), link-local, unspecified, or ``.local``."""
    import ipaddress

    host = (urlsplit(route).hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    v4 = getattr(addr, "ipv4_mapped", None) or addr
    is_cgnat = isinstance(v4, ipaddress.IPv4Address) and v4.packed[0] == 100 and 64 <= v4.packed[1] <= 127
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_unspecified or is_cgnat)


def _trust_env(route: str) -> bool:
    """Backwards-compatible shim: bypass HTTP proxies for local/LAN/CGNAT routes; allow them for public domains."""
    return not is_local_route(route)


def proxy_for_route(route: str) -> str | None:
    """Resolved outbound proxy URL for ``route``, or ``None`` for local/direct routes."""
    if is_local_route(route) or not _trust_env(route):
        return None
    from openprogram.host.security.http_proxy import proxy_for_url

    return proxy_for_url(route)


def httpx_options(route: str, *, timeout: Any = None) -> dict[str, Any]:
    """Keyword arguments for ``httpx`` requests to a paired peer ``route``.

    Always sets ``trust_env=False`` and passes an explicit ``proxy=...`` only when resolved via
    :func:`proxy_for_route`, avoiding urllib's ``NO_PROXY``-suppresses-system-proxy bug.
    """
    resolved_timeout = (TIMEOUT_SECONDS if is_local_route(route) else REMOTE_TIMEOUT_SECONDS) if timeout is None else timeout
    options: dict[str, Any] = {"timeout": resolved_timeout, "trust_env": False}
    proxy = proxy_for_route(route)
    if proxy:
        options["proxy"] = proxy
    return options


def _allows_direct_fallback() -> bool:
    """True when an ambient/system proxy failure may fall back to direct once.

    Never overrides an explicit ``OPENPROGRAM_PROXY_URL`` or configured ``security.outbound_url.policy_proxy``.
    """
    from openprogram.host.security import http_proxy

    if http_proxy.has_explicit_override():
        return False
    try:
        from openprogram.state.user import config as user_config

        security = (user_config.read_config() or {}).get("security")
        if isinstance(security, dict):
            outbound = security.get("outbound_url")
            if isinstance(outbound, dict) and outbound.get("policy_proxy"):
                return False
    except Exception:
        _log.debug("policy proxy lookup skipped", exc_info=True)
    return True


def _iter_exceptions(exc: BaseException):
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
        for arg in getattr(cur, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)


def _is_ssl_error(exc: BaseException) -> bool:
    import ssl

    for err in _iter_exceptions(exc):
        if isinstance(err, ssl.SSLError):
            return True
    lowered = str(exc).lower()
    return any(token in lowered for token in ("ssl:", "unexpected_eof", "tls", "certificate_verify_failed"))


def _is_dns_error(exc: BaseException) -> bool:
    import socket

    for err in _iter_exceptions(exc):
        if isinstance(err, socket.gaierror):
            return True
    lowered = str(exc).lower()
    return any(
        token in lowered
        for token in (
            "nodename nor servname",
            "name or service not known",
            "getaddrinfo failed",
            "temporary failure in name resolution",
            "no address associated with hostname",
        )
    )


def _is_proxy_connect_error(exc: BaseException, *, proxied: bool) -> bool:
    """True when a proxied request failed at the proxy hop before dispatching the request body."""
    import httpx

    if not proxied:
        return False
    if isinstance(exc, httpx.ProxyError):
        return True
    if isinstance(exc, httpx.ConnectError):
        if _is_ssl_error(exc):
            return False
        for err in _iter_exceptions(exc):
            if isinstance(err, (ConnectionRefusedError, PermissionError)):
                return True
        lowered = str(exc).lower()
        return any(token in lowered for token in ("connection refused", "econnrefused", "proxy", "socks"))
    return False


def _describe_pair_failure(route: str, exc: BaseException, *, proxied: bool, proxy_failed: bool = False) -> Both:
    """Actionable bilingual failure diagnostic for ``redeem()`` without leaking pairing codes or raw error text."""
    import httpx

    kind = exc.__class__.__name__
    host = (urlsplit(route).hostname or "").strip().lower().rstrip(".")
    is_tsnet = host.endswith(".ts.net")

    if isinstance(exc, httpx.ProxyError) or (proxied and _is_proxy_connect_error(exc, proxied=True)):
        return Both(
            f"{route} could not be reached through the configured proxy ({kind}). "
            "Check your proxy or VPN settings, or try Same Wi-Fi",
            f"无法通过当前代理访问 {route}（{kind}）。请检查代理或 VPN 设置，或改用“同一 Wi-Fi”",
        )

    if _is_dns_error(exc):
        if is_tsnet:
            return Both(
                f"{route} could not be resolved (DNS error). Check that OpenProgram and Anywhere are running "
                "on the other computer, and that your network or proxy/VPN can resolve *.ts.net (or try Same Wi-Fi)",
                f"无法解析 {route}（DNS 错误）。请确认另一台电脑上的 OpenProgram 和“任何地方”正在运行，"
                "且当前网络或代理/VPN 可以解析 *.ts.net（或改用“同一 Wi-Fi”）",
            )
        return Both(
            f"{route} could not be resolved (DNS error). Check the address and that OpenProgram is running on the other computer",
            f"无法解析 {route}（DNS 错误）。请检查地址，并确认另一台电脑上的 OpenProgram 正在运行",
        )

    if is_tsnet and isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        if proxied:
            return Both(
                f"{route} did not answer ({kind}). Check that the other computer is awake with OpenProgram and "
                "Anywhere running, and that your proxy/VPN rules allow *.ts.net (or try Same Wi-Fi)",
                f"{route} 没有响应（{kind}）。请确认另一台电脑未休眠且已开启 OpenProgram 和“任何地方”，"
                "并检查代理/VPN 规则是否放行 *.ts.net（或改用“同一 Wi-Fi”）",
            )
        if proxy_failed:
            return Both(
                f"{route} did not answer via proxy or directly ({kind}). Check your proxy/VPN settings, "
                "confirm Anywhere is running on the other computer, or try Same Wi-Fi",
                f"{route} 通过代理和直连均无响应（{kind}）。请检查代理或 VPN 设置，"
                "确认另一台电脑已开启“任何地方”，或改用“同一 Wi-Fi”",
            )
        return Both(
            f"{route} did not answer ({kind}). Reaching *.ts.net may require a proxy or VPN on this network, "
            "and Anywhere must be running on the other computer (or try Same Wi-Fi)",
            f"{route} 没有响应（{kind}）。当前网络访问 *.ts.net 可能需要代理或 VPN，"
            "且另一台电脑需要开启“任何地方”（或改用“同一 Wi-Fi”）",
        )

    if proxy_failed:
        return Both(
            f"{route} did not answer via proxy or directly ({kind}). Check your proxy or VPN settings, or try Same Wi-Fi",
            f"{route} 通过代理和直连均无响应（{kind}）。请检查代理或 VPN 设置，或改用“同一 Wi-Fi”",
        )

    return Both(f"{route} did not answer ({kind})", f"{route} 没有响应（{kind}）")


def host_facts(host: Any) -> dict[str, str]:
    """What a machine entry keeps of the ``host`` the other OpenProgram names (``handshake.host_identity``):
    its permanent id, its computer's and its profile; nothing when it names none."""
    if not isinstance(host, dict) or not isinstance(host.get("id"), str) or not host["id"]:
        return {}
    name, profile = str(host.get("name") or ""), host.get("profile")
    if not isinstance(profile, str):
        # 1.16.1 names the profile only behind the computer's name: "Mac (Dev)".
        profile = name.rpartition(" (")[2][:-1] if name.endswith(")") else ""
    return {"host_id": host["id"][:64], "host_machine": str(host.get("machine") or "")[:64],
            "host_profile": profile.lower()[:64]}


def redeem(link: str, *, own_port: int | None = None) -> dict:
    """Redeem a pairing link: ``{"url", "routes", "token", "device_id"}`` from the first address that answers,
    and what the other OpenProgram says it is (``host_facts``)."""
    import httpx

    parsed = parse_link(link)
    for route in parsed.routes:
        if _is_self(route, own_port):
            raise PairingError(Both("That link is this computer's own; open it on another computer.",
                                    "这是这台电脑自己的链接，请在另一台电脑上打开它。"))
    def _post(url: str, payload: dict[str, Any], request_options: dict[str, Any]):
        return httpx.post(url, json=payload, **request_options)

    failures: list[Both] = []
    for route in parsed.routes:
        url = f"{route}/api/auth/pair"
        payload = {"code": parsed.code, "label": device_label()}
        options = httpx_options(route)
        used_proxy = bool(options.get("proxy"))
        proxy_failed = False
        # A connect timeout or proxy-connect failure occurs before the single-use code is sent.
        # Try the next address first, then retry only the final one once on connect timeout.
        attempts = 2 if route == parsed.routes[-1] else 1
        try:
            for attempt in range(attempts):
                try:
                    response = _post(url, payload, options)
                    break
                except httpx.HTTPError as exc:
                    if used_proxy and _is_proxy_connect_error(exc, proxied=True) and _allows_direct_fallback():
                        proxy_failed = True
                        used_proxy = False
                        direct_options = {key: value for key, value in options.items() if key != "proxy"}
                        response = _post(url, payload, direct_options)
                        break
                    if isinstance(exc, httpx.ConnectTimeout) and attempt + 1 < attempts:
                        continue
                    raise
        except httpx.HTTPError as exc:
            failures.append(_describe_pair_failure(route, exc, proxied=used_proxy, proxy_failed=proxy_failed))
            continue
        if response.status_code == 401:
            raise PairingError(Both("The code was used or has expired. Make a new one on the other computer.",
                                    "配对码已使用或已过期。请在另一台电脑上重新生成。"))
        if response.status_code != 200:
            failures.append(Both(f"{route} answered {response.status_code}", f"{route} 返回了 {response.status_code}"))
            continue
        body = response.json()
        rest = [item for item in parsed.routes if item != route]
        paired = {"url": route, "routes": rest, "token": str(body["token"]), "device_id": str(body["device_id"])}
        return {**paired, **host_facts(body.get("host"))}
    en_parts = [failure.rstrip(".") for failure in failures]
    zh_parts = [failure.zh.rstrip("。") for failure in failures]
    raise PairingError(Both("Could not pair with the other computer. " + ". ".join(en_parts) + ".",
                            "无法与另一台电脑配对。" + "；".join(zh_parts) + "。"))


def same_id(one, other) -> bool:
    """Both entries name the same permanent id. Two profiles have the same one when the data folder of one was
    made from the other's, so their profiles tell them apart; an entry of 1.16.1 has the id alone."""
    return (bool(one.host_id) and one.host_id == other.host_id
            and (not (one.host_machine and other.host_machine) or one.host_profile == other.host_profile))


def share_address(one, other) -> bool:
    return bool(set(routes_of(one.connection.settings)).intersection(routes_of(other.connection.settings)))


def share_name(one, other) -> bool:
    """Both have the same ts.net address. Unlike an address of the home network, that name stays with one computer."""
    from urllib.parse import urlsplit

    names = [{host for route in routes_of(machine.connection.settings)
              if (host := urlsplit(route).hostname or "").endswith(".ts.net")} for machine in (one, other)]
    return bool(names[0] & names[1])


def gave(route: str, machine) -> bool:
    """The computer at ``route`` proves that it gave the entry's credential, still accepted or not."""
    from openprogram.host.machines import proof

    return proof.prove(route, credential(machine)[1]) != proof.UNKNOWN


def _paired_before(new, route: str):
    """The entry of the OpenProgram just paired as ``new`` at ``route``: the one with its permanent id, else one
    without an id at one of its addresses.

    A key it has proved decides first. An id can be said by any computer, and an address passes from one to
    another, so the computer has to prove that it gave the entry's credential.
    Only a Worker that names no id cannot; the address decides then, unless
    the entry's computer could prove itself (it has an id, or has done so).
    """
    from openprogram.host.machines import list_machines

    known = [machine for machine in list_machines() if is_paired(machine)]
    if new.key:
        if (same := next((machine for machine in known if machine.key == new.key), None)) is not None:
            return same
        known = [machine for machine in known if not machine.key]
    likely = [machine for machine in known if same_id(machine, new)]
    likely += [machine for machine in known
               if not (machine.host_id and new.host_id) and share_address(machine, new)]
    return next((machine for machine in likely
                 if not (new.host_id or machine.host_id or machine.proves) or gave(route, machine)), None)


def pair_link(link: str, expect_host: str = "", *, name: str = "", own_port: int | None = None,
              mine: bool | None = True):
    """Redeem a pairing link and keep that computer as a machine; returns the machine.

    Pairing again with a computer already here (its pairing was revoked, its
    link was pasted twice, its address changed) renews its entry, which keeps
    its id and name, and ends the credential it had. With ``expect_host``
    another OpenProgram than that one is not kept. ``mine``: the owner counts
    it among their own devices, as far as the code says the same there; None
    when they are still to be asked.
    """
    paired = redeem(link, own_port=own_port)
    if expect_host and paired.get("host_id") != expect_host:
        end_row(paired["url"], paired["token"], paired["device_id"])
        raise PairingError(Both("Another computer answered at that address.", "在那个地址响应的是另一台电脑。"))
    return keep(paired, name=name, mine=mine)


def keep(paired: dict, *, name: str = "", key: str = "", mine: bool | None = True):
    """Keep the computer just paired (``redeem``, ``my_devices/join.py``) as a machine: its entry renewed, or a new one."""
    from openprogram.host import machines

    connection = {"kind": METHOD, "url": paired["url"], "token": paired["token"], "device_id": paired["device_id"]}
    if paired["routes"]:
        connection["routes"] = paired["routes"]
    routes = [paired["url"], *paired["routes"]]
    facts = {field: value for field, value in paired.items() if field.startswith("host_")}
    new = machines.Machine("new", "new", machines.Connection(METHOD, connection), **facts, key=key)
    with machines.pairing_lock:
        before = _paired_before(new, paired["url"])
        held = credential(before)[1]
        # In a copied data folder it is the credential of the computer it was copied from, which goes on using it.
        copied = is_copied(before)
        stale = set() if copied else rows_of(before)
        # The new credential works already; the old one can end as soon as the entry says so.
        renewed = machines.credential_replaced(held, paired["token"], routes)
        # Its address names a new one until it connects and says its own name (remote_machines/links.py).
        payload = {"name": name.strip() or (before.name if before is not None else computer_name(routes)),
                   "connection": connection}
        machine = machines.save_machine(payload if before is None else {**payload, "id": before.id})
        if held and not renewed:
            machines.owe(machine, [*machines.owed(machine), held])

        def renew(raw: dict) -> None:
            # Whether this credential's giver proves itself, and its key, is seen at the next connection.
            raw.pop("copy_of", None)
            raw.update(facts, holder=holder(), key=key, proves=bool(key), mine=mine)
            raw["stale"] = sorted({*(() if copied else raw.get("stale") or ()), *stale} - {paired["device_id"]})

        machines.change_entry(machine.id, renew)
    end_stale(machines.get_machine(machine.id), paired["url"])
    return machines.get_machine(machine.id)


def may_be_one(before, new) -> bool:
    """Two entries may be one computer, so the person is asked: one profile of one computer before and after its
    data was lost (or two user accounts there), or an entry whose id is not known, at the same address or with a
    credential that ``new`` gave."""
    if not (is_paired(before) and is_paired(new)):
        return False
    if before.host_id and new.host_id:
        return same_id(before, new) or (bool(before.host_machine) and (
            before.host_machine, before.host_profile) == (new.host_machine, new.host_profile))
    # At one address, one that could prove itself before and does not now is another computer.
    return gave(new.connection.get("url"), before) or (
        not (before.host_id or before.proves) and share_address(before, new))


def holder() -> str:
    """This computer and profile, as the holder of a credential; "" when the system names no computer."""
    from openprogram.state.paths import get_active_profile

    machine = here.hardware_id()
    return f"{machine}/{(get_active_profile() or '').lower()}" if machine else ""


def is_copied(machine) -> bool:
    """The credential was given to another computer or profile, from whose data folder this one was made: it is
    that one's to end. A folder copied from a version that did not note the holder is known only once the other
    computer says so (``copy_of``)."""
    return machine is not None and bool(
        machine.copy_of or (machine.holder and holder() and machine.holder != holder()))


def note_holder(machine) -> None:
    """Note this computer as the holder of a credential from a version that did not."""
    from openprogram.host.machines import change_entry

    if not (machine.holder or machine.copy_of) and holder():
        change_entry(machine.id, lambda raw: raw.update(holder=holder()))


def rows_of(machine) -> set[str]:
    """Every row this computer is known to have in that one's list for a machine: the one its entry names and
    the one its credential names, which differ when a merge was cut short."""
    from openprogram.host.machines import proof

    if not is_paired(machine):
        return set()
    return {str(machine.connection.get("device_id")), proof.row_of(credential(machine)[1])} - {""}


def own_row(machine) -> str:
    """The row the credential in use stands under there."""
    from openprogram.host.machines import proof

    return proof.row_of(credential(machine)[1]) or str(machine.connection.get("device_id"))


def listed_rows(route: str, token: str) -> set[str]:
    """Every row in the list of the computer at ``route``; none when it does not say."""
    import httpx

    try:
        response = httpx.get(f"{route}/api/auth/devices", headers={"Authorization": f"Bearer {token}"},
                             **httpx_options(route))
        return {str(row["id"]) for row in response.json()["devices"]} if response.status_code == 200 else set()
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return set()


def end_row(route: str, token: str, row_id: str, *, timeout: float = TIMEOUT_SECONDS) -> bool:
    """End one row in the list of the computer at ``route``. True once that computer has it no more."""
    return _delete_row(route, token, row_id, timeout) in (204, 404)


def _delete_row(route: str, token: str, row_id: str, timeout: float) -> int:
    """What the computer at ``route`` answers; 0 when it was not asked or did not answer."""
    import httpx

    from openprogram.host.machines import proof

    try:
        if not proof.trusted(route, token):
            return 0
        response = httpx.delete(f"{route}/api/auth/devices/{quote(row_id, safe='')}",
                                headers={"Authorization": f"Bearer {token}"},
                                **httpx_options(route, timeout=timeout))
    except httpx.HTTPError as exc:
        _log.info("%s did not end a pairing that was replaced: %s", route, exc.__class__.__name__)
        return 0
    return response.status_code


def end_stale(machine, route: str) -> None:
    """End the credentials a machine had before the one it has now (``stale``), signed in with that one at
    ``route``. What is not ended now is tried again at the next connection, as is one of which a copy still has
    to be renewed."""
    from openprogram.host.machines import change_entry, owed, proof

    if machine is None or not machine.stale or is_copied(machine):
        return
    token = credential(machine)[1]
    in_use = own_row(machine)
    needed = {proof.row_of(old) for old in owed(machine)}
    left = [row for row in machine.stale
            if row != in_use and (row in needed or not end_row(route, token, row))]
    done = set(machine.stale) - set(left)
    if done:
        change_entry(machine.id, lambda raw: raw.update(
            stale=[row for row in raw.get("stale") or () if row not in done]))


def renew_copies(machine) -> None:
    """Try again to renew the copies of the credentials a machine had before (``machines.owed``)."""
    from openprogram.host.machines import credential_replaced, owe, owed

    if waiting := owed(machine):
        token = credential(machine)[1]
        owe(machine, [old for old in waiting if not credential_replaced(old, token)])


def leave(machine, route: str = "") -> bool:
    """Have a computer that is about to be removed here list this one no more. ``route`` is the address in use.
    False when it was not found, so it may still do."""
    import httpx

    from openprogram.host.machines import proof

    if is_copied(machine):
        return True  # That row is another computer's; this one has none.
    routes, token = credential(machine)
    # The row in use last: with it the others are ended.
    own = own_row(machine)
    rows = [*sorted({*machine.stale, *rows_of(machine)} - {own}), own]
    until = time.monotonic() + LEAVE_SECONDS
    for address in sorted(routes, key=lambda known: known != route):
        left = until - time.monotonic()
        if not token or not own or left <= 0:
            break
        try:
            state = proof.ask(address, token, timeout=min(3.0, left))
        except httpx.HTTPError:
            continue
        if state == proof.REVOKED:
            return True
        if state == proof.PAIRED or not machine.proves:
            answers = [_delete_row(address, token, row, 3.0) for row in rows]
            # 401: it does not accept this computer's credential, so it has dropped the row itself.
            if 401 in answers or all(answer in (204, 404) for answer in answers):
                return True
    return False


def is_paired(machine) -> bool:
    """The machine is another computer's OpenProgram, reached by pairing."""
    return machine is not None and machine.method == METHOD


def credential(machine) -> tuple[list[str], str]:
    """Every address of a paired machine, the one that answered last first, and its device credential."""
    from openprogram.host.machines import secret

    if not is_paired(machine):
        return [], ""
    return routes_of(machine.connection.settings), secret(machine, "token")


def reachable(machine) -> tuple[str, str]:
    """``(route, "")`` for the first address that accepts this computer's credential, or ``("", why)``."""
    import httpx

    if not is_paired(machine):
        return "", Both("no OpenProgram connection", "不是 OpenProgram 连接")
    from openprogram.host.machines import proof

    routes, token = credential(machine)
    if not token:
        return "", Both("not paired", "尚未配对")
    revoked = Both("the other computer revoked this one; pair again", "另一台电脑已撤销这台电脑的访问权限，请重新配对")
    reasons: list[Both] = []
    for route in routes:
        try:
            state = proof.ask(route, token)
            if state == proof.PAIRED:
                return route, ""
            if state == proof.REVOKED:
                return "", revoked
            if machine.proves:
                reasons.append(Both(f"{route}: another computer", f"{route}：是另一台电脑"))
                continue
            response = httpx.get(f"{route}/api/auth/session", headers={"Authorization": f"Bearer {token}"},
                                 **httpx_options(route))
        except httpx.HTTPError as exc:
            reasons.append(Both(f"{route}: {exc.__class__.__name__}", f"{route}：{exc.__class__.__name__}"))
            continue
        if response.status_code == 204:
            return route, ""
        if response.status_code == 401:
            return "", revoked
        reasons.append(Both(f"{route}: {response.status_code}", f"{route}：{response.status_code}"))
    return "", Both("; ".join(reasons), "；".join(reason.zh for reason in reasons)) if reasons else Both("no address", "没有地址")


def _check(machine) -> tuple[bool, str]:
    route, why = reachable(machine)
    return (True, route) if route else (False, why)


def _normalize(settings: dict) -> dict:
    routes = routes_of(settings)
    if not routes:
        raise KindError(Both("openprogram: url must be http:// or https:// with a host",
                             "openprogram：url 必须以 http:// 或 https:// 开头并包含主机名"))
    out = {**settings, "url": routes[0]}
    if routes[1:]:
        out["routes"] = routes[1:]
    else:
        out.pop("routes", None)
    return out


register(Kind(
    name=METHOD, label="OpenProgram", label_zh="OpenProgram", paired=True,
    settings={
        "type": "object",
        "description": "Another computer's OpenProgram, paired from its Settings → Devices → Add device.",
        "x-zh": {"description": "另一台电脑上的 OpenProgram，在它的 设置 → 远程访问 里配对。"},
        "properties": {
            "url": {"type": "string", "title": "Address", "x-zh": {"title": "地址"},
                    "examples": ["http://192.168.1.20:18100"]},
            "routes": {"type": "array", "items": {"type": "string"}, "title": "Other addresses",
                       "x-zh": {"title": "其他地址"}},
            "device_id": {"type": "string", "title": "Device ID", "x-zh": {"title": "设备 ID"}},
            "token": {"type": "string", "secret": True, "title": "Credential", "x-zh": {"title": "凭据"}},
        },
        "required": ["url", "token"],
    },
    check=_check, normalize=_normalize,
    where=lambda settings: (routes_of(settings) or [""])[0]))


__all__ = ["METHOD", "PairingError", "PairingLink", "REMOTE_TIMEOUT_SECONDS", "TIMEOUT_SECONDS", "build_link",
           "computer_name", "credential", "device_label", "end_row", "end_stale", "gave", "holder", "host_facts",
           "httpx_options", "is_copied", "is_local_route", "is_paired", "keep", "leave", "listed_rows", "may_be_one",
           "named_by_address", "note_holder", "own_row", "pair_link", "parse_link", "proxy_for_route", "reachable",
           "redeem", "renew_copies", "routes_of", "rows_of", "same_id", "share_address", "share_name", "system_of"]
