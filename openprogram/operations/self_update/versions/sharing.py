"""What a new version takes from earlier ones instead of storing it again.

Most files of a version are, byte for byte, files of an earlier one. Where the
filesystem has copy-on-write clones, such a file is made a clone of the earlier
version's: both use the same disk blocks until one of them is written to, and
then only that one gets blocks of its own. Versions therefore stay independent:
any of them can be edited, restored or removed without another one changing,
and nothing has to count who uses what.

Hard links would also reach ext4 and NTFS, and are not used: a running version
can be edited in place, and a link would carry the edit into every version with
the same file, the one to roll back to included. Without clones each version
keeps full copies.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import os
from pathlib import Path
import stat
import tempfile
from typing import IO
import zipfile
import zlib

from openprogram.host._platform import filesystem

_BLOCK = 1 << 20
_UNREADABLE = (OSError, EOFError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error)


def _same_bytes(one: IO[bytes], other: IO[bytes]) -> bool:
    while block := one.read(_BLOCK):
        if block != other.read(_BLOCK):
            return False
    return not other.read(1)


def same_files(one: Path, other: Path) -> bool:
    with open(one, "rb") as first, open(other, "rb") as second:
        return _same_bytes(first, second)


def _has_content(info: os.stat_result) -> bool:
    """Whether this is a regular file with something in it to share."""
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _take(source: Path, target: Path, scratch: Path) -> bool:
    """Make ``target`` a clone of ``source`` when both hold the same bytes."""
    try:
        own, other = os.lstat(target), os.lstat(source)
        if not _has_content(own) or not _has_content(other) or own.st_size != other.st_size:
            return False
        # A clone has its source's flags: one of a locked file could not be moved or deleted.
        if getattr(own, "st_flags", 0) != getattr(other, "st_flags", 0):
            return False
        # Looking first is cheaper than making a clone to throw away.
        if not same_files(source, target) or not filesystem.clone_file(source, scratch):
            return False
        try:
            if not same_files(scratch, target):
                return False  # The source was edited in between.
            os.chmod(scratch, stat.S_IMODE(own.st_mode))
            os.utime(scratch, ns=(own.st_atime_ns, own.st_mtime_ns))
            filesystem.replace_file(scratch, target)
            return True
        finally:
            scratch.unlink(missing_ok=True)
    except OSError:
        return False  # The file that was there is untouched.


def share_files(tree: Path, names: Iterable[str], earlier: Sequence[Path]) -> list[str]:
    """Make the files of ``tree`` that an ``earlier`` version also has clones of them.

    A version has a file when the same path there holds the same bytes; the
    first one that does is used. Each file keeps its own mode and time, and one
    that no version has, or that cannot be cloned, stays as it is. Returns the
    names of the clones.
    """
    names = list(names)
    present = (tree / name for name in names)
    sample = next((path for path in present if _has_content(os.lstat(filesystem.filesystem_path(path)))), None)
    with tempfile.TemporaryDirectory(dir=tree) as directory:
        scratch = Path(directory) / "clone"
        if sample is None or not filesystem.clone_file(sample, scratch):
            return []  # No clones here, so there is nothing to compare files for.
        scratch.unlink()
        return [name for name in names if any(_take(version / name, tree / name, scratch) for version in earlier)]


def _holds(archive: zipfile.ZipFile, entry: zipfile.ZipInfo, path: Path) -> bool:
    """Whether ``entry`` is the file or link at ``path``, with its mode."""
    try:
        info = os.lstat(path)
        if entry.external_attr >> 16 != info.st_mode & 0xFFFF:
            return False
        with archive.open(entry) as sealed:
            if stat.S_ISLNK(info.st_mode):
                return sealed.read() == os.readlink(path).encode("utf-8")
            with open(path, "rb") as present:
                return _same_bytes(sealed, present)
    except _UNREADABLE:
        return False


def continue_zip(earlier: Path, target: Path, root: Path, names: Iterable[str]) -> frozenset[str]:
    """Start the zip ``target`` as a clone of ``earlier`` that lists only what still holds.

    Returns the ``names`` whose file under ``root`` is already in it, for the
    caller to append the others. What is no longer listed stays in the file as
    unused bytes, so once less than half of ``earlier`` is of use, or where it
    cannot be cloned, nothing is returned and the caller writes a new zip.
    """
    if not filesystem.clone_file(earlier, target):
        return frozenset()
    wanted = frozenset(names)
    try:
        with zipfile.ZipFile(target, "a") as archive:
            kept = {
                entry.filename: entry for entry in archive.infolist()
                if entry.filename in wanted and _holds(archive, entry, root / entry.filename)
            }
            if 2 * sum(entry.compress_size for entry in kept.values()) < os.path.getsize(target):
                return frozenset()
            archive.filelist[:] = kept.values()
            archive.NameToInfo = kept
            archive.comment = archive.comment  # Set, so closing writes the list again.
    except _UNREADABLE:
        return frozenset()
    return frozenset(kept)
