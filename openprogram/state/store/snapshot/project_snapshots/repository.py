"""A private Git repository that stores files byte for byte and reads no configuration but its own."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import batched
from pathlib import Path

from openprogram.host._platform.filesystem import deep_directory, plain_path, restrict_directory_to_user
from openprogram.host._platform.process_ownership import ProcessTreeOwner, low_priority_creation_flags, run_with_deadline

#: Without a system or user configuration no filter, hook or line-ending rule applies. ``core.fscache``
#: answers with file times that Windows has not brought up to date while another program holds the file open.
_OPTIONS = tuple(part for option in (
    "core.autocrlf=false", "core.safecrlf=false", "core.symlinks=true", "core.fileMode=false", "core.longpaths=true",
    "core.ignorecase=false", "core.precomposeunicode=false", "core.protectNTFS=" + ("true" if os.name == "nt" else "false"),
    "core.protectHFS=false", "core.quotepath=false", "core.fscache=false", "core.fsmonitor=false",
    "core.untrackedCache=false", "core.sparseCheckout=false", "core.splitIndex=false", "core.preloadIndex=true",
    "core.compression=1", "core.fsync=objects,reference", "core.fsyncMethod=batch", "core.hooksPath=/dev/null",
    "core.excludesFile=/dev/null", "core.attributesFile=/dev/null", "core.logAllRefUpdates=false",
    "pack.threads=4", "pack.windowMemory=32m",  # Packing goes on beside the user's work.
    "gc.auto=0", "maintenance.auto=false", "advice.addEmbeddedRepo=false",
) for part in ("-c", option))
#: Wins over every ``.gitattributes`` of the project.
_ATTRIBUTES = "* -text -filter -ident -working-tree-encoding !diff\n"
_ENVIRONMENT = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_DEFAULT_REF_FORMAT": "files", "LC_ALL": "C",
}
COMMAND_SECONDS = 30.0
READ_SECONDS = 600.0
#: How much :meth:`Repository.store_contents` holds in memory.
_HELD_BYTES = 32 * 1024 * 1024
_READERS = 8
#: A larger file is left to Git, which reads it in pieces: eight threads hold the contents of 32 files.
_PACKED_BYTES = 1024 * 1024


class GitFailed(RuntimeError):
    """Git ended with an error, ran out of time or is not installed."""


class GitMissing(GitFailed):
    """There is no Git on this computer."""


def _not_started(said: str, error: Exception) -> GitFailed:
    missing = isinstance(error, FileNotFoundError) and shutil.which("git") is None
    return (GitMissing if missing else GitFailed)(f"{said}: {error}")


def _environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")} | _ENVIRONMENT


class Repository:
    """``folder`` holds the repository; ``root`` is the folder whose files it stores, where a command needs one."""

    def __init__(self, folder: Path, root: str | None = None) -> None:
        self.folder = Path(folder)
        self.root = root

    def _command(self, args: tuple[str, ...]) -> list[str]:
        place = [f"--git-dir={plain_path(self.folder)}"]
        if self.root is not None:
            place.append(f"--work-tree={plain_path(self.root)}")
        return ["git", *_OPTIONS, *place, *args]

    def create(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        restrict_directory_to_user(self.folder)
        try:
            done = run_with_deadline(
                ["git", "init", "--quiet", "--bare", "--template=", "--object-format=sha1", plain_path(self.folder)],
                timeout=COMMAND_SECONDS, env=_environment(), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            raise _not_started("git init", error) from error
        if done.returncode:
            raise GitFailed(done.stderr.decode("utf-8", "replace").strip()[:500])
        (self.folder / "info").mkdir(exist_ok=True)
        (self.folder / "info" / "attributes").write_text(_ATTRIBUTES, encoding="ascii", newline="\n")

    def run(
        self, *args: str, input: bytes | None = None, ok: tuple[int, ...] = (0,), seconds: float = COMMAND_SECONDS,
        background: bool = False, durable: bool = True,
    ) -> subprocess.CompletedProcess:
        """Run Git. ``durable=False`` leaves it to the system when what Git writes reaches the disk.

        Git goes to the project's folder by itself. It starts above it: on Windows a Git that
        hangs in the folder would keep the user from renaming or deleting it. Started in a
        folder of the project, it would read the paths it is given from there.
        """
        if not durable:
            args = ("-c", "core.fsync=none", *args)
        options: dict = {} if input is not None else {"stdin": subprocess.DEVNULL}
        if background and os.name == "nt":
            options["creationflags"] = low_priority_creation_flags()
        try:
            done = run_with_deadline(self._command(args), input=input, timeout=seconds, env=_environment(),
                                     cwd=Path(self.root).anchor if self.root is not None else plain_path(self.folder), **options)
        except (OSError, subprocess.SubprocessError) as error:
            raise _not_started(f"git {' '.join(args)[:80]}", error) from error
        if done.returncode not in ok:
            text = done.stderr.decode("utf-8", "replace").strip()
            raise GitFailed(f"git {' '.join(args)[:80]} ended with {done.returncode}: {text[:500]}")
        return done

    def store_contents(self, files: Iterable[Path], *, seconds: float) -> None:
        """Store the contents of many files in packs, which takes a fraction of the time of a file for each.

        A file that is large or cannot be read is passed over: whoever names it next stores it or finds that out.
        """
        parts: list[bytes] = []
        held = 0

        def send() -> None:
            nonlocal held
            if parts:
                self.run("fast-import", "--quiet", "--done", "--depth=0", input=b"".join([*parts, b"done\n"]), seconds=seconds)
            parts.clear()
            held = 0

        def read(path: Path) -> bytes | None:
            try:
                return path.read_bytes() if os.stat(path).st_size <= _PACKED_BYTES else None
            except OSError:
                return None

        # The first reading of a file can wait for a virus scanner.
        with ThreadPoolExecutor(_READERS, thread_name_prefix="snapshot-read") as readers:
            for some in batched(files, 4 * _READERS):
                for content in readers.map(read, some):
                    if content is not None:
                        parts += (b"blob\ndata %d\n" % len(content), content, b"\n")
                        held += len(content)
                if held > _HELD_BYTES:
                    send()
        send()

    def names(self) -> frozenset[str]:
        """The paths in the index."""
        return frozenset(filter(None, os.fsdecode(self.run("ls-files", "-z").stdout).split("\0")))

    def entries(self) -> int | None:
        """How many entries the index has, as its first bytes say."""
        try:
            with open(self.folder / "index", "rb") as stream:
                head = stream.read(12)
        except OSError:
            return None
        return int.from_bytes(head[8:], "big") if len(head) == 12 and head[:4] == b"DIRC" else None

    def missing(self, objects: Iterable[str]) -> set[str]:
        """Those of ``objects`` that are not there."""
        asked = list(dict.fromkeys(objects))
        if not asked:
            return set()
        said = self.run("cat-file", "--batch-check=%(objectname)", input="".join(f"{name}\n" for name in asked).encode())
        return {line.split()[0] for line in said.stdout.decode("ascii", "replace").splitlines() if line.endswith(" missing")}

    def contents(self, objects: Iterable[str]) -> Iterator[tuple[str, int, Iterator[bytes]]]:
        """Each stored content as ``(object, size, its pieces)``; one that cannot be read is left out.

        The pieces are read from Git while they are used, so no more than one of them is in memory.
        """
        asked = list(dict.fromkeys(objects))
        if not asked:
            return
        with self._reading("cat-file", "--batch", "--buffer", input="".join(f"{name}\n" for name in asked).encode()) as stream:
            for name in asked:
                header = stream.readline().split()
                if len(header) == 2 and header[1] == b"missing":
                    continue
                if len(header) != 3:
                    raise GitFailed("git cat-file ended early")
                left = int(header[2])
                pieces = _pieces(stream, left)
                if header[1] == b"blob":
                    yield name, left, pieces
                for _rest in pieces:
                    pass
                stream.read(1)

    @contextmanager
    def _reading(self, *args: str, input: bytes):
        tree = ProcessTreeOwner()
        try:
            process = tree.popen(self._command(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=_environment(), cwd=plain_path(self.folder))
        except OSError as error:
            raise _not_started(f"git {args[0]}", error) from error

        def feed() -> None:
            try:
                process.stdin.write(input)
                process.stdin.close()
            except OSError:
                pass  # Git ended first; the reader finds out.

        threading.Thread(target=feed, name="snapshot-objects", daemon=True).start()
        limit = threading.Timer(READ_SECONDS, tree.terminate)
        limit.daemon = True
        limit.start()
        try:
            yield process.stdout
        finally:
            limit.cancel()
            tree.terminate()
            process.stdout.close()
            process.wait(5)

    def remove_stale_index_lock(self) -> None:
        """Remove the lock a killed Git left on the index. The caller holds the store, so no other Git writes it."""
        lock = self.folder / "index.lock"
        deadline = time.monotonic() + 2
        while lock.exists():
            if time.monotonic() > deadline:  # What a killed process started may still be ending.
                lock.unlink(missing_ok=True)
                return
            time.sleep(0.05)

    def size(self) -> int:
        total = 0
        for folder, _folders, files in os.walk(deep_directory(self.folder)):
            for name in files:
                try:
                    total += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    continue
        return total


def _pieces(stream, left: int) -> Iterator[bytes]:
    while left:
        piece = stream.read(min(left, 1024 * 1024))
        if not piece:
            raise GitFailed("git cat-file ended early")
        left -= len(piece)
        yield piece


__all__ = ["GitFailed", "GitMissing", "Repository"]
