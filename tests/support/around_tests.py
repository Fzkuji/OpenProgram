"""What pytest does around each test, without touching the disk for a test that does not.

A test file in this suite runs on a disk that every process of the run shares,
where making a folder or cutting a file takes from 1 to 10 ms while the others
write. pytest does several of these for each test, whatever the test does:

* It keeps what a test prints in a file and cuts that file six times, also when
  nothing was printed. Here an empty file is left as it is.
* For each temporary folder it lists all earlier ones to find the next number,
  and moves a link to the newest, which nothing here reads. Here the numbers are
  kept in memory. The names of the folders stay the same.
"""
from __future__ import annotations

import os
from pathlib import Path
import re

from _pytest import capture
from _pytest.tmpdir import TempPathFactory

#: The product's own programs may print into the file through a descriptor they
#: inherited, so its size decides, and not what this process has written.
_PLAIN = re.compile(r"[\w-]+")

_mktemp = TempPathFactory.mktemp


def _mktemp_counted(factory: TempPathFactory, basename: str, numbered: bool = True) -> Path:
    if not numbered or not _PLAIN.fullmatch(basename):
        return _mktemp(factory, basename, numbered)
    root = factory.getbasetemp()
    counted = vars(factory).setdefault("_openprogram_next", {})
    prefix = basename.lower()  # a disk may not tell the two apart
    number = counted.get(prefix, 0)
    while True:
        path = root / f"{basename}{number}"
        number += 1
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:  # "test_1" + "0" and "test_" + "10"
            continue
        counted[prefix] = number
        return path


def _cut_only_when_written(kind: type) -> None:
    whole = kind.snap

    def snap(self):
        self._assert_state("snap", ("started", "suspended"))
        self.tmpfile.seek(0)  # writes out what is still buffered
        if os.fstat(self.tmpfile.fileno()).st_size == 0:
            return self.EMPTY_BUFFER
        return whole(self)

    kind.snap = snap


def install() -> None:
    TempPathFactory.mktemp = _mktemp_counted
    for kind in (capture.FDCapture, capture.FDCaptureBinary):
        _cut_only_when_written(kind)
