"""Give the scripts a test makes executable files that macOS has already checked.

macOS assesses every new executable file the first time it runs, which takes
0.2-0.7 s. Tests put their own ``git``, ``npm`` or ``codesign`` on the path, a
dozen in one test, and spent most of their time there. The assessment belongs
to the file on disk (its inode) and stays when a script is written again in
place. So the ``chmod`` that makes a script in a temporary folder executable
puts its text into a file of an ended test and that file in its place: every
test has its own paths and its own contents, and only the inode has been used
before. ``tests/conftest.py`` installs this for the whole run.

Scripts only: the kernel keeps the signature of a compiled program with its
file and ends a program whose file was written again.
"""
from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import stat
import sys

_LARGEST = 1 << 20


class Checked:
    """The files of one test process that have been run, and where they are now."""

    def __init__(self, chmod: Callable = os.chmod) -> None:
        self._chmod = chmod
        self.root: str | None = None
        self._free: list[str] = []
        self._given: dict[str, int] = {}

    def chmod(self, path, mode, *, dir_fd=None, follow_symlinks=True) -> None:
        self._chmod(path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if self.root is not None and mode & stat.S_IXUSR and dir_fd is None and isinstance(path, (str, os.PathLike)):
            self.take(os.path.abspath(path))

    def take(self, path: str) -> None:
        """Let ``path``, when it is a script, stand on a file that has been run, and remember it for later tests."""
        try:
            now = os.lstat(path)
            if not stat.S_ISREG(now.st_mode) or now.st_nlink != 1 or now.st_size > _LARGEST or self._given.get(path) == now.st_ino:
                return
            with open(path, "rb") as stream:
                text = stream.read()
            if not text.startswith(b"#!"):
                return
            if self._free:
                spare = self._free.pop()
                self._chmod(spare, 0o700)
                with open(spare, "wb") as stream:
                    stream.write(text)
                self._chmod(spare, stat.S_IMODE(now.st_mode))
                os.utime(spare, ns=(now.st_atime_ns, now.st_mtime_ns))
                os.replace(spare, path)
            self._given[path] = os.lstat(path).st_ino
        except OSError:
            return  # it stays the file it is, which only takes the one check

    def take_below(self, folder: Path) -> None:
        """The same for the scripts of a folder that was copied as a whole."""
        if self.root is None:
            return
        for parent, _folders, names in os.walk(folder):
            for name in names:
                if not name.endswith(".sample") and os.access(path := os.path.join(parent, name), os.X_OK):
                    self.take(path)

    def give_back(self, folder: str | Path) -> None:
        """What is left of an ended test's scripts in its own folder is for the next ones."""
        # Compared as text: a test may still have os.name patched, and Path would look at it.
        below = os.path.join(os.fspath(folder), "")
        for path in [path for path in self._given if path.startswith(below)]:
            inode = self._given.pop(path)
            try:
                if os.lstat(path).st_ino == inode:
                    spare = os.path.join(self.root, str(inode))
                    os.replace(path, spare)
                    self._free.append(spare)
            except OSError:
                continue


CHECKED = Checked()


def install() -> None:
    if sys.platform == "darwin":
        for able in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
            if os.chmod in able:
                able.add(CHECKED.chmod)
        os.chmod = CHECKED.chmod


def of_one_test(request, tmp_path_factory):
    """The body of an autouse fixture. The files of a failed test stay where someone will look at them."""
    if sys.platform == "darwin" and CHECKED.root is None:
        CHECKED.root = os.fspath(tmp_path_factory.mktemp("checked-executables"))
    failed = request.session.testsfailed
    yield
    folder = (request.node.funcargs or {}).get("tmp_path")
    if CHECKED.root is not None and folder is not None and request.session.testsfailed == failed:
        for spelled in {os.path.realpath(folder), os.fspath(folder)}:
            CHECKED.give_back(spelled)
