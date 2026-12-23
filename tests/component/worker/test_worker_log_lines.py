"""Every line of the worker log says which day it is from."""
from __future__ import annotations

import io
import re
import subprocess
import sys
import threading

from openprogram.host.process_logging import DatedLines

DATED = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ")


def test_every_line_a_process_writes_into_a_file_has_its_date(tmp_path):
    """Old lines of a log with many starts were taken for current faults."""
    log = tmp_path / "worker.log"
    code = """
import logging, sys, threading, traceback
from openprogram.host.process_logging import configure_process_logging, date_every_line
configure_process_logging("WARNING")  # the CLI came first
date_every_line(); date_every_line()
configure_process_logging("INFO")
print("[worker +0.1s] ready")
print("two\\nlines", file=sys.stderr)
try:
    1 / 0
except ZeroDivisionError:
    traceback.print_exc()
    logging.getLogger("openprogram.example").warning("failed\\nin two lines", exc_info=True)
thread = threading.Thread(target=lambda: 1 / 0); thread.start(); thread.join()
print("a question?", end="", flush=True); print()
raise SystemExit("the end")
"""
    with open(log, "w") as out:
        subprocess.run([sys.executable, "-u", "-c", code], stdout=out, stderr=out, timeout=60)
    lines = [line for line in log.read_text().splitlines() if line]
    # Only what the interpreter prints after Python's streams are gone may lack it.
    assert [line for line in lines if not DATED.match(line)] == []
    text = "\n".join(line[20:] for line in lines)
    assert "[worker +0.1s] ready\ntwo\nlines\nTraceback" in text and "WARNING openprogram.example: failed\nin two lines\nTraceback" in text
    assert "Exception in thread" in text and "a question?" in text and "the end" in text
    assert not re.search(r"\d\d:\d\d:\d\d", text), "a record had its time twice"


def test_two_threads_never_share_a_line():
    stream = io.StringIO()
    lines = DatedLines(stream)

    def work(name):
        for n in range(200):
            print(name, n, file=lines)

    threads = [threading.Thread(target=work, args=(name,)) for name in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    written = [line[20:] for line in stream.getvalue().splitlines()]
    assert sorted(written) == sorted(f"{name} {n}" for name in ("one", "two") for n in range(200))
