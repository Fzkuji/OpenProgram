"""scripts/checks/async_blocking.py: blocking calls in async def, held by a baseline."""
from __future__ import annotations

import json
from pathlib import Path

from scripts.checks import async_blocking as check


def _names(source: str) -> list[str]:
    return [name for _line, name in check.hits(source)]


def test_blocking_calls_directly_in_async_def_are_found_through_import_aliases() -> None:
    source = """
import time, subprocess as sp
import urllib.request
from requests import get as fetch
from os import system

async def route():
    time.sleep(1)
    sp.run(["git", "status"])
    fetch("https://example.invalid")
    urllib.request.urlopen("https://example.invalid")
    system("true")
"""
    assert _names(source) == ["time.sleep", "subprocess.run", "requests.get",
                              "urllib.request.urlopen", "os.system"]


def test_handed_off_work_sync_functions_and_lookalikes_are_not_reported() -> None:
    source = """
import asyncio, time, subprocess

def sync_helper():
    time.sleep(1)

async def route(requests):
    await asyncio.sleep(1)
    await asyncio.to_thread(time.sleep, 1)
    await asyncio.to_thread(lambda: subprocess.run(["x"]))
    def worker():
        subprocess.check_output(["x"])
    requests.get("not the requests module")
    await asyncio.create_subprocess_exec("x")
"""
    assert _names(source) == []


def test_an_allow_comment_with_a_reason_exempts_the_call() -> None:
    source = """
import time

async def shutdown():
    # blocking-ok: a bounded 50 ms wait while the process exits
    time.sleep(0.05)
    time.sleep(0.05)  # blocking-ok: same
    time.sleep(1)  # blocking-ok:
"""
    assert check.hits(source) == [(8, "time.sleep")]


def test_nested_async_def_is_checked_on_its_own() -> None:
    source = """
import time
def outer():
    async def inner():
        time.sleep(1)
    return inner
"""
    assert _names(source) == ["time.sleep"]


def test_counts_rise_fail_and_falls_are_lowered_never_raised() -> None:
    baseline = {"openprogram/a.py": {"time.sleep": 2}, "openprogram/b.py": {"os.system": 1}}
    counts = {"openprogram/a.py": {"time.sleep": 1, "subprocess.run": 1}}
    raised, lowered = check.compare(counts, baseline, ["openprogram/a.py", "openprogram/b.py"])
    assert raised == [("openprogram/a.py", "subprocess.run", 1, 0)]
    assert lowered == [("openprogram/a.py", "time.sleep", 1, 2), ("openprogram/b.py", "os.system", 0, 1)]
    assert check.lower(baseline, counts, ["openprogram/a.py"]) == {
        "openprogram/a.py": {"time.sleep": 1}, "openprogram/b.py": {"os.system": 1}}


def test_raises_lists_entries_that_grew_or_appeared() -> None:
    before = {"openprogram/a.py": {"time.sleep": 1}}
    after = {"openprogram/a.py": {"time.sleep": 2}, "openprogram/c.py": {"input": 1}}
    assert check.raises(before, after) == [("openprogram/a.py", "time.sleep", 1, 2),
                                           ("openprogram/c.py", "input", 0, 1)]
    assert check.raises(after, before) == []


def test_main_fails_on_a_new_hit_in_a_changed_file(tmp_path: Path, monkeypatch, capsys) -> None:
    package = tmp_path / "openprogram"
    package.mkdir()
    (package / "route.py").write_text("import time\nasync def r():\n    time.sleep(1)\n", encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check, "BASELINE", baseline)
    monkeypatch.chdir(tmp_path)
    original = check.counts_for
    monkeypatch.setattr(check, "counts_for", lambda paths, root=tmp_path: original(paths, root))

    assert check.main(["openprogram/route.py"]) == 1
    assert "openprogram/route.py:3 time.sleep()" in capsys.readouterr().err

    baseline.write_text(json.dumps({"openprogram/route.py": {"time.sleep": 2}}), encoding="utf-8")
    assert check.main(["openprogram/route.py", "--lower"]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"openprogram/route.py": {"time.sleep": 1}}


def test_the_recorded_baseline_holds_only_files_in_the_package() -> None:
    recorded = json.loads(check.BASELINE.read_text(encoding="utf-8"))
    assert all(check.in_package(path) for path in recorded)
    assert all(name in check.BLOCKING for calls in recorded.values() for name in calls)
