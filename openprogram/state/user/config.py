"""Reading and writing the user's ``config.json``.

Every layer that reads or changes the user config goes through these four
functions; the file lives at ``openprogram.state.paths.get_config_path()``
(profile-aware). Writes are private (0o600), atomic and file-locked.

- ``read_config()``: the whole file as a dict, ``{}`` when it is missing.
  For read-only use. A file that is not valid JSON is unknown, not empty:
  it is set aside and its last good copy (``config.json.bak``) is read
  instead (``openprogram.state.files.last_good``).
- ``read_config_with_revision()``: a snapshot plus its exact-byte revision,
  for a later ``write_config`` / ``update_config`` that must refuse to
  clobber a concurrent change.
- ``write_config(cfg, expected_revision=...)``: full replace.
- ``update_config(mutator, expected_revision=...)``: the only correct way
  to change *part* of the config.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform import changes
from openprogram.state.paths import get_config_path

#: Signalled after this process wrote the configuration.
CONFIG_TOPIC = "configuration"


def _document(path, raw: bytes | None) -> dict[str, Any]:
    """The config in ``raw``; an unreadable file reads as its last good copy."""
    from openprogram.state.files.last_good import load_json

    config = load_json(path, raw)
    return config if isinstance(config, dict) else {}


_CONFIG_SETTLE_NS = 1_000_000_000
_config_cache_lock = threading.Lock()
_config_cache: tuple[Path, tuple, int, bytes | None, dict[str, Any], bytes | None] | None = None


def clear_config_cache() -> None:
    """Drop the cached parsed ``config.json`` snapshot."""
    global _config_cache
    with _config_cache_lock:
        _config_cache = None


def _file_identity(st: os.stat_result) -> tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def config_identity() -> tuple | None:
    """What stays the same while ``config.json`` does, for one ``stat``.

    ``None`` while the file is so new that another write could leave all of
    it as it is: whoever looks then has to read the file again.
    """
    path = get_config_path()
    now = time.time_ns()
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return (path,)
    return (path, *_file_identity(st)) if st.st_mtime_ns + _CONFIG_SETTLE_NS < now else None


def _serialized_dict_bytes(raw: bytes | None, doc: dict[str, Any]) -> bytes | None:
    """UTF-8 JSON bytes matching ``doc`` for fast fresh-dict decoding on cache hits."""
    if raw is not None:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if parsed == doc:
            return raw
    try:
        return json.dumps(doc).encode("utf-8")
    except (TypeError, ValueError):
        return None


def _read_config_cached() -> tuple[dict[str, Any], bytes | None]:
    """Return the shared cached config dict and its JSON bytes (do not mutate!).

    A script's run on its own model reads no settings: see
    ``openprogram.state.standalone``.
    """
    global _config_cache
    from openprogram.state.standalone import profile_closed
    if profile_closed():
        return {}, b"{}"
    path = get_config_path()
    from openprogram.host._platform.filesystem import retry_sharing_violation

    try:
        st = os.stat(path)
        identity = _file_identity(st)
    except FileNotFoundError:
        identity = ()
        st = None

    with _config_cache_lock:
        held = _config_cache
        if (
            st is not None
            and held is not None
            and held[0] == path
            and held[1] == identity
            and st.st_mtime_ns + _CONFIG_SETTLE_NS < held[2]
        ):
            return held[4], held[5]

    if st is None:
        raw = None
    else:
        try:
            raw = retry_sharing_violation(path.read_bytes)
        except FileNotFoundError:
            raw = None

    read_at = time.time_ns()
    with _config_cache_lock:
        held = _config_cache
        if held is not None and held[0] == path and raw is not None and held[3] == raw:
            _config_cache = (path, identity, read_at, raw, held[4], held[5])
            return held[4], held[5]

    doc = _document(path, raw)
    serialized = _serialized_dict_bytes(raw, doc)
    if raw is not None:
        with _config_cache_lock:
            _config_cache = (path, identity, read_at, raw, doc, serialized)
    return doc, serialized


def read_config() -> dict[str, Any]:
    """The whole config file as a dict, or ``{}`` if it is missing."""
    doc, serialized = _read_config_cached()
    if serialized is not None:
        return json.loads(serialized)
    return copy.deepcopy(doc)


def read_config_value(key: str) -> Any:
    """One top-level value of the config file, a copy the caller may change."""
    doc, _ = _read_config_cached()
    return copy.deepcopy(doc.get(key))


def read_config_with_revision() -> tuple[dict[str, Any], str]:
    """Read a prompt snapshot and its exact-byte revision under the file lock."""
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from openprogram.state.files.private import _private_file_lock, _read_private_bytes, _revision

    with _private_file_lock(path, root=path.parent):
        raw = _read_private_bytes(path, root=path.parent)
        revision = _revision(raw)
    return _document(path, raw), revision


def write_config(cfg: dict[str, Any], *, expected_revision: str | None = None):
    """Replace the whole config file; refuse if ``expected_revision`` is stale."""
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(cfg, indent=2) + "\n"
    from openprogram.state.files.private import _private_atomic_write

    res = _private_atomic_write(
        path,
        lambda handle: handle.write(data.encode("utf-8")),
        root=path.parent,
        expected_revision=expected_revision,
    )
    clear_config_cache()
    changes.signal(CONFIG_TOPIC)
    return res


# In-process lock for the read-modify-write critical section. Cross-process
# safety comes from the file lock acquired inside ``update_config``.
_config_write_lock = threading.Lock()


def update_config(
    mutator: Callable[[dict], Any], *, expected_revision: str | None = None
) -> dict:
    """Atomic read-modify-write of config.json.

    Holds an in-process lock (the worker's threads) AND a cross-process file
    lock (``config.json.lock``: the worker vs the ``openprogram config`` /
    ``openprogram setup`` processes), reads the current config, applies
    ``mutator(cfg)`` in place, writes it back (0o600) and returns it.

    This is the ONLY correct way to change *part* of the config: a bare
    ``read_config()`` ... ``write_config()`` pair races (the later write
    clobbers a concurrent one). ``read_config`` / ``write_config`` remain for
    read-only and full-replace.
    """
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    updated: dict[str, Any] = {}

    def update(raw: bytes | None) -> bytes:
        nonlocal updated
        cfg = _document(path, raw)
        mutator(cfg)
        updated = cfg
        return (json.dumps(cfg, indent=2) + "\n").encode("utf-8")

    with _config_write_lock:
        from openprogram.state.files.private import _private_atomic_update

        _private_atomic_update(
            path,
            update,
            root=path.parent,
            expected_revision=expected_revision,
        )
    clear_config_cache()
    changes.signal(CONFIG_TOPIC)
    return updated
