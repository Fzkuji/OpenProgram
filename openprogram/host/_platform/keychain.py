"""macOS' keychain: the one way to it, and when it may be taken.

The keychain is the person's. Nothing that runs in the background, at start,
while polling or while a page is shown reaches it, not even to ask whether an
item is there. An item is read or written only when both hold:

* the feature it is for has the person's permission: a setting of that feature,
  off by default, whose text says that the keychain is used and why;
* the call is part of an act of the person in that feature: :func:`explicit_act`
  is opened where such an act arrives (a settings route, a command), and holds
  neither in a thread started from it nor after it.

Taking out an item OpenProgram saved needs the act alone, as that is how a
permission is withdrawn. Anything else raises before a process is started.

Every program and interface that reaches the keychain is kept to this module,
to the callers in :data:`FEATURES` and to the signing of releases by
``tests/contracts/security/test_keychain_boundary.py``.

A secret is given to ``security`` on its standard input, never on a command
line other processes can read, and is never in an error or a log.
"""
from __future__ import annotations

import shlex
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional, Sequence

PROGRAM = "/usr/bin/security"
#: How long one call may take: the person may be answering macOS' prompt in it.
WAIT = 60.0
#: Each feature that uses the keychain, by the one module that calls for it.
FEATURES = {
    # agy reads its Google sign-in nowhere else: switched among its accounts there
    "agy": "openprogram/models/gateway/agents/agy_keyring.py",
    # Zed reads a provider's API key nowhere else: the gateway's key saved there
    "zed": "openprogram/models/gateway/agents/keychain.py",
}

_NOT_FOUND = 44  # errSecItemNotFound's low byte
_LONGEST_LINE = 4095  # `security -i` cuts a longer command, which would save a part of the secret


class KeychainError(Exception):
    """The keychain wasn't reached, refused or didn't answer, in words for the person."""


class NotAllowed(KeychainError):
    """No permission, or no act of the person: the keychain wasn't touched."""


class NoItem(KeychainError):
    """There is no such item."""


class _Act:
    open = True


_act: ContextVar[Optional[_Act]] = ContextVar("keychain_explicit_act", default=None)


@contextmanager
def explicit_act() -> Iterator[None]:
    """What runs inside is the person's own act: opened only where one arrives."""
    act = _Act()
    token = _act.set(act)
    try:
        yield
    finally:
        act.open = False  # a context copied meanwhile (a task) is past it too
        _act.reset(token)


def in_act() -> bool:
    act = _act.get()
    return act is not None and act.open


def _allow(feature: str, permitted: bool) -> None:
    if feature not in FEATURES:
        raise NotAllowed(f"{feature} is not a feature that uses macOS' keychain")
    if not permitted:
        raise NotAllowed("OpenProgram doesn't have your permission to use macOS' keychain for this")
    if not in_act():
        raise NotAllowed("OpenProgram uses macOS' keychain only as you ask for it yourself")


def _run(args: Sequence[str], line: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([PROGRAM, *args], input=line, capture_output=True, text=True, timeout=WAIT)
    except subprocess.TimeoutExpired:
        raise KeychainError("macOS' keychain didn't answer") from None
    except OSError as exc:
        raise KeychainError(f"macOS' keychain couldn't be reached ({exc.strerror})") from None


def _take(words: Sequence[str]) -> None:
    """One command on ``security -i``'s standard input, each word quoted for its reader."""
    line = shlex.join(words)
    if "\n" in line:
        raise KeychainError("macOS' keychain takes no value holding a line break here")
    if len(line.encode("utf-8")) + 1 > _LONGEST_LINE:
        raise KeychainError("it is too long to be saved in macOS' keychain")
    done = _run(["-i"], line + "\n")
    if done.returncode != 0 or done.stderr.strip():
        raise KeychainError("macOS' keychain didn't take it")


def read_password(feature: str, service: str, account: str, *, permitted: bool) -> str:
    """A generic password as ``security`` prints it; :class:`NoItem` for none."""
    _allow(feature, permitted)
    done = _run(["find-generic-password", "-s", service, "-a", account, "-w"])
    if done.returncode == _NOT_FOUND:
        raise NoItem("no such item in macOS' keychain")
    if done.returncode != 0:
        raise KeychainError("macOS' keychain didn't give it to OpenProgram")
    return done.stdout


def write_password(feature: str, service: str, account: str, secret: str, *, permitted: bool) -> None:
    """Update a generic password in place, or make it: ``-U`` keeps its access list."""
    _allow(feature, permitted)
    _take(["add-generic-password", "-U", "-s", service, "-a", account, "-w", secret])


def write_url_password(feature: str, url: str, account: str, secret: str, *, trusted: Sequence[str] = (),
                       permitted: bool) -> None:
    """Update or make the Internet password for ``url``, which the ``trusted`` programs read with no prompt."""
    _allow(feature, permitted)
    apps = [word for app in (*trusted, PROGRAM) for word in ("-T", app)]  # itself too: it updates the item later
    _take(["add-internet-password", "-U", *apps, "-s", url, "-a", account, "-w", secret])


def remove_url_password(feature: str, url: str, account: str) -> None:
    """Take out an Internet password OpenProgram saved; one that is gone is fine."""
    _allow(feature, True)
    done = _run(["delete-internet-password", "-s", url, "-a", account])
    if done.returncode not in (0, _NOT_FOUND):
        raise KeychainError("macOS' keychain didn't take it out")
