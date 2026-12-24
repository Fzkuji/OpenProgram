"""Platform terminal."""
from __future__ import annotations
import contextlib
import logging
import ntpath
import os
import re
import subprocess as _subprocess
import sys as _sys
import threading
from openprogram.host._platform import processes

_log = logging.getLogger(__name__)


_PROMPT_TOOLKIT_USABLE_CACHE: bool | None = None


class _CommandLineText(str):
    """The end of a Windows command line, already quoted for ``cmd.exe``.

    ``cmd.exe`` does not read the ``\\"`` that :func:`subprocess.list2cmdline`
    writes, so text quoted for it has to reach ``CreateProcess`` unchanged.
    ``list2cmdline`` looks for blanks to decide on quotes and then copies its
    argument item by item: this string reports no blank and is one item, so
    every caller that takes an argv list (``subprocess``, ``asyncio``,
    ``pywinpty``) passes it on verbatim.
    """

    def __contains__(self, item) -> bool:
        return False

    def __iter__(self):
        yield str.__str__(self)

    def __str__(self) -> str:
        return self


# The lines npm's cmd-shim writes around the program it starts. A script with
# any other line may prepare something and has to run in cmd.exe.
_NPM_SHIM_LINES = frozenset((
    "@echo off", "goto start", ":find_dp0", "set dp0=%~dp0", "exit /b",
    ":start", "setlocal", "call :find_dp0",
    'if exist "%dp0%\\node.exe" (', 'set "_prog=%dp0%\\node.exe"', ") else (",
    'set "_prog=node"', "set pathext=%pathext:;.js;=;%", ")",
))
_NPM_SHIM_START = re.compile(
    r'(?:endlocal & goto #_undefined_# 2>nul \|\| title %comspec% & )?'
    r'(?P<node>"%_prog%"\s+)?"%dp0%\\(?P<target>[^"%]+)"\s+%\*', re.IGNORECASE)


def _npm_shim_target(script: str, env=None) -> list[str] | None:
    """What an npm-generated ``.cmd`` shim starts, or None for any other script."""
    import shutil

    try:
        with open(script, encoding="utf-8") as stream:
            lines = [line.strip() for line in stream.read(8192).splitlines()]
    except (OSError, UnicodeDecodeError):
        return None
    lines = [line for line in lines if line]
    start = _NPM_SHIM_START.fullmatch(lines[-1]) if lines else None
    if start is None or any(line.lower() not in _NPM_SHIM_LINES for line in lines[:-1]):
        return None
    folder = ntpath.dirname(ntpath.abspath(script))
    target = ntpath.normpath(ntpath.join(folder, start["target"]))
    if not start["node"]:
        return [target] if target.lower().endswith(".exe") else None
    node = ntpath.join(folder, "node.exe")
    if not os.path.isfile(node):
        path = None if env is None else next(
            (value for name, value in env.items() if name.upper() == "PATH"), None)
        node = shutil.which("node.exe", path=path) or ""
    return [node, target] if node else None


def _cmd_quoted(argument: str) -> str:
    """One argument, spelled so that ``cmd.exe`` and then the program it starts read it back."""
    if re.fullmatch(r"[A-Za-z0-9_#$*+\-./:?@\\]*[A-Za-z0-9_#$*+\-./:?@]", argument):
        return argument
    # Two quotes keep cmd.exe inside the quoted text, where & | < > ^ are
    # plain characters, and are one quote to the program. Backslashes in front
    # of a quote are doubled, as the C runtime reads them.
    quoted = re.sub(r'(\\*)"', r'\1\1""', argument)
    quoted = re.sub(r"(\\+)$", r"\1\1", quoted)
    # cmd.exe replaces %NAME% inside quotes too. %cd:~,% is an empty substring
    # of a variable that always exists, so the percent sign in front of it has
    # no name to pair with.
    return '"' + quoted.replace("%", "%%cd:~,%") + '"'


def cmd_script_arguments(script: str, arguments, env=None) -> list[str]:
    """The argv that starts a ``.cmd``/``.bat`` with exactly ``arguments``.

    Pass the result, unchanged, to ``subprocess``, ``asyncio`` or
    :class:`InteractivePty` with ``shell=False``; do not append to it, because
    its last item is the whole ``cmd.exe`` command. ``cmd.exe`` reads a
    command line by its own rules: it strips outer quotes, replaces
    ``%NAME%`` and splits at ``&``. Here a script path with blanks starts and
    every argument reaches the program as it was given.

    A shim npm generated is resolved to the program it starts, without
    ``cmd.exe``; ``env`` is the child's environment, whose ``PATH`` names
    ``node``. No line break can pass through any other batch file, so an
    argument with one raises ``ValueError``, as it would otherwise end the
    command there.
    """
    arguments = [os.fspath(argument) for argument in arguments]
    target = _npm_shim_target(script, env)
    if target is not None:
        return [*target, *arguments]
    if any("\n" in argument or "\r" in argument for argument in arguments):
        raise ValueError(f"an argument with a line break cannot be passed to the batch file {script}")
    # The path is always quoted. /d skips AutoRun commands, /e:on and /v:off
    # state the parsing rules the quoting relies on, and with /s cmd.exe
    # strips exactly the outer pair of quotes.
    path = '"' + script.replace("%", "%%cd:~,%") + '"'
    command = " ".join([path, *map(_cmd_quoted, arguments)])
    return [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/e:on", "/v:off", "/s", "/c",
            _CommandLineText(f'"{command}"')]


def split_command(command: str) -> list[str]:
    """The program and arguments of a command the user wrote as one string.

    On Windows as ``CommandLineToArgvW`` reads it: quotes group and are
    dropped, a backslash in a path stays. Elsewhere as a POSIX shell reads it;
    an unclosed quote is a ``ValueError``.
    """
    command = command.strip()
    if _sys.platform != "win32":
        import shlex

        return shlex.split(command)
    if not command:
        return []  # the call answers with this program's own path
    import ctypes
    from ctypes import wintypes

    split = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
    split.argtypes, split.restype = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)], ctypes.POINTER(wintypes.LPWSTR)
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes, free.restype = [wintypes.HLOCAL], wintypes.HLOCAL
    count = ctypes.c_int()
    found = split(command, ctypes.byref(count))
    if not found:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return found[:count.value]
    finally:
        free(found)


def executable_cmd(argv: list[str], env=None) -> list[str]:
    """Return an argv that ``subprocess(..., shell=False)`` can execute.

    Windows ``CreateProcess`` cannot directly launch ``.cmd``/``.bat`` files
    or scripts whose interpreter is declared by a POSIX shebang. Start batch
    files as :func:`cmd_script_arguments` does and resolve a shebang
    interpreter without ever enabling shell interpolation. This supports
    credential helpers and other user-configured subprocesses while
    preserving their argv boundaries. Pass the complete argv: arguments
    cannot be appended to the result. ``env`` is the child's environment when
    it differs from this process's: a batch file's ``node`` is looked for on
    its ``PATH``.

    A Git-for-Windows shell is discovered next to ``git.exe`` only when a
    helper explicitly asks for ``sh``/``bash``. It is not a runtime
    dependency; an absent interpreter remains a clear launch failure.
    """
    import shlex
    import shutil
    from pathlib import Path

    if not argv:
        return argv
    exe, rest = argv[0], list(argv[1:])
    resolved = shutil.which(exe) or exe
    if _sys.platform != "win32":
        return [resolved, *rest]
    if resolved.lower().endswith((".cmd", ".bat")):
        return cmd_script_arguments(resolved, rest, env)
    if resolved.lower().endswith(".ps1"):
        powershell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        if powershell:
            return [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                # The default policy of Windows refuses every script file.
                "-ExecutionPolicy", "Bypass",
                "-File",
                resolved,
                *rest,
            ]

    try:
        with Path(resolved).open("rb") as script:
            first_line = script.readline(4096)
    except OSError:
        first_line = b""
    if first_line.startswith(b"#!"):
        declaration = first_line[2:].decode("utf-8", errors="replace").strip()
        words = shlex.split(declaration, posix=True)
        if words:
            interpreter, interpreter_args = words[0], words[1:]
            if interpreter.replace("\\", "/").rsplit("/", 1)[-1] == "env":
                if interpreter_args[:1] == ["-S"]:
                    interpreter_args = shlex.split(" ".join(interpreter_args[1:]))
                if interpreter_args:
                    interpreter, interpreter_args = (
                        interpreter_args[0], interpreter_args[1:]
                    )
            interpreter_name = interpreter.replace("\\", "/").rsplit("/", 1)[-1]
            found = shutil.which(interpreter) or shutil.which(interpreter_name)
            if found is None and interpreter_name in {"python", "python3"}:
                found = _sys.executable
            if found is None and interpreter_name in {"sh", "bash"}:
                git = shutil.which("git.exe")
                if git:
                    candidate = Path(git).parent.parent / "bin" / f"{interpreter_name}.exe"
                    if candidate.is_file():
                        found = str(candidate)
            if found:
                return [found, *interpreter_args, resolved, *rest]
    return [resolved, *rest]


def node_tool_cmd(argv: list[str]) -> list[str]:
    """Compatibility alias for existing Node-ecosystem call sites."""
    return executable_cmd(argv)


def desktop_bundle_metadata(app_path):
    """Read the installed shell version and resources without launching it.

    Select the actual bundle layout, so release tooling can inspect macOS
    fixtures on any host. Windows PE metadata requires native PowerShell.
    """
    import plistlib
    from pathlib import Path

    app = Path(app_path)
    if app.name == "OpenProgram.exe" and app.is_file():
        app = app.parent
    plist = app / "Contents" / "Info.plist"
    if plist.is_file():
        with plist.open("rb") as stream:
            version = plistlib.load(stream).get("CFBundleShortVersionString")
        return app / "Contents" / "Resources", version

    executable = app / "OpenProgram.exe"
    resources = app / "resources"
    if not executable.is_file() or not (resources / "app.asar").is_file():
        raise ValueError("installed Desktop bundle layout is unavailable")
    # A single-quoted PowerShell literal treats all path characters as data;
    # doubling apostrophes also handles installation folders such as O'Brien.
    literal = str(executable.resolve()).replace("'", "''")
    version = processes._windows_powershell(
        f"[Diagnostics.FileVersionInfo]::GetVersionInfo('{literal}').ProductVersion",
        timeout=15,
    ).strip()
    if not version:
        raise ValueError("installed Windows EXE product version is unavailable")
    # Electron's Windows resource can express the three-part release version
    # with a zero fourth component. Do not discard a nonzero revision.
    parts = version.split(".")
    if len(parts) == 4 and parts[-1] == "0" and all(part.isdecimal() for part in parts):
        version = ".".join(parts[:3])
    return resources, version


def _utf8_shell_environment(env=None):
    child_env = dict(os.environ if env is None else env)
    child_env.setdefault("PYTHONUTF8", "1")
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    return child_env


# Before the command: UTF-8 on all three console streams (a pipe otherwise
# carries the OEM code page), and no progress records, which Windows
# PowerShell writes to a redirected stderr as CLIXML. After it: -Command
# reports any failure as 1, so the last program's own exit code is passed on,
# as bash does.
_POWERSHELL_UTF8 = (
    "try { $OutputEncoding=[Console]::OutputEncoding=[Console]::InputEncoding="
    "[Text.UTF8Encoding]::new() } catch {}; "
)
_POWERSHELL_BEFORE = _POWERSHELL_UTF8 + "$ProgressPreference='SilentlyContinue'\n"
# Windows PowerShell 5.1 writes `>` and Out-File as UTF-16, which read and
# grep see as text full of NUL bytes. As Claude Code does, Out-File (and so
# `>`) writes UTF-8 instead; 5.1 adds a byte order mark, which read and grep
# decode. Set-Content and Add-Content keep their own default, so one file never
# mixes two encodings. PowerShell 7 already writes UTF-8 without a mark.
_POWERSHELL_51_FILE_ENCODING = (
    "try { $PSDefaultParameterValues['Out-File:Encoding']='utf8' } catch {}\n"
)
_POWERSHELL_AFTER = "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }"
POWERSHELL_FLAGS = (
    "-NoLogo", "-NoProfile", "-NonInteractive",
    # npm, pnpm and yarn resolve to .ps1 shims, which the default Restricted
    # policy refuses. This holds for this process only and a Group Policy
    # setting still wins.
    "-ExecutionPolicy", "Bypass",
    "-OutputFormat", "Text",
)
# The environment variable that carries a command's source to its shell. The
# shell removes it before the command runs, so programs do not inherit a
# second copy of the command (which may contain credentials).
_SOURCE_ENV = "OPENPROGRAM_INTERNAL_SHELL_COMMAND"
_POWERSHELL_READ_SOURCE = (
    f"$__openprogram_source=$env:{_SOURCE_ENV}; $env:{_SOURCE_ENV}=$null; "
)
_POWERSHELL_RUN = _POWERSHELL_READ_SOURCE + "Invoke-Expression $__openprogram_source"


def _powershell_run_with_input(program: str) -> str:
    """The script that runs a command which reads its stdin through ``$input``.

    ``$input`` is empty inside Invoke-Expression, so the command runs as a
    script block fed from stdin. Other commands do not, since the pipeline
    would take the stdin they read themselves. PowerShell decodes a ``$input``
    of its own before the first statement runs, in the console's OEM code
    page, so the lines are read here, once the console has UTF-8.
    ConstrainedLanguage refuses that call, and there a second PowerShell
    passes them on in the console's code page.
    """
    return (
        _POWERSHELL_READ_SOURCE + _POWERSHELL_UTF8
        + "& { if ($ExecutionContext.SessionState.LanguageMode -eq 'FullLanguage') { "
        "while ([Console]::IsInputRedirected -and $null -ne ($__openprogram_line=[Console]::In.ReadLine())) "
        "{ $__openprogram_line } } "
        f"else {{ & (Join-Path $PSHOME '{program}') -NoLogo -NoProfile -NonInteractive -Command '$input' }} }} "
        "| . (Invoke-Expression ('{' + $__openprogram_source + '}'))"
    )


def powershell_invocation(executable: str, command: str, env=None):
    """Run PowerShell source independent of native argv quoting and length.

    The source travels in an environment variable. With ``-EncodedCommand``
    PowerShell writes its errors as CLIXML whatever ``-OutputFormat`` says,
    and the source, 2.7 times its length once encoded, has to fit the 32,767
    characters of a Windows command line.
    """
    before = _POWERSHELL_BEFORE
    if not ntpath.basename(executable).lower().startswith("pwsh"):
        before += _POWERSHELL_51_FILE_ENCODING
    child_env = _utf8_shell_environment(env)
    child_env[_SOURCE_ENV] = before + command + _POWERSHELL_AFTER
    run = (_powershell_run_with_input(ntpath.basename(executable))
           if re.search(r"\$input\b", command, re.IGNORECASE) else _POWERSHELL_RUN)
    return [executable, *POWERSHELL_FLAGS, "-Command", run], child_env


def git_bash_invocation(bash: str, command: str, env=None, *, utf8_console: bool = False):
    """Transport shell source past MSYS argv parsing without losing escapes.

    MSYS parses the native Windows command line differently from the CRT
    quoting used by subprocess. In particular, doubled backslashes inside a
    `-c` argument can collapse. Environment values are passed verbatim.

    A new console has the OEM code page, in which Windows' own programs
    write. With ``utf8_console`` it is set to UTF-8 before the command, as
    for PowerShell: only for a command that has a console to itself, so that
    no terminal of the user's changes.
    """
    child_env = _utf8_shell_environment(env)
    child_env[_SOURCE_ENV] = command
    code_page = ('"${SYSTEMROOT:-C:/Windows}/System32/chcp.com" 65001 </dev/null >/dev/null 2>&1; '
                 if utf8_console else "")
    trampoline = (
        code_page +
        '__openprogram_source=$OPENPROGRAM_INTERNAL_SHELL_COMMAND; '
        'unset OPENPROGRAM_INTERNAL_SHELL_COMMAND; '
        'export -n __openprogram_source; eval "$__openprogram_source"'
    )
    return [bash, "-c", trampoline], child_env


def interactive_pty_available() -> bool:
    """True when an :class:`InteractivePty` can be spawned on this host."""
    if _sys.platform == "win32":
        try:
            _pseudo_console_api()
            return True
        except Exception:
            return False
    try:
        import pty  # noqa: F401
        return True
    except Exception:
        return False


def _pseudo_console_api():
    """The functions that create, resize and close a Windows pseudo console (ConPTY).

    The console host pywinpty ships is preferred, because the one in Windows
    is as old as that Windows; :class:`OSError` when there is neither.
    """
    import ctypes
    from importlib.util import find_spec

    winpty = find_spec("winpty")
    shipped = ntpath.join(ntpath.dirname(winpty.origin), "conpty.dll") if winpty and winpty.origin else ""
    if os.path.isfile(shipped):
        try:
            library = ctypes.WinDLL(shipped)
            return (library.ConptyCreatePseudoConsole, library.ConptyResizePseudoConsole,
                    library.ConptyClosePseudoConsole)
        except (OSError, AttributeError):
            _log.debug("pywinpty's console host not usable", exc_info=True)
    kernel32 = ctypes.WinDLL("kernel32")
    try:
        return kernel32.CreatePseudoConsole, kernel32.ResizePseudoConsole, kernel32.ClosePseudoConsole
    except AttributeError:
        raise OSError("this Windows has no pseudo console (ConPTY)") from None


@contextlib.contextmanager
def _children_take_ctrl_c():
    """Start programs that Ctrl-C interrupts, whatever this process does with it.

    A Windows process that leads a process group of its own ignores Ctrl-C, and
    so does every program it starts: the setting is inherited. Windows has no
    call that reads it, so the bit is read where the setting is kept
    (``RTL_USER_PROCESS_PARAMETERS.ConsoleFlags``) and put back afterwards.
    """
    import ctypes

    current = ctypes.WinDLL("ntdll").RtlGetCurrentPeb
    current.restype = ctypes.c_void_p
    parameters = ctypes.c_void_p.from_address(current() + 4 * ctypes.sizeof(ctypes.c_void_p)).value
    flags = ctypes.c_ulong.from_address(parameters + 16 + ctypes.sizeof(ctypes.c_void_p))
    with _CTRL_C_LOCK:
        ignored = flags.value & 1
        set_handler = ctypes.WinDLL("kernel32").SetConsoleCtrlHandler
        if ignored:
            set_handler(None, False)
        try:
            yield
        finally:
            if ignored:
                set_handler(None, True)


_CTRL_C_LOCK = threading.Lock()

#: The console's host asks first of all what its terminal can do (a DA1
#: request) and starts no program for three seconds unless it is answered.
_HOST_SEQUENCES = re.compile(r"(?:\x1b\[[0-9;?]+[A-Za-z])*")
_HOST_ASKS_TERMINAL = re.compile(rf"({_HOST_SEQUENCES.pattern})\x1b\[c")


class _PseudoConsoleProcess:
    """One program in a Windows pseudo console without a window.

    The console's input is an ordinary blocking pipe, so :meth:`write` returns
    only when the console has room for the text. pywinpty's own ``write``
    returns while Windows still uses its buffer: once 128 KB wait to be read,
    the process that writes ends with an access violation.
    """

    def __init__(self, argv, env, cols: int, rows: int, cwd: str | None = None, tree=None) -> None:
        import _winapi
        import codecs
        import ctypes
        import msvcrt
        import shutil
        from ctypes import wintypes

        class StartupInfo(ctypes.Structure):  # STARTUPINFOEXW
            _fields_ = [("cb", wintypes.DWORD), ("names", wintypes.LPWSTR * 3),
                        ("place", wintypes.DWORD * 7), ("dwFlags", wintypes.DWORD),
                        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", wintypes.LPVOID), ("std", wintypes.HANDLE * 3),
                        ("lpAttributeList", wintypes.LPVOID)]

        class ProcessInformation(ctypes.Structure):
            _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        def checked(done) -> None:
            if not done:
                raise ctypes.WinError(ctypes.get_last_error())

        path = next((value for name, value in (env or os.environ).items() if name.upper() == "PATH"), None)
        program = shutil.which(argv[0], path=path)
        if program is None:
            raise FileNotFoundError(f"the command was not found or is not executable: {argv[0]}")
        create, self._resize_console, self._close_console = _pseudo_console_api()
        create.argtypes = [wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD,
                           ctypes.POINTER(wintypes.HANDLE)]
        create.restype = ctypes.HRESULT
        self._close_console.argtypes, self._close_console.restype = [wintypes.HANDLE], None
        self._resize_console.argtypes, self._resize_console.restype = [wintypes.HANDLE, wintypes.DWORD], ctypes.HRESULT
        self._console_lock = threading.Lock()
        # Windows gives the number of a closed descriptor or handle to the next
        # file, so none is used after close(), whichever thread uses it.
        self._input_lock = threading.Lock()
        self._process_lock = threading.RLock()

        console_input, input_end = _winapi.CreatePipe(None, 0)
        output_end, console_output = _winapi.CreatePipe(None, 0)
        self._input: int | None = msvcrt.open_osfhandle(input_end, 0)
        self._output = msvcrt.open_osfhandle(output_end, os.O_RDONLY)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._opening = True
        self._console = wintypes.HANDLE()
        self._process = 0
        self.exitstatus: int | None = None
        try:
            try:
                # COORD by value: the columns are its low word
                create(cols | rows << 16, console_input, console_output, 0, ctypes.byref(self._console))
            finally:
                # the console holds its own copies; the output ends when it does
                _winapi.CloseHandle(console_input)
                _winapi.CloseHandle(console_output)
            size = ctypes.c_size_t()
            initialize = kernel32.InitializeProcThreadAttributeList
            initialize.argtypes = [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
            initialize(None, 1, 0, ctypes.byref(size))
            attributes = ctypes.create_string_buffer(size.value)
            checked(initialize(attributes, 1, 0, ctypes.byref(size)))
            update = kernel32.UpdateProcThreadAttribute
            update.argtypes = [wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.HANDLE, ctypes.c_size_t,
                               wintypes.LPVOID, wintypes.LPVOID]
            # PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE
            checked(update(attributes, 0, 0x00020016, self._console, ctypes.sizeof(self._console), None, None))
            # STARTF_USESTDHANDLES with none: the program gets the console's,
            # not this process's redirected ones
            startup = StartupInfo(cb=ctypes.sizeof(StartupInfo), dwFlags=0x100,
                                  lpAttributeList=ctypes.addressof(attributes))
            block = None if env is None else ctypes.create_unicode_buffer(
                "".join(f"{name}={value}\0" for name, value in env.items()) + "\0")
            started = ProcessInformation()
            command = ctypes.create_unicode_buffer(_subprocess.list2cmdline([program, *argv[1:]]))
            # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT, and
            # CREATE_SUSPENDED until the process belongs to ``tree``
            flags = 0x00080400 | (0x00000004 if tree is not None else 0)
            with _children_take_ctrl_c():
                checked(kernel32.CreateProcessW(program, command, None, None, False, flags, block, cwd,
                                                ctypes.byref(startup), ctypes.byref(started)))
            self._process = started.hProcess
            self.pid = started.dwProcessId
            try:
                if tree is not None:
                    tree.adopt(started.hProcess)
                    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
                    kernel32.ResumeThread.restype = wintypes.DWORD
                    checked(kernel32.ResumeThread(started.hThread) != 0xFFFFFFFF)
            finally:
                _winapi.CloseHandle(started.hThread)
        except BaseException:
            self.close()
            self.close_output()
            raise

    @property
    def handle(self) -> int:
        """The program's process handle, until :meth:`close`."""
        return self._process

    def resize(self, cols: int, rows: int) -> None:
        with self._console_lock:
            if self._console:
                self._resize_console(self._console, cols | rows << 16)

    def wait(self, timeout: float | None = None) -> int | None:
        """The program's exit code, or None when ``timeout`` seconds passed first."""
        import _winapi
        with self._process_lock:
            if not self._process:
                return self.exitstatus
            me = _winapi.GetCurrentProcess()
            # A handle of its own: close() may run while this waits.
            process = _winapi.DuplicateHandle(me, self._process, me, 0, False, _winapi.DUPLICATE_SAME_ACCESS)
        try:
            limit = _winapi.INFINITE if timeout is None else max(0, int(timeout * 1000))
            if _winapi.WaitForSingleObject(process, limit) != 0:
                return None
            return _winapi.GetExitCodeProcess(process)
        finally:
            _winapi.CloseHandle(process)

    def read(self) -> str:
        """The next output, waiting for it; EOFError once the console is closed."""
        while True:
            if self._output is None:
                raise EOFError
            try:
                data = os.read(self._output, 65536)
            except OSError:  # the pipe is broken
                data = b""
            if not data:
                raise EOFError
            text = self._decoder.decode(data)
            if self._opening and text:
                asked = _HOST_ASKS_TERMINAL.match(text)
                # The request may follow other sequences in a write of its own.
                self._opening = asked is None and _HOST_SEQUENCES.fullmatch(text) is not None
                if asked:
                    text = asked[1] + text[asked.end():]
                    with contextlib.suppress(OSError):  # closed meanwhile; its last output follows
                        self.write("\x1b[?1;2c")
            if text:
                return text

    def write(self, text: str) -> None:
        data = memoryview(text.encode("utf-8"))
        while data:
            with self._input_lock:
                if self._input is None:
                    raise BrokenPipeError("the pseudo console is closed")
                data = data[os.write(self._input, data):]

    def isalive(self) -> bool:
        import _winapi
        with self._process_lock:
            if self.exitstatus is None and self._process and _winapi.WaitForSingleObject(self._process, 0) == 0:
                self.exitstatus = _winapi.GetExitCodeProcess(self._process)
            return self.exitstatus is None and bool(self._process)

    def terminate(self) -> None:
        import _winapi
        with self._process_lock:
            if not self.isalive():
                return
            _winapi.TerminateProcess(self._process, 1)
        self.wait(1)

    def close(self) -> None:
        """End the program and its console; :meth:`read` then reaches the end."""
        import _winapi
        try:
            self.terminate()
        finally:
            self.isalive()
            with self._console_lock:
                console, self._console = self._console, None
                if console:
                    # first the console, which releases a write that waits for room
                    self._close_console(console)
            with self._input_lock:
                input_end, self._input = self._input, None
                if input_end is not None:
                    os.close(input_end)
            with self._process_lock:
                process, self._process = self._process, 0
                if process:
                    if self.exitstatus is None:
                        self.exitstatus = 1  # what it was ended with; Windows is still at it
                    _winapi.CloseHandle(process)

    def close_output(self) -> None:
        """Close the output's pipe, by the thread that reads it."""
        output, self._output = self._output, None
        if output is not None:
            os.close(output)


class InteractivePty:
    """Spawn ``argv`` under a pseudo-terminal and drive it line by line.

    Unified API over POSIX ``pty`` and the Windows pseudo console (ConPTY):

      * ``read_nonblocking(timeout)`` → text seen so far, or ``""`` if nothing
        arrived within ``timeout`` seconds.
      * ``read()`` → the next output as UTF-8 bytes, waiting for it; ``b""``
        once the terminal has ended, on Windows with ``close()``. It takes
        the place of ``read_nonblocking`` with ``reader_thread=False``: a
        thread of the caller's then reads until the end.
      * ``write(text)`` → send ``text`` as if typed at the prompt; with
        ``raw=True`` a line feed stays one, as a pasted text carries it.
      * ``wait(timeout)`` → the child's exit code (raises
        :class:`subprocess.TimeoutExpired` on timeout).
      * ``resize(cols, rows)`` → a new size of the terminal.
      * ``kill()`` / ``close()`` → terminate + release the pty.
      * ``alive`` → whether the child is still running.

    ``tree`` is a ``ProcessTreeOwner`` that takes ownership of the child on
    Windows, before it runs; ``kill()`` then ends everything the child
    started. On POSIX the child leads a session of its own.

    Raises :class:`RuntimeError` (POSIX) or :class:`OSError` (Windows) from
    the constructor when no pty backend exists — guard with :func:`interactive_pty_available` to fall back."""

    def __init__(self, argv, env=None, *, cols: int = 120, rows: int = 40, cwd: str | None = None, tree=None,
                 reader_thread: bool = True) -> None:
        self._argv = list(argv)
        self._closed = False
        self._tree = tree
        if _sys.platform == "win32":
            self._init_windows(env, cols, rows, cwd, reader_thread)
        else:
            self._init_posix(env, cols, rows, cwd)

    # -- POSIX (stdlib pty) -----------------------------------------------
    def _init_posix(self, env, cols, rows, cwd) -> None:
        try:
            import pty
        except ImportError as e:  # pragma: no cover - exotic POSIX build
            raise RuntimeError("pty unavailable on this host") from e
        self._backend = "posix"
        self._master, slave = pty.openpty()
        try:
            self._posix_resize(cols, rows)
            self._proc = _subprocess.Popen(
                self._argv, stdin=slave, stdout=slave, stderr=slave,
                close_fds=True, env=env, cwd=cwd, start_new_session=True,
            )
        except BaseException:
            # Popen failed (ENOENT / EMFILE / permissions): close both fds so
            # they don't leak — __init__ is aborting and the half-built object
            # won't be close()d by the caller.
            for _fd in (self._master, slave):
                try:
                    os.close(_fd)
                except OSError:
                    pass
            raise
        os.close(slave)

    def _posix_resize(self, cols: int, rows: int) -> None:
        try:
            import fcntl as _f
            import struct
            import termios
            _f.ioctl(self._master, termios.TIOCSWINSZ,
                     struct.pack("HHHH", rows, cols, 0, 0))
        except Exception:
            # Window size is cosmetic; the child still runs at the
            # size it had.
            _log.debug("PTY window size not set", exc_info=True)

    def _posix_read(self, timeout: float) -> str:
        import select
        try:
            r, _w, _e = select.select([self._master], [], [], timeout)
        except (OSError, ValueError):
            return ""
        if self._master not in r:
            return ""
        try:
            data = os.read(self._master, 4096)
        except OSError:
            return ""
        return data.decode("utf-8", "replace")

    # -- Windows (ConPTY) -------------------------------------------------
    def _init_windows(self, env, cols, rows, cwd, reader_thread) -> None:
        import queue as _queue
        self._backend = "win"
        self._queue: "_queue.Queue" = _queue.Queue()
        self._proc = _PseudoConsoleProcess(self._argv, env, cols, rows, cwd, self._tree)

        def _pump() -> None:
            # The console's output blocks; a daemon thread funnels chunks to
            # the queue so read_nonblocking() can honour a timeout.
            try:
                while True:
                    self._queue.put(self._proc.read())
            except EOFError:
                _log.debug("pseudo console closed")
            finally:
                self._proc.close_output()
                self._queue.put(None)  # EOF sentinel

        self._reader = threading.Thread(target=_pump, daemon=True) if reader_thread else None
        if self._reader is not None:
            self._reader.start()

    def _win_read(self, timeout: float) -> str:
        import queue as _queue
        try:
            chunk = self._queue.get(timeout=timeout)
        except _queue.Empty:
            return ""
        if chunk is None:  # EOF sentinel — child exited
            return ""
        buf = [chunk]
        try:  # drain anything already queued without blocking
            while True:
                more = self._queue.get_nowait()
                if more is None:
                    break
                buf.append(more)
        except _queue.Empty:
            pass
        return "".join(buf)

    # -- unified API -------------------------------------------------------
    def read_nonblocking(self, timeout: float = 1.0) -> str:
        if self._backend == "win":
            return self._win_read(timeout)
        return self._posix_read(timeout)

    def read(self) -> bytes:
        if self._backend == "win":
            try:
                return self._proc.read().encode("utf-8")
            except EOFError:
                self._proc.close_output()
                return b""
        try:
            return os.read(self._master, 8192)
        except OSError:
            return b""

    def resize(self, cols: int, rows: int) -> None:
        if self._backend == "win":
            self._proc.resize(cols, rows)
        else:
            self._posix_resize(cols, rows)

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def handle(self) -> int:
        """The child's process handle, on Windows until :meth:`close`."""
        return self._proc.handle

    def write(self, text: str, *, raw: bool = False) -> None:
        try:
            if self._backend == "win" and raw:
                self._proc.write(text)
            elif self._backend == "win":
                # A ConPTY completes a line on CR (the Enter keypress), not a
                # bare LF — so translate "\n" to "\r\n". Callers can keep
                # writing "<line>\n" and it works on both platforms. (Normalise
                # any existing CRLF first to avoid "\r\r\n".)
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
                self._proc.write(text)
            else:
                os.write(self._master, text.encode("utf-8"))
        except Exception:
            # The child has exited or closed its terminal; nothing reads it.
            _log.debug("PTY write dropped", exc_info=True)

    @property
    def alive(self) -> bool:
        try:
            if self._backend == "win":
                return bool(self._proc.isalive())
            return self._proc.poll() is None
        except Exception:
            return False

    def wait(self, timeout: float | None = None) -> int:
        if self._backend == "win":
            code = self._proc.wait(timeout)
            if code is None:
                raise _subprocess.TimeoutExpired(self._argv, timeout)
            return code
        return self._proc.wait(timeout=timeout)

    def kill(self) -> None:
        # Kill the whole tree, not just the leader. On Windows the spawned
        # child is `cmd.exe /c meridian.cmd …` (node_tool_cmd wraps the .cmd
        # shim) which in turn spawns node; on POSIX the backend itself spawns
        # `claude`. Terminating only the leader would orphan the real OAuth
        # process. kill_process_tree handles both (taskkill /T on Windows,
        # killpg on POSIX — the child leads its own session via start_new_session).
        pid = getattr(getattr(self, "_proc", None), "pid", None)
        if self._tree is not None and self._backend == "win":
            self._tree.terminate()
        elif pid:
            try:
                processes.kill_process_tree(pid)
            except Exception:
                # Fall through to killing the leader directly below.
                _log.debug("PTY process tree kill failed for pid %s", pid,
                           exc_info=True)
        try:
            if self._backend == "win":
                self._proc.terminate()
            else:
                self._proc.kill()
        except Exception:
            # Usually already gone after the tree kill above.
            _log.debug("PTY leader kill failed", exc_info=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._backend == "win":
                try:
                    self._proc.close()
                except Exception:
                    # Teardown is best-effort; the process was already killed.
                    _log.debug("ConPTY close failed", exc_info=True)
                # The reader sees the console's end before close() returns:
                # one left running keeps its thread and the output's handle.
                if self._reader is not None:
                    self._reader.join(timeout=2.0)
            else:
                # The next file gets the descriptor's number: a later write or
                # read must fail instead of using it.
                master, self._master = self._master, -1
                try:
                    os.close(master)
                except OSError:
                    pass
        except Exception:
            # close() is a cleanup path and must not raise.
            _log.debug("PTY close failed", exc_info=True)


def is_terminal(stream) -> bool:
    """Whether a person can read or type at ``stream``.

    ``isatty()`` alone is not enough on Windows, where it is true for every
    character device and so for the null device too: a command started without
    input would wait for an answer that nobody can give. Only a console has a
    console mode.
    """
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False
    if _sys.platform != "win32":
        return True
    try:
        descriptor = stream.fileno()
    except (AttributeError, ValueError, OSError):
        return True  # an object that answers for itself
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_mode = ctypes.WinDLL("kernel32").GetConsoleMode
    get_mode.argtypes = [wintypes.HANDLE, wintypes.LPDWORD]
    try:
        handle = msvcrt.get_osfhandle(descriptor)
    except (OSError, TypeError):
        return False
    return bool(get_mode(handle, ctypes.byref(wintypes.DWORD())))


def prompt_toolkit_usable() -> bool:
    """Return True if ``prompt_toolkit`` (and therefore ``questionary``,
    ``inquirer``, …) can render a full-screen interactive prompt in the
    current terminal.

    On POSIX with a tty, or Windows with a native ``cmd.exe`` /
    Windows Terminal / PowerShell console, returns True.

    On Git Bash (MinTTY), Cygwin without a winpty wrapper, redirected
    stdio, IDEs that pipe through pseudo-ttys, or any other case where
    prompt_toolkit's ``create_output()`` fails — returns False, so
    callers can fall back to plain ``input()``-driven menus.

    The probe is destructive-free (it creates and immediately drops
    the output backend) but does a small amount of work, so the
    result is cached for the lifetime of the process.
    """
    global _PROMPT_TOOLKIT_USABLE_CACHE
    if _PROMPT_TOOLKIT_USABLE_CACHE is not None:
        return _PROMPT_TOOLKIT_USABLE_CACHE
    try:
        from prompt_toolkit.output.defaults import create_output
    except ImportError:
        _PROMPT_TOOLKIT_USABLE_CACHE = False
        return False
    try:
        # create_output() raises NoConsoleScreenBufferError on Windows
        # MinTTY and friends; any other terminal-detection issue also
        # surfaces here.
        create_output()
        _PROMPT_TOOLKIT_USABLE_CACHE = True
    except Exception:  # noqa: BLE001 — any failure is "don't use it"
        _PROMPT_TOOLKIT_USABLE_CACHE = False
    return _PROMPT_TOOLKIT_USABLE_CACHE


def print_qr(payload: str) -> bool:
    """Render ``payload`` as an ASCII QR code to stdout. Returns True
    on success, False if the ``qrcode`` library isn't installed.

    Uses ``print_ascii(invert=True)`` so the QR has a white background
    and black squares — the orientation phone cameras expect.
    Half-block rendering isn't used because many terminal font pairings
    still clip at 1x row heights; the full-block ASCII path is
    reliable across iTerm / Terminal.app / VS Code terminal.
    """
    try:
        import qrcode
    except ImportError:
        return False
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    qr.print_ascii(invert=True)
    return True
