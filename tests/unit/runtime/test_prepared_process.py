"""What a process that loaded the runtime in advance counts as changed, and when the Worker keeps one."""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from openprogram.runtime.conversation import prepared_process
from openprogram.runtime.conversation.prepared_process import _Sources


@pytest.fixture
def sources():
    noting = []

    def begin(begun: int | None = None) -> _Sources:
        noting.append(_Sources(time.time_ns() if begun is None else begun))
        return noting[-1]

    yield begin
    for one in noting:
        one._noting = False     # the audit hook itself stays for the life of the process


def test_a_file_or_folder_read_while_loading_is_compared(sources, tmp_path):
    read, listed, absent, unread = (tmp_path / name for name in ("read", "listed", "absent", "unread"))
    read.write_text("1")
    unread.write_text("1")
    listed.mkdir()
    loading = sources()
    read.read_text()
    os.listdir(listed)
    with pytest.raises(OSError):
        absent.read_text()
    loading.add(tmp_path / "asked for")
    loading.loaded()
    assert loading.changed() == ""

    unread.write_text("22")
    assert loading.changed() == ""
    for path, change in (
        (read, lambda: read.write_text("22")), (listed, lambda: (listed / "new").touch()),
        (absent, absent.touch), (tmp_path / "asked for", (tmp_path / "asked for").touch),
    ):
        change()
        assert loading.changed() == str(path)
        loading._stamps[str(path)] = prepared_process._stamp(str(path))


def test_the_source_of_a_module_counts_when_its_compiled_form_was_read(sources, tmp_path, monkeypatch):
    (tmp_path / "prepared_sample.py").write_text("A = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    __import__("prepared_sample")
    try:
        loading = sources()
        loading.loaded()
        assert loading.changed() == ""
        os.utime(tmp_path / "prepared_sample.py", ns=(1, 1))    # as a restored file has it
        assert loading.changed().endswith("prepared_sample.py")

        late = sources(begun=0)     # written after the process began: which form it read is not known
        late.loaded()
        assert late.changed()
    finally:
        sys.modules.pop("prepared_sample", None)


def test_the_check_before_a_call_is_a_lookup_per_file(sources):
    """A runtime of 3,000 files is compared in at most 60 ms of CPU, and where one ``stat`` takes 25 µs in 150 ms."""
    loading = sources()
    loading.loaded()
    for number in range(3000):
        loading.add(f"/usr/lib/not-there-{number}")
    used = []
    for _ in range(5 if os.name == "nt" else 1):    # Windows counts CPU time in steps of 16 ms.
        began = time.process_time()
        loading.changed()
        used.append(time.process_time() - began)
    assert min(used) < (0.6 if os.name == "nt" else 0.06)


def test_only_a_worker_prepares_one(monkeypatch):
    started = []
    monkeypatch.setattr(prepared_process, "_start", lambda: started.append(1))
    monkeypatch.setattr(prepared_process, "_allowed", False)
    prepared_process.prepare_next()
    assert started == [] and prepared_process.take("anything") is None


def test_a_changed_argument_or_import_path_is_noticed(monkeypatch):
    before = prepared_process._inherited([])
    assert before == prepared_process._inherited([])
    monkeypatch.setattr(sys, "argv", [*sys.argv])
    sys.argv.append("--other")
    assert before != prepared_process._inherited([])
    sys.argv.pop()
    monkeypatch.syspath_prepend("/nowhere")
    assert before != prepared_process._inherited([])
    assert prepared_process._inherited(["a.link"]) != prepared_process._inherited([])


def test_what_a_program_imported_is_not_loaded_in_advance_when_no_agent_method_began(monkeypatch):
    monkeypatch.setattr(prepared_process, "_before_the_program", [])
    monkeypatch.setattr(prepared_process, "_modules", ("known",))
    assert prepared_process.note_modules(prepared_process.loaded_modules(ended=True))
    assert prepared_process._modules == ("known",)
    assert prepared_process.note_modules(prepared_process.loaded_modules())
    assert "openprogram" in prepared_process._modules


def test_a_call_cancelled_while_its_process_loads_starts_no_other(monkeypatch, tmp_path):
    from openprogram.runtime.conversation import process_runner

    cancel = threading.Event()
    monkeypatch.setattr(prepared_process, "take", lambda _name, event: event.set())
    monkeypatch.setattr(process_runner.mp, "get_context", lambda _method: pytest.fail("a process was started"))
    closed = []
    monkeypatch.setattr(process_runner, "_close_records_left_open", lambda *asked: closed.append(asked[4]))
    monkeypatch.setattr(process_runner.tempfile, "mkdtemp", lambda prefix: str(tmp_path / prefix))
    (tmp_path / "op_subproc_").mkdir()
    assert process_runner.run_agent_method_in_subprocess(
        tool_name="any", kwargs={}, session_id="session", anchor_msg_id="anchor", cancel_event=cancel,
    ) == {"killed": True}
    assert closed == ["cancelled"] and list(tmp_path.iterdir()) == []
