"""Keychains OpenProgram makes for a code-signing certificate, and the search list.

Such a keychain has a password no person knows. A program that looks for a
password asks every keychain on the user's search list, and macOS asks the
person at the screen to unlock the locked ones, so a signing keychain that
stays on the list produces prompts nobody can answer. Two rules prevent that:

* The keychain is on the search list only while ``codesign`` signs with it
  (:func:`on_search_list`). ``man codesign``: the identity must be in a
  keychain on the search list, and ``--keychain`` alone does not complete the
  certificate chain. Nothing else needs the list: ``security`` and
  ``notarytool`` take the keychain by its path, and ``codesign --verify`` and
  ``--display`` read the certificate from the signature.
* It does not lock itself (:func:`unlock`).

The list belongs to the user and every program may change it, so it is read
again before each write and only our own entry is added or removed. A run
leaves a note in :func:`notes_folder` before it adds the entry and holds a lock
on that note while it signs. The system releases the lock with the process: a
note nobody holds is what a killed run left, and the next run, or
:func:`clear` in a deploy, takes that entry off. Without a note :func:`clear`
starts no program.

This is the one module that runs ``security`` for signing. It imports the
standard library alone, because ``scripts/release`` loads it by its path.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import Iterable, Iterator
import uuid

SECURITY = "/usr/bin/security"
CALL_TIMEOUT = 60
#: A holder of the list's lock makes two calls of ``security``.
LOCK_TIMEOUT = 2 * CALL_TIMEOUT + 10
#: 0 outside Windows, as in host/_platform/filesystem.py, which this module cannot import.
O_BINARY = getattr(os, "O_BINARY", 0)
_HEX = re.compile(r'0x([0-9A-Fa-f]+)\s+".*"')


def security(*arguments: str, holding: Iterable[int] = ()) -> str:
    """Run ``security``. An error has its words, with the passwords it was given removed.

    It inherits the locks in ``holding``: when this process is killed, they
    stay held until the ``security`` it started has ended.
    """
    label = f"security {arguments[0]} failed"
    try:
        done = subprocess.run([SECURITY, *arguments], capture_output=True, text=True, timeout=CALL_TIMEOUT,
                              pass_fds=tuple(holding))
    except (OSError, subprocess.SubprocessError):
        # TimeoutExpired carries the command line.
        raise RuntimeError(label) from None
    if done.returncode:
        said = done.stderr or done.stdout
        # -k names a password for one command and a keychain for the others.
        options = {"-p", "-P", "-k"} if arguments[0] == "set-key-partition-list" else {"-p", "-P"}
        for option, value in zip(arguments, arguments[1:]):
            if option in options and value:
                said = said.replace(value, "***")
        raise RuntimeError(f"{label}: {said.strip()}")
    return done.stdout


# --- The keychain ------------------------------------------------------------

def unlock(keychain: Path | str, password: str) -> None:
    """Unlock it, and turn its automatic locking off (no ``-l``, ``-u`` or ``-t``)."""
    security("unlock-keychain", "-p", password, str(keychain))
    security("set-keychain-settings", str(keychain))


def create(keychain: Path | str, password: str, identity: Path, identity_password: str, *, partitions: str) -> None:
    """A new keychain that holds the certificate and key of ``identity`` (PKCS#12)."""
    # Whether macOS adds a new keychain to the list by itself is not documented.
    with off_search_list(keychain) as note:
        # With the note, so that no other run settles it before the entry this may add.
        security("create-keychain", "-p", password, str(keychain), holding=(note,))
        unlock(keychain, password)
        security("import", str(identity), "-k", str(keychain), "-P", identity_password, "-T", "/usr/bin/codesign")
        security("set-key-partition-list", "-S", partitions, "-s", "-k", password, str(keychain))


def delete(keychain: Path | str) -> None:
    security("delete-keychain", str(keychain))


# --- The search list ---------------------------------------------------------

def _entries() -> list[str]:
    """The user's search list.

    ``security`` prints one quoted path per line, and a path with characters
    outside ASCII as ``0x<bytes>  "<escaped>"``. A line of another form stops
    here: writing the list back without it would remove an entry of the user.
    """
    entries = []
    for line in filter(None, map(str.strip, security("list-keychains", "-d", "user").splitlines())):
        written = _HEX.fullmatch(line)
        if written:
            entries.append(os.fsdecode(bytes.fromhex(written[1])))
        elif len(line) > 2 and line[0] == line[-1] == '"':
            entries.append(line[1:-1].replace("\\134", "\\"))
        else:
            raise RuntimeError("the keychain search list has an entry in an unknown form")
    return entries


def _same(one: str, other: str) -> bool:
    if os.path.realpath(one) == os.path.realpath(other):
        return True
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def _among(keychain: str, others: Iterable[str]) -> bool:
    return any(_same(keychain, other) for other in others)


def _change(lock: int, *, add: str | None = None, remove: Iterable[str] = ()) -> None:
    """Read the list, change our entries alone, and write it if that changed it.

    The write inherits the lock. Without that, the write of a killed run could
    end after the next run had read the list, and undo what was written since.
    """
    if add is None and not remove:
        return
    entries = _entries()
    wanted = [entry for entry in entries if not _among(entry, remove)]
    if add is not None and not _among(add, wanted):
        wanted.append(add)
    if wanted != entries:
        security("list-keychains", "-d", "user", "-s", *wanted, holding=(lock,))


# --- Who has an entry on it --------------------------------------------------

def notes_folder() -> Path:
    """One for all profiles: the search list is the user's, not a profile's."""
    return Path.home() / "Library/Application Support/OpenProgram/signing-search-list"


@contextmanager
def _locked() -> Iterator[tuple[Path, int]]:
    """One change of the list at a time, among the processes that sign; the notes' folder and the lock."""
    import fcntl

    folder = notes_folder()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("the notes on the keychain search list must be private and owned by this user")
    descriptor = os.open(folder / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | O_BINARY, 0o600)
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise RuntimeError("another signing keeps the keychain search list") from None
                time.sleep(0.05)
        yield folder, descriptor
    finally:
        os.close(descriptor)


def _read_note(descriptor: int) -> str:
    """The keychain a note names; ``""`` for one cut short, whose run had added nothing yet."""
    try:
        keychain = json.loads(os.read(descriptor, 65536))["keychain"]
    except (ValueError, KeyError, TypeError):
        return ""
    return keychain if isinstance(keychain, str) else ""


def _others(folder: Path, mine: Path | None) -> tuple[list[str], list[tuple[Path, str]]]:
    """The keychains other runs sign with now, and the notes of runs that ended without removing them."""
    import fcntl

    signing, left = [], []
    for note in sorted(folder.glob("*.json")):
        if note == mine:
            continue
        descriptor = os.open(note, os.O_RDWR | os.O_NOFOLLOW | O_BINARY)
        try:
            keychain = _read_note(descriptor)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                signing.append(keychain)
            else:
                left.append((note, keychain))
        finally:
            os.close(descriptor)
    return signing, left


def _settle(folder: Path, lock: int, mine: Path | None = None, *,
            enter: str | None = None, leave: str | None = None) -> None:
    """Add or remove one entry together with what ended runs left; the caller holds the lock."""
    signing, left = _others(folder, mine)
    gone = [keychain for _, keychain in left] + ([leave] if leave else [])
    _change(lock, add=enter, remove=[keychain for keychain in gone if keychain and not _among(keychain, signing)])
    # After the list, so that a run ended in between leaves its note.
    for note, _ in left:
        note.unlink()


class _Hold:
    """One run's note on one keychain, locked from before the list changes until after."""

    def __init__(self, keychain: str, *, add: bool, keep: bool) -> None:
        self.keychain, self.add, self.keep = keychain, add, keep
        self.note: Path | None = None
        self.descriptor = -1

    def _found_on_the_list(self, folder: Path) -> bool:
        signing, left = _others(folder, None)
        ours = signing + [keychain for _, keychain in left]
        return not _among(self.keychain, filter(None, ours)) and _among(self.keychain, _entries())

    def enter(self) -> None:
        import fcntl

        with _locked() as (folder, lock):
            if self.keep and self._found_on_the_list(folder):
                return
            note = folder / f"{uuid.uuid4().hex}.json"
            self.descriptor = os.open(note, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | O_BINARY, 0o600)
            self.note = note
            fcntl.flock(self.descriptor, fcntl.LOCK_EX)
            os.write(self.descriptor, json.dumps({"keychain": self.keychain, "pid": os.getpid()}).encode())
            os.fsync(self.descriptor)
            _settle(folder, lock, note, enter=self.keychain if self.add else None)

    def leave(self) -> None:
        if self.note is None:
            return
        try:
            with _locked() as (folder, lock):
                _settle(folder, lock, self.note, leave=self.keychain)
                self.note.unlink()
        except (OSError, RuntimeError) as error:
            # What was signed stays valid, and an error of the block goes on.
            print(f"The signing keychain is still on the keychain search list; the next signing or deploy "
                  f"removes it ({error})", file=sys.stderr, flush=True)
        finally:
            os.close(self.descriptor)


@contextmanager
def _signals_later() -> Iterator[None]:
    """Hold signals back until the list and the note agree. A program started inside inherits this."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


@contextmanager
def ended_by_signals() -> Iterator[None]:
    """SIGTERM and SIGHUP end the block as an exception, as Ctrl-C does, so that it cleans up.

    A handler the process has already installed stays in charge.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    replaced = [number for number in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(number) is signal.SIG_DFL]

    def end(number, _frame):
        for each in replaced:
            signal.signal(each, signal.SIG_IGN)  # Once: a second one must not end the cleaning up.
        raise SystemExit(128 + number)

    try:
        for number in replaced:
            signal.signal(number, end)
        yield
    finally:
        for number in replaced:
            signal.signal(number, signal.SIG_DFL)


@contextmanager
def _held(keychain: Path | str, *, add: bool, keep: bool = False) -> Iterator[int]:
    hold = _Hold(os.path.abspath(keychain), add=add, keep=keep)
    with ended_by_signals():
        try:
            with _signals_later():
                hold.enter()
            yield hold.descriptor
        finally:
            with _signals_later():
                hold.leave()


def on_search_list(keychain: Path | str, *, keep: bool = False):
    """Within the block the keychain is on the search list; afterwards it is not.

    Several runs may sign with one keychain: the last to end removes it. With
    ``keep``, an entry the user had on the list before is left there; that is
    for a keychain that may be the user's own.
    """
    return _held(keychain, add=True, keep=keep)


def off_search_list(keychain: Path | str):
    """After the block the keychain is not on the search list, whatever the block did.

    Gives the descriptor of the run's note, for :func:`security` to hold.
    """
    return _held(keychain, add=False)


def clear() -> None:
    """Take off what a killed run left. With no note nothing is started and nothing is read."""
    if any(notes_folder().glob("*.json")):
        with _signals_later(), _locked() as (folder, lock):
            _settle(folder, lock)


# --- Releases ----------------------------------------------------------------

#: Names the password file for the scripts of a release that take no argument for it.
PASSWORD_FILE = "OPENPROGRAM_SIGNING_KEYCHAIN_PASSWORD_FILE"


def developer_id_folder() -> Path:
    return Path.home() / "Library/Application Support/OpenProgram/developer-id"


def release_keychain(named: Path | str | None = None) -> Path | None:
    """The keychain a release is signed from: the one named, else the one in :func:`developer_id_folder`.

    ``None`` when there is neither: the certificate is then in a keychain the
    user has on the search list.
    """
    if named:
        return Path(os.path.abspath(named))  # security looks up a relative one in ~/Library/Keychains
    found = sorted(developer_id_folder().rglob("*.keychain-db"))
    if len(found) > 1:
        raise RuntimeError("several Developer ID keychains; name one with --keychain")
    return found[0] if found else None


@contextmanager
def release_signing(keychain: Path | None, password_file: Path | None = None) -> Iterator[None]:
    """Sign a release from ``keychain`` within the block.

    A keychain of ours is unlocked first with the password in
    ``password_file``, by default the one $OPENPROGRAM_SIGNING_KEYCHAIN_PASSWORD_FILE
    names, else ``password`` beside it: ``codesign`` would have macOS ask for
    it. Any other one is unlocked only with a file that is named, and its
    settings stay: it may be the user's own.
    """
    if keychain is None:
        yield
        return
    ours = keychain.resolve().is_relative_to(developer_id_folder().resolve())
    if password_file is None and os.environ.get(PASSWORD_FILE):
        password_file = Path(os.environ[PASSWORD_FILE])
    if password_file is None and ours and (keychain.parent / "password").is_file():
        password_file = keychain.parent / "password"
    if password_file is not None:
        if password_file.stat().st_mode & 0o077:
            raise RuntimeError("the password file of the signing keychain must be private (chmod 600)")
        password = password_file.read_text(encoding="utf-8").rstrip("\n")
        if ours:
            unlock(keychain, password)
        else:
            security("unlock-keychain", "-p", password, str(keychain))
    elif ours:
        raise RuntimeError(f"no password for {keychain}: name its file with --keychain-password-file or ${PASSWORD_FILE}")
    with on_search_list(keychain, keep=not ours):
        yield
