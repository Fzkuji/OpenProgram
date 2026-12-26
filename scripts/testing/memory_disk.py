"""A disk in memory for what the tests write.

    python -m scripts.testing.memory_disk pytest -q tests/unit/store   # any command, with its TMPDIR there

Tests commit to SQLite, flush files and create folders all the time, and every
test process waits for the same physical disk. On a disk in memory the same
flush takes a fraction of the time and still happens: the product runs
unchanged, and a test that counts flushes counts the same.

The gate holds the disk for its run. macOS gets an APFS volume of its own,
which no window shows; Linux gets a folder in ``/dev/shm``. The disk is made
for the first user, shared by those who come while it is in use, and removed
by the last one, because macOS returns its memory only then. One that a killed
run left behind belongs to nobody (the kernel drops its locks) and is removed
by the next run, once its volume name and mount point show that it is ours.

Without enough free memory, on Windows, or when anything about the disk fails,
the tests write to the ordinary temporary folder, and one line says why.
``tests/support/disk_space.py`` moves running tests there when the disk is
nearly full. ``OPENPROGRAM_TEST_DISK=off`` leaves the disk out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

NAME = "openprogram-tests"
SWITCH = "OPENPROGRAM_TEST_DISK"
# The temporary folder a run would have without the disk; tests/support/disk_space.py goes back to it.
ORDINARY = "OPENPROGRAM_TEST_ORDINARY_TMPDIR"
MEGABYTE = 1 << 20
SMALLEST, LARGEST = 1024 * MEGABYTE, 4096 * MEGABYTE
# The share of the free memory a disk may take.
OF_FREE_MEMORY = 0.5
# What stays free on it: several processes write between two looks, and single tests write 200 MB.
RESERVE = 400 * MEGABYTE
# Written on the disk by the first test process that left it.
LEFT_MARK = ".tests-left-this-disk"
_COMMAND_LIMIT = 60


class Unavailable(Exception):
    """Why the tests write to the ordinary folder."""


def _output(*command: str, limit: float = _COMMAND_LIMIT) -> bytes:
    """What a system command prints. It ends before an interrupt goes on: half a disk would stay behind."""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True)
    try:
        output, errors = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise Unavailable(f"{Path(command[0]).name} did not answer for {limit:.0f} s") from None
    except BaseException:
        process.communicate(timeout=limit)
        raise
    if process.returncode:
        raise Unavailable(f"{Path(command[0]).name} failed: {errors.decode(errors='replace').strip()[-200:]}")
    return output


# ------------------------------------------------------------------- memory


def free_memory() -> int:
    """Bytes that can be had without taking memory from a running program.

    While macOS warns of memory pressure, no more than the smallest disk needs:
    its content is a fraction of what the test processes take themselves.
    """
    if sys.platform == "darwin":
        pressure = int(_output("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"))
        shown = _output("/usr/bin/vm_stat").decode()
        page = int(re.search(r"page size of (\d+) bytes", shown).group(1))
        pages = dict(re.findall(r"^(.+?):\s+(\d+)\.$", shown, re.MULTILINE))
        free = page * sum(int(pages[name]) for name in
                          ("Pages free", "Pages speculative", "Pages purgeable", "File-backed pages"))
        return {1: free, 2: min(free, int(SMALLEST / OF_FREE_MEMORY))}.get(pressure, 0)  # 4 is critical
    shown = Path("/proc/meminfo").read_text(encoding="ascii")
    return 1024 * int(re.search(r"^MemAvailable:\s+(\d+) kB", shown, re.MULTILINE).group(1))


def size_for(free: int) -> int:
    """The size of the disk, in whole megabytes; it takes memory only as it fills."""
    size = min(LARGEST, int(free * OF_FREE_MEMORY)) // MEGABYTE * MEGABYTE
    if size < SMALLEST:
        raise Unavailable(f"only {free // MEGABYTE} MB of memory are free")
    return size


def nearly_full(folder: Path | str) -> bool:
    """Whether the next tests may not have enough room."""
    status = os.statvfs(folder)
    return status.f_bavail * status.f_frsize < RESERVE


# -------------------------------------------------------------------- disks


@dataclass(frozen=True)
class ApfsVolume:
    """macOS: a volume on a ``ram://`` image, made and removed without administrator rights."""

    folder: Path
    name: str = NAME

    def _images(self) -> list[tuple[str, dict]]:
        """RAM volumes mounted here or still unmounted, with their physical stores."""
        found = []
        for image in plistlib.loads(_output("/usr/bin/hdiutil", "info", "-plist"))["images"]:
            if not str(image.get("image-path", "")).startswith("ram://"):
                continue
            entities = image.get("system-entities", ())
            devices = [entity["dev-entry"] for entity in entities]
            for entity in entities:
                # Asking diskutil about an unrelated mount can block in the
                # kernel. hdiutil already identifies it as somebody else's.
                place = entity.get("mount-point")
                if place and Path(place) != self.folder:
                    continue
                device = entity["dev-entry"]
                if not re.fullmatch(r"/dev/disk\d+s\d+", device):
                    continue
                try:
                    volume = plistlib.loads(_output("/usr/sbin/diskutil", "info", "-plist", device))
                except Unavailable:
                    continue  # detached since hdiutil listed it
                stores = [f"/dev/{store['APFSPhysicalStore']}" for store in volume.get("APFSPhysicalStores", ())]
                if len(stores) == 1 and stores[0] in devices:
                    found.append((device, {**volume, "image": stores[0]}))
        return found

    def _ours(self) -> dict | None:
        """The volume with our name that is mounted at our folder, or nowhere."""
        for _device, volume in self._images():
            place = volume.get("MountPoint")
            if volume.get("VolumeName") == self.name and (not place or Path(place) == self.folder):
                return volume
        return None

    def present(self) -> bool:
        volume = self._ours()
        return bool(volume and volume.get("MountPoint"))

    def make(self, size: int) -> None:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.folder.is_mount():
            raise Unavailable(f"another disk is mounted at {self.folder}")
        attached = _output("/usr/bin/hdiutil", "attach", "-nomount", f"ram://{size // 512}").split()
        image = attached[0].decode()
        try:
            _output("/sbin/newfs_apfs", "-v", self.name, image)
            deadline = time.monotonic() + 10
            while not (made := [device for device, volume in self._images() if volume["image"] == image]):
                if time.monotonic() > deadline:
                    raise Unavailable("the new volume did not appear")
                time.sleep(0.05)
            _output("/sbin/mount_apfs", "-o", "nobrowse,noatime", made[0], str(self.folder))
            (self.folder / ".metadata_never_index").touch()  # nothing for Spotlight here
        except BaseException:
            _output("/usr/bin/hdiutil", "detach", "-force", image)
            raise

    def remove(self, *, force: bool = False) -> None:
        """Detach the disk, which returns its memory. Without ``force`` one with open files stays."""
        volume = self._ours()
        if volume is not None:
            _output("/usr/bin/hdiutil", "detach", *(["-force"] if force else []), volume["image"])


@dataclass(frozen=True)
class SharedMemoryFolder:
    """Linux: a folder in ``/dev/shm``, whose size the system limits."""

    folder: Path

    def present(self) -> bool:
        try:
            status = self.folder.lstat()
        except FileNotFoundError:
            return False
        if not self.folder.is_dir() or self.folder.is_symlink() or status.st_uid != os.getuid():
            raise Unavailable(f"{self.folder} belongs to someone else")
        return True

    def make(self, size: int) -> None:
        status = os.statvfs(self.folder.parent)
        if status.f_flag & os.ST_NOEXEC:
            raise Unavailable(f"programs cannot be started from {self.folder.parent}")
        if status.f_bavail * status.f_frsize < min(size, SMALLEST):
            raise Unavailable(f"{self.folder.parent} has less than {SMALLEST // MEGABYTE} MB free")
        self.folder.mkdir(mode=0o700)

    def remove(self, *, force: bool = False) -> None:
        if self.present():
            shutil.rmtree(self.folder, ignore_errors=True)


Disk = ApfsVolume | SharedMemoryFolder


def disk_of_this_machine() -> Disk | None:
    """Where the tests' disk is or would be; None where the ordinary folder is meant to be used.

    On macOS it lies in the account's own temporary folder below ``/var/folders``,
    so that the folders above it are the ones tests have without it. Not below
    the home folder: code that looks for settings in the folders above a project
    would find the person's.
    """
    if os.environ.get(SWITCH) == "off" or "PYTEST_CURRENT_TEST" in os.environ:
        return None  # a gate that a test runs writes into that test's folder
    if sys.platform == "darwin":
        temporary = os.confstr(65537)  # _CS_DARWIN_USER_TEMP_DIR, which Python does not name
        return ApfsVolume(Path(temporary).resolve() / NAME) if temporary else None
    if sys.platform.startswith("linux"):
        return SharedMemoryFolder(Path(f"/dev/shm/{NAME}-{os.getuid()}"))
    return None


# --------------------------------------------------------------------- use


def _say(line: str) -> None:
    print(f"memory disk: {line}", flush=True)


def _lock_file(folder: Path, purpose: str) -> int:
    """Open a lock beside the disk; the kernel drops it when the process ends, however it ends."""
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.open(folder.with_name(f"{folder.name}.{purpose}"), os.O_RDWR | os.O_CREAT, 0o600)


def _only_user(users: int) -> bool:
    import fcntl

    try:
        fcntl.flock(users, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _enter(disk: Disk, users: int, size: Callable[[], int]) -> None:
    """Make the disk, or join those who use it."""
    if _only_user(users):
        try:
            disk.remove()  # left by a run that was killed
        except Unavailable:
            pass  # something still has files open there; it is used as it is and removed at the end
        if not disk.present():
            disk.make(size())
    elif not disk.present():
        raise Unavailable("another run holds a disk that is not there")


def _leave(disk: Disk) -> None:
    """Remove the disk. A failure here changes no result of the run."""
    try:
        left = (disk.folder / LEFT_MARK).exists()
        try:
            disk.remove()
        except Unavailable:
            # Only what a test started and left running can still have files open.
            disk.remove(force=True)
    except (Unavailable, OSError) as error:
        _say(f"it stays until the next run removes it: {error}")
    else:
        if left:
            _say("it was nearly full; the tests after that wrote to the ordinary folder")


_held: Path | None = None


@contextmanager
def attached(disk: Disk | None = None, size: Callable[[], int] = lambda: size_for(free_memory())) -> Iterator[Path | None]:
    """The disk for as long as the block runs; None when the tests write to the ordinary folder."""
    global _held
    disk = disk or disk_of_this_machine()
    if disk is None or Path(tempfile.gettempdir()).resolve().is_relative_to(disk.folder):
        yield None  # not wanted, or this process was started on it
        return
    import fcntl  # not on Windows, which has no such disk

    locks: list[int] = []
    try:
        try:
            # One process at a time makes or removes the disk; every user holds the second lock.
            locks += [_lock_file(disk.folder, "change")]
            locks += [_lock_file(disk.folder, "users")]
            fcntl.flock(locks[0], fcntl.LOCK_EX)
            _enter(disk, locks[1], size)
            fcntl.flock(locks[1], fcntl.LOCK_SH)
            fcntl.flock(locks[0], fcntl.LOCK_UN)
            folder = disk.folder
        except (Unavailable, OSError, ValueError, KeyError, AttributeError) as error:
            while locks:
                os.close(locks.pop())
            _say(f"the tests write to the ordinary folder: {error}")
            folder = None
        before, _held = _held, folder
        try:
            yield folder
        finally:
            _held = before
            if folder:
                fcntl.flock(locks[0], fcntl.LOCK_EX)
                if _only_user(locks[1]):
                    _leave(disk)
    finally:
        for lock in locks:
            os.close(lock)


def environment() -> dict[str, str]:
    """What a process gets so that it writes to the disk this process holds; nothing without one."""
    if _held is None:
        return {}
    if nearly_full(_held):
        _say("it is nearly full; the next tests write to the ordinary folder")
        return {}
    return {"TMPDIR": str(_held), ORDINARY: tempfile.gettempdir()}


def without(environment: dict[str, str]) -> dict[str, str]:
    """The same surroundings with the ordinary temporary folder."""
    if ORDINARY not in environment:
        return environment
    return {**{name: value for name, value in environment.items() if name != ORDINARY}, "TMPDIR": environment[ORDINARY]}


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    command = [sys.executable, "-m", *argv] if argv[0] == "pytest" else argv
    for number in (signal.SIGTERM, signal.SIGHUP) if sys.platform != "win32" else (signal.SIGTERM,):
        signal.signal(number, lambda received, _frame: sys.exit(128 + received))
    with attached():
        process = subprocess.Popen(command, env={**os.environ, **environment()})
        while True:
            try:
                return process.wait()
            except KeyboardInterrupt:
                continue  # the command got it as well and ends by itself
            except SystemExit:
                process.terminate()
                process.wait()
                raise


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
