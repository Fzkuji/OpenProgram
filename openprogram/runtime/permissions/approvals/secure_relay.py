"""A protected form that is filled in through another process than the one that asked.

``approvals/secure_input.py`` hands what is typed to the tool that waits, in
this process's memory. The tool can also wait in another process: another
Worker on the same stores, or an interface started on its own such as ACP.
The value then goes there through the state store all of them use
(``state.backend_adapter``), sealed so that nothing that is stored can be read:

* the process with the form makes a key pair for this form and publishes the
  public half; the private one stays in its memory and goes with the form;
* the process the value was sent to seals it with that half and stores it;
* the first one takes it out within a second, fills the form in and says how
  that went, without the value.

Everything stored expires by itself. The published key is renewed while the
form is open, so that no key means that nobody waits any more.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from openprogram.state.backend_adapter import get_state_backend_adapter

_log = logging.getLogger(__name__)

_SPACE = "secure-input"
#: How often the process with the form looks for a value, and renews its key.
_LOOK_SECONDS, _RENEW_SECONDS = 0.5, 5.0
_KEY_SECONDS = 30.0
#: A form that opened a moment ago may have no key yet.
_KEY_WAIT_SECONDS = 1.0
#: How long a sealed value waits to be taken, and how long filling it in may take after that.
_TAKE_SECONDS, _FILL_SECONDS = 10.0, 60.0
#: The sealed text is filled up to a multiple of this, so that its length does not tell that of the value.
_PADDED = 1024


def is_needed() -> bool:
    """Whether what is typed can arrive in another process than this one."""
    from openprogram.host.worker import lock
    from openprogram.state.backend_adapter import distributed_coordination_enabled

    return distributed_coordination_enabled() or not lock.this_process_is_the_worker()


def _cipher(secret: bytes, ours: bytes, theirs: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return AESGCM(HKDF(SHA256(), 32, None, b"openprogram secure input" + ours + theirs).derive(secret))


def _raw(public: Any) -> bytes:
    return public.public_bytes_raw()


def _seal(public: bytes, wait_id: str, content: Any) -> bytes:
    """Its first 32 bytes are the sender's public key. Each key encrypts one text, so the nonce is constant."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

    own = X25519PrivateKey.generate()
    text = json.dumps(content).encode("ascii")
    text += b" " * (-len(text) % _PADDED)
    sender = _raw(own.public_key())
    secret = own.exchange(X25519PublicKey.from_public_bytes(public))
    return sender + _cipher(secret, sender, public).encrypt(bytes(12), text, wait_id.encode())


def _open(own: Any, wait_id: str, sealed: bytes) -> Any:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

    sender, text = sealed[:32], sealed[32:]
    secret = own.exchange(X25519PublicKey.from_public_bytes(sender))
    return json.loads(_cipher(secret, sender, _raw(own.public_key())).decrypt(bytes(12), text, wait_id.encode()))


class Receiver:
    """In the process with the form: takes what another one sends for it, until :meth:`close`.

    ``fill(values)`` fills the form in and returns ``{}``, or the ``code`` and ``message`` of a refusal."""

    def __init__(self, wait_id: str, fill: Callable[[Any], dict[str, str]]) -> None:
        self._wait_id, self._fill, self._closed = wait_id, fill, threading.Event()
        threading.Thread(target=self._run, name="secure-relay", daemon=True).start()

    def close(self) -> None:
        self._closed.set()

    def _run(self) -> None:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        own, renewed, told = X25519PrivateKey.generate(), 0.0, False
        public, key, sent = _raw(own.public_key()), f"{self._wait_id}/key", f"{self._wait_id}/sent"
        while not self._closed.is_set():
            try:
                store = get_state_backend_adapter()
                if not renewed or time.monotonic() - renewed > _RENEW_SECONDS:
                    store.set(_SPACE, key, public, ttl_s=_KEY_SECONDS)
                    renewed = time.monotonic()
                sealed = store.get(_SPACE, sent)
                # Whoever removes it has it: a sender that waited too long takes it back the same way.
                if sealed is not None and store.delete(_SPACE, sent):
                    self._take(store, own, sealed)
            except Exception as exc:  # noqa: BLE001 - the store may answer again; the form can still be filled in here
                (_log.debug if told else _log.warning)("a protected form is not reachable from other processes: %s", type(exc).__name__)
                told = True
            self._closed.wait(_LOOK_SECONDS)
        try:
            store = get_state_backend_adapter()
            store.delete(_SPACE, key)
            store.delete(_SPACE, sent)
        except Exception as exc:  # noqa: BLE001 - both expire
            _log.debug("the key of a closed form stays until it expires: %s", type(exc).__name__)

    def _take(self, store: Any, own: Any, sealed: bytes) -> None:
        try:
            content = _open(own, self._wait_id, sealed)
        except Exception as exc:  # noqa: BLE001 - not sealed for this form; nobody waits for an answer it could name
            _log.warning("something sent to a protected form could not be opened: %s", type(exc).__name__)
            return
        try:
            result = self._fill(content["values"])
        except Exception as exc:  # noqa: BLE001 - report failure immediately so sender does not stall
            _log.warning("filling a protected form failed: %s", type(exc).__name__)
            result = {"code": "secure_input_failed", "message": f"could not fill form: {type(exc).__name__}"}
        store.set(_SPACE, f"{self._wait_id}/said/{content['call']}", json.dumps(result).encode(), ttl_s=_FILL_SECONDS)


def send(wait_id: str, values: Any) -> dict[str, str] | None:
    """Give ``values`` to the process that has the form, and wait until they are filled in.

    ``{}`` when they are, the ``code`` and ``message`` of a refusal, or None when no process has the form."""
    try:
        store = get_state_backend_adapter()
        until = time.monotonic() + _KEY_WAIT_SECONDS
        while (public := store.get(_SPACE, f"{wait_id}/key")) is None:
            if time.monotonic() > until:
                return None
            time.sleep(0.1)
        call, sent = uuid.uuid4().hex, f"{wait_id}/sent"
        sealed = _seal(public, wait_id, {"call": call, "values": values})
        if not store.cas(_SPACE, sent, None, sealed, ttl_s=_TAKE_SECONDS * 2):
            return {"code": "secure_input_busy", "message": "another entry for this form is on its way"}
        answer, until, taken = f"{wait_id}/said/{call}", time.monotonic() + _TAKE_SECONDS, False
        while True:
            said = store.get(_SPACE, answer)
            if said is not None:
                store.delete(_SPACE, answer)
                return dict(json.loads(said))
            if time.monotonic() > until:
                if taken:
                    return {"code": "secure_input_failed", "message": "the run that asked did not say that it was filled in"}
                if store.delete(_SPACE, sent):
                    return None     # nobody took it, and nobody can any more
                taken, until = True, time.monotonic() + _FILL_SECONDS
            time.sleep(0.1)
    except Exception as exc:  # noqa: BLE001 - its text may hold what was sent to the store
        _log.warning("a protected form in another process could not be reached: %s", type(exc).__name__)
        return {"code": "secure_input_failed", "message": "the run that asked could not be reached"}


__all__ = ["Receiver", "is_needed", "send"]
