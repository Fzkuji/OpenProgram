"""Hello and join: how a device of the owner's list gets a credential here without a code.

Two computers that were never paired with each other may be in one list
(``host/my_devices``). Each of them proves its own key:

* ``POST /api/auth/hello`` names the asking device and the address it asks
  at. This computer signs both, so the device knows whom it has reached. An
  address that is not one of this computer's now is refused: a computer that
  passes the question on would be believed otherwise.
* ``POST /api/auth/join`` answers with the device's own signature, its card
  and the facts that show it is in. Only if it is in once this computer has
  heard them does it get an entry (``device_access``) and is anything kept.

Nobody has signed in yet, so ``hello`` keeps nothing: the number it gives
out carries the question itself, the end of its time and an HMAC of both. A
number is remembered as used once a join with it was accepted. A request
that came through another computer is refused (``owner_auth``).

Every function reads and writes files; call them off the event loop.

Design: docs/reference/design/integrations/remote-openprogram.html
"""
from __future__ import annotations

import hmac
import secrets
import time
from typing import Any

from openprogram.host.my_devices import facts, key, rules, store
from openprogram.interfaces.server.device_access import DeviceRegistry

#: Seconds in which a hello is to be answered with a join.
ANSWER_SECONDS = 60
#: The most bytes of a request.
HELLO_BYTES, JOIN_BYTES = 1024, 256 * 1024


class Refused(Exception):
    """The request is answered ``status`` with ``said``, an ``error`` and what goes with it."""

    def __init__(self, status: int, error: str, **more: Any) -> None:
        super().__init__(error)
        self.status, self.said = status, {"error": error, **more}


def _ways() -> list:
    """The addresses at which other devices reach this computer now."""
    from openprogram.host.security import ways_in
    from openprogram.interfaces.server import lan_listener

    return ways_in.current(lan_listener.origin(), ways_in.own_configured())


def is_here(url: str) -> bool:
    """Whether ``url`` is an address of this computer now."""
    from openprogram.host.security import ways_in

    return ways_in.names(url, _ways())


# ---- the number a hello gives out ------------------------------------------------


def _mac(device: str, said: bytes) -> bytes:
    return hmac.digest(key.derived("hello"), f"{device}\n".encode("ascii") + said, "sha256")


def _give(device: str, nonce: str, at: str) -> str:
    said = "\n".join((str(int(time.time()) + ANSWER_SECONDS), secrets.token_hex(16), nonce, at)).encode("utf-8")
    return key.b64(_mac(device, said) + said)


def _given(number: object, device: str) -> tuple[int, str, str]:
    """The end of its time, the nonce and the address of a number given to ``device``; ``ValueError`` for another."""
    raw = key.unb64(number) if isinstance(number, str) else b""
    if not hmac.compare_digest(raw[:32], _mac(device, raw[32:])):
        raise ValueError("not a number given to this device")
    end, _, nonce, at = raw[32:].decode("utf-8").split("\n")
    return int(end), nonce, at


# ---- the requests -----------------------------------------------------------------


def hello(asked: Any, _devices: DeviceRegistry) -> dict[str, Any]:
    """Who this computer is, proved to the device that asks at one of its addresses, and the keys it has given up."""
    said = asked if isinstance(asked, dict) else {}
    device, nonce, at = said.get("key"), said.get("nonce"), said.get("at")
    # A nonce is 32 bytes too, written as a key is.
    if said.get("v") != 1 or not key.is_key(device) or not key.is_key(nonce) or not isinstance(at, str):
        raise Refused(400, "invalid_request")
    if not is_here(at):
        raise Refused(421, "not_this_address")
    me, number = key.public(), _give(device, nonce, at)
    said = {"key": me, "nonce": number, "sig": key.sign("hello", device, me, nonce, number, at)}
    return {**said, "given_up": old} if (old := key.given_up()) else said


def join(asked: Any, devices: DeviceRegistry) -> dict[str, Any]:
    """A credential for a device that proves its key and is in the list."""
    from openprogram.interfaces.server.handshake import device_identity, host_identity

    me, device, end, card = key.public(), "", 0, {}
    said = asked if isinstance(asked, dict) else {}
    number, envelopes = said.get("nonce"), said.get("facts")
    try:
        if said.get("v") == 1 and key.is_key(said.get("key")) and said["key"] != me and isinstance(envelopes, list):
            end, nonce, at = _given(number, said["key"])
            if key.check(said["key"], said.get("sig"), "join", said["key"], me, nonce, number, at):
                device, card = said["key"], facts.open_(facts.CARD, said.get("card"))[1]
    except ValueError:
        device = ""
    if not device or card.get("v") != 1 or card["key"] != device or end <= time.time():
        raise Refused(401, "join_rejected")
    if card["owner"] or store.cards().get(device, {}).get("owner"):
        raise Refused(403, "not_in_list")  # It belongs to somebody else.
    try:
        if store.try_join(device, envelopes) is None:
            # One that was removed while it was off learns it here. A stranger is named by no fact.
            raise Refused(403, "not_in_list", facts=store.envelopes(store.proof_of(device)))
    except store.PairAgain:
        raise Refused(403, "pair_again") from None
    if not store.spend(number, end):
        raise Refused(401, "join_rejected")
    store.put_card(said["card"], direct=True)
    state = store.load()
    # What the list says it is, not the device itself: a phone is forgotten when it is not used.
    kinds = {fact["kind"] for fact in map(state.facts.get, state.good) if fact["t"] == "add" and fact["id"] == device}
    kind = "phone" if "phone" in kinds else "computer"
    row, token = devices.add_row(device, card["label"], kind,
                                 f"OpenProgram on {card['name']}" if card["name"] else "", profile=card["profile"])
    if device not in rules.devices_in(store.load()):
        devices.revoke(row.id)  # Removed in this moment, before it had an entry to end.
        raise Refused(403, "not_in_list")
    host = host_identity()
    return {"device_id": row.id, "token": token, "name": host["name"] or "OpenProgram", "host": host,
            "card": store.own_card(device_identity(), _ways())}


#: Each address with what answers it and the most bytes it reads.
DOORS = {"/api/auth/hello": (hello, HELLO_BYTES), "/api/auth/join": (join, JOIN_BYTES)}

__all__ = ["ANSWER_SECONDS", "DOORS", "Refused", "hello", "is_here", "join"]
