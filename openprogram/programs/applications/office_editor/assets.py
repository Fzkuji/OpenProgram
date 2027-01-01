"""Verified, pinned Office resources shared by release tools and the server."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat as stat_mod
import tempfile
import threading
import json
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from openprogram.host._platform.filesystem import (
    make_staging_directory, move_folder, replace_file, sync_directory,
)

_MANIFEST = "openprogram-office-assets.json"
OFFICE_SOURCE = "d15d12b6945be4d8b0f3aa1806120e740d2950ee"
OFFICE_PACKAGE_VERSION = "0.3.34"
OFFICE_FONT_MANIFEST_DIGEST = "e06827b3e04245fe2c636659511290667a93b1ba76d420ddd1a8781b0cf14524"
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_ASSETS = 8192
MAX_LICENSES = 256
MAX_PATH_CHARS = 1024
MAX_HOST_BUILD_ID_CHARS = 128
_BOOTSTRAP = frozenset({
    "office-host.html", "reset.html", "document_editor_service_worker.js", "sw.js",
    "plugins.json", "themes.json", "onlyoffice-runtime-assets.json",
})


@dataclass
class OfficeAssetPack:
    root: Path
    manifest: dict
    manifest_bytes: bytes
    runtime_manifest_bytes: bytes
    assets: dict[str, tuple[int, str, int, int]]
    available: bool = True
    unavailable_reason: str | None = None
    resolved_paths: dict[str, Path] = field(default_factory=dict)
    br_siblings: dict[str, str] = field(default_factory=dict)
    verified: set[str] = field(default_factory=set)
    _verify_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _csp_cache: dict[tuple[str, str], str] = field(default_factory=dict, repr=False, compare=False)
    _body_cache: OrderedDict[str, tuple[tuple[int, int, int], bytes]] = field(
        default_factory=OrderedDict, repr=False, compare=False
    )
    _body_cache_bytes: int = field(default=0, repr=False, compare=False)

    @classmethod
    def unavailable_pack(cls, root: Path, reason: str) -> "OfficeAssetPack":
        return cls(root, {}, b"", b"", {}, False, reason)

    def ensure_verified(self, relative: str, fd: int, expected_digest: str) -> bool:
        """Verify an asset's SHA-256 once before serving if it was deferred at load."""
        if relative in self.verified:
            return True
        with self._verify_lock:
            if relative in self.verified:
                return True
            hasher = hashlib.sha256()
            offset = 0
            while True:
                chunk = os.pread(fd, 1024 * 1024, offset) if hasattr(os, "pread") else os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                offset += len(chunk)
            if not hasattr(os, "pread"):
                os.lseek(fd, 0, os.SEEK_SET)
            if hasher.hexdigest() != expected_digest:
                return False
            self.verified.add(relative)
            return True

    @classmethod
    def from_root(cls, root: Path, *, verify_contents: bool = True) -> "OfficeAssetPack":
        root = Path(root).absolute()
        try:
            if root.is_symlink():
                raise ValueError("Office pack root must not be a symlink")
            version = None
            pointer = root / "current.json"
            if pointer.is_file():
                if pointer.is_symlink() or pointer.stat().st_size > 1024:
                    raise ValueError("invalid Office pack pointer")
                selection = json.loads(pointer.read_bytes())
                if not isinstance(selection, dict):
                    raise ValueError("invalid Office pack pointer")
                version = selection.get("version")
                if not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{64}", version):
                    raise ValueError("invalid Office pack version")
                selected = root / "versions" / version
                if selected.is_symlink() or selected.parent.is_symlink():
                    raise ValueError("invalid Office pack directory")
                root = selected
            manifest_path = root / _MANIFEST
            with manifest_path.open("rb") as handle:
                raw = handle.read(MAX_MANIFEST_BYTES + 1)
            with (root / "onlyoffice-runtime-assets.json").open("rb") as handle:
                runtime_raw = handle.read(MAX_MANIFEST_BYTES + 1)
            if len(raw) > MAX_MANIFEST_BYTES or len(runtime_raw) > MAX_MANIFEST_BYTES:
                raise ValueError("Office asset manifest too large")
            if version and hashlib.sha256(raw).hexdigest() != version:
                raise ValueError("Office selected version digest mismatch")
            manifest = json.loads(raw)
            if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
                raise ValueError("invalid Office asset manifest version")
            if manifest.get("source") != OFFICE_SOURCE or manifest.get("packageVersion") != OFFICE_PACKAGE_VERSION:
                raise ValueError("unverified Office asset identity")
            declared_identity = manifest.get("expectedHostIdentity")
            if declared_identity is not None and declared_identity != hashlib.sha256(runtime_raw).hexdigest():
                raise ValueError("Office native host identity mismatch")
            if type(manifest.get("hostBuildId")) is not str or not manifest["hostBuildId"] or len(manifest["hostBuildId"]) > MAX_HOST_BUILD_ID_CHARS:
                raise ValueError("invalid Office host build identity")
            for key in ("packageVersion", "hostBuildId", "source", "assets", "licenses"):
                if not manifest.get(key):
                    raise ValueError("invalid Office asset manifest")
            if not isinstance(manifest["assets"], list) or len(manifest["assets"]) > MAX_ASSETS or not isinstance(manifest["licenses"], list) or len(manifest["licenses"]) > MAX_LICENSES:
                raise ValueError("invalid Office asset manifest collections")
            assets: dict[str, tuple[int, str, int, int]] = {}
            resolved_paths: dict[str, Path] = {}
            verified: set[str] = set()
            root_resolved = root.resolve()
            root_str = str(root)
            root_resolved_str = str(root_resolved)
            checked_dirs: set[str] = {root_str}
            eager_verify = _BOOTSTRAP | {"npm/public-api.js"}
            for item in manifest["assets"]:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise ValueError("invalid Office asset entry")
                rel = item["path"]
                if len(rel) > MAX_PATH_CHARS:
                    raise ValueError("Office asset path too long")
                path = _safe_relative(rel)
                size = item.get("bytes")
                if path in assets or type(size) is not int or size < 0 or not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]):
                    raise ValueError("invalid or duplicate Office asset entry")
                found = _contained_file_stat(root_str, root_resolved_str, path, checked_dirs)
                if found is None:
                    raise ValueError("Office asset unavailable")
                target_str, stat = found
                content_size = stat.st_size
                if content_size != size:
                    raise ValueError("Office asset size mismatch")
                digest = item["sha256"]
                if verify_contents or path in eager_verify:
                    hasher = hashlib.sha256()
                    with open(target_str, "rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            hasher.update(chunk)
                    if hasher.hexdigest() != digest:
                        raise ValueError("Office asset digest mismatch")
                    verified.add(path)
                assets[path] = (content_size, digest, stat.st_mtime_ns, stat.st_ino)
                resolved_paths[path] = Path(target_str)
            if not _BOOTSTRAP.issubset(assets):
                raise ValueError("Office asset manifest omits bootstrap resource")
            for license_path in manifest["licenses"]:
                if not isinstance(license_path, str) or _contained_file_stat(root_str, root_resolved_str, _safe_relative(license_path), checked_dirs) is None:
                    raise ValueError("invalid Office asset license")
            br_siblings = {
                name[:-3]: name
                for name in assets
                if name.endswith(".br") and name[:-3] in assets
            }
            return cls(
                root, manifest, raw, runtime_raw, assets,
                resolved_paths=resolved_paths,
                br_siblings=br_siblings,
                verified=verified,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return cls.unavailable_pack(root, "invalid Office asset pack")


def _safe_relative(value: str) -> str:
    if not value or "\\" in value or "\x00" in value:
        raise ValueError("invalid Office asset path")
    path = Path(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("invalid Office asset path")
    return value


def _contained_file_stat(
    root_str: str,
    root_resolved_str: str,
    relative: str,
    checked_dirs: set[str],
) -> tuple[str, os.stat_result] | None:
    """Verify containment without symlinks in a single ``os.lstat`` per leaf."""
    try:
        current = root_str
        parts = relative.split("/")
        for part in parts[:-1]:
            current = os.path.join(current, part)
            if current not in checked_dirs:
                st_dir = os.lstat(current)
                if not stat_mod.S_ISDIR(st_dir.st_mode):
                    return None
                checked_dirs.add(current)
        leaf = os.path.join(current, parts[-1])
        st = os.lstat(leaf)
        if not stat_mod.S_ISREG(st.st_mode):
            return None
        target = os.path.join(root_resolved_str, *parts)
        return target, st
    except (OSError, ValueError):
        return None


def _contained_file(root: Path, relative: str) -> Path | None:
    try:
        root_str = str(root)
        root_st = os.lstat(root_str)
        if not stat_mod.S_ISDIR(root_st.st_mode):
            return None
        found = _contained_file_stat(root_str, str(root.resolve()), relative, {root_str})
        return Path(found[0]) if found is not None else None
    except (OSError, ValueError):
        return None



OFFICE_PATCH_SHA256 = "dc31dd9d3ee4cf777d3e2d19c5a00d76eec2115e239720cd09298be919741b9a"
# The npm lock the published Office pack (install.OFFICE_ARCHIVE_SHA256) was
# built from. scripts/release/office/package-lock.json is the reviewed lock for
# the next pack build; this digest moves with the archive it verifies.
OFFICE_LOCK_SHA256 = "7b71a099e703545a80d06454ae2af6f52e52f0c3f1fbe5ead31dfdf11faf2590"
OFFICE_HOST_BUILD_ID = "office-host-0.3.34-r1"
OFFICE_CACHE_KEY = f"{OFFICE_SOURCE}-{OFFICE_PATCH_SHA256[:16]}"


def prepared_office_cache() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "cache" / "office" / OFFICE_CACHE_KEY


def earlier_office_packs() -> list[Path]:
    """The folders of packs an earlier version pinned, which this one never loads."""
    current = prepared_office_cache()
    try:
        return sorted(path for path in current.parent.iterdir()
                      if path.name != current.name and not path.name.startswith(".") and path.is_dir())
    except OSError:
        return []


def remove_earlier_office_packs() -> None:
    """Delete the packs of other builds once this build's pack is in place."""
    for folder in earlier_office_packs():
        if folder.is_symlink():
            folder.unlink()
        else:
            shutil.rmtree(folder, ignore_errors=True)


def remove_office_packs() -> None:
    """Delete the downloaded packs of every build: the folder all of them live in."""
    folder = prepared_office_cache().parent
    if folder.is_symlink():
        folder.unlink()
    elif folder.exists():
        shutil.rmtree(folder)


def validate_prepared_office_pack(root: Path, *, verify_contents: bool = True) -> OfficeAssetPack:
    pack = OfficeAssetPack.from_root(root, verify_contents=verify_contents)
    if not pack.available:
        raise ValueError(pack.unavailable_reason or "Office resources unavailable")
    assembly = pack.manifest.get("assembly", {})
    if (pack.manifest.get("hostBuildId") != OFFICE_HOST_BUILD_ID
            or assembly.get("adoptionPatchSha256") != OFFICE_PATCH_SHA256
            or assembly.get("reviewedNpmLockSha256") != OFFICE_LOCK_SHA256
            or pack.manifest.get("expectedHostIdentity") != hashlib.sha256(pack.runtime_manifest_bytes).hexdigest()
            or not set(pack.manifest["licenses"]).issubset(pack.assets)):
        raise ValueError("Office resource build identity mismatch")
    fonts = assembly.get("fonts", {})
    if fonts.get("manifestDigest") != OFFICE_FONT_MANIFEST_DIGEST:
        raise ValueError("Office font build identity mismatch")
    return pack


def install_office_pack(source: Path, target: Path) -> Path:
    """Publish immutable verified bytes, then atomically select the version.

    Earlier versions stay available to running readers and for rollback.
    Concurrent installers can only select a fully verified version.
    """
    pack = validate_prepared_office_pack(source)
    version = hashlib.sha256(pack.manifest_bytes).hexdigest()
    target = Path(target).absolute()
    if target.is_symlink() or (target / "versions").is_symlink():
        raise ValueError("Office installation cannot use symbolic links")
    versions = target / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    destination = versions / version
    if not destination.exists():
        stage = make_staging_directory(versions)
        try:
            for relative in [*pack.assets, _MANIFEST]:
                original = _contained_file(pack.root, relative)
                if original is None:
                    raise ValueError("Office resource changed during installation")
                output = stage / relative
                output.parent.mkdir(parents=True, exist_ok=True)
                with original.open("rb") as src, output.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
            validate_prepared_office_pack(stage)
            for directory, _, _ in os.walk(stage, topdown=False):
                sync_directory(Path(directory))
            try:
                move_folder(stage, destination)
            except OSError:
                if not destination.is_dir():
                    raise
                existing = validate_prepared_office_pack(destination)
                if hashlib.sha256(existing.manifest_bytes).hexdigest() != version:
                    raise ValueError("Office version directory identity mismatch")
            sync_directory(versions)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    else:
        existing = validate_prepared_office_pack(destination)
        if hashlib.sha256(existing.manifest_bytes).hexdigest() != version:
            raise ValueError("Office version directory identity mismatch")
    fd, name = tempfile.mkstemp(prefix=".current-", dir=target)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"version": version}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(name, target / "current.json")
        sync_directory(target)
    finally:
        Path(name).unlink(missing_ok=True)
    return destination


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Install or verify pinned local Office resources.")
    parser.add_argument("action", choices=("install", "verify", "cache-path"))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--target", type=Path)
    args = parser.parse_args()
    target = args.target or prepared_office_cache()
    if args.action == "cache-path":
        print(target)  # noqa: T201 - command output
    elif args.action == "verify":
        print(validate_prepared_office_pack(target).root)  # noqa: T201 - command output
    elif args.source is None:
        parser.error("install requires --source")
    else:
        print(install_office_pack(args.source, target))  # noqa: T201 - command output


if __name__ == "__main__":
    main()
