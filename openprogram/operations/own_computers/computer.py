"""Asking another computer of the person, over the credential it gave this one when they were paired.

Every address of it is tried, the one that answered last first. ``Away``
says why there is no answer, with a code the clients put in words.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Optional

from openprogram.host.machines import Machine, get_machine, list_machines
from openprogram.host.machines import peer

_log = logging.getLogger(__name__)

PATH = "/api/own-computers"
#: Seconds the other computer may take over an answer; a project's files are written meanwhile.
ANSWER_SECONDS = 60.0
_lock = threading.Lock()
_answered: dict[str, str] = {}


class Away(Exception):
    """The other computer did not do what was asked.

    ``code``: ``unpaired`` (no such paired computer), ``switched_off``, ``offline``,
    ``revoked``, ``old`` (its version cannot do this), ``not_encrypted``,
    ``no_answer`` (it may have done it), ``refused`` (it said why).
    """

    def __init__(self, code: str, message: str, *, name: str = "", reason: str = "") -> None:
        super().__init__(message)
        self.code, self.message, self.name, self.reason = code, message, name, reason


def paired() -> list[Machine]:
    return [machine for machine in list_machines() if peer.is_paired(machine)]


def is_encrypted(route: str) -> bool:
    from urllib.parse import urlsplit

    from openprogram.host.security.backend_endpoint import is_loopback_host
    parts = urlsplit(route)
    # An SSH tunnel ends at an address of this computer.
    return parts.scheme == "https" or is_loopback_host(parts.hostname or "")


class Computer:
    def __init__(self, machine_id: str) -> None:
        machine = get_machine(machine_id)
        if machine is None or not peer.is_paired(machine):
            raise Away("unpaired", "This computer is no longer paired. Pair it again in Settings > Devices.")
        self.machine, self.id, self.name = machine, machine.id, machine.name
        if not machine.enabled:
            raise Away("switched_off", f"{self.name} is switched off in Settings > Devices.", name=self.name)
        self.routes, self._token = peer.credential(machine)
        if not self._token:
            raise Away("revoked", f"{self.name} is not paired any more. Pair it again in Settings > Devices.", name=self.name)
        with _lock:
            last = _answered.get(self.id)
        if last in self.routes:
            self.routes = [last, *(route for route in self.routes if route != last)]
        #: The address that answered last, at first the one that is tried first.
        self.route = self.routes[0] if self.routes else ""

    @property
    def can_encrypt(self) -> bool:
        return any(map(is_encrypted, self.routes))

    def ask(self, method: str, path: str, body: Any = None, *, data: Optional[bytes] = None,
            encrypted: bool = False, seconds: float = ANSWER_SECONDS) -> Any:
        """The answer's JSON, or its bytes when it is no JSON. ``encrypted`` leaves out addresses anybody can read."""
        import httpx

        from openprogram.host.machines import status

        routes = [route for route in self.routes if not encrypted or is_encrypted(route)]
        if not routes:
            raise Away("not_encrypted", f"{self.name} is reached only over the open connection of this network. "
                       "Switch on Anywhere there in Settings > Devices, and pair again.", name=self.name)
        headers = {"Authorization": f"Bearer {self._token}"}
        if data is not None:
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode("utf-8"), "application/json"
        why = []
        for route in routes:
            try:
                answer = httpx.request(method, f"{route}{PATH}{path}", content=data, headers=headers,
                                       timeout=httpx.Timeout(seconds, connect=peer.TIMEOUT_SECONDS),
                                       trust_env=peer._trust_env(route))
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                why.append(f"{route}: {exc.__class__.__name__}")
                continue
            except httpx.HTTPError as exc:
                raise Away("no_answer", f"{self.name} did not answer ({exc.__class__.__name__}).", name=self.name) from exc
            with _lock:
                _answered[self.id] = self.route = route
            return self._read(answer)
        status.note(self.machine, False, "; ".join(why))
        raise Away("offline", f"{self.name} cannot be reached. It is off, asleep or in another network.", name=self.name)

    def _read(self, answer: Any) -> Any:
        is_json = "json" in answer.headers.get("content-type", "")
        try:
            said = answer.json() if is_json else {}
        except ValueError:
            said = {}
        if answer.status_code == 200 and (is_json or "octet-stream" in answer.headers.get("content-type", "")):
            return said if is_json else answer.content
        if answer.status_code == 200:
            # The sign-in page of a network, or another program at an address that was given to somebody else.
            raise Away("no_answer", f"Something else answered at the address of {self.name}.", name=self.name)
        if answer.status_code == 401:
            raise Away("revoked", f"{self.name} revoked this computer. Pair it again in Settings > Devices.", name=self.name)
        code = str(said.get("code") or "") if isinstance(said, dict) else ""
        message = str(said.get("error") or "") if isinstance(said, dict) else ""
        if not code and answer.status_code in (404, 405):
            raise Away("old", f"The OpenProgram on {self.name} needs an update before it can do this.", name=self.name)
        raise Away("refused", message or f"{self.name} answered {answer.status_code}.", name=self.name, reason=code)


__all__ = ["ANSWER_SECONDS", "Away", "Computer", "PATH", "is_encrypted", "paired"]
