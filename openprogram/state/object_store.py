"""Files stored under a key in one local folder, each written whole and private to the user."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import threading

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file


def normalize_object_key(key: str) -> str:
    """Validate and normalize a relative POSIX object key."""
    if not isinstance(key, str):
        raise ValueError("object key must be a string")
    if "\x00" in key or "\\" in key:
        raise ValueError(f"unsafe object key: {key!r}")
    stripped = key.strip().lstrip("/")
    if not stripped:
        raise ValueError("object key must not be empty")
    parts = stripped.split("/")
    for seg in parts:
        if seg in ("", ".", ".."):
            raise ValueError(f"unsafe path segment in object key: {key!r}")
    return "/".join(parts)


class LocalFSObjectStore:
    """Atomic 0600 local filesystem object store."""

    def __init__(self, root_dir: Path | str) -> None:
        root = Path(root_dir)
        root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self._root = root.resolve()
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        candidate = (self._root / normalize_object_key(key)).resolve()
        if not candidate.is_relative_to(self._root) or candidate == self._root:
            raise ValueError(f"object key escapes storage root: {key!r}")
        return candidate

    def put(self, key: str, data: bytes) -> None:
        target = self._path(key)
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                replace_file(tmp_path, target)
                os.chmod(target, 0o600)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise

    def get(self, key: str) -> bytes | None:
        target = self._path(key)
        if not target.is_file():
            return None
        try:
            return target.read_bytes()
        except FileNotFoundError:
            return None

    def delete(self, key: str) -> bool:
        target = self._path(key)
        with self._lock:
            if not target.is_file():
                return False
            try:
                target.unlink()
                return True
            except FileNotFoundError:
                return False


__all__ = ["LocalFSObjectStore", "normalize_object_key"]
