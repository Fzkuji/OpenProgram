"""The disk in memory the tests write to: made, shared, removed, and left out when there is no room."""
from __future__ import annotations

import os
import plistlib
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap

import pytest

from scripts.testing import memory_disk

ROOT = Path(__file__).resolve().parents[3]
SMALL = 512 * memory_disk.MEGABYTE
on_macos = pytest.mark.skipif(sys.platform != "darwin", reason="hdiutil is part of macOS")


class Folder:
    """A disk that is a folder, so that the rules of its use run on every system."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.busy, self.calls = folder, False, []

    def present(self) -> bool:
        return self.folder.is_dir()

    def make(self, size: int) -> None:
        self.calls.append(f"make {size}")
        self.folder.mkdir()

    def remove(self, *, force: bool = False) -> None:
        if self.present():
            self.calls.append("remove by force" if force else "remove")
            if self.busy and not force:
                raise memory_disk.Unavailable("in use")
            memory_disk.shutil.rmtree(self.folder)


@pytest.fixture
def disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folder:
    pytest.importorskip("fcntl")
    monkeypatch.setattr(memory_disk, "_held", None)
    monkeypatch.setattr(memory_disk, "nearly_full", lambda folder: False)  # how full this machine is
    return Folder(tmp_path / "disk")


def test_a_process_gets_the_disk_for_as_long_as_it_is_held(disk: Folder) -> None:
    assert memory_disk.environment() == {}
    with memory_disk.attached(disk, lambda: 7) as folder:
        assert folder == disk.folder
        assert memory_disk.environment() == {
            "TMPDIR": str(disk.folder), memory_disk.ORDINARY: tempfile.gettempdir()}
    assert memory_disk.environment() == {}
    assert disk.calls == ["make 7", "remove"]


def test_the_last_user_removes_what_the_first_one_made(disk: Folder) -> None:
    first, second = memory_disk.attached(disk, lambda: 7), memory_disk.attached(disk, lambda: 8)
    first.__enter__()
    (disk.folder / "of the first").touch()
    with second:
        first.__exit__(None, None, None)
        assert (disk.folder / "of the first").exists()
        assert disk.calls == ["make 7"]
    assert disk.calls == ["make 7", "remove"]


def test_what_a_killed_run_left_is_removed_first(disk: Folder) -> None:
    disk.folder.mkdir()
    (disk.folder / "old").touch()
    with memory_disk.attached(disk, lambda: 7):
        assert disk.calls == ["remove", "make 7"]
        assert not (disk.folder / "old").exists()


def test_a_left_disk_with_open_files_is_used_and_removed_at_the_end(disk: Folder) -> None:
    disk.folder.mkdir()
    disk.busy = True
    with memory_disk.attached(disk, lambda: 7) as folder:
        assert folder == disk.folder
        assert disk.calls == ["remove"]
    assert disk.calls == ["remove", "remove", "remove by force"]
    assert not disk.present()


def test_without_room_the_tests_get_the_ordinary_folder_and_one_line_says_why(
        disk: Folder, capsys: pytest.CaptureFixture[str]) -> None:
    with memory_disk.attached(disk, lambda: memory_disk.size_for(1500 * memory_disk.MEGABYTE)) as folder:
        assert folder is None
        assert memory_disk.environment() == {}
    assert capsys.readouterr().out == (
        "memory disk: the tests write to the ordinary folder: only 1500 MB of memory are free\n")
    assert disk.calls == []


def test_a_disk_that_cannot_be_made_leaves_no_lock(disk: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as broken:
        broken.setattr(disk, "make", lambda size: memory_disk._output("/usr/bin/false"))
        with memory_disk.attached(disk, lambda: 7) as folder:
            assert folder is None
            with memory_disk.attached(Folder(disk.folder), lambda: 8) as other:
                assert other == disk.folder


def test_the_size_follows_the_free_memory_within_bounds() -> None:
    megabytes = memory_disk.MEGABYTE
    assert memory_disk.size_for(100_000 * megabytes) == memory_disk.LARGEST
    assert memory_disk.size_for(3000 * megabytes + 17) == 1500 * megabytes
    with pytest.raises(memory_disk.Unavailable):
        memory_disk.size_for(2 * memory_disk.SMALLEST - megabytes)
    if sys.platform in ("darwin", "linux"):
        assert 0 <= memory_disk.free_memory() < os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


@pytest.mark.parametrize("pressure, free", [(1, 8000), (2, 2048), (4, 0)])
def test_under_memory_pressure_macos_gives_the_smallest_disk_or_none(
        monkeypatch: pytest.MonkeyPatch, pressure: int, free: int) -> None:
    pages = 2000 * memory_disk.MEGABYTE // 16384
    shown = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n" + "".join(
        f"{name}: {pages:>20}.\n" for name in
        ("Pages free", "Pages active", "Pages speculative", "Pages wired down", "Pages purgeable", "File-backed pages"))
    monkeypatch.setattr(memory_disk.sys, "platform", "darwin")
    monkeypatch.setattr(memory_disk, "_output", lambda *command, **_limits: (
        f"{pressure}\n" if command[0].endswith("sysctl") else shown).encode())
    assert memory_disk.free_memory() == free * memory_disk.MEGABYTE


def test_a_nearly_full_disk_is_named_and_not_handed_out(
        disk: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    with memory_disk.attached(disk, lambda: 7):
        monkeypatch.setattr(memory_disk, "nearly_full", lambda folder: folder == disk.folder)
        assert memory_disk.environment() == {}
    assert "nearly full" in capsys.readouterr().out


def test_the_disk_lies_outside_the_home_folder_and_a_gate_that_a_test_runs_makes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # Check each switch independently even when the outer gate uses the
    # ordinary temporary folder.
    monkeypatch.delenv(memory_disk.SWITCH, raising=False)
    assert memory_disk.disk_of_this_machine() is None
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    if sys.platform in ("darwin", "linux"):
        import pwd

        found = memory_disk.disk_of_this_machine()
        assert found is not None
        assert not found.folder.is_relative_to(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    monkeypatch.setenv(memory_disk.SWITCH, "off")
    assert memory_disk.disk_of_this_machine() is None


def _run_on_a_disk(tmp_path: Path, nearly_full: str, tests: str) -> Path:
    """Run tests whose disk is a folder, and which count as nearly full when the expression says so.

    The run has a base folder of its own there, as every process of pytest-xdist does.
    """
    folder, ordinary = tmp_path / "disk", tmp_path / "ordinary"
    folder.mkdir()
    ordinary.mkdir()
    (tmp_path / "conftest.py").write_text(textwrap.dedent(f"""
        import pathlib
        from scripts.testing import memory_disk
        from tests.support.disk_space import pytest_runtest_logfinish, pytest_runtest_setup, pytest_runtest_teardown
        memory_disk.nearly_full = lambda folder: {nearly_full}
        """))
    (tmp_path / "test_inside.py").write_text(textwrap.dedent(tests))
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", os.devnull, "--rootdir", str(tmp_path),
         "--confcutdir", str(tmp_path), f"--basetemp={folder / 'base'}", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={**environment, "PYTHONPATH": str(ROOT), "TMPDIR": str(folder), memory_disk.ORDINARY: str(ordinary)})
    assert done.returncode == 0, done.stdout + done.stderr
    return folder


def test_running_tests_leave_a_nearly_full_disk(tmp_path: Path) -> None:
    """The second test of a run finds the disk nearly full; it and the third write elsewhere."""
    folder = _run_on_a_disk(tmp_path, "pathlib.Path(folder, 'filled').exists()", """
        import pathlib, subprocess, sys, tempfile
        HERE = pathlib.Path(__file__).resolve().parent

        def lands_in(tmp_path, name):
            child = subprocess.run([sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
                                   capture_output=True, text=True).stdout.strip()
            assert {p.resolve().relative_to(HERE).parts[0] for p in
                    (tmp_path, pathlib.Path(tempfile.mkdtemp()), pathlib.Path(child))} == {name}

        def test_first(tmp_path):
            lands_in(tmp_path, "disk")
            (HERE / "disk/filled").touch()

        def test_second(tmp_path):
            lands_in(tmp_path, "ordinary")

        def test_third(tmp_path):
            lands_in(tmp_path, "ordinary")
        """)
    assert (folder / memory_disk.LEFT_MARK).exists()


def test_a_test_that_writes_a_lot_does_so_on_the_ordinary_disk(tmp_path: Path) -> None:
    """One of them filled the disk in memory, and tests beside it failed for want of room."""
    _run_on_a_disk(tmp_path, "False", """
        import pathlib, pytest, tempfile
        HERE = pathlib.Path(__file__).resolve().parent
        pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnknownMarkWarning")

        def lands_in(tmp_path, name):
            assert {p.resolve().relative_to(HERE).parts[0] for p in (tmp_path, pathlib.Path(tempfile.mkdtemp()))} == {name}

        def test_first(tmp_path):
            lands_in(tmp_path, "disk")

        @pytest.mark.much_disk
        def test_second(tmp_path):
            lands_in(tmp_path, "ordinary")

        def test_third(tmp_path):
            lands_in(tmp_path, "disk")
        """)


def test_what_failed_is_repeated_on_the_ordinary_disk() -> None:
    surroundings = {"PATH": "/bin", "TMPDIR": "/memory", memory_disk.ORDINARY: "/ordinary"}
    assert memory_disk.without(surroundings) == {"PATH": "/bin", "TMPDIR": "/ordinary"}
    assert memory_disk.without({"TMPDIR": "/mine"}) == {"TMPDIR": "/mine"}


def test_a_nearly_full_disk_loses_the_folders_of_tests_that_ended_long_ago_first(tmp_path: Path) -> None:
    folder = _run_on_a_disk(tmp_path, "len(list(pathlib.Path(folder).rglob('written'))) >= 25", """
        import pytest

        @pytest.mark.parametrize("number", range(30))
        def test_writes(tmp_path, number):
            (tmp_path / "written").write_text(str(number))
            there = {int(path.read_text()) for path in tmp_path.parent.glob("*/written")}
            # Whatever is removed, what the last twenty tests wrote is not.
            assert there >= set(range(max(0, number - 20), number + 1))
            assert (0 in there) == (number < 25)
        """)
    assert not (folder / memory_disk.LEFT_MARK).exists()


# ------------------------------------------------------------ the real disk


def test_finding_a_ram_volume_avoids_other_mount_points(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = memory_disk.ApfsVolume(tmp_path / "disk", "example")
    locations = [str(tmp_path / "other"), str(disk.folder), ""]
    images = [{"image-path": "ram://1024", "system-entities": [
        {"dev-entry": f"/dev/disk{n}"},
        {"dev-entry": f"/dev/disk{n}s1", **({"mount-point": where} if where else {})},
    ]} for n, where in enumerate(locations)]

    def output(*command, **_):
        if command[0].endswith("hdiutil"):
            return plistlib.dumps({"images": images})
        assert command[-1] != "/dev/disk0s1", "an unrelated mount may not answer"
        n = int(command[-1][-3])
        return plistlib.dumps({"APFSPhysicalStores": [{"APFSPhysicalStore": f"disk{n}"}],
                               "MountPoint": locations[n], "VolumeName": disk.name})

    monkeypatch.setattr(memory_disk, "_output", output)
    assert [volume["image"] for _, volume in disk._images()] == ["/dev/disk1", "/dev/disk2"]
    assert disk.present()


@pytest.fixture
def volume(tmp_path: Path):
    volume = memory_disk.ApfsVolume(tmp_path.resolve() / "disk", f"op-test-{os.getpid()}")
    yield volume
    volume.remove(force=True)


@on_macos
def test_the_volume_is_found_by_its_name_and_place_only(volume: memory_disk.ApfsVolume, tmp_path: Path) -> None:
    volume.make(SMALL)
    status = os.statvfs(volume.folder)
    assert volume.folder.is_mount()
    assert 0.8 * SMALL < status.f_blocks * status.f_frsize <= SMALL
    assert not memory_disk.nearly_full(volume.folder)

    another_place = memory_disk.ApfsVolume(tmp_path / "elsewhere", volume.name)
    another_name = memory_disk.ApfsVolume(volume.folder, "op-test-another")
    for other in (another_place, another_name):
        assert not other.present()
        other.remove(force=True)
    with pytest.raises(memory_disk.Unavailable):
        another_name.make(SMALL)
    assert volume.present()

    with (volume.folder / "open").open("w"):
        with pytest.raises(memory_disk.Unavailable):
            volume.remove()
        assert volume.present()
        volume.remove(force=True)
    assert not volume.present()
    assert not volume.folder.is_mount()


@on_macos
def test_a_volume_that_could_not_be_mounted_is_detached(
        volume: memory_disk.ApfsVolume, monkeypatch: pytest.MonkeyPatch) -> None:
    real, attached = memory_disk._output, []

    def output(*command: str, **limits) -> bytes:
        if command[0].endswith("mount_apfs"):
            raise memory_disk.Unavailable("no mount")
        shown = real(*command, **limits)
        if command[1] == "attach":
            attached.append(shown.split()[0].decode())
        return shown

    monkeypatch.setattr(memory_disk, "_output", output)
    with pytest.raises(memory_disk.Unavailable):
        volume.make(SMALL)
    assert attached
    assert attached[0] not in [found["image"] for _device, found in volume._images()]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such disk")
def test_a_command_gets_the_disk_and_its_status_is_returned(tmp_path: Path) -> None:
    """The command line, stopped from outside: the command ends and nothing stays."""
    script = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        from scripts.testing import memory_disk
        from tests.component.repository.test_memory_disk import Folder
        disk = Folder(Path({str(tmp_path / 'disk')!r}))
        memory_disk.disk_of_this_machine = lambda: disk
        memory_disk.free_memory = lambda: memory_disk.LARGEST
        memory_disk.nearly_full = lambda folder: False
        sys.exit(memory_disk.main(sys.argv[1:]))
        """)

    def start(command: str) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-c", script, "sh", "-c", command], cwd=ROOT, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    done = start("echo $TMPDIR; exit 7")
    output, _ = done.communicate(timeout=60)
    assert (output, done.returncode) == (f"{tmp_path / 'disk'}\n", 7)
    assert not (tmp_path / "disk").exists()

    stopped = start("echo started; exec sleep 60")
    assert stopped.stdout is not None
    assert stopped.stdout.readline() == "started\n"
    stopped.send_signal(signal.SIGTERM)
    stopped.communicate(timeout=30)
    assert stopped.returncode == 128 + signal.SIGTERM
    assert not (tmp_path / "disk").exists()
