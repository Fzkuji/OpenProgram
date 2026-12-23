"""Product code reads and writes files the same way on every system.

Python picks the text encoding from the system locale when a call names
none: UTF-8 on macOS and Linux, the ANSI code page on Windows (GBK on a
Chinese system, cp1252 on a Western one). A file written that way on Windows
cannot be read back as UTF-8, and a character outside the code page fails the
write. So every text open in ``openprogram/`` and ``scripts/`` names its
encoding, and so does every text-mode subprocess under ``openprogram/state``.

The Worker runs in Python's UTF-8 mode, where the text of a subprocess is
decoded strictly as UTF-8. Programs on Windows also write in the OEM or ANSI
code page, and one such byte leaves the whole output ``None`` there. So a
text-mode subprocess in ``openprogram/`` that can run on Windows names its
error handler, or takes bytes and decodes them with
``host/_platform/processes.console_text``, the reader for Windows' own tools.

Three more rules cover what Windows does differently below the encoding:

* A file in ``openprogram/`` is published with
  ``host/_platform/filesystem.replace_file``, which waits out the moment
  another handle holds the destination. A bare ``os.replace`` or
  ``Path.replace`` fails there. ``KNOWN_BARE_REPLACE`` names the renames
  that are not such a publish, each with its reason.
* A descriptor from ``os.open`` that ``os.write`` writes to carries
  ``O_BINARY``; without it Windows turns each LF into CRLF and byte offsets
  stop matching.
* A folder only its owner reads is created with
  ``filesystem.PRIVATE_DIRECTORY_MODE`` in ``openprogram/``. Python turns the
  literal 0700 into an ACL on Windows that shuts out the user's own processes
  when a process run as administrator created the folder. ``tempfile.mkdtemp``
  and ``TemporaryDirectory`` create such a folder too, and a file moved out of
  it keeps that ACL, so a folder whose content is moved to where it stays
  comes from ``filesystem.make_staging_directory``.

The scan reads source, so it sees calls inside functions too. ``KNOWN``
lists what is left, by file and count; a number there only goes down.
"""
from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PRODUCT = ("openprogram", "scripts")
_MODE = re.compile(r"[rwaxtb+]+")
_TEMPORARY = {"NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile"}
_SUBPROCESS = {"run", "Popen", "check_output", "check_call", "call"}
# Modules whose ``open`` is not a text open of a path.
_OTHER_OPENS = {"os", "io", "webbrowser", "tarfile", "zipfile", "gzip", "bz2", "lzma"}
# ``x.replace(y)`` on these is not a file move.
_NOT_A_PATH = {"dataclasses", "copy"}
_WRITE_FLAGS = ("O_WRONLY", "O_RDWR", "O_APPEND")
# What a file must spell for any of the rules to apply; the others are not parsed.
_MENTION = re.compile(r"\b(?:open|fdopen|read_text|write_text|replace|\w*TemporaryFile"
                      r"|mkdir|makedirs|mkdtemp|TemporaryDirectory)\s*\(|\btext\b|universal_newlines|\bencoding\b")

KNOWN_TEXT_OPENS = {
    # Lock files opened in append mode: nothing is read from or written to them.
    "openprogram/state/store/snapshot/checkpoint/prompt_checkpoints.py": 1,
    "openprogram/state/store/snapshot/checkpoint/store.py": 4,
    # Reads a JSON credential file.
    "openprogram/models/providers/adapters/xai_subscription/auth_adapter.py": 1,
}
KNOWN_SUBPROCESS_TEXT: dict[str, int] = {}
# Programs that exist on macOS or Linux only; a call that names one is not
# checked. ``KNOWN_STRICT_SUBPROCESS_TEXT`` lists calls that never run on
# Windows and name their program some other way.
_POSIX_PROGRAMS = {
    "cp", "launchctl", "lsof", "mdfind", "pactl", "pgrep", "pmset", "ps", "security", "sysctl",
    "systemctl", "vm_stat", "xdotool", "xprop",
    "codesign", "osascript", "bash", "sips",
}
KNOWN_STRICT_SUBPROCESS_TEXT = {
    # systemd-run, bwrap, systemd and loginctl.
    "openprogram/host/processes/__init__.py": 1,
    "openprogram/host/sandbox/__init__.py": 1,
    "openprogram/operations/self_update/delivery/launcher_linux.py": 2,
    "openprogram/operations/worker/services/systemd.py": 1,
    # The shell shims of a machine reached over SSH or of a container.
    "openprogram/host/sandbox/shims/sitecustomize.py": 1,
    # zenity, secret-tool, xdg-mime and the Linux clipboard and screen tools.
    "openprogram/interfaces/server/routes/files/workdir.py": 1,
    "openprogram/models/gateway/agents/agy_keyring.py": 2,
    "openprogram/models/gateway/agents/applink.py": 1,
    "openprogram/programs/tools/computer_use/computer_use/desktop/linux/screen.py": 2,
    # security, launchctl, open, sandbox-exec and codesign of macOS.
    "openprogram/host/_platform/keychain.py": 1,
    "openprogram/operations/self_update/delivery/signing_keychain.py": 1,
    "openprogram/models/gateway/agents/keychain.py": 1,
    "openprogram/models/gateway/agents/userenv.py": 1,
    "openprogram/operations/self_update/control/supervisor.py": 1,
    "openprogram/operations/self_update/delivery/launcher.py": 1,
    "openprogram/operations/self_update/delivery/local_signing.py": 1,
    "openprogram/operations/worker/dev_instance.py": 1,
    # cp, and a launcher that is a POSIX script.
    "openprogram/operations/self_update/delivery/controller_bundle.py": 1,
    "openprogram/operations/self_update/trial/engine.py": 1,
}
KNOWN_BARE_REPLACE = {
    # Each entry is a rename that is not a publish through the seam, and why.
    # The seam itself: a file, and a finished folder.
    "openprogram/host/_platform/filesystem.py": 2,
    # Inside the seam's retry, with extended-length paths on both sides.
    "openprogram/state/store/session/files/atomic_file.py": 1,
    # The POSIX branch; Windows moves the pointer with MoveFileExW and retries.
    "openprogram/operations/self_update/versions/pointer.py": 1,
    # A discard into trash: a tree a running version holds waits for the next pass.
    "openprogram/operations/self_update/versions/retention.py": 1,
    # Log rotation under the log lock: a held log is appended to and rotated later.
    "openprogram/runtime/events/event_log.py": 1,
    # An application package imports nothing of the host, so it retries a
    # sharing violation itself (meeting/backend/meetings.py write_json).
    "openprogram/programs/applications/meeting/backend/meetings.py": 1,
}
KNOWN_PRIVATE_FOLDER_MODE = {
    # macOS only, and run by path with a Python that has no openprogram package.
    "openprogram/operations/self_update/delivery/local_signing.py": 1,
    # The search list of macOS' keychain.
    "openprogram/operations/self_update/delivery/signing_keychain.py": 1,
}
# Temporary folders made in a named place, the sign of a file that is moved out
# of one. In these nothing is moved out on Windows; each entry says why.
KNOWN_TEMPORARY_FOLDERS_BESIDE = {
    # macOS only.
    "openprogram/models/gateway/agents/claude_desktop.py": 1,
    "openprogram/operations/self_update/control/supervisor.py": 1,
    "openprogram/operations/self_update/delivery/local_signing.py": 2,
    # The Electron cache and install-app.sh of macOS, and a runtime copied with cp.
    "openprogram/operations/self_update/delivery/controller_bundle.py": 3,
    # Files are moved out only where the filesystem clones them, which NTFS does not.
    "openprogram/operations/self_update/versions/sharing.py": 1,
    # The content is used in the folder and removed with it.
    "openprogram/models/gateway/claude_plan/tui.py": 1,
    "openprogram/operations/self_update/verification/native_checks.py": 1,
    # The content is read and written again as new files.
    "openprogram/operations/backup.py": 1,
    "openprogram/operations/self_update/official/channel.py": 1,
    "openprogram/programs/applications/office_editor/install.py": 1,
    "openprogram/state/store/document_history.py": 1,
}
KNOWN_TEXT_DESCRIPTORS = {
    # Lock files.
    "openprogram/models/providers/recording/recording.py": 2,
    # macOS only: the flags name O_NOFOLLOW without a fallback.
    "openprogram/host/system_access/identity.py": 1,
}


def _sources(*roots: str) -> Iterator[tuple[str, str]]:
    for root in roots:
        for path in sorted((ROOT / root).rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            if "/tests/" not in relative and "__pycache__" not in relative:
                yield relative, path.read_text(encoding="utf-8")


def _calls(tree: ast.AST) -> Iterator[ast.Call]:
    return (node for node in ast.walk(tree) if isinstance(node, ast.Call))


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _splat(call: ast.Call) -> bool:
    return any(keyword.arg is None for keyword in call.keywords)


def _mode(call: ast.Call, position: int, default: str | None) -> str | None:
    """The literal mode a call opens with, or ``None`` when it is not one."""
    value = _keyword(call, "mode")
    if value is None and len(call.args) > position:
        value = call.args[position]
    if value is None:
        return default
    if isinstance(value, ast.Constant) and isinstance(value.value, str) and _MODE.fullmatch(value.value):
        return value.value
    return None


def _opens_text_without_encoding(call: ast.Call) -> bool:
    if _keyword(call, "encoding") is not None or _splat(call):
        return False
    function = call.func
    if isinstance(function, ast.Name):
        if function.id != "open":
            return False
        mode = _mode(call, 1, "r")
        return mode is not None and "b" not in mode and len(call.args) < 4
    if not isinstance(function, ast.Attribute):
        return False
    name = function.attr
    if name == "read_text":
        return not call.args
    if name == "write_text":
        return len(call.args) < 2
    if name == "fdopen":
        mode = _mode(call, 1, "r")
        return mode is not None and "b" not in mode
    if name in _TEMPORARY:
        mode = _mode(call, 0, "w+b")
        return mode is not None and "b" not in mode
    if name == "open":
        # ``path.open()`` and ``path.open("w")``. A first argument that is
        # not a mode is another library's open (tarfile, urllib, PIL).
        owner = function.value
        if isinstance(owner, ast.Name) and owner.id in _OTHER_OPENS:
            return False
        mode = _mode(call, 0, "r" if not call.args else None)
        return mode is not None and "b" not in mode
    return False


def _runs_text_without_encoding(call: ast.Call) -> bool:
    function = call.func
    name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
    if name not in _SUBPROCESS or _keyword(call, "encoding") is not None or _splat(call):
        return False
    for flag in ("text", "universal_newlines"):
        value = _keyword(call, flag)
        if value is not None and not (isinstance(value, ast.Constant) and not value.value):
            return True
    return False


def _decodes_output_strictly(call: ast.Call) -> bool:
    function = call.func
    name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
    if name not in {*_SUBPROCESS, "run_with_deadline"} or _keyword(call, "errors") is not None:
        return False
    flags = [_keyword(call, flag) for flag in ("text", "universal_newlines", "encoding")]
    if not any(value is not None and not (isinstance(value, ast.Constant) and not value.value) for value in flags):
        return False
    command = call.args[0] if call.args else _keyword(call, "args")
    program = command.elts[0] if isinstance(command, ast.List) and command.elts else None
    return not (isinstance(program, ast.Constant) and str(program.value).rsplit("/", 1)[-1] in _POSIX_PROGRAMS)


def _is_os_call(call: ast.Call, name: str) -> bool:
    function = call.func
    return (isinstance(function, ast.Attribute) and function.attr == name
            and isinstance(function.value, ast.Name) and function.value.id == "os")


def _replaces_a_file(call: ast.Call) -> bool:
    """``os.replace(a, b)`` or ``path.replace(target)``.

    ``Path.replace`` takes one positional argument and nothing else;
    ``str.replace`` takes two, and ``datetime.replace`` and
    ``dataclasses.replace`` take keywords or a named module.
    """
    function = call.func
    if not isinstance(function, ast.Attribute) or function.attr != "replace":
        return False
    owner = function.value
    if isinstance(owner, ast.Name) and owner.id == "os":
        return True
    if isinstance(owner, ast.Name) and owner.id in _NOT_A_PATH:
        return False
    return len(call.args) == 1 and not call.keywords


def _scopes(tree: ast.AST):
    """Each function with its own nodes, then the module with the rest."""
    functions = [node for node in ast.walk(tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for function in functions:
        yield function
    yield tree


def _flag_sources(source: str, tree: ast.AST) -> dict[int, str]:
    """For each ``os.open`` call, by id, the source of everything that
    builds its flags: the argument, and every assignment to the name it is
    when the flags are built on lines of their own (in the same function,
    or at module level for a constant)."""
    result: dict[int, str] = {}

    def assignments(scope: ast.AST) -> dict[str, list[ast.expr]]:
        names: dict[str, list[ast.expr]] = {}
        for node in ast.walk(scope):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and node.value is not None:
                targets = [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    names.setdefault(target.id, []).append(node.value)
        return names

    module_names = assignments(tree)
    for scope in _scopes(tree):
        local = assignments(scope) if scope is not tree else module_names
        for call in _calls(scope):
            if not _is_os_call(call, "open") or id(call) in result:
                continue
            flags = call.args[1] if len(call.args) > 1 else _keyword(call, "flags")
            text = ast.get_source_segment(source, call) or ""
            if isinstance(flags, ast.Name):
                built = local.get(flags.id) or module_names.get(flags.id) or []
                text += " " + " ".join(ast.get_source_segment(source, value) or "" for value in built)
            result[id(call)] = text
    return result


def _report(found: Counter, known: dict[str, int], what: str) -> None:
    over = {path: count for path, count in found.items() if count > known.get(path, 0)}
    assert not over, f"{what}: {over}"
    stale = {path: count for path, count in known.items() if found.get(path, 0) < count}
    assert not stale, f"fixed; lower or remove these entries: {stale}"


def _text_descriptors(source: str, tree: ast.AST) -> int:
    """Writable ``os.open`` calls without ``O_BINARY`` in a file that writes
    with ``os.write``. A call with ``dir_fd`` runs on POSIX only."""
    if not any(flag in source for flag in _WRITE_FLAGS):
        return 0
    if not any(_is_os_call(call, "write") for call in _calls(tree)):
        return 0
    return sum(
        any(flag in text for flag in _WRITE_FLAGS) and "O_BINARY" not in text and "dir_fd" not in text
        for text in _flag_sources(source, tree).values()
    )


@cache
def _found() -> dict[str, Counter]:
    """What each rule finds, by file. One pass for all of them: parsing the
    package once for every rule took most of this file's time."""
    found = {rule: Counter() for rule in ("open", "subprocess", "replace", "descriptor",
                                          "strict", "folder mode", "folder beside")}
    for relative, source in _sources(*PRODUCT):
        if not _MENTION.search(source):
            continue
        tree = ast.parse(source)
        calls = list(_calls(tree))
        found["open"][relative] = sum(map(_opens_text_without_encoding, calls))
        found["descriptor"][relative] = _text_descriptors(source, tree)
        if relative.startswith("openprogram/state/"):
            found["subprocess"][relative] = sum(map(_runs_text_without_encoding, calls))
        if relative.startswith("openprogram/"):
            found["replace"][relative] = sum(map(_replaces_a_file, calls))
            found["strict"][relative] = sum(map(_decodes_output_strictly, calls))
            found["folder mode"][relative] = sum(map(_creates_a_folder_with_0700, calls))
            found["folder beside"][relative] = sum(map(_makes_a_temporary_folder_beside, calls))
    return {rule: +counted for rule, counted in found.items()}


def test_every_text_open_names_its_encoding() -> None:
    _report(_found()["open"], KNOWN_TEXT_OPENS, 'text opened without encoding="utf-8"')


def test_every_text_subprocess_in_state_names_its_encoding() -> None:
    _report(_found()["subprocess"], KNOWN_SUBPROCESS_TEXT, 'subprocess text=True without encoding="utf-8"')


def test_subprocess_text_survives_output_that_is_not_utf8() -> None:
    _report(_found()["strict"], KNOWN_STRICT_SUBPROCESS_TEXT, 'subprocess text without errors="replace"')


def test_the_subprocess_scan_sees_each_spelling() -> None:
    def count(snippet: str) -> int:
        return sum(_decodes_output_strictly(call) for call in _calls(ast.parse(snippet)))

    assert count("subprocess.run(command, text=True)") == 1
    assert count("subprocess.check_output(['git', 'status'], universal_newlines=True)") == 1
    assert count("run_with_deadline(['git', 'status'], encoding='utf-8', timeout=5)") == 1
    assert count("subprocess.run(command, text=True, encoding='utf-8', errors='replace')") == 0
    assert count("subprocess.run(command, capture_output=True)") == 0
    assert count("subprocess.run(command, text=False)") == 0
    assert count("subprocess.run(['/bin/ps', '-p', pid], text=True)") == 0


def test_files_are_published_through_the_platform_seam() -> None:
    _report(_found()["replace"], KNOWN_BARE_REPLACE, "os.replace or Path.replace instead of filesystem.replace_file")


def test_the_replace_scan_sees_each_spelling() -> None:
    def count(snippet: str) -> int:
        return sum(_replaces_a_file(call) for call in _calls(ast.parse(snippet)))

    assert count("os.replace(tmp, path)") == 1
    assert count("tmp.replace(path)") == 1
    assert count("Path(tmp).replace(path)") == 1
    assert count("name.replace('a', 'b')") == 0
    assert count("moment.replace(tzinfo=None)") == 0
    assert count("dataclasses.replace(record)") == 0
    assert count("replace_file(tmp, path)") == 0


def test_descriptors_written_with_os_write_are_binary() -> None:
    _report(_found()["descriptor"], KNOWN_TEXT_DESCRIPTORS, "os.open for os.write without O_BINARY")


def _creates_a_folder_with_0700(call: ast.Call) -> bool:
    function = call.func
    if not isinstance(function, ast.Attribute) or function.attr not in ("mkdir", "makedirs"):
        return False
    values = [*call.args, *(keyword.value for keyword in call.keywords if keyword.arg == "mode")]
    return any(isinstance(value, ast.Constant) and value.value == 0o700 for value in values)


def test_private_folders_are_created_with_the_platform_mode() -> None:
    _report(_found()["folder mode"], KNOWN_PRIVATE_FOLDER_MODE,
            "mkdir with 0o700 instead of filesystem.PRIVATE_DIRECTORY_MODE")


def _makes_a_temporary_folder_beside(call: ast.Call) -> bool:
    function = call.func
    name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
    return name in ("mkdtemp", "TemporaryDirectory") and (
        _keyword(call, "dir") is not None or len(call.args) > 2)


def test_what_is_moved_into_place_is_staged_with_the_platform_helper() -> None:
    _report(_found()["folder beside"], KNOWN_TEMPORARY_FOLDERS_BESIDE,
            "mkdtemp or TemporaryDirectory in a named folder instead of filesystem.make_staging_directory")


def test_the_temporary_folder_scan_sees_each_spelling() -> None:
    def count(snippet: str) -> int:
        return sum(_makes_a_temporary_folder_beside(call) for call in _calls(ast.parse(snippet)))

    assert count("tempfile.mkdtemp(prefix='.new-', dir=parent)") == 1
    assert count("TemporaryDirectory(dir=parent)") == 1
    assert count("tempfile.mkdtemp('', '.new-', parent)") == 1
    assert count("tempfile.TemporaryDirectory(prefix='probe-')") == 0
    assert count("filesystem.make_staging_directory(parent)") == 0


def test_the_folder_scan_sees_each_spelling() -> None:
    def count(snippet: str) -> int:
        return sum(_creates_a_folder_with_0700(call) for call in _calls(ast.parse(snippet)))

    assert count("path.mkdir(0o700)") == 1
    assert count("path.mkdir(parents=True, mode=0o700)") == 1
    assert count("os.mkdir(path, 0o700)") == 1
    assert count("os.makedirs(path, mode=0o700, exist_ok=True)") == 1
    assert count("path.mkdir(mode=PRIVATE_DIRECTORY_MODE)") == 0
    assert count("path.mkdir()\nos.chmod(path, 0o700)") == 0


def test_the_descriptor_scan_follows_flags_built_on_their_own_lines() -> None:
    def count(snippet: str) -> int:
        return _text_descriptors(snippet, ast.parse(snippet))

    separate = (
        "def append(path, data):\n"
        "    flags = os.O_WRONLY | os.O_APPEND\n"
        "    if hasattr(os, 'O_NOFOLLOW'):\n"
        "        flags |= os.O_NOFOLLOW\n"
        "    fd = os.open(path, flags)\n"
        "    os.write(fd, data)\n"
    )
    assert count(separate) == 1
    assert count(separate.replace("os.O_APPEND", "os.O_APPEND | getattr(os, 'O_BINARY', 0)")) == 0
    assert count("FLAGS = os.O_WRONLY\ndef f(p, d):\n    os.write(os.open(p, FLAGS), d)\n") == 1
    assert count("def f(p, d):\n    os.write(os.open(p, os.O_WRONLY | O_BINARY), d)\n") == 0
    assert count("def f(p):\n    return os.open(p, os.O_RDONLY)\ndef g(fd, d):\n    os.write(fd, d)\n") == 0
