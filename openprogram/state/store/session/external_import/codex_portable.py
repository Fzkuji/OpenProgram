"""Codex rollouts written so a thread goes on without the gateway.

After yetone/magpie ``internal/sessions/codex_portable.go`` (MIT License,
Copyright (c) yetone). A reasoning item the gateway gave Codex for a reply
another vendor made (its ``encrypted_content`` the gateway's wrapped
signature, ``opgw1.…``, or none at all) is kept in the thread's rollout, and
Codex sends it back with every later turn: to OpenAI itself, once Codex is
off the gateway, the turn is refused (``invalid_encrypted_content``, or
"unverifiable hidden reasoning state" for one with only a summary) and the
thread can't go on. :func:`port_rollouts` writes each reasoning item OpenAI
didn't seal (its ``encrypted_content`` is a Fernet token, ``gAAAA…``) as
:data:`RETIRED`, a type Codex reads as one it doesn't know and never sends,
without its id and seal; in a ``compacted`` line's ``replacement_history``,
which Codex would send as ``other``, it is left out. Only threads begun on
OpenAI's provider or the gateway's are written: another provider's are the
user's own.

Every other line keeps its bytes, and the file its line count, mode and
time. Codex keeps places in a paginated rollout by byte (a fork's
``history_base``, the state database's turn offsets), so a rewritten line
keeps its length: a shorter one is padded with spaces after its JSON, which
Codex's reader skips, and one that would be longer is left as it was
(:func:`fit_line`). A rollout is written as Codex publishes a compressed one:
under its home's coordination lock and only while no Codex holds the
thread's writer lock (:func:`take_thread`), so never under a Codex that has
the thread open; such a rollout is left for the next pass. A Codex home
without ``thread-writer-locks`` (a Codex from before them) is left alone.
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

_log = logging.getLogger(__name__)

#: The type a retired reasoning item is written as (magpie ``magpie_reasoning``).
RETIRED = "openprogram_reasoning"
#: The providers whose threads are made portable: OpenAI's and the gateway's.
PORTABLE_PROVIDERS = ("", "openai", "openprogram")
#: Codex's name for a rollout (``rollout_file_name.rs``): its time, its thread
#: and, for a later segment of the thread, its own id.
ROLLOUT_NAME = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:_[0-9a-fA-F-]{36})?\.jsonl(?:\.zst)?$")
_REASONING = b'"type":"reasoning"'
_OPENAI_SEALED = b'"encrypted_content":"gAAAA'


class Held(Exception):
    """A Codex has the thread open (its writer lock), or the rollout changed while read."""


def thread_of(name: str) -> str:
    """The thread a rollout's file name says it is of; ``""`` for any other file."""
    match = ROLLOUT_NAME.match(name)
    return match.group(1).lower() if match else ""


def packed(path: Path) -> bool:
    return path.name.endswith(".zst")


def iter_lines(path: Path):
    """Yield a rollout's lines as written, each with its newline; a ``.zst`` one streamed."""
    if packed(path):
        import zstandard
        with open(path, "rb") as raw:
            with zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True) as reader:
                for line in io.BufferedReader(reader):
                    yield line
        return
    with open(path, "rb") as raw:
        for line in raw:
            yield line


def read_lines(path: Path) -> list[bytes]:
    """A rollout's lines as written, each with its newline; a ``.zst`` one unpacked."""
    return list(iter_lines(path))


def _meta(line: bytes) -> Optional[dict]:
    if b'"session_meta"' not in line[:1024]:
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) and record.get("type") == "session_meta" else None


def paginated(meta: dict) -> bool:
    return ((meta.get("payload") or {}).get("history_mode")) == "paginated"


def fit_line(line: bytes, out: bytes, paged: bool) -> tuple[bytes, bool]:
    """``out`` in ``line``'s place at ``line``'s length, padded with spaces
    after its JSON; ``(line, False)`` when ``out`` is longer and the rollout
    keeps places by byte (magpie ``fitLine``)."""
    body = line.rstrip(b"\r\n")
    end = line[len(body):]
    new = out.rstrip(b"\r\n").rstrip(b" ")
    if len(new) > len(body):
        return (line, False) if paged else (new + end, True)
    return new + b" " * (len(body) - len(new)) + end, True


def _retire(item: dict) -> Optional[dict]:
    """A reasoning item OpenAI didn't seal, as :data:`RETIRED`; ``None`` for any other item."""
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return None
    sealed = item.get("encrypted_content")
    if isinstance(sealed, str) and sealed.startswith("gAAAA"):
        return None  # OpenAI's own
    return {k: (RETIRED if k == "type" else v) for k, v in item.items() if k not in ("id", "encrypted_content")}


def _dump(record: dict) -> bytes:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def port_line(line: bytes) -> tuple[bytes, bool]:
    """A rollout line with its unsealed reasoning items retired."""
    count = line.count(_REASONING)
    if not count or (count <= line.count(_OPENAI_SEALED) and b'"type":"compacted"' not in line[:256]):
        return line, False
    try:
        record = json.loads(line)
    except ValueError:
        return line, False
    if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
        return line, False
    payload = record["payload"]
    if record.get("type") == "response_item":
        retired = _retire(payload)
        if retired is None:
            return line, False
        record["payload"] = retired
    elif record.get("type") == "compacted" and isinstance(payload.get("replacement_history"), list):
        history = payload["replacement_history"]
        kept = [item for item in history if _retire(item) is None
                and not (isinstance(item, dict) and item.get("type") == RETIRED)]
        if len(kept) == len(history):
            return line, False
        payload["replacement_history"] = kept
    else:
        return line, False
    return _dump(record) + line[len(line.rstrip(b"\r\n")):], True


# Codex's writer locks (codex-rs/rollout/src/writer_lock.rs)

@contextlib.contextmanager
def _flock(path: Path, *, wait: bool, create: bool) -> Iterator[bool]:
    """``path`` locked as a Codex writer locks it (Rust's ``File::lock``); yields whether it was taken."""
    from openprogram.host._platform import locking
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        yield True  # never made: no Codex holds it
        return
    except OSError:
        yield False
        return
    try:
        try:
            locking.whole_file_flock(fd, locking.LOCK_EX | (0 if wait else locking.LOCK_NB))
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            locking.whole_file_flock(fd, locking.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def take_thread(home: Path, thread: str, *, create: bool = False) -> Iterator[None]:
    """Hold ``thread``'s writer lock in ``home`` as a Codex writer takes it,
    under the coordination lock every Codex writer takes first; :class:`Held`
    when a Codex holds it (magpie ``takeThread``, ``holdCodexThread``). With
    ``create`` the lock file is made, so a Codex resuming the thread meanwhile
    is turned away, and taken away again after."""
    locks = home / "thread-writer-locks"
    if not locks.is_dir():
        yield
        return
    lock = locks / f"{thread.lower()}.lock"
    made = create and not lock.exists()
    with _flock(locks / ".coordination.lock", wait=True, create=True) as coordinated:
        if not coordinated:
            raise Held(thread)
        free = False
        try:
            with _flock(lock, wait=False, create=create) as free:
                if not free:
                    raise Held(thread)
                yield
        finally:
            # Once it is closed, as Windows deletes no open file; the
            # coordination lock still keeps every Codex from taking it.
            if made and free:
                with contextlib.suppress(OSError):
                    lock.unlink()


def rewrite(home: Path, path: Path, edit: Callable[[bytes, bool], tuple[bytes, bool]], *,
            locked: bool = True) -> bool:
    """Write the rollout at ``path`` with each line as ``edit(line, paged)``
    gives it, if one changed; whether it did. Written beside it and renamed
    over it with its mode and time, under the thread's writer lock unless the
    caller holds it (``locked=False``); :class:`Held` when a Codex has it."""
    from openprogram.host._platform.filesystem import replace_file
    stat = path.stat()
    lines = read_lines(path)
    paged = False
    out, changed = [], False
    for line in lines:
        meta = _meta(line)
        if meta is not None and not out:
            paged = paginated(meta)
        new, did = edit(line, paged)
        changed = changed or did
        out.append(new)
    if not changed:
        return False
    data = b"".join(out)
    if packed(path):
        import zstandard
        data = zstandard.ZstdCompressor().compress(data)
    fd, partial = tempfile.mkstemp(prefix=f".openprogram-{path.name}-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(partial, stat.st_mode & 0o7777)
        os.utime(partial, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        lock = take_thread(home, thread_of(path.name) or path.stem) if locked else contextlib.nullcontext()
        with lock:
            now = path.stat()
            if now.st_size != stat.st_size or now.st_mtime_ns != stat.st_mtime_ns:
                raise Held(str(path))  # written to since it was read: a Codex had it
            replace_file(partial, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(partial)
    return True


def rollouts(home: Path, since: float = 0.0) -> list[Path]:
    """The rollouts of ``home`` written at or after ``since``."""
    found = []
    for folder in ("sessions", "archived_sessions"):
        for root, _dirs, names in os.walk(home / folder):
            for name in names:
                if name.startswith("rollout-") and (name.endswith(".jsonl") or name.endswith(".jsonl.zst")):
                    path = Path(root) / name
                    try:
                        if path.stat().st_mtime >= since:
                            found.append(path)
                    except OSError:
                        continue
    return found


def _portable(home: Path, path: Path) -> bool:
    """Whether the rollout at ``path`` was written portable; :class:`Held` for one a Codex has."""
    ours = True

    def edit(line: bytes, paged: bool) -> tuple[bytes, bool]:
        nonlocal ours
        meta = _meta(line)
        if meta is not None and (meta.get("payload") or {}).get("model_provider", "") not in PORTABLE_PROVIDERS:
            ours = False
        if not ours:
            return line, False
        out, changed = port_line(line)
        return fit_line(line, out, paged) if changed else (line, False)

    with take_thread(home, thread_of(path.name) or path.stem):
        pass  # one a Codex has open is left before it is read
    return rewrite(home, path, edit)


def _state_path() -> Path:
    from openprogram.state.paths import get_state_dir
    # what a pass keeps between passes: lost, the next pass reads every rollout again
    return get_state_dir() / "cache" / "codex-portable.json"


#: How far before a pass began the next one looks again: a file's time can be
#: coarser than the clock (magpie ``codexPortSlack``).
SLACK_SECONDS = 120.0


def port_rollouts(home: Path) -> tuple[list[Path], list[Path]]:
    """Make ``home``'s rollouts portable: those written since the last whole
    pass and those a Codex held then. ``(rewritten, held)``."""
    if not (home / "thread-writer-locks").is_dir():
        return [], []
    key = str(home.expanduser().resolve())
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    was = state.get(key) if isinstance(state.get(key), dict) else {}
    since = float(was.get("since") or 0) - SLACK_SECONDS if was.get("since") else 0.0
    start = time.time()
    due = list(dict.fromkeys([*[Path(p) for p in was.get("pending") or [] if Path(p).is_file()],
                              *rollouts(home, since)]))
    rewritten, held = [], []
    for path in due:
        try:
            if _portable(home, path):
                rewritten.append(path)
        except Held:
            held.append(path)
        except (OSError, ValueError) as exc:
            _log.info("Codex rollout %s not made portable: %s", path, exc)
    state[key] = {"since": start, "pending": [str(p) for p in held]}
    try:
        _state_path().parent.mkdir(parents=True, exist_ok=True)
        _state_path().write_text(json.dumps(state, indent=1), encoding="utf-8")
    except OSError as exc:
        _log.info("Codex portable state not kept: %s", exc)
    if rewritten:
        _log.info("%d Codex rollout(s) made portable for OpenAI", len(rewritten))
    return rewritten, held


def port_thread(home: Path, thread_id: str) -> bool:
    """Make one thread's rollouts portable; whether any was rewritten (one a
    Codex holds is left as it is)."""
    if not (home / "thread-writer-locks").is_dir():
        return False
    changed = False
    for path in rollouts(home):
        if thread_id in path.name:
            try:
                changed = _portable(home, path) or changed
            except Held:
                _log.info("Codex rollout %s is open in a Codex; left as it is", path)
            except (OSError, ValueError) as exc:
                _log.info("Codex rollout %s not made portable: %s", path, exc)
    return changed
