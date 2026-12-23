"""Moving a folder and deleting a file while another program has something open.

Windows refuses both for as long as the other program holds its handle: a
virus scanner going through new files, or a reader in another process.
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from openprogram.host._platform import filesystem

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses a file that is open")


def _open_for(path, seconds: float) -> threading.Thread:
    """Hold ``path`` open as a reader does, and let go of it after ``seconds``."""
    stream = open(path, "rb")

    def let_go() -> None:
        time.sleep(seconds)
        stream.close()

    holder = threading.Thread(target=let_go)
    holder.start()
    return holder


@on_windows
def test_a_finished_folder_waits_for_a_scanner_that_takes_seconds(tmp_path) -> None:
    source, target = tmp_path / "staged", tmp_path / "final"
    (source / "deep").mkdir(parents=True)
    (source / "deep" / "program.exe").write_bytes(b"new")
    holder = _open_for(source / "deep" / "program.exe", 1.5)  # Longer than one file is waited for.

    filesystem.move_folder(source, target)

    holder.join()
    assert (target / "deep" / "program.exe").read_bytes() == b"new" and not source.exists()


@on_windows
def test_a_folder_that_is_there_already_is_reported_at_once(tmp_path) -> None:
    source, target = tmp_path / "staged", tmp_path / "final"
    source.mkdir()
    target.mkdir()
    started = time.monotonic()

    with pytest.raises(FileExistsError):
        filesystem.move_folder(source, target)

    assert time.monotonic() - started < 5


def test_a_refused_move_is_not_tried_again_off_windows(tmp_path, monkeypatch) -> None:
    calls = []

    def refuse(source, _target):
        calls.append(source)
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(filesystem.os, "replace", refuse)
    monkeypatch.setattr(filesystem._sys, "platform", "linux")
    with pytest.raises(PermissionError):
        filesystem.move_folder(tmp_path / "staged", tmp_path / "final")
    assert len(calls) == 1


@on_windows
def test_a_file_is_deleted_once_its_reader_is_done(tmp_path) -> None:
    marker = tmp_path / "marker.json"
    marker.write_text("{}")
    holder = _open_for(marker, 0.3)

    filesystem.remove_file(marker)

    holder.join()
    assert not marker.exists()


def test_a_file_that_is_not_there_is_already_deleted(tmp_path) -> None:
    filesystem.remove_file(tmp_path / "missing")
    assert os.listdir(tmp_path) == []
