"""SHA-256 supply-chain pinning and optional Ed25519 signature verification for plugins & skills."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Iterable, Iterator

from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.language import Both
from openprogram.host._platform.locking import advisory_lock
from openprogram.state.paths import get_state_dir

_log = logging.getLogger(__name__)
_SKIP_DIR_NAMES = frozenset({"__pycache__", ".git", ".mypy_cache", ".pytest_cache"})
_HEX64_CHARS = frozenset("0123456789abcdef")


def _is_hex64(value: str) -> bool:
    return len(value) == 64 and all(ch in _HEX64_CHARS for ch in value)


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 of a regular file."""
    target = Path(path)
    if target.is_symlink():
        real = target.resolve()
        if not real.is_file():
            raise ValueError(f"extension file target is invalid: {target}")
        target = real
    h = hashlib.sha256()
    with target.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_directory_sha256(root: Path) -> str:
    """Compute a deterministic recursive SHA-256 digest over *root* rejecting escaping symlinks."""
    base = Path(root).resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"extension directory not found: {base}")

    entries: list[tuple[Path, bool]] = []
    for cur_root, dirs, files in os.walk(base, topdown=True, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIR_NAMES)
        cur_p = Path(cur_root)
        for d in dirs:
            dp = cur_p / d
            if dp.is_symlink():
                if not dp.resolve().is_relative_to(base):
                    raise ValueError(f"symlink escapes extension root: {dp}")
                raise ValueError(f"directory symlink not permitted in extension root: {dp}")
        for fname in sorted(files):
            fp = cur_p / fname
            if fp.is_symlink():
                real_fp = fp.resolve()
                if not real_fp.is_relative_to(base):
                    raise ValueError(f"symlink escapes extension root: {fp}")
                if not real_fp.is_file():
                    raise ValueError(f"invalid file symlink target in extension root: {fp}")
                entries.append((fp, True))
            elif fp.is_file():
                entries.append((fp, False))

    entries.sort(key=lambda item: item[0].relative_to(base).as_posix())
    h = hashlib.sha256()
    for fp, is_sym in entries:
        rel = fp.relative_to(base).as_posix().encode("utf-8")
        if is_sym:
            real_fp = fp.resolve()
            target_rel = real_fp.relative_to(base).as_posix().encode("utf-8")
            size_b = str(real_fp.stat().st_size).encode("ascii")
            h.update(b"L\x00" + rel + b"\x00" + target_rel + b"\x00" + size_b + b"\x00")
            read_target = real_fp
        else:
            size_b = str(fp.stat().st_size).encode("ascii")
            h.update(rel + b"\x00" + size_b + b"\x00")
            read_target = fp
        with read_target.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
    return h.hexdigest()


def verify_ed25519_digest(digest_hex: str, signature_b64: str, pubkey_b64: str) -> bool:
    """Verify an Ed25519 signature over *digest_hex*, failing closed on errors."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        clean_digest = str(digest_hex or "").strip().lower()
        if not _is_hex64(clean_digest):
            return False
        pub_raw = base64.b64decode(pubkey_b64.encode("ascii"), validate=True)
        sig_raw = base64.b64decode(signature_b64.encode("ascii"), validate=True)
        pub = Ed25519PublicKey.from_public_bytes(pub_raw)
        pub.verify(sig_raw, clean_digest.encode("ascii"))
        return True
    except Exception:
        return False


@dataclass(frozen=True)
class ExtensionPin:
    kind: str
    key: str
    sha256: str
    source: str = ""
    pinned_at: float = 0.0
    signature_b64: str | None = None
    pubkey_b64: str | None = None
    #: What the check of an installed skill or plugin found (``skill_scanner``).
    held: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PinsUnreadable(OSError):
    """``extension-pins.json`` is there and cannot be read: what it pins and what it holds back is
    not known, which is not the same as nothing. Nothing is written over it either."""


class ExtensionSupplyChainStore:
    """Thread-safe persistent SHA-256 pin store for plugins and skills (``extension-pins.json``).

    Every method that needs the pins raises :class:`PinsUnreadable` when the file cannot be read."""

    def __init__(self, path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.path = path or (get_state_dir() / "extension-pins.json")
        # The pins as last read, with the file they were read from: every
        # listing of skills asks for one pin per skill.
        self._read: tuple[tuple[int, int, int], dict[str, dict[str, Any]]] | None = None

    @staticmethod
    def _compound_key(kind: str, key: str) -> str:
        k_kind = str(kind or "").strip().lower()
        k_id = str(key or "").strip()
        if not k_kind or not k_id:
            raise ValueError("pin kind and key must be non-empty")
        return f"{k_kind}:{k_id}"

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """One read and write of the pins at a time: the Worker and a
        terminal's ``openprogram skills trust`` must not drop each other's."""
        with self._lock, advisory_lock(self.path.with_name(f"{self.path.name}.lock")):
            yield

    def _load_locked(self) -> dict[str, dict[str, Any]]:
        try:
            found = self.path.stat()
            seen = (found.st_ino, found.st_mtime_ns, found.st_size)
            if self._read is not None and self._read[0] == seen:
                return dict(self._read[1])
            data = json.loads(self.path.read_text(encoding="utf-8"))
            pins = data.get("pins") if isinstance(data, dict) else None
            if not isinstance(pins, dict) or not all(isinstance(row, dict) for row in pins.values()):
                raise ValueError("it holds no pins")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise PinsUnreadable(Both(
                f"{self.path} cannot be read, so no pinned skill or plugin can be checked: {exc}. Restore the file "
                "from a backup, or delete it to begin without pins",
                f"无法读取 {self.path}，因此不能核对已固定的技能和插件：{exc}。请从备份恢复该文件，或将其删除以重新开始",
            )) from exc
        rows = {str(k): dict(v) for k, v in pins.items()}
        self._read = (seen, rows)
        return dict(rows)

    def problem(self) -> str:
        """Why the pins cannot be read, ``""`` when they can."""
        try:
            with self._lock:
                self._load_locked()
        except PinsUnreadable as exc:
            return Both.of(exc)
        return ""

    def _save_locked(self, pins: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps({"version": 1, "pins": pins}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        replace_file(tmp, self.path)
        if os.name == "posix":
            os.chmod(self.path, 0o600)

    def get_pin(self, kind: str, key: str) -> ExtensionPin | None:
        ckey = self._compound_key(kind, key)
        with self._lock:
            row = self._load_locked().get(ckey)
        if not isinstance(row, dict):
            return None
        return ExtensionPin(
            kind=str(row.get("kind") or kind),
            key=str(row.get("key") or key),
            sha256=str(row.get("sha256") or ""),
            source=str(row.get("source") or ""),
            pinned_at=float(row.get("pinned_at") or 0.0),
            signature_b64=str(row["signature_b64"]) if row.get("signature_b64") else None,
            pubkey_b64=str(row["pubkey_b64"]) if row.get("pubkey_b64") else None,
            held=tuple(one for one in row.get("held") or () if isinstance(one, dict)),
        )

    def record_pin(
        self,
        kind: str,
        key: str,
        sha256: str,
        *,
        source: str = "",
        signature_b64: str | None = None,
        pubkey_b64: str | None = None,
        held: Iterable[dict[str, Any]] = (),
    ) -> ExtensionPin:
        ckey = self._compound_key(kind, key)
        clean_sha = str(sha256 or "").strip().lower()
        if not _is_hex64(clean_sha):
            raise ValueError(f"invalid sha256 digest: {sha256!r}")
        if (signature_b64 or pubkey_b64) and not verify_ed25519_digest(
            clean_sha, signature_b64 or "", pubkey_b64 or ""
        ):
            raise ValueError("Ed25519 signature verification failed while recording extension pin")
        pin = ExtensionPin(
            kind=str(kind).strip().lower(),
            key=str(key).strip(),
            sha256=clean_sha,
            source=str(source or "")[:128],
            pinned_at=time.time(),
            signature_b64=signature_b64,
            pubkey_b64=pubkey_b64,
            held=tuple(held),
        )
        with self._changing():
            pins = self._load_locked()
            pins[ckey] = pin.to_dict()
            self._save_locked(pins)
        return pin

    def remove_pin(self, kind: str, key: str) -> bool:
        ckey = self._compound_key(kind, key)
        with self._changing():
            pins = self._load_locked()
            if ckey not in pins:
                return False
            pins.pop(ckey, None)
            self._save_locked(pins)
            return True

    def verify_pin(
        self,
        kind: str,
        key: str,
        observed_sha256: str,
        *,
        auto_pin_missing: bool = False,
        source: str = "",
    ) -> tuple[bool, str]:
        clean_obs = str(observed_sha256 or "").strip().lower()
        if not _is_hex64(clean_obs):
            return False, f"invalid observed sha256 for {kind}:{key}"
        existing = self.get_pin(kind, key)
        if existing is None:
            if auto_pin_missing:
                self.record_pin(kind, key, clean_obs, source=source)
                return True, "auto_pinned"
            return True, "unpinned"
        if existing.pubkey_b64 or existing.signature_b64:
            if not verify_ed25519_digest(
                clean_obs, existing.signature_b64 or "", existing.pubkey_b64 or ""
            ):
                return False, f"Ed25519 signature mismatch for {kind}:{key}"
        if existing.sha256 != clean_obs:
            return (
                False,
                f"SHA-256 supply-chain pin mismatch for {kind}:{key}: expected {existing.sha256[:12]}..., got {clean_obs[:12]}...",
            )
        return True, "verified"


_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: ExtensionSupplyChainStore | None = None


def get_extension_supply_chain_store() -> ExtensionSupplyChainStore:
    global _DEFAULT_STORE
    path = get_state_dir() / "extension-pins.json"
    with _STORE_LOCK:
        if _DEFAULT_STORE is None or _DEFAULT_STORE.path != path:
            _DEFAULT_STORE = ExtensionSupplyChainStore(path)
        return _DEFAULT_STORE


def reset_extension_supply_chain_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        _DEFAULT_STORE = None


__all__ = [
    "ExtensionPin",
    "ExtensionSupplyChainStore",
    "PinsUnreadable",
    "compute_directory_sha256",
    "compute_file_sha256",
    "get_extension_supply_chain_store",
    "reset_extension_supply_chain_store",
    "verify_ed25519_digest",
]
