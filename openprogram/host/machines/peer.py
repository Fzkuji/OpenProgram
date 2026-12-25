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

Design: docs/reference/design/integrations/remote-openprogram.html
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, quote, urlsplit

from openprogram.host._platform.language import Both
from openprogram.host.machines import here
from openprogram.host.machines.kinds import Kind, KindError, register

#: Seconds one address may take to answer before the next is tried.
TIMEOUT_SECONDS = 6.0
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

    try:
        response = httpx.get(f"{route}/api/system/features", headers={"Authorization": f"Bearer {token}"},
                             timeout=TIMEOUT_SECONDS, trust_env=_trust_env(route))
        return here.system_name(response.json().get("platform")) if response.status_code == 200 else ""
    except (httpx.HTTPError, ValueError, AttributeError):
        return ""


def device_label() -> str:
    name = here.own_name()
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


def _trust_env(route: str) -> bool:
    """Bypass HTTP proxies for local/LAN routes; allow them for public/Tailnet domains."""
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(route).hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        addr = ipaddress.ip_address(host)
        return not (addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_unspecified)
    except ValueError:
        return True


def redeem(link: str, *, own_port: int | None = None) -> dict:
    """Redeem a pairing link: ``{"url", "routes", "token", "device_id"}`` from the first address that answers,
    and ``host_id``, the other OpenProgram's permanent id, when it says one."""
    import httpx

    parsed = parse_link(link)
    for route in parsed.routes:
        if _is_self(route, own_port):
            raise PairingError(Both("That link is this computer's own; open it on another computer.",
                                    "这是这台电脑自己的链接，请在另一台电脑上打开它。"))
    failures: list[Both] = []
    for route in parsed.routes:
        try:
            url = f"{route}/api/auth/pair"
            payload = {"code": parsed.code, "label": device_label()}
            # A connect timeout occurs before the single-use code is sent.
            # Try the next address first, then retry only the final one once.
            attempts = 2 if route == parsed.routes[-1] else 1
            for attempt in range(attempts):
                try:
                    response = httpx.post(url, json=payload, timeout=TIMEOUT_SECONDS, trust_env=_trust_env(route))
                    break
                except httpx.ConnectTimeout:
                    if attempt + 1 == attempts:
                        raise
        except httpx.HTTPError as exc:
            failures.append(Both(f"{route} did not answer ({exc.__class__.__name__})",
                                 f"{route} 没有响应（{exc.__class__.__name__}）"))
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
        host = body.get("host")
        if isinstance(host, dict) and isinstance(host.get("id"), str) and host["id"]:
            paired["host_id"] = host["id"][:64]
        return paired
    raise PairingError(Both("Could not pair with the other computer. " + ". ".join(failures) + ".",
                            "无法与另一台电脑配对。" + "；".join(failure.zh for failure in failures) + "。"))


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
    routes, token = credential(machine)
    if not token:
        return "", Both("not paired", "尚未配对")
    reasons = []
    for route in routes:
        try:
            response = httpx.get(f"{route}/api/auth/session", headers={"Authorization": f"Bearer {token}"},
                                 timeout=TIMEOUT_SECONDS, trust_env=_trust_env(route))
        except httpx.HTTPError as exc:
            reasons.append(f"{route}: {exc.__class__.__name__}")
            continue
        if response.status_code == 204:
            return route, ""
        if response.status_code == 401:
            return "", Both("the other computer revoked this one; pair again", "另一台电脑已撤销这台电脑的访问权限，请重新配对")
        reasons.append(f"{route}: {response.status_code}")
    return "", "; ".join(reasons) or Both("no address", "没有地址")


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


__all__ = ["METHOD", "PairingError", "PairingLink", "TIMEOUT_SECONDS", "build_link", "computer_name", "credential",
           "device_label", "is_paired", "named_by_address", "parse_link", "reachable", "redeem", "routes_of",
           "system_of"]
