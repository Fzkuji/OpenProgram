"""Sealed versions: writing the seal, reading it back, and boot records.

A sealed version carries ``files.tsv`` (relative path, size, mtime in
nanoseconds, for every sealed file), ``pristine.zip`` (every sealed file except
the frontend bundle) and ``version.json``. The bundle is the same between most
versions, so one zip per distinct bundle is kept in ``pristine-frontend/``.
Files and zips share disk space with earlier versions' (``sharing``).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time
from typing import Iterable, Iterator
import zipfile

from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform.runtime_layout import Layout, valid_id
from openprogram.host._platform import filesystem, locking
from openprogram.host._platform.process_ownership import run_with_deadline
from . import sharing

VERSION_FILE = "version.json"
FILES_FILE = "files.tsv"
PRISTINE_FILE = "pristine.zip"
SEAL_FILES = frozenset({VERSION_FILE, FILES_FILE, PRISTINE_FILE})
REQUIRED_MANIFEST = (
    "id", "commit", "base", "shell_compat", "built_by", "built_at",
    "components", "parent", "frontend_sha",
)
ATTEMPT_WINDOW_SECONDS = 600


class SealError(RuntimeError):
    """A version cannot be sealed, or its seal does not hold."""


@contextmanager
def build_lock(layout: Layout, *, wait: bool = True) -> Iterator[bool]:
    """Serialize preparation with cleanup, even before there is an update record.

    Official assembly calls the builder under this same lock. Cleanup must
    never re-enter a build or wait on one from a starting Worker. Never unlink
    the lock file: each process must lock the same inode.
    """
    path = layout.root / "build.lock"
    if wait:
        with locking.advisory_lock(path):
            yield True
        return
    with path.open("a+b") as handle:
        try:
            locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True  # Closing the handle releases the lock, also on exceptions.


def iter_files(version_dir: Path) -> Iterator[str]:
    """Every sealed file and symlink, as a ``/`` path, sorted by bytes."""
    root_fs = filesystem.deep_directory(version_dir)
    found: list[str] = []
    for current, directories, names in os.walk(root_fs):
        directory = Path(current)
        for name in list(directories):
            if os.path.islink(directory / name):
                names.append(name)
                directories.remove(name)
        for name in names:
            relative = (directory / name).relative_to(root_fs).as_posix()
            if relative in SEAL_FILES:
                continue
            if "\t" in relative or "\n" in relative or "\r" in relative:
                raise SealError(f"a sealed path has a control character: {relative!r}")
            found.append(relative)
    yield from sorted(found, key=lambda value: value.encode("utf-8"))


def _hash_entry(path: Path) -> bytes:
    fs_path = filesystem.filesystem_path(path)
    if os.path.islink(fs_path):
        return hashlib.sha256(os.readlink(fs_path).encode("utf-8")).digest()
    digest = hashlib.sha256()
    with open(fs_path, "rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.digest()


def bundle_digest(bundle: Path) -> str:
    """Content identity of a frontend bundle."""
    digest = hashlib.sha256()
    for relative in iter_files(bundle):
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(_hash_entry(bundle / relative))
    return digest.hexdigest()


def _zip_entry(archive: zipfile.ZipFile, source: Path, name: str) -> None:
    fs_source = filesystem.filesystem_path(source)
    info = os.lstat(fs_source)
    entry = zipfile.ZipInfo(name, date_time=time.gmtime(max(info.st_mtime, 315532800))[:6])
    entry.create_system = 3
    entry.external_attr = (info.st_mode & 0xFFFF) << 16
    if stat.S_ISLNK(info.st_mode):
        archive.writestr(entry, os.readlink(fs_source).encode("utf-8"))
        return
    entry.compress_type = zipfile.ZIP_DEFLATED
    with open(fs_source, "rb") as stream, archive.open(entry, "w", force_zip64=True) as output:
        shutil.copyfileobj(stream, output, 1 << 20)


def _write_zip(target: Path, root: Path, names: Iterable[str], earlier: Iterable[Path] = ()) -> None:
    """Zip the files ``names`` of ``root``, going on from the first ``earlier`` zip there is."""
    wanted = list(names)
    start = next((path for path in earlier if path.is_file()), None)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    fs_temp = filesystem.filesystem_path(temporary)
    try:
        kept = sharing.continue_zip(start, temporary, root, wanted) if start is not None else frozenset()
        with zipfile.ZipFile(fs_temp, "a" if kept else "w", allowZip64=True) as archive:
            for name in wanted:
                if name not in kept:
                    _zip_entry(archive, root / name, name)
        with open(fs_temp, "r+b") as stream:  # Windows flushes only a handle opened for writing.
            os.fsync(stream.fileno())
        filesystem.replace_file(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _flush_file(path: str) -> None:
    # A flush needs a handle opened for writing. A file that cannot be opened keeps what the system wrote.
    with contextlib.suppress(OSError), open(path, "r+b") as stream:
        os.fsync(stream.fileno())


def flush_files(root: Path) -> None:
    """Windows: write the contents of every file under ``root`` to the disk.

    Closing a file leaves its bytes in the system's cache, while the rename
    that puts the finished folder in place is journaled. A power cut could
    keep the folder and lose what is in its files, and their recorded size and
    time would still hold. Several files at once share one flush of the disk.
    """
    names = (os.path.join(current, name)
             for current, _directories, names in os.walk(filesystem.deep_directory(root)) for name in names)
    with ThreadPoolExecutor(max_workers=16) as pool:
        for _ in pool.map(_flush_file, names):
            pass


def _fsync_tree(root: Path) -> None:
    if os.name == "nt":
        flush_files(root)  # A directory has no handle to sync; the journal keeps its entries.
        return
    for current, directories, names in os.walk(root):
        directory = Path(current)
        for name in names:
            path = directory / name
            if not path.is_symlink():
                with open(path, "rb") as stream:
                    os.fsync(stream.fileno())
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def write_files_tsv(version_dir: Path) -> None:
    """Record every sealed file as it is now."""
    lines: list[str] = []
    for relative in iter_files(version_dir):
        info = os.lstat(filesystem.filesystem_path(version_dir / relative))
        lines.append(f"{relative}\t{info.st_size}\t{info.st_mtime_ns}\n")
    Path(filesystem.filesystem_path(version_dir / FILES_FILE)).write_text("".join(lines), encoding="utf-8", newline="\n")


def read_files_tsv(version_dir: Path) -> dict[str, tuple[int, int]]:
    recorded: dict[str, tuple[int, int]] = {}
    for line in (version_dir / FILES_FILE).read_text(encoding="utf-8").splitlines():
        relative, size, mtime = line.split("\t")
        recorded[relative] = (int(size), int(mtime))
    return recorded


def seal(layout: Layout, staging: Path, manifest: dict) -> Path:
    """Finish ``staging`` as ``versions/<id>`` and return that path.

    Files are not marked read-only: a direct edit is noticed by the launcher,
    and read-only trees are awkward to delete on Windows.
    """
    missing = [key for key in REQUIRED_MANIFEST if key not in manifest and key != "frontend_sha"]
    if missing:
        raise SealError(f"version.json is missing {', '.join(missing)}")
    version_id = paths.require_id(manifest["id"], "version id")
    target = layout.version(version_id)
    if target.exists():
        raise SealError(f"version {version_id} already exists")
    site = paths.site_packages(staging, manifest["base"])
    bundle = paths.frontend_bundle(site)
    frontend_prefix = bundle.relative_to(staging).as_posix() + "/"
    sealed = list(iter_files(staging))
    # The parent is the likeliest to have the same files, then the newest.
    earlier = sorted(list_versions(layout), key=lambda item: item["id"] != manifest["parent"])
    earlier_paths = [layout.version(str(item["id"])) for item in earlier]
    sharing.share_files(staging, sealed, earlier_paths)
    frontend_sha = bundle_digest(bundle)
    layout.frontends.mkdir(parents=True, exist_ok=True)
    frontend_zip = layout.frontends / f"{frontend_sha}.zip"
    if not frontend_zip.exists():
        _write_zip(
            frontend_zip, bundle, iter_files(bundle),
            (layout.frontends / f"{item.get('frontend_sha')}.zip" for item in earlier),
        )
    _write_zip(
        staging / PRISTINE_FILE, staging,
        (name for name in sealed if not name.startswith(frontend_prefix)),
        (path / PRISTINE_FILE for path in earlier_paths),
    )
    (staging / VERSION_FILE).write_text(
        json.dumps({**manifest, "frontend_sha": frontend_sha}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    write_files_tsv(staging)
    _fsync_tree(staging)
    filesystem.move_folder(staging, target)
    return target


def changed_files(version_dir: Path, base_id: str) -> list[str]:
    """What differs from the seal: the same check the launcher makes."""
    version_dir = filesystem.deep_directory(version_dir)
    recorded = read_files_tsv(version_dir)
    differences = []
    for relative, (size, mtime) in recorded.items():
        try:
            info = (version_dir / relative).lstat()
        except OSError:
            differences.append(relative)
            continue
        if info.st_size != size or info.st_mtime_ns != mtime:
            differences.append(relative)
    site = paths.site_packages(version_dir, base_id) / "openprogram"
    for root in (site, version_dir / "desktop"):
        for current, directories, names in os.walk(root):
            if Path(current).name == "__pycache__":
                directories[:] = []
                continue
            for name in names:
                relative = (Path(current) / name).relative_to(version_dir).as_posix()
                if relative not in recorded:
                    differences.append(relative)
    return differences


def destructive_migration(previous: dict, candidate: dict) -> str | None:
    """Compare with what runs, not the build parent, which may never have run."""
    if local := candidate.get("destructive_migration"):
        return local
    boundary = candidate.get("migration_boundary")
    if boundary and boundary != previous.get("migration_boundary"):
        return "declared"
    return None


def read_manifest(layout: Layout, version_id: str) -> dict:
    try:
        manifest = json.loads((layout.version(version_id) / VERSION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SealError(f"version {version_id} has no readable version.json: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("id") != version_id:
        raise SealError(f"version {version_id} has a mismatched version.json")
    return manifest


def list_versions(layout: Layout) -> list[dict]:
    """Sealed versions, newest first. A directory without a seal is skipped."""
    if not layout.versions.is_dir():
        return []
    manifests = []
    for entry in layout.versions.iterdir():
        if entry.name.startswith(".") or not valid_id(entry.name):
            continue
        try:
            manifests.append(read_manifest(layout, entry.name))
        except SealError:
            continue
    return sorted(manifests, key=lambda item: str(item["id"]), reverse=True)


def committed_versions(layout: Layout) -> set[str] | None:
    """Versions a switch committed, from their pinning refs; ``None`` if unknown."""
    try:
        result = run_with_deadline(
            ["git", "-C", str(layout.repo), "for-each-ref", "--format=%(refname)", "refs/openprogram/version/"],
            encoding="utf-8", errors="replace", text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return {line.rsplit("/", 1)[-1] for line in result.stdout.splitlines() if line}


def recent_attempts(layout: Layout, version_id: str, *, now: float | None = None) -> int:
    """Abnormal starts of a version within the launcher's 10-minute window."""
    moment = time.time() if now is None else now
    try:
        lines = layout.attempts(version_id).read_text(encoding="ascii").split()
    except (OSError, UnicodeDecodeError):
        return 0
    return sum(1 for line in lines if line.isdigit() and moment - int(line) < ATTEMPT_WINDOW_SECONDS)


@contextmanager
def migration_progress() -> Iterator[None]:
    """Say, while stores migrate at start, which process is migrating.

    ``boot/<id>.migrating`` names this process once; the controller and the
    trial extend their start limits while it exists and that process still
    runs (:func:`migrating_process`). It is removed when the migration ends,
    and a process that dies leaves a marker naming a process that no longer
    runs. Outside a version store this is a no-op.
    """
    from openprogram.host._platform.processes import process_start_token

    runtime = paths.current_runtime()
    if runtime is None:
        yield
        return
    marker = runtime.layout.migrating(runtime.version)
    with contextlib.suppress(OSError):
        marker.parent.mkdir(parents=True, exist_ok=True)
        staged = marker.with_name(f".{marker.name}.{os.getpid()}")
        # ``started`` stays empty: the version before this one may read the
        # marker and knows other tokens. It then goes by the pid.
        staged.write_text(json.dumps({"pid": os.getpid(), "started": None,
                                      "start_token": process_start_token(os.getpid())}),
                          encoding="utf-8")
        filesystem.replace_file(staged, marker)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            marker.unlink()


def migrating_process(marker: Path) -> int | None:
    """The pid a ``.migrating`` marker names, while that process still runs.

    A process that could not read its own start (a sandbox forbids it)
    is checked by its pid alone."""
    from openprogram.host._platform.processes import process_alive, process_started_as

    try:
        said = json.loads(marker.read_text(encoding="utf-8"))
        pid, started = int(said["pid"]), said.get("start_token") or said.get("started")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if started is None:
        return pid if process_alive(pid) else None
    return pid if process_started_as(pid, started) is not False else None


def forget_last_attempt(layout: Layout, version_id: str) -> None:
    """Take back this start's record: it got as far as the worker lock."""
    try:
        with open(layout.attempts(version_id), "r+", encoding="ascii") as stream:
            lines = stream.read().split()
            stream.seek(0)
            stream.truncate(0)
            stream.write("".join(f"{line}\n" for line in lines[:-1]))
    except (OSError, UnicodeDecodeError):
        pass


def serving_begins(layout: Layout, version_id: str) -> None:
    """This process is the worker now; what the one before it left says how that one ended.

    The launcher counts the lines of ``boot/<id>.attempts`` and cannot tell a
    start that runs from one that crashed, so a worker that runs has no line
    there. ``boot/<id>.serving`` holds when it began and goes with a clean
    end (:func:`clear_attempts`). One that is still there was left by a
    worker that ended abnormally, which counts from now on, unless the
    computer went off under it.
    """
    from openprogram.host._platform.processes import computer_started_at

    marker = layout.serving_since(version_id)
    with contextlib.suppress(OSError):
        layout.boot.mkdir(parents=True, exist_ok=True)
        try:
            before = int(marker.read_text(encoding="ascii"))
        except (OSError, ValueError):
            before = None
        if before is not None and before >= (computer_started_at() or 0):
            with open(layout.attempts(version_id), "a", encoding="ascii") as stream:
                stream.write(f"{before}\n")
        filesystem.write_json_atomic(marker, int(time.time()), indent=None, trailing_newline=True)


def clear_attempts(layout: Layout, version_id: str) -> None:
    """Forget how its starts ended: the version shut down cleanly or served stably."""
    with contextlib.suppress(OSError):
        filesystem.retry_sharing_violation(lambda: layout.serving_since(version_id).unlink(missing_ok=True))
    try:
        with open(layout.attempts(version_id), "r+", encoding="ascii") as stream:
            stream.truncate(0)
    except OSError:
        pass
