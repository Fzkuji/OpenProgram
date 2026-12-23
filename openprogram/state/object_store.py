"""Pluggable object storage abstraction for blobs, backups, and sandbox snapshots.

Supports atomic private local filesystem storage (``LocalFSObjectStore``) and
S3-compatible object storage (``S3ObjectStore`` — AWS S3, Cloudflare R2,
MinIO, and GCS S3-interoperability endpoints via optional ``boto3``).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import io
import os

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file, walk
from pathlib import Path
import secrets
import tarfile
import threading
import time
from typing import Any, Literal, Protocol, runtime_checkable

from openprogram.state.paths import get_state_dir

_DEFAULT_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: "ObjectStore | None" = None


@dataclass(frozen=True)
class ObjectMeta:
    """Metadata describing an object stored in an :class:`ObjectStore`."""

    key: str
    size: int
    sha256: str | None = None
    content_type: str | None = None
    etag: str | None = None
    last_modified: float | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class ObjectStore(Protocol):
    """Protocol for pluggable durable blob/object storage backends."""

    backend_name: str

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        ...

    def get(self, key: str) -> bytes | None:
        ...

    def head(self, key: str) -> ObjectMeta | None:
        ...

    def delete(self, key: str) -> bool:
        ...

    def list_keys(self, prefix: str = "", *, limit: int = 1000) -> list[str]:
        ...

    def presign_get(self, key: str, *, expires_s: int = 900) -> str | None:
        ...

    def health_check(self) -> dict[str, Any]:
        ...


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


def _normalize_prefix(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise ValueError("object prefix must be a string")
    clean = prefix.strip().strip("/")
    if not clean:
        return ""
    return normalize_object_key(clean)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_not_found_exc(exc: BaseException) -> bool:
    if isinstance(exc, (FileNotFoundError, KeyError)):
        return True
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        err = resp.get("Error") or {}
        code = str(err.get("Code") or "").strip()
        if code in {"NoSuchKey", "404", "NotFound", "NoSuchBucket"}:
            return True
        meta = resp.get("ResponseMetadata") or {}
        if meta.get("HTTPStatusCode") == 404:
            return True
    return False


class LocalFSObjectStore:
    """Atomic 0600 local filesystem implementation of :class:`ObjectStore`."""

    backend_name = "local"

    def __init__(self, root_dir: Path | str | None = None) -> None:
        base = Path(root_dir) if root_dir is not None else (get_state_dir() / "object_store")
        base.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self._root = base
        self._root_resolved = base.resolve()
        self._lock = threading.Lock()

    @property
    def root_dir(self) -> Path:
        return self._root

    def _resolve_path(self, key: str) -> tuple[str, Path]:
        norm = normalize_object_key(key)
        candidate = (self._root_resolved / norm).resolve()
        if not candidate.is_relative_to(self._root_resolved) or candidate == self._root_resolved:
            raise ValueError(f"object key escapes storage root: {key!r}")
        return norm, candidate

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        norm, target = self._resolve_path(key)
        raw = bytes(data)
        digest = _sha256_hex(raw)
        clean_meta = {str(k): str(v) for k, v in (metadata or {}).items()}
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
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                replace_file(tmp_path, target)
                os.chmod(target, 0o600)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
            st = target.stat()
        return ObjectMeta(
            key=norm,
            size=len(raw),
            sha256=digest,
            content_type=content_type or "application/octet-stream",
            etag=digest,
            last_modified=float(st.st_mtime),
            metadata=clean_meta,
        )

    def get(self, key: str) -> bytes | None:
        _, target = self._resolve_path(key)
        if not target.is_file():
            return None
        try:
            return target.read_bytes()
        except FileNotFoundError:
            return None

    def head(self, key: str) -> ObjectMeta | None:
        norm, target = self._resolve_path(key)
        if not target.is_file():
            return None
        try:
            raw = target.read_bytes()
            st = target.stat()
        except FileNotFoundError:
            return None
        digest = _sha256_hex(raw)
        return ObjectMeta(
            key=norm,
            size=len(raw),
            sha256=digest,
            content_type="application/octet-stream",
            etag=digest,
            last_modified=float(st.st_mtime),
            metadata={},
        )

    def delete(self, key: str) -> bool:
        _, target = self._resolve_path(key)
        with self._lock:
            if not target.is_file():
                return False
            try:
                target.unlink()
                return True
            except FileNotFoundError:
                return False

    def list_keys(self, prefix: str = "", *, limit: int = 1000) -> list[str]:
        norm_prefix = _normalize_prefix(prefix) if prefix.strip() else ""
        lim = max(1, int(limit))
        if not self._root_resolved.is_dir():
            return []
        keys: list[str] = []
        for path in self._root_resolved.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                continue
            rel = path.relative_to(self._root_resolved).as_posix()
            if norm_prefix and not (rel == norm_prefix or rel.startswith(norm_prefix + "/")):
                continue
            keys.append(rel)
        keys.sort()
        return keys[:lim]

    def presign_get(self, key: str, *, expires_s: int = 900) -> str | None:
        self._resolve_path(key)
        return None

    def health_check(self) -> dict[str, Any]:
        ok = self._root.is_dir()
        return {
            "backend": self.backend_name,
            "ok": ok,
            "root_dir": str(self._root),
        }


class S3ObjectStore:
    """S3-compatible object store supporting AWS S3, Cloudflare R2, MinIO, and GCS S3 interop."""

    backend_name = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str = "",
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        client: Any | None = None,
    ) -> None:
        clean_bucket = str(bucket or "").strip()
        if not clean_bucket:
            raise ValueError("S3 bucket must be non-empty")
        self.bucket = clean_bucket
        self.prefix = _normalize_prefix(prefix) if prefix else ""
        self.endpoint_url = endpoint_url.strip() if isinstance(endpoint_url, str) and endpoint_url.strip() else None
        self.region_name = region_name.strip() if isinstance(region_name, str) and region_name.strip() else None
        if client is not None:
            self._client = client
        else:
            try:
                import boto3  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "S3ObjectStore requires the optional 'boto3' package"
                ) from exc
            kwargs: dict[str, Any] = {}
            if self.endpoint_url:
                kwargs["endpoint_url"] = self.endpoint_url
            if self.region_name:
                kwargs["region_name"] = self.region_name
            if access_key_id and secret_access_key:
                kwargs["aws_access_key_id"] = access_key_id
                kwargs["aws_secret_access_key"] = secret_access_key
            self._client = boto3.client("s3", **kwargs)

    def _full_key(self, key: str) -> tuple[str, str]:
        norm = normalize_object_key(key)
        full = f"{self.prefix}/{norm}" if self.prefix else norm
        return norm, full

    def _strip_prefix(self, full_key: str) -> str | None:
        if not self.prefix:
            return full_key
        pref = self.prefix + "/"
        if full_key.startswith(pref):
            return full_key[len(pref):]
        return None

    def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        norm, full = self._full_key(key)
        raw = bytes(data)
        digest = _sha256_hex(raw)
        clean_meta = {str(k): str(v) for k, v in (metadata or {}).items()}
        clean_meta.setdefault("sha256", digest)
        resp = self._client.put_object(
            Bucket=self.bucket,
            Key=full,
            Body=raw,
            ContentType=content_type or "application/octet-stream",
            Metadata=clean_meta,
        )
        etag = None
        if isinstance(resp, dict) and resp.get("ETag") is not None:
            etag = str(resp["ETag"]).strip('"')
        return ObjectMeta(
            key=norm,
            size=len(raw),
            sha256=digest,
            content_type=content_type or "application/octet-stream",
            etag=etag or digest,
            last_modified=time.time(),
            metadata=clean_meta,
        )

    def get(self, key: str) -> bytes | None:
        _, full = self._full_key(key)
        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=full)
        except Exception as exc:
            if _is_not_found_exc(exc):
                return None
            raise
        if resp is None:
            return None
        body = resp["Body"] if isinstance(resp, dict) else getattr(resp, "Body", None)
        if body is None:
            return None
        if isinstance(body, (bytes, bytearray, memoryview)):
            return bytes(body)
        return bytes(body.read())

    def head(self, key: str) -> ObjectMeta | None:
        norm, full = self._full_key(key)
        try:
            resp = self._client.head_object(Bucket=self.bucket, Key=full)
        except Exception as exc:
            if _is_not_found_exc(exc):
                return None
            raise
        if resp is None or not isinstance(resp, dict):
            return None
        raw_meta = resp.get("Metadata") or {}
        meta = {str(k): str(v) for k, v in raw_meta.items()} if isinstance(raw_meta, dict) else {}
        lm = resp.get("LastModified")
        if hasattr(lm, "timestamp"):
            last_mod: float | None = float(lm.timestamp())
        elif isinstance(lm, (int, float)):
            last_mod = float(lm)
        else:
            last_mod = None
        etag_val = resp.get("ETag")
        etag = str(etag_val).strip('"') if etag_val is not None else None
        return ObjectMeta(
            key=norm,
            size=int(resp.get("ContentLength") or 0),
            sha256=meta.get("sha256"),
            content_type=str(resp.get("ContentType")) if resp.get("ContentType") else None,
            etag=etag,
            last_modified=last_mod,
            metadata=meta,
        )

    def delete(self, key: str) -> bool:
        _, full = self._full_key(key)
        if self.head(key) is None:
            return False
        self._client.delete_object(Bucket=self.bucket, Key=full)
        return True

    def list_keys(self, prefix: str = "", *, limit: int = 1000) -> list[str]:
        lim = max(1, int(limit))
        norm_prefix = _normalize_prefix(prefix) if prefix.strip() else ""
        if self.prefix and norm_prefix:
            full_prefix = f"{self.prefix}/{norm_prefix}/"
        elif self.prefix:
            full_prefix = self.prefix + "/"
        else:
            full_prefix = f"{norm_prefix}/" if norm_prefix else ""

        keys: list[str] = []
        token: str | None = None
        while len(keys) < lim:
            params: dict[str, Any] = {
                "Bucket": self.bucket,
                "Prefix": full_prefix,
                "MaxKeys": min(1000, lim - len(keys)),
            }
            if token:
                params["ContinuationToken"] = token
            resp = self._client.list_objects_v2(**params)
            if not isinstance(resp, dict):
                break
            for item in resp.get("Contents") or ():
                if not isinstance(item, dict) or not isinstance(item.get("Key"), str):
                    continue
                stripped = self._strip_prefix(item["Key"])
                if stripped is None:
                    continue
                if norm_prefix and not (stripped == norm_prefix or stripped.startswith(norm_prefix + "/")):
                    continue
                keys.append(stripped)
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
            if not token:
                break
        keys.sort()
        return keys[:lim]

    def presign_get(self, key: str, *, expires_s: int = 900) -> str | None:
        _, full = self._full_key(key)
        fn = getattr(self._client, "generate_presigned_url", None)
        if not callable(fn):
            return None
        url = fn(
            "get_object",
            Params={"Bucket": self.bucket, "Key": full},
            ExpiresIn=max(1, int(expires_s)),
        )
        return str(url) if isinstance(url, str) and url else None

    def health_check(self) -> dict[str, Any]:
        try:
            self._client.head_bucket(Bucket=self.bucket)
            return {"backend": self.backend_name, "bucket": self.bucket, "ok": True}
        except Exception as exc:
            return {
                "backend": self.backend_name,
                "bucket": self.bucket,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }


def configured_object_store_backend() -> Literal["local", "s3"]:
    """Return the active object storage backend configured via environment."""
    raw = os.environ.get("OPENPROGRAM_OBJECT_STORE_BACKEND", "local").strip().lower()
    bucket = os.environ.get("OPENPROGRAM_OBJECT_STORE_BUCKET", "").strip()
    if raw in {"s3", "r2", "gcs"} and bucket:
        return "s3"
    return "local"


def open_object_store(
    namespace: str = "",
    local_dir: Path | str | None = None,
    *,
    backend: Literal["local", "s3"] | None = None,
) -> ObjectStore:
    """Open a namespaced :class:`ObjectStore` honoring environment backend config."""
    eff_backend = backend or configured_object_store_backend()
    clean_ns = _normalize_prefix(namespace) if namespace.strip() else ""
    if eff_backend == "s3":
        base_prefix = _normalize_prefix(os.environ.get("OPENPROGRAM_OBJECT_STORE_PREFIX", ""))
        combined_prefix = "/".join(part for part in (base_prefix, clean_ns) if part)
        return S3ObjectStore(
            bucket=os.environ.get("OPENPROGRAM_OBJECT_STORE_BUCKET", ""),
            prefix=combined_prefix,
            endpoint_url=os.environ.get("OPENPROGRAM_OBJECT_STORE_ENDPOINT"),
            region_name=os.environ.get("OPENPROGRAM_OBJECT_STORE_REGION") or os.environ.get("AWS_REGION"),
            access_key_id=os.environ.get("OPENPROGRAM_OBJECT_STORE_ACCESS_KEY_ID")
            or os.environ.get("AWS_ACCESS_KEY_ID"),
            secret_access_key=os.environ.get("OPENPROGRAM_OBJECT_STORE_SECRET_ACCESS_KEY")
            or os.environ.get("AWS_SECRET_ACCESS_KEY"),
        )
    if local_dir is not None:
        return LocalFSObjectStore(local_dir)
    root = get_state_dir() / "object_store"
    return LocalFSObjectStore(root / clean_ns if clean_ns else root)


def get_default_object_store() -> ObjectStore:
    """Return the process-wide default :class:`ObjectStore` singleton."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = open_object_store()
        return _DEFAULT_STORE


def reset_default_object_store() -> None:
    """Clear the cached process-wide default :class:`ObjectStore` singleton."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        _DEFAULT_STORE = None


def pack_directory_tar_gz(
    src_dir: Path | str,
    *,
    exclude: Callable[[Path], bool] | None = None,
    compresslevel: int = 6,
) -> tuple[bytes, str]:
    """Pack ``src_dir`` into a deterministic ``tar.gz`` buffer and return ``(raw_bytes, sha256)``."""
    root = Path(src_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"source directory missing: {src_dir!r}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=compresslevel) as tar:
        items = [Path(current, name) for current, folders, files in walk(root) for name in (*folders, *files)]
        for item in sorted(items, key=lambda p: p.as_posix()):
            if item.is_symlink() or (exclude is not None and exclude(item)):
                continue
            resolved = item.resolve()
            if not resolved.is_relative_to(root):
                continue
            rel = item.relative_to(root).as_posix()
            info = tar.gettarinfo(str(item), arcname=rel)
            if info.issym() or info.islnk():
                continue
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            if info.isdir():
                tar.addfile(info)
            elif info.isfile():
                with item.open("rb") as handle:
                    tar.addfile(info, handle)
    raw = buf.getvalue()
    return raw, _sha256_hex(raw)


def unpack_directory_tar_gz(
    raw_bytes: bytes,
    dest_dir: Path | str,
    *,
    file_mode: int | None = None,
    max_files: int = 10_000,
    max_total_bytes: int = 512 * 1024 * 1024,
) -> Path:
    """Safely validate and extract a bounded ``tar.gz`` buffer into ``dest_dir``."""
    dst_root = Path(dest_dir).resolve()
    dst_root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tar:
        members = tar.getmembers()
        if len(members) > max(1, int(max_files)):
            raise ValueError(f"tar archive exceeds max_files limit ({len(members)} > {max_files})")
        declared_bytes = 0
        for member in members:
            if (
                member.issym()
                or member.islnk()
                or member.ischr()
                or member.isblk()
                or member.isfifo()
                or member.isdev()
            ):
                raise ValueError(f"unsafe non-regular tar member rejected: {member.name!r}")
            raw_name = member.name.replace("\\", "/")
            if raw_name.startswith("/") or "\x00" in raw_name:
                raise ValueError(f"unsafe absolute/null tar member rejected: {member.name!r}")
            parts = [p for p in raw_name.split("/") if p]
            if ".." in parts or "." in parts:
                raise ValueError(f"path traversal tar member rejected: {member.name!r}")
            if not parts:
                continue
            resolved = (dst_root / "/".join(parts)).resolve()
            if not resolved.is_relative_to(dst_root):
                raise ValueError(f"tar member escapes target root: {member.name!r}")
            if member.isfile():
                declared_bytes += max(0, int(member.size))
                if declared_bytes > max_total_bytes:
                    raise ValueError(
                        f"tar archive declared size exceeds limit ({declared_bytes} > {max_total_bytes})"
                    )
        extracted_bytes = 0
        for member in members:
            raw_name = member.name.replace("\\", "/").strip("/")
            if not raw_name:
                continue
            target_path = (dst_root / raw_name).resolve()
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            elif member.isfile():
                target_path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                data = extracted.read(max_total_bytes - extracted_bytes + 1)
                extracted_bytes += len(data)
                if extracted_bytes > max_total_bytes:
                    raise ValueError(
                        f"tar archive extracted size exceeds limit ({extracted_bytes} > {max_total_bytes})"
                    )
                if file_mode is not None:
                    fd = os.open(
                        str(target_path),
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                        file_mode,
                    )
                    try:
                        view = memoryview(data)
                        written = 0
                        while written < len(view):
                            written += os.write(fd, view[written:])
                    finally:
                        os.close(fd)
                else:
                    target_path.write_bytes(data)
    return dst_root


__all__ = [
    "LocalFSObjectStore",
    "ObjectMeta",
    "ObjectStore",
    "S3ObjectStore",
    "configured_object_store_backend",
    "get_default_object_store",
    "normalize_object_key",
    "open_object_store",
    "pack_directory_tar_gz",
    "reset_default_object_store",
    "unpack_directory_tar_gz",
]
