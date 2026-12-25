"""grep reads only as much of a search's result as it returns, and says when there is more."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import threading
import time

import pytest

from openprogram.host._platform.ripgrep import ripgrep
from openprogram.host.cancellation import Cancelled, cancel_scope

grep = importlib.import_module("openprogram.programs.tools.files.grep")
needs_rg = pytest.mark.skipif(not ripgrep(), reason="ripgrep is not installed")
SEARCHES = [pytest.param(grep._run_rg, marks=needs_rg, id="rg"), pytest.param(grep._run_python_fallback, id="python")]


def _search(run, path, mode="content", pattern="hit", **options):
    return run(pattern, str(path), None, mode, False, **options).split("\n")


@needs_rg
def test_a_broad_search_stops_when_the_page_is_full(tmp_path, monkeypatch):
    for number in range(8):
        (tmp_path / f"{number}.log").write_text("hit\n" * 100_000)
    read = 0
    records = grep._rg_records

    def counted(stream, end):
        nonlocal read
        for record in records(stream, end):
            read += 1
            yield record

    monkeypatch.setattr(grep, "_rg_records", counted)
    started = []
    popen = subprocess.Popen
    monkeypatch.setattr(grep.subprocess, "Popen", lambda *args, **options: started.append(popen(*args, **options)) or started[-1])
    lines = _search(grep._run_rg, tmp_path)
    assert len(lines) == 501 and read == 501
    assert "More results follow" in lines[-1] and "offset" not in lines[-1]
    assert started[0].returncode is not None


@pytest.mark.parametrize("run", SEARCHES)
@pytest.mark.parametrize("mode", ["content", "files_with_matches", "count"])
def test_a_cut_page_says_so_and_a_whole_one_does_not(tmp_path, run, mode):
    for number in range(4):
        (tmp_path / f"{number}.txt").write_text("hit\n")
    whole = _search(run, tmp_path, mode, head_limit=4)
    assert len(whole) == 4 and all(line.startswith(str(tmp_path)) for line in whole)
    cut = _search(run, tmp_path, mode, head_limit=3)
    assert len(cut) == 4 and cut[-1].startswith("[More results follow these 3 lines")
    assert _search(run, tmp_path, mode, offset=4) == ["No matches"]


@needs_rg
def test_pages_after_the_first_follow_one_order(tmp_path):
    for number in range(60):
        (tmp_path / f"{number:02}.txt").write_text("hit\n")
    seen = []
    for offset in (1, 21, 41):
        page = _search(grep._run_rg, tmp_path, head_limit=20, offset=offset)
        if offset < 41:
            assert f"offset={offset + 20}" in page.pop()
        seen += page
    assert seen == [f"{tmp_path / f'{number:02}.txt'}:1:hit" for number in range(1, 60)]


@needs_rg
@pytest.mark.skipif(os.name == "nt", reason="characters Windows does not allow in names")
def test_any_file_name_is_read_whole(tmp_path):
    names = ["a:1:b-2-c.txt", "two\nlines.txt", "plain.txt"]
    for name in names:
        (tmp_path / name).write_bytes(b"before\r\nhit 9-x\r\nafter\n")
    text = "\n".join(_search(grep._run_rg, tmp_path, context_lines=1, offset=0))
    for name in names:
        path = tmp_path / name
        assert f"{path}-1-before\n{path}:2:hit 9-x\n{path}-3-after" in text
    assert text.count("\n--\n") == 2
    counts = "\n".join(_search(grep._run_rg, tmp_path, "count"))
    assert all(f"{tmp_path / name}:1" in counts for name in names)
    assert _search(grep._run_rg, tmp_path / names[2], "count") == [f"{tmp_path / names[2]}:1"]


@needs_rg
def test_separators_stand_only_between_groups_that_are_shown(tmp_path, monkeypatch):
    for name in ("a", "b", "c", "d"):
        (tmp_path / name).write_text("hit\n")
    from openprogram.programs.tools.files import _read_denier

    monkeypatch.setattr(_read_denier, "read_denier", lambda: lambda path: os.path.basename(path) in "ad")
    lines = _search(grep._run_rg, tmp_path, context_lines=1, head_limit=10)
    assert sorted(lines) == ["--", f"{tmp_path / 'b'}:1:hit", f"{tmp_path / 'c'}:1:hit"] and lines[1] == "--"


@needs_rg
@pytest.mark.parametrize("mode", ["content", "files_with_matches", "count"])
def test_a_file_that_cannot_be_opened_does_not_take_the_other_matches(tmp_path, mode):
    """On Windows a running program's database is locked against reading."""
    (tmp_path / "a.txt").write_text("hit\n")
    held = tmp_path / "held.db"
    held.write_text("hit\n")
    if os.name == "nt":
        import msvcrt

        file = open(held, "rb")
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 4)
    else:
        file = None
        held.chmod(0)
        if os.access(held, os.R_OK):
            pytest.skip("this account opens every file")
    try:
        found, note = _search(grep._run_rg, tmp_path, mode)
        assert found.startswith(str(tmp_path / "a.txt"))
        assert note.startswith("[Some files could not be searched, the first: ") and "held.db" in note
        nothing, note = _search(grep._run_rg, tmp_path, mode, pattern="nowhere")
        assert nothing == "No matches" and note.startswith("[Some files could not be searched, the first: ")
        assert grep.matching_lines(str(tmp_path), "nowhere") == ([], False, ("UNREADABLE",))
    finally:
        if file is not None:
            file.close()


@needs_rg
def test_a_failed_search_is_reported_and_a_slow_one_ends(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("hit\n")
    assert _search(grep._run_rg, tmp_path, pattern="(")[0].startswith("Error: rg exited 2: ")
    popen = subprocess.Popen
    monkeypatch.setattr(grep, "_SEARCH_SECONDS", 0.2)
    monkeypatch.setattr(grep.subprocess, "Popen", lambda _command, **options: popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], **options))
    assert _search(grep._run_rg, tmp_path)[0].startswith("Error: The search stopped after 0.2 seconds")
    # What it had printed until then is shown.
    monkeypatch.setattr(grep.subprocess, "Popen", lambda _command, **options: popen(
        [sys.executable, "-u", "-c", "import sys, time; sys.stdout.write('a\\0'); time.sleep(30)"], **options))
    monkeypatch.setattr(grep, "_SEARCH_SECONDS", 3)
    found = _search(grep._run_rg, tmp_path, "files_with_matches")
    assert found[0].endswith("a") and found[1].startswith("[The search stopped after 3 seconds; ")


@needs_rg
def test_a_search_that_ran_out_of_time_is_not_followed_by_another(tmp_path, monkeypatch):
    """A pattern that may match letters outside ASCII is looked for in files of other encodings too, in the same time."""
    (tmp_path / "a").write_text("hit\n")
    popen, started = subprocess.Popen, []

    def slow(command, **options):
        started.append(command)
        return popen([sys.executable, "-c", "import time; time.sleep(30)"], **options)

    monkeypatch.setattr(grep, "_SEARCH_SECONDS", 0.5)
    monkeypatch.setattr(grep.subprocess, "Popen", slow)
    assert _search(grep._run_rg, tmp_path, pattern="h.t")[0].startswith("Error: The search stopped after 0.5 seconds")
    assert len(started) == 1


@needs_rg
@pytest.mark.parametrize("found", [True, False])
def test_a_file_that_cannot_be_read_does_not_hide_that_the_search_stopped(tmp_path, monkeypatch, found):
    """The first run ends with an unreadable file, the one for other encodings with the time limit."""
    (tmp_path / "a").write_text("hit\n")
    popen, started = subprocess.Popen, []
    first = ("import sys; sys.stdout.write('a\\0' + '1:hit\\n' if %r else ''); "
             "sys.stderr.write('rg: held.db: in use (os error 33)\\n'); sys.exit(2)" % found)

    def run(command, **options):
        started.append(command)
        return popen([sys.executable, "-c", first if len(started) == 1 else "import time; time.sleep(30)"], **options)

    monkeypatch.setattr(grep, "_SEARCH_SECONDS", 3)
    monkeypatch.setattr(grep.subprocess, "Popen", run)
    said = _search(grep._run_rg, tmp_path, pattern="h.t")
    assert len(started) == 2
    if found:
        assert said[0].endswith("1:hit") and said[1].startswith("[The search stopped after 3 seconds; ")
    else:
        assert said[0].startswith("Error: The search stopped after 3 seconds; ")
    assert said[-1] == "[Some files could not be searched, the first: rg: held.db: in use (os error 33)]"


@pytest.mark.parametrize("program", [pytest.param("rg", marks=needs_rg), "walk"])
def test_the_stop_button_ends_a_search(tmp_path, monkeypatch, program):
    (tmp_path / "a").write_text("hit\n")
    stop = threading.Event()
    popen = subprocess.Popen
    if program == "rg":
        monkeypatch.setattr(grep.subprocess, "Popen", lambda _command, **options: popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], **options))
        threading.Timer(0.3, stop.set).start()
    else:
        stop.set()
    run = grep._run_rg if program == "rg" else grep._run_python_fallback
    started = time.monotonic()
    with cancel_scope(stop), pytest.raises(Cancelled):
        run("hit", str(tmp_path), None, "content", False)
    assert time.monotonic() - started < 15


def test_the_walk_says_when_it_stopped_early(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("hit\n")
    monkeypatch.setattr(grep, "_SEARCH_SECONDS", -1)
    assert "before it had read every file" in grep._run_python_fallback("hit", str(tmp_path), None, "content", False)
    monkeypatch.setattr(grep, "ripgrep", lambda: None)
    assert grep.matching_lines(str(tmp_path), "hit") == ([], False, ("TIMEOUT",))


def test_a_form_feed_ends_no_line_of_the_walk(tmp_path):
    (tmp_path / "a").write_bytes(b"one\x0cstill one\r\nhit\r\n")
    assert _search(grep._run_python_fallback, tmp_path, "content") == [f"{tmp_path / 'a'}:2:hit"]
