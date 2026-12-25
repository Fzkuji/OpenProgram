"""``openprogram web pair`` and ``openprogram web devices``.

Pairing signs another device (a phone, a second computer's browser) in to
this profile's Web server for good: the printed link carries a single-use
code in its fragment, valid ten minutes. The worker mints and checks the
codes (``interfaces/server/device_access.py``); this module only asks it.

A device that pairs is one of my devices (``host/my_devices``) unless the code
is for this computer only, and revoking one of them removes it from all.
"""
from __future__ import annotations

import json
import sys
import time

from openprogram.interfaces.cli import worker_client
from openprogram.host._platform.terminal import print_qr

_NO_REMOTE_ORIGIN = """\
This Web server only listens on this computer, so another device cannot open it.
Make it reachable first, then pair again:
  - same Wi-Fi: switch on Settings → Devices → Same Wi-Fi
    (or  openprogram remote-access set --lan on)
  - from anywhere: switch on Settings → Devices → Anywhere
    (or  openprogram remote-access set --anywhere on)
  - an https address of your own: add it under Settings → Devices → Own address
    (or to web.allowed_origins; it applies within a minute)
  - custom bind or VPN: set both web.host (e.g. 0.0.0.0) and web.allowed_origins,
    then run  openprogram worker restart
Or pass --base-url with an Origin the server already accepts."""


def _what_it_opens(mine: bool) -> str:
    """What the device that uses the code can do, as Settings → Devices says it."""
    from openprogram.host.my_devices import rules, store
    from openprogram.state.paths import get_active_profile

    if not mine:
        return ("Whoever uses it can run commands on this computer, and through it could reach your other devices. "
                "Only for someone you trust completely.")
    if str(get_active_profile() or "").lower() == "dev":  # It keeps no list.
        return "It will have full access to this computer."
    state, cards = store.load(), store.cards()
    inside = sorted(rules.devices_in(state), key=lambda key: key != state.me)
    names = [cards[key]["name"] for key in inside if cards.get(key, {}).get("name")]
    return f"It will have full access to all your devices: {', '.join(names)}." if len(names) > 1 else (
        "It will have full access to this computer and to every device you add later.")


def cmd_web_pair(base_url: str | None, label: str | None, *, mine: bool = True) -> int:
    from openprogram.host.security.backend_endpoint import (
        OwnerAuthError,
        canonicalize_origin,
        read_active_web_access,
    )

    endpoint = worker_client.require_backend_endpoint()
    body = {"mine": mine, **({"label": label} if label else {})}
    status, payload = worker_client.request(endpoint, "POST", "/api/auth/pairings", body)
    if status != 200 or not isinstance(payload, dict):
        print(f"error: the worker refused to create a pairing ({status})", file=sys.stderr)
        return 1
    origins = payload.get("origins") or []
    links = payload.get("links") or {}
    if base_url:
        try:
            origin = canonicalize_origin(base_url)
        except OwnerAuthError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if origin not in origins:
            try:
                effective = read_active_web_access().effective_origins
            except OwnerAuthError:
                effective = frozenset()
            if origin not in effective:
                print(f"error: {origin} is not an Origin this Web server accepts", file=sys.stderr)
                return 1
    elif origins:
        origin = origins[0]
    else:
        print(_NO_REMOTE_ORIGIN, file=sys.stderr)
        return 1

    url = links.get(origin) if isinstance(links, dict) and isinstance(links.get(origin), str) else ""
    if not url:
        url = f"{origin}/#pair={payload['code']}"
    minutes = max(1, round((float(payload["expires_at"]) - time.time()) / 60))
    print("Scan with the other device's camera, or open the link there.")
    print()
    print_qr(url)
    print(url)
    print()
    print(_what_it_opens(mine))
    print(f"Works once, for {minutes} minutes. Treat it like a password.")
    print("Paired devices stay signed in; see or revoke them with `openprogram web devices`.")
    for warning in payload.get("warnings") or ():
        if isinstance(warning, str) and warning.strip():
            print(f"warning: {warning}", file=sys.stderr)
    return 0


def _ago(timestamp: float) -> str:
    seconds = max(0, int(time.time() - float(timestamp)))
    if seconds < 90:
        return "just now"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return "just now"


def _lines(devices: list[dict]) -> list[list[dict]]:
    """The entries of each device, the last used first: one device may hold several, as in Settings → Devices."""
    lines: dict[tuple, list[dict]] = {}
    for device in sorted(devices, key=lambda d: d["last_used_at"], reverse=True):
        member = device.get("member")
        lines.setdefault((member, device.get("profile")) if member else (device["id"],), []).append(device)
    return list(lines.values())


def cmd_web_devices(verb: str | None, device_id: str | None, *, as_json: bool) -> int:
    endpoint = worker_client.require_backend_endpoint()
    if verb == "revoke":
        status, payload = worker_client.request(endpoint, "GET", "/api/auth/devices")
        listed = (payload.get("devices") or []) if status == 200 and isinstance(payload, dict) else []
        line = next((line for line in _lines(listed) if any(d["id"] == device_id for d in line)), [])
        # Of one of my devices the first removes it from all of them, with its other entries here.
        answers = [worker_client.request(endpoint, "DELETE", f"/api/auth/devices/{one}")
                   for one in [*(entry["id"] for entry in line if entry["id"] != device_id), device_id]]
        status = next((status for status, _payload in answers if status not in (204, 404)), 0) or min(
            status for status, _payload in answers)
        if status == 204:
            everywhere = any(entry.get("mine") for entry in line)
            print(f"Revoked {device_id}." + (" It is removed from all your devices." if everywhere else ""))
            return 0
        if status == 409:
            print("error: the list of your devices is full. Use Settings → Devices → Start again from this computer.",
                  file=sys.stderr)
            return 1
        if status == 404:
            print(f"error: no paired device {device_id}", file=sys.stderr)
            return 1
        print(f"error: the worker refused ({status})", file=sys.stderr)
        return 1

    status, payload = worker_client.request(endpoint, "GET", "/api/auth/devices")
    if status != 200 or not isinstance(payload, dict):
        print(f"error: the worker refused ({status})", file=sys.stderr)
        return 1
    devices = payload.get("devices") or []
    if as_json:
        print(json.dumps(devices, indent=2))
        return 0
    if not devices:
        print("No paired devices. Pair one with `openprogram web pair`.")
        return 0
    devices = [line[0] for line in _lines(devices)]
    width = max(5, max(len(d["label"]) for d in devices))
    print(f"{'ID':<16}  {'NAME':<{width}}  LAST USED")
    for device in devices:
        print(f"{device['id']:<16}  {device['label']:<{width}}  {_ago(device['last_used_at'])}")
    return 0
