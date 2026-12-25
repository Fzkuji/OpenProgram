"""Get a credential from a computer of the list without a code, at an address on its card.

``hello`` asks who is there; nothing secret goes out before that computer has proved its key. ``join`` then proves
this one's and shows the facts that put it in the list. The other half is ``interfaces/server/device_doors.py``.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass

from openprogram.host.machines import Machine
from openprogram.host.machines.peer import TIMEOUT_SECONDS, PairingError, _trust_env, host_facts, keep, routes_of
from openprogram.host.my_devices import facts, key, store


class JoinRefused(PairingError):
    """A computer of the list that gives this one no credential: ``why`` is its answer, ``not_in_list``, also of one
    that has left the list and has a new key, or ``pair_again``. ``heard`` are the facts it says that with, if any:
    of who removed this computer."""

    def __init__(self, why: str, heard: list) -> None:
        super().__init__(f"that computer answered {why}")
        self.why, self.heard = why, heard


@dataclass(frozen=True)
class Hello:
    """A computer that has proved its key at ``url``, and the two numbers for the answer (``join``)."""

    url: str
    key: str
    asked: str
    nonce: str


def _post(route: str, path: str, payload: dict) -> tuple[int, dict]:
    import httpx

    response = httpx.post(f"{route}{path}", json=payload, timeout=TIMEOUT_SECONDS, trust_env=_trust_env(route))
    try:
        said = response.json()
    except ValueError:
        said = {}
    return response.status_code, said if isinstance(said, dict) else {}


def hello(url: str, device: str) -> Hello:
    """Ask who is at ``url``. ``PairingError`` unless it is the computer ``device``, a ``JoinRefused`` when it was;
    raises ``httpx.HTTPError`` when nothing answers."""
    me, asked = key.public(), secrets.token_urlsafe(32)
    _, said = _post(url, "/api/auth/hello", {"v": 1, "key": me, "nonce": asked, "at": url})
    nonce = str(said.get("nonce"))
    if key.gave_up(device, said.get("given_up")):
        raise JoinRefused("not_in_list", [])
    if said.get("key") != device or not key.check(device, str(said.get("sig")), "hello", me, device, asked, nonce, url):
        raise PairingError(f"{url} is not that computer's address.")
    return Hello(url, device, asked, nonce)


def join(there: Hello, shown: list, card: dict) -> Machine:
    """Get a credential from the computer that answered, and keep it as a machine.

    ``shown`` are the facts that say this computer is in the list, and ``card`` is this one's (``store``)."""
    me, url = key.public(), there.url
    status, answer = _post(url, "/api/auth/join", {
        "v": 1, "key": me, "nonce": there.nonce, "sig": key.sign("join", me, there.key, there.asked, there.nonce, url),
        "card": card, "facts": shown})
    if status == 403 and answer.get("error") in ("not_in_list", "pair_again"):
        raise JoinRefused(answer["error"], heard if isinstance(heard := answer.get("facts"), list) else [])
    if status != 200 or not answer.get("token") or not answer.get("device_id"):
        raise PairingError(f"{url} answered {status}")
    try:
        if facts.body(facts.CARD, answer.get("card")).get("key") == there.key:
            store.put_card(answer["card"], direct=True)
    except ValueError:
        pass  # The card held before still names its addresses.
    ways = [way["url"] for way in store.cards().get(there.key, {}).get("ways", ())]
    return keep({"url": url, "routes": [route for route in routes_of({"routes": ways}) if route != url],
                 "token": str(answer["token"]), "device_id": str(answer["device_id"]),
                 **host_facts(answer.get("host"))}, key=there.key)


__all__ = ["Hello", "JoinRefused", "hello", "join"]
