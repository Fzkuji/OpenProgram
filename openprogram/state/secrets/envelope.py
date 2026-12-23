"""At-rest authenticated envelope encryption, key rotation, and BYOK/KMS management.

Supports AES-256-GCM when ``cryptography`` is available and falls back to
pure-stdlib HKDF-SHA256 + SHA-256-CTR + Encrypt-then-MAC HMAC-SHA256 so every
installation gets authenticated confidentiality with zero hard dependency.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file, restrict_to_user, sync_directory
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable, Protocol, runtime_checkable
import urllib.error
from urllib.parse import quote as _url_quote
import urllib.request

_log = logging.getLogger(__name__)

ENVELOPE_MARKER = "__op_envelope__"
ENVELOPE_VERSION = 1

_MASTER_KEY_ENV = "OPENPROGRAM_MASTER_KEY"
_ENCRYPT_SECRETS_ENV = "OPENPROGRAM_ENCRYPT_SECRETS"
_KEY_LOCK = threading.Lock()
_KEYRING_CACHE: dict[tuple[str, int, int, str], tuple[str, dict[str, bytes]]] = {}
_VAULT_KEY_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_B64_STD_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_B64_URL_RE = re.compile(r"^[A-Za-z0-9_-]+=*$")


class EnvelopeDecryptionError(ValueError):
    """Raised when an encrypted secret envelope cannot be authenticated or decrypted."""


class KMSError(ValueError):
    """Raised when an external or local KMS wrap/unwrap operation fails."""


def encrypt_secrets_enabled() -> bool:
    """Return True when secrets-at-rest encryption is enabled via environment."""
    return os.environ.get(_ENCRYPT_SECRETS_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _decode_master_key(raw: str, *, strict: bool = False) -> bytes | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _HEX_RE.fullmatch(cleaned):
        return bytes.fromhex(cleaned)
    padded = cleaned + "=" * (-len(cleaned) % 4)
    if _B64_STD_RE.fullmatch(padded):
        decoded = base64.b64decode(padded.encode("ascii"), validate=True)
        if len(decoded) >= 16:
            return hashlib.sha256(decoded).digest() if len(decoded) != 32 else decoded
    if _B64_URL_RE.fullmatch(padded):
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        if len(decoded) >= 16:
            return hashlib.sha256(decoded).digest() if len(decoded) != 32 else decoded
    if strict:
        raise ValueError("corrupt master.key format")
    return hashlib.sha256(cleaned.encode("utf-8")).digest()


def _normalize_key(master_key: bytes) -> bytes:
    raw = bytes(master_key)
    return hashlib.sha256(raw).digest() if len(raw) != 32 else raw


def _key_id(key: bytes) -> str:
    return "mk_" + hashlib.sha256(b"openprogram-kid:" + key).hexdigest()[:12]


def _resolve_state_dir(state_dir: Path | str | None) -> Path:
    if state_dir is None:
        from openprogram.state.paths import get_state_dir

        return Path(get_state_dir())
    return Path(state_dir)


def _atomic_private_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp, path)
        restrict_to_user(path)
        sync_directory(path.parent)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _read_keyring_file_detailed(
    keyring_path: Path,
) -> tuple[str | None, dict[str, bytes], dict[str, dict[str, Any]], float | None]:
    if not keyring_path.is_file():
        return None, {}, {}, None
    try:
        payload = json.loads(keyring_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("corrupt master.keyring.json format") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("keys"), dict):
        raise ValueError("corrupt master.keyring.json format")
    keys: dict[str, bytes] = {}
    for kid, raw_hex in payload["keys"].items():
        if not isinstance(kid, str) or not isinstance(raw_hex, str):
            raise ValueError("corrupt master.keyring.json key entry")
        decoded = _decode_master_key(raw_hex, strict=True)
        if decoded is None:
            raise ValueError("empty key entry in master.keyring.json")
        keys[kid] = decoded
    active_kid = payload.get("active_kid")
    if active_kid is not None and (not isinstance(active_kid, str) or active_kid not in keys):
        raise ValueError("invalid active_kid in master.keyring.json")
    raw_upd = payload.get("updated_at")
    updated_at = (
        float(raw_upd)
        if isinstance(raw_upd, (int, float)) and not isinstance(raw_upd, bool)
        else keyring_path.stat().st_mtime
    )
    raw_meta = payload.get("key_metadata")
    meta: dict[str, dict[str, Any]] = {}
    if isinstance(raw_meta, dict):
        for kid in keys:
            entry = raw_meta.get(kid)
            if isinstance(entry, dict) and isinstance(entry.get("created_at"), (int, float)) and not isinstance(entry.get("created_at"), bool):
                meta[kid] = {"created_at": float(entry["created_at"])}
    return active_kid, keys, meta, updated_at


def _read_keyring_file(keyring_path: Path) -> tuple[str | None, dict[str, bytes]]:
    active_kid, keys, _meta, _upd = _read_keyring_file_detailed(keyring_path)
    return active_kid, keys


def _write_keyring_file(
    keyring_path: Path,
    *,
    active_kid: str,
    keys: dict[str, bytes],
    key_metadata: dict[str, dict[str, Any]] | None = None,
) -> None:
    now = time.time()
    clean_meta: dict[str, dict[str, Any]] = {}
    for kid in keys:
        existing = (key_metadata or {}).get(kid) or {}
        created = existing.get("created_at")
        clean_meta[kid] = {
            "created_at": float(created)
            if isinstance(created, (int, float)) and not isinstance(created, bool)
            else now
        }
    payload = {
        "v": 1,
        "active_kid": active_kid,
        "updated_at": now,
        "keys": {kid: key.hex() for kid, key in keys.items()},
        "key_metadata": clean_meta,
    }
    _atomic_private_write_text(
        keyring_path,
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _stat_fingerprint(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
        return (int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return (-1, -1, -1)


def resolve_keyring(state_dir: Path | str | None = None) -> tuple[str, dict[str, bytes]]:
    """Resolve ``(active_kid, {kid: key_bytes})`` from env, ``master.keyring.json``, and ``master.key``."""
    base = _resolve_state_dir(state_dir)
    key_path = base / "master.key"
    keyring_path = base / "master.keyring.json"
    lock_path = base / ".master.key.lock"
    from openprogram.host._platform import locking

    env_val = os.environ.get(_MASTER_KEY_ENV, "")
    env_key = _decode_master_key(env_val, strict=False) if env_val.strip() else None

    with _KEY_LOCK:
        cache_key = (str(base), _stat_fingerprint(keyring_path), _stat_fingerprint(key_path), env_val)
        cached = _KEYRING_CACHE.get(cache_key)
        if cached is not None:
            return cached[0], dict(cached[1])
        base.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            locking.flock(lock_fd, locking.LOCK_EX)
            try:
                active_kid, keys = _read_keyring_file(keyring_path)
                keyring_had_active = active_kid is not None
                if key_path.is_file():
                    file_key = _decode_master_key(key_path.read_text(encoding="utf-8"), strict=True)
                    if file_key is not None:
                        file_kid = _key_id(file_key)
                        keys.setdefault(file_kid, file_key)
                        if active_kid is None:
                            active_kid = file_kid
                if active_kid is None and env_key is None:
                    new_key = secrets.token_bytes(32)
                    new_kid = _key_id(new_key)
                    keys[new_kid] = new_key
                    active_kid = new_kid
                    _atomic_private_write_text(key_path, new_key.hex() + "\n", encoding="ascii")
                if env_key is not None:
                    env_kid = _key_id(env_key)
                    keys[env_kid] = env_key
                    if not keyring_had_active:
                        active_kid = env_kid
                assert active_kid is not None
                cache_key2 = (str(base), _stat_fingerprint(keyring_path), _stat_fingerprint(key_path), env_val)
                if len(_KEYRING_CACHE) >= 32:
                    _KEYRING_CACHE.clear()
                _KEYRING_CACHE[cache_key2] = (active_kid, dict(keys))
                return active_kid, keys
            finally:
                locking.flock(lock_fd, locking.LOCK_UN)
        finally:
            os.close(lock_fd)


def resolve_master_key(state_dir: Path | str | None = None) -> tuple[str, bytes]:
    """Resolve the active 256-bit master key from env or ``<state_dir>/master.key``."""
    active_kid, keys = resolve_keyring(state_dir)
    return active_kid, keys[active_kid]


def rotate_master_key(
    state_dir: Path | str | None = None,
    *,
    new_master_key: bytes | None = None,
) -> tuple[str, str]:
    """Generate or register a new active master key while keeping prior keys for decryption."""
    base = _resolve_state_dir(state_dir)
    key_path = base / "master.key"
    keyring_path = base / "master.keyring.json"
    lock_path = base / ".master.key.lock"
    from openprogram.host._platform import locking

    env_val = os.environ.get(_MASTER_KEY_ENV, "")
    env_key = _decode_master_key(env_val, strict=False) if env_val.strip() else None

    next_key = (
        _normalize_key(new_master_key)
        if new_master_key is not None
        else secrets.token_bytes(32)
    )
    next_kid = _key_id(next_key)

    with _KEY_LOCK:
        base.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            locking.flock(lock_fd, locking.LOCK_EX)
            try:
                old_kid, keys, key_meta, upd_at = _read_keyring_file_detailed(keyring_path)
                now_ts = time.time()
                if key_path.is_file():
                    file_key = _decode_master_key(key_path.read_text(encoding="utf-8"), strict=True)
                    if file_key is not None:
                        file_kid = _key_id(file_key)
                        keys.setdefault(file_kid, file_key)
                        if file_kid not in key_meta:
                            key_meta[file_kid] = {"created_at": float(key_path.stat().st_mtime)}
                        if old_kid is None:
                            old_kid = file_kid
                if env_key is not None:
                    env_kid = _key_id(env_key)
                    keys.setdefault(env_kid, env_key)
                    if env_kid not in key_meta:
                        key_meta[env_kid] = {"created_at": float(upd_at or now_ts)}
                    if old_kid is None:
                        old_kid = env_kid
                if old_kid is None:
                    seed_key = secrets.token_bytes(32)
                    old_kid = _key_id(seed_key)
                    keys[old_kid] = seed_key
                    key_meta[old_kid] = {"created_at": float(upd_at or now_ts)}
                keys[next_kid] = next_key
                key_meta[next_kid] = {"created_at": now_ts}
                _write_keyring_file(keyring_path, active_kid=next_kid, keys=keys, key_metadata=key_meta)
                _atomic_private_write_text(key_path, next_key.hex() + "\n", encoding="ascii")
                return old_kid, next_kid
            finally:
                _KEYRING_CACHE.clear()
                locking.flock(lock_fd, locking.LOCK_UN)
        finally:
            os.close(lock_fd)


def get_keyring_metadata(state_dir: Path | str | None = None) -> dict[str, Any]:
    """Return non-secret key lifecycle metadata (`created_at`, active status) for all keyring keys."""
    base = _resolve_state_dir(state_dir)
    active_kid, keys = resolve_keyring(base)
    keyring_path = base / "master.keyring.json"
    key_path = base / "master.key"
    _kr_active, _kr_keys, raw_meta, upd_at = _read_keyring_file_detailed(keyring_path)
    default_ts = float(upd_at) if upd_at is not None else (
        float(key_path.stat().st_mtime) if key_path.is_file() else None
    )
    entries: dict[str, dict[str, Any]] = {}
    for kid in keys:
        created = raw_meta.get(kid, {}).get("created_at")
        eff_created = float(created) if isinstance(created, (int, float)) else default_ts
        entries[kid] = {
            "created_at": eff_created,
            "is_active": kid == active_kid,
        }
    return {
        "active_kid": active_kid,
        "key_count": len(entries),
        "keys": entries,
    }


def check_rotation_policy(
    state_dir: Path | str | None = None,
    *,
    max_key_age_days: float = 90.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Evaluate active master key age against *max_key_age_days*."""
    meta = get_keyring_metadata(state_dir)
    active_kid = str(meta["active_kid"])
    active_info = meta["keys"].get(active_kid) or {}
    eff_now = time.time() if now is None else float(now)
    raw_created = active_info.get("created_at")
    max_days = max(1.0, float(max_key_age_days))
    if raw_created is None:
        return {
            "status": "env_managed",
            "rotation_due": False,
            "active_kid": active_kid,
            "active_created_at": None,
            "active_key_age_days": 0.0,
            "max_key_age_days": max_days,
            "key_count": int(meta["key_count"]),
        }
    created_at = float(raw_created)
    age_days = max(0.0, (eff_now - created_at) / 86400.0)
    rotation_due = age_days >= max_days
    return {
        "status": "rotation_due" if rotation_due else "compliant",
        "rotation_due": rotation_due,
        "active_kid": active_kid,
        "active_created_at": created_at,
        "active_key_age_days": round(age_days, 3),
        "max_key_age_days": max_days,
        "key_count": int(meta["key_count"]),
    }


def _hkdf_expand(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = bytearray()
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes((counter,)), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _xor_keystream(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        pad = hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest()
        chunk = data[offset : offset + len(pad)]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ pad[i]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def _aead_encrypt_raw(key: bytes, plaintext: bytes, aad: bytes) -> tuple[str, bytes, bytes, bytes]:
    nonce = secrets.token_bytes(12)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        ct_and_tag = AESGCM(key).encrypt(nonce, plaintext, aad)
        return "aes-256-gcm", nonce, ct_and_tag[:-16], ct_and_tag[-16:]
    except ImportError:
        enc_key = _hkdf_expand(key, nonce, b"enc", 32)
        mac_key = _hkdf_expand(key, nonce, b"mac", 32)
        ct = _xor_keystream(enc_key, nonce, plaintext)
        tag = hmac.new(mac_key, aad + nonce + ct, hashlib.sha256).digest()
        return "hkdf-sha256-ctr-hmac", nonce, ct, tag


def _aead_decrypt_raw(
    key: bytes,
    alg: str,
    nonce: bytes,
    ct: bytes,
    tag: bytes,
    aad: bytes,
) -> bytes:
    if alg == "aes-256-gcm":
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            return AESGCM(key).decrypt(nonce, ct + tag, aad)
        except InvalidTag as exc:
            raise EnvelopeDecryptionError("envelope authentication failed") from exc
    if alg == "hkdf-sha256-ctr-hmac":
        enc_key = _hkdf_expand(key, nonce, b"enc", 32)
        mac_key = _hkdf_expand(key, nonce, b"mac", 32)
        expected_tag = hmac.new(mac_key, aad + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(expected_tag, tag):
            raise EnvelopeDecryptionError("envelope authentication failed")
        return _xor_keystream(enc_key, nonce, ct)
    raise ValueError(f"unsupported envelope algorithm: {alg!r}")


def is_envelope(value: Any) -> bool:
    """Return True when ``value`` is a decoded JSON envelope or serialized envelope bytes/str."""
    if isinstance(value, (bytes, bytearray)):
        try:
            value = json.loads(bytes(value).decode("utf-8"))
        except Exception:
            return False
    elif isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return False
    return (
        isinstance(value, dict)
        and value.get(ENVELOPE_MARKER) is True
        and isinstance(value.get("ct"), str)
        and isinstance(value.get("nonce"), str)
    )


def encrypt_bytes(
    plaintext: bytes,
    *,
    master_key: bytes | None = None,
    state_dir: Path | str | None = None,
    aad: bytes = b"openprogram-secret-v1",
) -> dict[str, Any]:
    """Encrypt ``plaintext`` into an authenticated JSON envelope dict."""
    if master_key is None:
        kid, key = resolve_master_key(state_dir)
    else:
        key = _normalize_key(master_key)
        kid = _key_id(key)
    alg, nonce, ct, tag = _aead_encrypt_raw(key, plaintext, aad)
    return {
        ENVELOPE_MARKER: True,
        "v": ENVELOPE_VERSION,
        "alg": alg,
        "kid": kid,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def decrypt_bytes(
    envelope: dict[str, Any] | bytes | str,
    *,
    master_key: bytes | None = None,
    state_dir: Path | str | None = None,
    keyring: dict[str, bytes] | None = None,
    aad: bytes = b"openprogram-secret-v1",
) -> bytes:
    """Authenticate and decrypt a JSON envelope created by :func:`encrypt_bytes`."""
    if isinstance(envelope, (bytes, bytearray)):
        doc = json.loads(bytes(envelope).decode("utf-8"))
    elif isinstance(envelope, str):
        doc = json.loads(envelope)
    else:
        doc = envelope
    if not is_envelope(doc):
        raise ValueError("not an OpenProgram encrypted envelope")
    nonce = base64.b64decode(str(doc["nonce"]))
    ct = base64.b64decode(str(doc["ct"]))
    tag = base64.b64decode(str(doc["tag"]))
    alg = str(doc.get("alg") or "")
    if master_key is not None:
        return _aead_decrypt_raw(_normalize_key(master_key), alg, nonce, ct, tag, aad)
    if keyring is not None:
        resolved_keys = keyring
        active_kid = next(iter(keyring), None)
    else:
        active_kid, resolved_keys = resolve_keyring(state_dir)
    kid = doc.get("kid")
    if isinstance(kid, str) and kid:
        if kid not in resolved_keys:
            raise EnvelopeDecryptionError(f"unknown envelope key id: {kid}")
        return _aead_decrypt_raw(resolved_keys[kid], alg, nonce, ct, tag, aad)
    if not resolved_keys:
        raise EnvelopeDecryptionError("no master key available for decryption")
    # Legacy v1 envelope without kid: try active key first, then prior keyring keys.
    ordered_kids = []
    if active_kid is not None and active_kid in resolved_keys:
        ordered_kids.append(active_kid)
    for rk in resolved_keys:
        if rk != active_kid:
            ordered_kids.append(rk)
    last_exc: Exception | None = None
    for rk in ordered_kids:
        try:
            return _aead_decrypt_raw(resolved_keys[rk], alg, nonce, ct, tag, aad)
        except EnvelopeDecryptionError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def rotate_envelope(
    envelope: dict[str, Any] | bytes | str,
    *,
    old_master_key: bytes | None = None,
    new_master_key: bytes,
    state_dir: Path | str | None = None,
    aad: bytes = b"openprogram-secret-v1",
) -> dict[str, Any]:
    """Decrypt with ``old_master_key`` and re-encrypt under ``new_master_key``."""
    plaintext = decrypt_bytes(envelope, master_key=old_master_key, state_dir=state_dir, aad=aad)
    return encrypt_bytes(plaintext, master_key=new_master_key, aad=aad)


def _canonical_kms_aad(key_id: str, context: dict[str, str] | None) -> bytes:
    ctx_items = sorted((str(k), str(v)) for k, v in (context or {}).items())
    return json.dumps({"key_id": key_id, "context": ctx_items}, separators=(",", ":")).encode("utf-8")


@runtime_checkable
class KMSProvider(Protocol):
    """Contract for wrapping and unwrapping 256-bit data encryption keys (DEKs)."""

    @property
    def provider_name(self) -> str: ...

    def generate_data_key(
        self,
        key_id: str,
        context: dict[str, str] | None = None,
    ) -> tuple[bytes, str]: ...

    def unwrap_data_key(
        self,
        key_id: str,
        wrapped_key: str,
        context: dict[str, str] | None = None,
    ) -> bytes: ...


class LocalKMSProvider:
    """Offline KMS provider wrapping DEKs with OpenProgram's local authenticated envelope cipher."""

    def __init__(
        self,
        *,
        master_key: bytes | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self._master_key = _normalize_key(master_key) if master_key is not None else None
        self._state_dir = Path(state_dir) if state_dir is not None else None

    @property
    def provider_name(self) -> str:
        return "local"

    def generate_data_key(
        self,
        key_id: str,
        context: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        if not key_id.strip():
            raise KMSError("kms key_id must be non-empty")
        dek = secrets.token_bytes(32)
        env = encrypt_bytes(
            dek,
            master_key=self._master_key,
            state_dir=self._state_dir,
            aad=_canonical_kms_aad(key_id, context),
        )
        wrapped = base64.urlsafe_b64encode(
            json.dumps(env, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        return dek, wrapped

    def unwrap_data_key(
        self,
        key_id: str,
        wrapped_key: str,
        context: dict[str, str] | None = None,
    ) -> bytes:
        try:
            raw = base64.urlsafe_b64decode(wrapped_key.encode("ascii"))
            env = json.loads(raw.decode("utf-8"))
            dek = decrypt_bytes(
                env,
                master_key=self._master_key,
                state_dir=self._state_dir,
                aad=_canonical_kms_aad(key_id, context),
            )
        except Exception as exc:
            raise KMSError(f"failed to unwrap local DEK: {exc}") from exc
        if len(dek) != 32:
            raise KMSError("unwrapped DEK has invalid length")
        return dek


class AWSKMSProvider:
    """AWS KMS provider using a boto3-compatible client for GenerateDataKey/Decrypt."""

    def __init__(
        self,
        *,
        region_name: str | None = None,
        client: Any | None = None,
    ) -> None:
        self._region_name = region_name
        self._client = client

    @property
    def provider_name(self) -> str:
        return "aws_kms"

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import boto3  # type: ignore[import-untyped]
        except ImportError as exc:
            raise KMSError("boto3 is required for AWSKMSProvider without an injected client") from exc
        self._client = boto3.client("kms", region_name=self._region_name)
        return self._client

    def generate_data_key(
        self,
        key_id: str,
        context: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        if not key_id.strip():
            raise KMSError("AWS KMS key_id must be non-empty")
        kwargs: dict[str, Any] = {"KeyId": key_id, "KeySpec": "AES_256"}
        if context:
            kwargs["EncryptionContext"] = {str(k): str(v) for k, v in context.items()}
        try:
            resp = self._get_client().generate_data_key(**kwargs)
            plaintext = bytes(resp["Plaintext"])
            blob = bytes(resp["CiphertextBlob"])
        except KMSError:
            raise
        except Exception as exc:
            raise KMSError(f"AWS KMS generate_data_key failed: {exc}") from exc
        if len(plaintext) != 32:
            raise KMSError("AWS KMS returned unexpected DEK length")
        return plaintext, base64.b64encode(blob).decode("ascii")

    def unwrap_data_key(
        self,
        key_id: str,
        wrapped_key: str,
        context: dict[str, str] | None = None,
    ) -> bytes:
        try:
            blob = base64.b64decode(wrapped_key.encode("ascii"))
        except Exception as exc:
            raise KMSError("invalid wrapped AWS KMS ciphertext blob") from exc
        kwargs: dict[str, Any] = {"CiphertextBlob": blob, "KeyId": key_id}
        if context:
            kwargs["EncryptionContext"] = {str(k): str(v) for k, v in context.items()}
        try:
            resp = self._get_client().decrypt(**kwargs)
            plaintext = bytes(resp["Plaintext"])
        except KMSError:
            raise
        except Exception as exc:
            raise KMSError(f"AWS KMS decrypt failed: {exc}") from exc
        if len(plaintext) != 32:
            raise KMSError("AWS KMS returned unexpected unwrapped DEK length")
        return plaintext


class VaultTransitKMSProvider:
    """HashiCorp Vault Transit secrets engine provider (datakey/plaintext + decrypt)."""

    def __init__(
        self,
        *,
        vault_addr: str | None = None,
        token: str | None = None,
        mount_path: str = "transit",
        transport: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._vault_addr = (vault_addr or os.environ.get("VAULT_ADDR") or "").rstrip("/")
        self._token = token or os.environ.get("VAULT_TOKEN") or ""
        self._mount = mount_path.strip("/") or "transit"
        self._transport = transport
        self._timeout_s = max(1.0, float(timeout_s))

    @property
    def provider_name(self) -> str:
        return "vault_transit"

    @staticmethod
    def _validate_key_id(key_id: str) -> str:
        clean = str(key_id or "").strip()
        if not clean or not _VAULT_KEY_ID_RE.fullmatch(clean) or ".." in clean:
            raise KMSError(f"invalid Vault Transit key_id: {key_id!r}")
        return _url_quote(clean, safe="")

    def _call(self, rel_path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return self._transport(rel_path, payload)
        if not self._vault_addr or not self._token:
            raise KMSError("VaultTransitKMSProvider requires vault_addr/VAULT_ADDR and token/VAULT_TOKEN")
        if not self._vault_addr.startswith(("https://", "http://")):
            raise KMSError("vault_addr must start with https:// or http://")
        url = f"{self._vault_addr}/v1/{self._mount}/{rel_path.lstrip('/')}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Vault-Token": self._token,
            },
        )

        class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
                raise KMSError("HTTP redirects are forbidden for Vault Transit requests")

        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=self._timeout_s) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except KMSError:
            raise
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
            raise KMSError(f"Vault Transit request failed: {exc}") from exc

    @staticmethod
    def _encode_context(context: dict[str, str] | None) -> str | None:
        if not context:
            return None
        raw = json.dumps({str(k): str(v) for k, v in sorted(context.items())}, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")

    def generate_data_key(
        self,
        key_id: str,
        context: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        safe_kid = self._validate_key_id(key_id)
        body: dict[str, Any] = {"bits": 256}
        encoded_ctx = self._encode_context(context)
        if encoded_ctx is not None:
            body["context"] = encoded_ctx
        resp = self._call(f"datakey/plaintext/{safe_kid}", body)
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict) or not data.get("plaintext") or not data.get("ciphertext"):
            raise KMSError("Vault Transit datakey response missing plaintext/ciphertext")
        dek = base64.b64decode(str(data["plaintext"]))
        if len(dek) != 32:
            raise KMSError("Vault Transit returned unexpected DEK length")
        return dek, str(data["ciphertext"])

    def unwrap_data_key(
        self,
        key_id: str,
        wrapped_key: str,
        context: dict[str, str] | None = None,
    ) -> bytes:
        safe_kid = self._validate_key_id(key_id)
        body: dict[str, Any] = {"ciphertext": wrapped_key}
        encoded_ctx = self._encode_context(context)
        if encoded_ctx is not None:
            body["context"] = encoded_ctx
        resp = self._call(f"decrypt/{safe_kid}", body)
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict) or not data.get("plaintext"):
            raise KMSError("Vault Transit decrypt response missing plaintext")
        dek = base64.b64decode(str(data["plaintext"]))
        if len(dek) != 32:
            raise KMSError("Vault Transit returned unexpected unwrapped DEK length")
        return dek


class GCPKMSProvider:
    """Google Cloud KMS provider wrapping 256-bit DEKs via ``projects/.../cryptoKeys/...``."""

    def __init__(self, *, client: Any = None) -> None:
        self._client = client

    @property
    def provider_name(self) -> str:
        return "gcp_kms"

    def _kms_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from google.cloud import kms  # type: ignore[import-not-found]
        except ImportError as exc:
            raise KMSError("GCPKMSProvider requires the 'google-cloud-kms' package") from exc
        self._client = kms.KeyManagementServiceClient()
        return self._client

    @staticmethod
    def _validate_key_name(key_id: str) -> str:
        clean = str(key_id or "").strip()
        if "/keyRings/" not in clean or "/cryptoKeys/" not in clean or not clean.startswith("projects/"):
            raise KMSError(f"invalid GCP KMS key resource name: {key_id!r}")
        return clean

    @staticmethod
    def _aad(key_id: str, context: dict[str, str] | None) -> bytes:
        return _canonical_kms_aad(key_id, context)

    def generate_data_key(
        self,
        key_id: str,
        context: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        name = self._validate_key_name(key_id)
        dek = secrets.token_bytes(32)
        aad = self._aad(name, context)
        try:
            client = self._kms_client()
            resp = client.encrypt(request={"name": name, "plaintext": dek, "additional_authenticated_data": aad})
        except KMSError:
            raise
        except Exception as exc:
            raise KMSError(f"GCP KMS encrypt failed: {exc}") from exc
        ct = getattr(resp, "ciphertext", None)
        if not isinstance(ct, (bytes, bytearray)) or not ct:
            raise KMSError("GCP KMS encrypt returned empty ciphertext")
        return dek, base64.b64encode(bytes(ct)).decode("ascii")

    def unwrap_data_key(
        self,
        key_id: str,
        wrapped_key: str,
        context: dict[str, str] | None = None,
    ) -> bytes:
        name = self._validate_key_name(key_id)
        aad = self._aad(name, context)
        try:
            ct = base64.b64decode(str(wrapped_key or ""))
        except Exception as exc:
            raise KMSError(f"invalid base64 wrapped_key for GCP KMS: {exc}") from exc
        try:
            resp = self._kms_client().decrypt(
                request={"name": name, "ciphertext": ct, "additional_authenticated_data": aad}
            )
        except KMSError:
            raise
        except Exception as exc:
            raise KMSError(f"GCP KMS decrypt failed: {exc}") from exc
        dek = getattr(resp, "plaintext", None)
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != 32:
            raise KMSError("GCP KMS decrypt returned unexpected DEK length")
        return bytes(dek)


_AZURE_KV_HOST_SUFFIXES = (
    ".vault.azure.net",
    ".vault.usgovcloudapi.net",
    ".vault.azure.cn",
    ".managedhsm.azure.net",
    ".managedhsm.usgovcloudapi.net",
)


class AzureKeyVaultKMSProvider:
    """Azure Key Vault cryptography provider using RSA-OAEP-256 key wrap/unwrap."""

    def __init__(self, *, client_factory: Any = None, credential: Any = None) -> None:
        self._client_factory = client_factory
        self._credential = credential

    @property
    def provider_name(self) -> str:
        return "azure_kv"

    def _crypto_client(self, key_id: str) -> Any:
        from urllib.parse import urlsplit

        clean = str(key_id or "").strip()
        try:
            parsed = urlsplit(clean)
        except ValueError as exc:
            raise KMSError(f"invalid Azure Key Vault key identifier URL: {key_id!r}") from exc
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or not any(host.endswith(suf) for suf in _AZURE_KV_HOST_SUFFIXES)
        ):
            raise KMSError(f"invalid Azure Key Vault key identifier URL: {key_id!r}")
        if self._client_factory is not None:
            return self._client_factory(clean)
        try:
            from azure.identity import DefaultAzureCredential  # type: ignore[import-not-found]
            from azure.keyvault.keys.crypto import CryptographyClient  # type: ignore[import-not-found]
        except ImportError as exc:
            raise KMSError("AzureKeyVaultKMSProvider requires 'azure-identity' and 'azure-keyvault-keys'") from exc
        if self._credential is None:
            self._credential = DefaultAzureCredential()
        return CryptographyClient(clean, credential=self._credential)

    @staticmethod
    def _wrap_alg() -> Any:
        try:
            from azure.keyvault.keys.crypto import KeyWrapAlgorithm  # type: ignore[import-not-found]

            return KeyWrapAlgorithm.rsa_oaep_256
        except ImportError:
            return "RSA-OAEP-256"

    def generate_data_key(
        self,
        key_id: str,
        context: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        del context
        dek = secrets.token_bytes(32)
        try:
            client = self._crypto_client(key_id)
            res = client.wrap_key(self._wrap_alg(), dek)
        except KMSError:
            raise
        except Exception as exc:
            raise KMSError(f"Azure Key Vault wrap_key failed: {exc}") from exc
        ct = getattr(res, "encrypted_key", None)
        if not isinstance(ct, (bytes, bytearray)) or not ct:
            raise KMSError("Azure Key Vault wrap_key returned empty ciphertext")
        return dek, base64.b64encode(bytes(ct)).decode("ascii")

    def unwrap_data_key(
        self,
        key_id: str,
        wrapped_key: str,
        context: dict[str, str] | None = None,
    ) -> bytes:
        del context
        try:
            ct = base64.b64decode(str(wrapped_key or ""))
        except Exception as exc:
            raise KMSError(f"invalid base64 wrapped_key for Azure Key Vault: {exc}") from exc
        try:
            client = self._crypto_client(key_id)
            res = client.unwrap_key(self._wrap_alg(), ct)
        except KMSError:
            raise
        except Exception as exc:
            raise KMSError(f"Azure Key Vault unwrap_key failed: {exc}") from exc
        dek = getattr(res, "key", None)
        if not isinstance(dek, (bytes, bytearray)) or len(dek) != 32:
            raise KMSError("Azure Key Vault unwrap_key returned unexpected DEK length")
        return bytes(dek)


class BYOKKeyManager:
    """Tenant Bring-Your-Own-Key envelope orchestrator backed by a :class:`KMSProvider`."""

    def __init__(
        self,
        *,
        kms_provider: KMSProvider | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self._state_dir = _resolve_state_dir(state_dir)
        self._kms: KMSProvider = kms_provider or LocalKMSProvider(state_dir=self._state_dir)
        self._lock = threading.Lock()
        self._registry_path = self._state_dir / "identity" / "byok_keys.json"

    @contextlib.contextmanager
    def _registry_lock(self, *, create: bool = True, timeout: float = 10.0):
        from openprogram.host._platform import locking

        with self._lock:
            if not create and not self._registry_path.exists():
                yield
                return
            self._registry_path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            lock_path = self._registry_path.with_suffix(self._registry_path.suffix + ".lock")
            descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                deadline = time.monotonic() + max(0.0, timeout)
                while True:
                    try:
                        locking.flock(descriptor, locking.LOCK_EX | locking.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise OSError(f"could not lock {lock_path}") from None
                        time.sleep(0.01)
                restrict_to_user(lock_path)
                try:
                    yield
                finally:
                    locking.flock(descriptor, locking.LOCK_UN)
            finally:
                os.close(descriptor)

    def _load_locked(self) -> dict[str, dict[str, Any]]:
        if not self._registry_path.is_file():
            return {}
        try:
            raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_locked(self, data: dict[str, dict[str, Any]]) -> None:
        self._registry_path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        _atomic_private_write_text(
            self._registry_path,
            json.dumps(data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def register_org_key(
        self,
        org_id: str,
        kms_key_id: str,
        *,
        rotation_interval_days: int = 90,
    ) -> dict[str, Any]:
        """Register or update an organization's BYOK KMS key reference."""
        clean_org = org_id.strip()
        clean_key = kms_key_id.strip()
        if not clean_org or not clean_key:
            raise ValueError("org_id and kms_key_id are required")
        now = time.time()
        with self._registry_lock():
            reg = self._load_locked()
            existing = reg.get(clean_org)
            version = int(existing.get("key_version", 0)) + 1 if isinstance(existing, dict) else 1
            history = list(existing.get("key_history") or ()) if isinstance(existing, dict) else []
            history.append({
                "kms_provider": self._kms.provider_name,
                "kms_key_id": clean_key,
                "key_version": version,
            })
            entry = {
                "org_id": clean_org,
                "kms_provider": self._kms.provider_name,
                "kms_key_id": clean_key,
                "key_version": version,
                "rotation_interval_days": max(1, int(rotation_interval_days)),
                "rotated_at": now,
                "key_history": history,
            }
            reg[clean_org] = entry
            self._save_locked(reg)
            return dict(entry)

    def get_org_key(self, org_id: str) -> dict[str, Any] | None:
        with self._registry_lock(create=False):
            entry = self._load_locked().get(org_id.strip())
            return dict(entry) if isinstance(entry, dict) else None

    def rotate_org_key(
        self,
        org_id: str,
        *,
        new_kms_key_id: str | None = None,
    ) -> dict[str, Any]:
        """Advance the organization's BYOK key version (optionally switching KMS key ID)."""
        clean_org = org_id.strip()
        with self._registry_lock():
            reg = self._load_locked()
            existing = reg.get(clean_org)
            if not isinstance(existing, dict):
                raise KeyError(f"org BYOK key not registered: {clean_org}")
            kms_key_id = (new_kms_key_id or existing["kms_key_id"]).strip()
            next_version = int(existing.get("key_version", 1)) + 1
            history = list(existing.get("key_history") or ())
            if not history:
                history.append({
                    "kms_provider": str(existing.get("kms_provider") or self._kms.provider_name),
                    "kms_key_id": str(existing["kms_key_id"]),
                    "key_version": int(existing.get("key_version", 1)),
                })
            history.append({
                "kms_provider": self._kms.provider_name,
                "kms_key_id": kms_key_id,
                "key_version": next_version,
            })
            updated = {
                **existing,
                "kms_provider": self._kms.provider_name,
                "kms_key_id": kms_key_id,
                "key_version": next_version,
                "rotated_at": time.time(),
                "key_history": history,
            }
            reg[clean_org] = updated
            self._save_locked(reg)
            return dict(updated)

    def needs_rotation(self, org_id: str, *, now: float | None = None) -> bool:
        entry = self.get_org_key(org_id)
        if entry is None:
            return False
        ts = time.time() if now is None else float(now)
        interval_s = float(entry.get("rotation_interval_days", 90)) * 86_400.0
        return (ts - float(entry.get("rotated_at", 0.0))) >= interval_s

    @staticmethod
    def _org_aad(org_id: str, key_version: int, aad: bytes) -> bytes:
        return aad + f"|byok|org={org_id}|v={key_version}".encode("utf-8")

    def encrypt_for_org(
        self,
        org_id: str,
        plaintext: bytes,
        *,
        aad: bytes = b"",
    ) -> dict[str, Any]:
        """Generate an org-bound DEK via KMS, wrap it, and encrypt ``plaintext``."""
        entry = self.get_org_key(org_id)
        if entry is None:
            raise KMSError(f"no BYOK key registered for org {org_id!r}")
        key_version = int(entry["key_version"])
        kms_key_id = str(entry["kms_key_id"])
        ctx = {"org_id": entry["org_id"], "key_version": str(key_version)}
        dek, wrapped_dek = self._kms.generate_data_key(kms_key_id, context=ctx)
        alg, nonce, ct, tag = _aead_encrypt_raw(
            dek,
            plaintext,
            self._org_aad(entry["org_id"], key_version, aad),
        )
        return {
            ENVELOPE_MARKER: True,
            "v": 2,
            "mode": "byok",
            "org_id": entry["org_id"],
            "kms_provider": self._kms.provider_name,
            "kms_key_id": kms_key_id,
            "key_version": key_version,
            "wrapped_dek": wrapped_dek,
            "alg": alg,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
            "tag": base64.b64encode(tag).decode("ascii"),
        }

    def decrypt_for_org(
        self,
        org_id: str,
        envelope: dict[str, Any],
        *,
        aad: bytes = b"",
    ) -> bytes:
        """Unwrap the BYOK DEK via KMS and decrypt an org envelope."""
        if not is_envelope(envelope) or envelope.get("mode") != "byok":
            raise EnvelopeDecryptionError("not a BYOK encrypted envelope")
        if str(envelope.get("org_id") or "") != org_id.strip():
            raise EnvelopeDecryptionError("envelope org_id mismatch")
        clean_org = org_id.strip()
        entry = self.get_org_key(clean_org)
        if entry is None:
            raise EnvelopeDecryptionError(f"no BYOK key registered for org {clean_org!r}")
        env_provider = str(envelope.get("kms_provider") or "")
        if env_provider != self._kms.provider_name:
            raise EnvelopeDecryptionError("envelope kms_provider mismatch")
        key_version = int(envelope.get("key_version") or 1)
        kms_key_id = str(envelope.get("kms_key_id") or "")
        authorized_keys: set[tuple[str, str]] = {
            (str(entry.get("kms_provider") or ""), str(entry.get("kms_key_id") or ""))
        }
        for hist in entry.get("key_history") or ():
            if isinstance(hist, dict):
                authorized_keys.add(
                    (str(hist.get("kms_provider") or ""), str(hist.get("kms_key_id") or ""))
                )
        if (env_provider, kms_key_id) not in authorized_keys:
            raise EnvelopeDecryptionError(f"untrusted BYOK kms_key_id for org {clean_org!r}")
        wrapped_dek = str(envelope.get("wrapped_dek") or "")
        ctx = {"org_id": clean_org, "key_version": str(key_version)}
        dek = self._kms.unwrap_data_key(kms_key_id, wrapped_dek, context=ctx)
        nonce = base64.b64decode(str(envelope["nonce"]))
        ct = base64.b64decode(str(envelope["ct"]))
        tag = base64.b64decode(str(envelope["tag"]))
        alg = str(envelope.get("alg") or "")
        return _aead_decrypt_raw(
            dek,
            alg,
            nonce,
            ct,
            tag,
            self._org_aad(org_id.strip(), key_version, aad),
        )

    def reencrypt_envelope_for_org(
        self,
        org_id: str,
        envelope: dict[str, Any],
        *,
        aad: bytes = b"",
    ) -> dict[str, Any]:
        """Decrypt an older BYOK envelope and re-encrypt it under the current active key version."""
        plaintext = self.decrypt_for_org(org_id, envelope, aad=aad)
        return self.encrypt_for_org(org_id, plaintext, aad=aad)


__all__ = [
    "AWSKMSProvider",
    "AzureKeyVaultKMSProvider",
    "BYOKKeyManager",
    "ENVELOPE_MARKER",
    "ENVELOPE_VERSION",
    "EnvelopeDecryptionError",
    "GCPKMSProvider",
    "KMSError",
    "KMSProvider",
    "LocalKMSProvider",
    "VaultTransitKMSProvider",
    "check_rotation_policy",
    "decrypt_bytes",
    "encrypt_bytes",
    "encrypt_secrets_enabled",
    "get_keyring_metadata",
    "is_envelope",
    "resolve_keyring",
    "resolve_master_key",
    "rotate_envelope",
    "rotate_master_key",
]
