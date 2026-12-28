"""The long forms of ``test_processes.py``, and a volume that is really full. For a nightly run."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all
from tests.support.conversation_record import content, user
from tests.support.record_processes import delete_beside_users, kill_writers, new_record, visit_many
from tests.support.waiting import wait_until


@pytest.mark.slow
@pytest.mark.timeout(300)
def test_two_writers_that_are_killed_66_times(home: Path) -> None:
    kill_writers(home, 66)


@pytest.mark.slow
@pytest.mark.timeout(600)
def test_forty_conversations_deleted_under_a_writer_and_a_reader(home: Path) -> None:
    delete_beside_users(home, 40)


def _wait_for_reclaimed_space(fd: int) -> None:
    # APFS may still reject even an 8-byte write after the filler is closed.
    # Require a new allocation on the same volume, not just a free-space count.
    block = os.urandom(16 * 1024)
    attempts = 0

    def writable() -> bool:
        nonlocal attempts
        attempts += 1
        try:
            os.ftruncate(fd, 0)
            written = os.pwrite(fd, block, 0)
            assert written == len(block)
            os.fsync(fd)
        except OSError as error:
            if error.errno != errno.ENOSPC or attempts >= 50:
                raise
            return False
        return True

    assert wait_until(writable, timeout=5, interval=0.1), "Test volume still full after closing the filler"


@pytest.mark.slow
@pytest.mark.macos
@pytest.mark.skipif(sys.platform != "darwin", reason="makes a small volume with hdiutil")
def test_a_volume_that_is_full(home: Path) -> None:
    image, volume = home / "small.dmg", home / "volume"
    subprocess.run(["hdiutil", "create", "-size", "12m", "-fs", "APFS", "-volname", "small", str(image)],
                   check=True, capture_output=True)
    subprocess.run(["hdiutil", "attach", str(image), "-mountpoint", str(volume), "-nobrowse"],
                   check=True, capture_output=True)
    try:
        limit = 12 * 1024 * 1024
        stats = os.statvfs(volume)
        capacity = stats.f_blocks * stats.f_frsize
        if not volume.is_mount() or volume.stat().st_dev == home.stat().st_dev or not 0 < capacity <= limit:
            pytest.fail("Refusing to fill anything except the mounted 12 MiB test image")
        record = new_record(volume / "record")
        acknowledged = []

        def write(step: str, times: int) -> list[str]:
            errors = []
            for i in range(times):
                try:
                    user(record, f"{step}{i}", os.urandom(700).hex(), durable=True)
                    acknowledged.append(f"{step}{i}")
                except Exception as error:
                    errors.append(str(error))
            return errors
        assert write("before", 100) == []
        # APFS can need space to unlink a file. Drop its name before filling
        # the image and release its blocks by closing the last descriptor.
        with tempfile.TemporaryFile(dir=volume, buffering=0) as probe:
            with tempfile.TemporaryFile(dir=volume, buffering=0) as fill:
                for size in (65536, 4096, 512):
                    block = bytes(size)
                    with pytest.raises(OSError) as full:
                        for _ in range((limit - fill.tell()) // size):
                            fill.write(block)
                    assert full.value.errno == errno.ENOSPC
                errors = write("full", 500)
                assert errors and all("full" in error or "No space" in error or "disk I/O" in error for error in errors)
                assert record.screen()
            _wait_for_reclaimed_space(probe.fileno())
        assert write("after", 50) == []
        assert set(acknowledged) <= {row[1] for row in content(record)["node"]}
        assert record.rest() is True
    finally:
        try:
            close_all()
        finally:
            subprocess.run(["hdiutil", "detach", str(volume), "-force"], check=True, capture_output=True)


@pytest.mark.slow
@pytest.mark.much_disk
@pytest.mark.timeout(600)
def test_a_look_at_ten_thousand_conversations(home: Path) -> None:
    visit_many(home, 10_000)
