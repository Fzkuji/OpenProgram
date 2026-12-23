"""Which running commands no record names, read from a table of processes."""
from __future__ import annotations

from openprogram.host.processes.store import ProcessStore
from openprogram.host.processes.unlisted import UnlistedCommand, unlisted_commands


def test_a_windows_supervisor_is_found_behind_its_launcher_and_console(tmp_path):
    """A virtual environment's python.exe runs the interpreter as a child with
    the same arguments, and the console's host is a child of the supervisor."""
    folder = tmp_path / "with space"
    folder.mkdir()
    store = ProcessStore(folder / "processes.db")
    listed = store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                          command="sleep 100", cwd="/work", backend_id="local")
    arguments = f'-m openprogram.host.processes.supervisor "{store.path}" '
    table = [
        (10, 1, r"C:\venv\Scripts\python.exe " + arguments + "0" * 32),
        (11, 10, r"C:\Python\python.exe " + arguments + "0" * 32),
        (12, 11, r"\??\C:\WINDOWS\system32\conhost.exe 0x4"),
        (13, 11, "bash.exe -c make"),
        (20, 1, r"C:\venv\Scripts\python.exe " + arguments + listed["id"]),
    ]
    assert unlisted_commands(store, table) == [UnlistedCommand(11, 13, "bash.exe -c make")]


def test_a_windows_shell_is_named_by_the_program_it_runs(tmp_path):
    """The command is in the shell's environment. Git Bash is a wrapper around another bash,
    which starts a copy of itself for each program; its own programs are nobody's children."""
    store = ProcessStore(tmp_path / "processes.db")
    supervisor = rf'C:\Python\python.exe -m openprogram.host.processes.supervisor {store.path} '
    shell = 'bash.exe -c "__openprogram_source=$OPENPROGRAM_INTERNAL_SHELL_COMMAND; eval"'
    table = [
        (10, 1, supervisor + "0" * 32),
        (11, 10, shell),
        (12, 11, r"\??\C:\WINDOWS\system32\conhost.exe 0x4"),
        (13, 11, shell), (14, 13, shell),
        (15, 14, "node.exe server.js"), (16, 15, "node.exe worker.js"),
        (20, 1, supervisor + "1" * 32),
        (21, 20, shell), (22, 21, shell),
    ]
    assert unlisted_commands(store, table) == [
        UnlistedCommand(10, 11, "node.exe server.js"), UnlistedCommand(20, 21, "")]
