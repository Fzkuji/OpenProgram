"""Platform filesystem."""
from __future__ import annotations
import errno
import functools
import os
import re
import sys as _sys


_DIRECTORY_FD_SUPPORTED = os.open in os.supports_dir_fd and os.scandir in os.supports_fd


def under(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or lies in it, by their names alone."""
    return path == root or path.startswith(root if root.endswith(os.sep) else root + os.sep)


def folder_identity(folder: str) -> tuple[int, int] | None:
    """What tells ``folder`` from another one put in its place; None when it is not there."""
    try:
        found = os.stat(filesystem_path(folder))
    except OSError:
        return None
    return found.st_dev, found.st_ino


def filesystem_path(path) -> str:
    """Return a Win32-safe spelling for a local filesystem path.

    Python still reaches legacy ``MAX_PATH`` APIs when Windows long-path
    policy is disabled.  The extended-length prefix bypasses that process-
    external registry dependency without changing the path on POSIX.  Keep
    this conversion at the compatibility seam so product modules do not grow
    scattered ``\\\\?\\`` branches.
    """

    value = os.fspath(path)
    if _sys.platform != "win32" or not isinstance(value, str):
        return value
    if value.startswith("\\\\?\\"):
        return value
    absolute = os.path.abspath(value)
    if len(absolute) < 248:
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def deep_directory(path):
    """``path`` spelled so that files at any depth below it open on Windows.

    :func:`filesystem_path` answers for one file. A folder whose own layout
    goes deeper than ``MAX_PATH`` (260 characters) allows is spelled with the
    extended-length prefix once, whatever its own length, and every path
    joined below it inherits the prefix. Unchanged on POSIX.
    """
    from pathlib import Path

    # os.name and not ``_sys.platform``: the prefix means nothing to a POSIX
    # kernel, also where a test names another platform.
    if os.name != "nt":
        return Path(path)
    absolute = os.path.abspath(os.fspath(path))
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def plain_path(path) -> str:
    """``path`` without the extended-length prefix :func:`filesystem_path` adds."""
    value = os.fspath(path)
    if os.name != "nt" or not value.startswith("\\\\?\\"):
        return value
    if value[4:8].upper() == "UNC\\":
        return "\\\\" + value[8:]
    return value[4:]


def file_uri_path(uri: str, windows: bool = os.name == "nt") -> str:
    """The path a ``file://`` URI names, or "" for one that names no local file.

    On Windows ``file:///C:/p`` and VS Code's ``file:///c%3A/p`` are ``C:\\p``,
    and ``file://server/share/p`` is ``\\\\server\\share\\p``. A native path
    written after ``file://`` without the third slash, with either separator, is
    that path. Elsewhere a URI that names another host has no path here. What
    follows an unescaped ``#`` or ``?`` belongs to the URI and not to the path;
    :func:`written_file_uri_path` takes a URI that was not escaped.
    """
    from urllib.parse import unquote, urlparse

    text = str(uri)
    try:
        parsed = urlparse(text.replace("\\", "/") if windows else text)
    except ValueError:
        return ""
    named = unquote(parsed.path)
    if parsed.scheme != "file" or not named:
        return ""
    host = "" if parsed.netloc.lower() == "localhost" else parsed.netloc
    if not windows:
        return "" if host else named
    named = named.replace("/", "\\")
    if len(host) == 2 and host[1] == ":":  # file://C:/p, written without the third slash
        host, named = "", "\\" + host + named
    if host:
        return "\\\\" + host + named
    if len(named) >= 3 and named[0] == "\\" and named[2] == ":":
        named = named[1].upper() + named[2:]
    return named


def written_file_uri_path(uri: str) -> str:
    """The path of a ``file://`` URI that a program or a model may have written unescaped.

    ``file://`` joined with a path leaves ``%``, ``#`` and ``?`` of a name as they
    are, and JavaScript's ``encodeURI`` leaves ``#`` and ``?``. The answer is the
    longest path that exists, as :func:`written_file_uri_parts` finds it.
    """
    return written_file_uri_parts(uri)[0]


def written_file_uri_parts(uri: str) -> tuple[str, str]:
    """The path of a ``file://`` URI that may be unescaped, and what follows the path.

    The whole URI is read with its escapes and then as the bare path; then the
    part in front of its last ``#`` or ``?``, and so on. The first path that
    exists is the answer, and the rest is the query or fragment as written, for
    example the lines of a selection. When no path exists the whole URI is the
    path. Both parts are empty for a URI that names no local file.
    """
    ends = [len(uri), *reversed([mark.start() for mark in re.finditer("[#?]", uri)])]
    first = ""
    for end in ends:
        for text in (uri[:end], uri[:end].replace("%", "%25")):
            path = file_uri_path(text.replace("#", "%23").replace("?", "%3F"))
            if path and os.path.exists(filesystem_path(path)):
                return path, uri[end:]
            first = first or path
    return first, ""


def resolved_path(path) -> str:
    """``os.path.realpath`` that also follows a link past ``MAX_PATH`` on Windows.

    ``os.path.realpath`` leaves the part of a path it cannot open as it is
    written, so a check on its result would miss a link in that part.
    """
    return plain_path(os.path.realpath(filesystem_path(path)))


_GIT_BASH_DRIVE = re.compile(r"/([A-Za-z])(?=[/\\]|$)")


def drive_path(path):
    """``path`` as Windows opens it, when it is written the way Git Bash prints it.

    Git Bash prints ``C:\\Users\\me`` as ``/c/Users/me``, which Windows reads as
    a folder named ``c`` on the current drive. Only the letter of a drive this
    computer has is read as a drive, so any other rooted path keeps the meaning
    Windows gives it. A share of this computer (``\\\\localhost\\C$\\x``) is read as
    the local path it stands for. ``/tmp/x`` is the file commands call by that
    name: Git Bash mounts ``/tmp`` on the user's temporary folder. Unchanged on
    POSIX.
    """
    if os.name != "nt" or _sys.platform != "win32" or not isinstance(path, str):
        return path
    if path[:1] in ("\\", "/") and path[1:2] in ("\\", "/"):
        return _own_share_path(path)
    if _is_below_tmp(path):
        from openprogram.host._platform import host_facts

        folder = host_facts.git_bash_temp_folder()
        if folder:
            return folder + path[4:].replace("/", "\\")
    found = _GIT_BASH_DRIVE.match(path)
    if found is None:
        return path
    import ctypes

    letter = found[1].upper()
    if not ctypes.windll.kernel32.GetLogicalDrives() >> (ord(letter) - ord("A")) & 1:
        return path
    return f"{letter}:" + (path[2:].replace("/", "\\") or "\\")


def _is_below_tmp(path: str) -> bool:
    """Whether Git Bash looks for ``path`` in the folder it mounts on ``/tmp``."""
    import posixpath

    # ``/tmp/../x`` is ``/x`` there, not a sibling of the folder.
    return path.startswith("/tmp") and re.match(r"/tmp(/|$)", posixpath.normpath(path.replace("\\", "/"))) is not None


def _is_this_computer(host: str) -> bool:
    """Whether ``host`` in a UNC path is this computer, without asking a name server.

    Windows reaches an address of its own from that same address; connecting a
    UDP socket chooses the source address and sends nothing.
    """
    import ctypes
    import ipaddress
    import socket

    host = host.rstrip(".").lower()
    own = {"localhost"}
    for name_format in (0, 1, 3):  # NetBIOS name, host name, full DNS name
        size = ctypes.c_ulong(256)
        name = ctypes.create_unicode_buffer(size.value)
        if ctypes.windll.kernel32.GetComputerNameExW(name_format, name, ctypes.byref(size)):
            own.add(name.value.lower())
    if host in own:
        return True
    suffix = ".ipv6-literal.net"
    try:
        if host.endswith(suffix):
            address = host[:-len(suffix)].replace("-", ":").replace("s", "%")
        else:
            address = socket.inet_ntoa(socket.inet_aton(host))
        if ipaddress.ip_address(address).is_loopback:
            return True
        family, _, _, _, endpoint = socket.getaddrinfo(address, 9, flags=socket.AI_NUMERICHOST)[0]
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.connect(endpoint)
            return probe.getsockname()[0] == endpoint[0]
    except (OSError, ValueError):
        return False


def _own_share_path(path: str) -> str:
    """The local path a UNC path to one of this computer's own shares stands for, else ``path``."""
    import re
    import winreg

    spelled = path.replace("/", "\\")
    if spelled[:8].upper() in ("\\\\?\\UNC\\", "\\\\.\\UNC\\"):
        spelled = "\\\\" + spelled[8:]
    found = re.match(r"\\\\([^\\]+)\\+([^\\]+)(.*)", spelled, re.DOTALL)
    if found is None or found[1] in ("?", ".") or not _is_this_computer(found[1]):
        return path
    share, rest = found[2], found[3] or "\\"
    if re.fullmatch(r"[A-Za-z]\$", share):
        return f"{share[0].upper()}:{rest}"
    folder = os.environ.get("SystemRoot") if share.upper() == "ADMIN$" else None
    if folder is None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares",
            ) as shares:
                settings, _ = winreg.QueryValueEx(shares, share)
            folder = next((line[5:] for line in settings if line.startswith("Path=")), None)
        except (OSError, TypeError):
            pass
    return folder.rstrip("\\") + rest if folder else path


def exceeds_max_path(path) -> bool:
    """Whether Windows opens ``path`` only as :func:`filesystem_path` spells it."""
    native = filesystem_path(path)
    return plain_path(native) != native


def read_only_database_uri(path) -> str:
    """The SQLite URI that opens the database at ``path`` for reading only.

    SQLite opens a file past ``MAX_PATH`` only by its extended-length spelling,
    whose ``?`` has to be quoted in a URI. To write to such a database, pass
    :func:`filesystem_path` to ``sqlite3.connect``.
    """
    from pathlib import Path
    from urllib.parse import quote

    if os.name != "nt":
        return f"{Path(path).resolve().as_uri()}?mode=ro"
    return f"file:{quote(filesystem_path(resolved_path(path)), safe='')}?mode=ro"


def past_max_path(path) -> str:
    """``path`` for a rule that resolves links itself with ``os.path.realpath``.

    A path :func:`filesystem_path` has to prefix is resolved here first
    (:func:`resolved_path`); any other is returned as given.
    """
    return resolved_path(path) if exceeds_max_path(path) else os.fspath(path)


def renamed_by_windows(path) -> str | None:
    """Why a file created at ``path`` would not get the name asked for, or ``None``.

    Windows reports success for these names and stores something else: a colon
    writes to a stream of the file named before it, which a folder listing
    does not show, a dot or space at the end is dropped, and a device name
    opens the device. Every other name Windows does not allow is refused by
    the system itself. Always ``None`` on POSIX.

    A relative ``path`` is one below some folder. Windows 11 opens the device
    for a bare ``aux`` alone; ``C:\\work\\aux`` is an ordinary file there.
    """
    if os.name != "nt":
        return None
    plain = plain_path(path)
    drive, tail = os.path.splitdrive(plain)
    # A drive belongs to an absolute path alone; ``c:note.md`` is a name with a colon.
    for name in (tail if os.path.isabs(plain) or not drive else plain).replace("/", "\\").split("\\"):
        if ":" in name:
            return f"invalid file name {name!r}: Windows does not allow a colon in a name"
        if name not in {".", ".."} and name.endswith((".", " ")):
            return f"invalid file name {name!r}: Windows drops a dot or space at the end of a name"
    if os.path.abspath(os.path.join("C:\\", plain)).startswith("\\\\.\\"):
        return f"invalid file name {os.path.basename(plain)!r}: it is the name of a Windows device"
    return None


#: What no Windows file name holds. A colon or a backslash there is read as
#: part of the path and leads out of the folder the name is joined to.
_NOT_IN_WINDOWS_NAMES = frozenset('\\/:*?"<>|')


def name_kept_by_windows(name: str, windows: bool = os.name == "nt") -> str | None:
    """The name Windows gives a file another system calls ``name``.

    One path component, without the dots and spaces at its end that Windows
    drops; ``None`` for a component no file can have there, ``..`` included.
    An extended-length path (:func:`deep_directory`) keeps such an ending, and
    an ordinary path then does not open the file, so a name from another
    system is converted before it is joined to one. Unchanged on POSIX.
    """
    if not windows:
        return name
    kept = name.rstrip(". ")
    if not kept or any(mark in _NOT_IN_WINDOWS_NAMES or mark < " " for mark in kept):
        return None
    return kept


def on_disk_path(path, seen: dict[str, str] | None = None) -> str:
    """``path`` as the disk names it, so that one file has one spelling.

    Windows opens a file by either separator, by any upper or lower case and
    by the 8.3 name of a component. The result is absolute, uses backslashes,
    and names each component that exists the way its folder lists it. A
    component that does not exist keeps the given name, and links are not
    followed. ``seen`` holds the components one caller has already looked up.
    A POSIX path is returned as given: another spelling is another file.
    """
    value = os.fspath(path)
    if os.name != "nt":
        return value
    drive, tail = os.path.splitdrive(plain_path(os.path.abspath(plain_path(value))))
    current = drive.upper() if len(drive) == 2 else drive
    seen = {} if seen is None else seen
    for name in filter(None, tail.split("\\")):
        # Joined by hand: ``os.path.join`` reads ``a:b`` as a path on drive a.
        asked = f"{current}\\{name}"
        if asked not in seen:
            seen[asked] = f"{current}\\{_listed_name(asked) or name}"
        current = seen[asked]
    return current if tail.strip("\\") else current + "\\"


def _listed_name(path: str) -> str | None:
    """The name a Windows folder lists for ``path``; ``None`` when it does not exist."""
    import ctypes
    from ctypes import wintypes

    if any(mark in path.rpartition("\\")[2] for mark in "*?<>\""):
        return None  # The call reads these as wildcards; no file name has them.
    find_first, find_close = _find_calls()
    found = wintypes.WIN32_FIND_DATAW()
    handle = find_first(filesystem_path(path), ctypes.byref(found))
    if handle == wintypes.HANDLE(-1).value:
        return None
    find_close(handle)
    return found.cFileName


@functools.cache
def _find_calls():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
    kernel32.FindFirstFileW.restype = wintypes.HANDLE
    kernel32.FindClose.argtypes = [wintypes.HANDLE]
    return kernel32.FindFirstFileW, kernel32.FindClose


# ``os.open`` hands back a text-mode descriptor on Windows unless this flag
# is set: ``os.write`` then turns every LF into CRLF and ``os.read`` stops at
# Ctrl-Z, so byte offsets and hashes stop matching what was written. Every
# descriptor that is written or read through ``os.write`` / ``os.read``
# carries it. Zero on POSIX.
O_BINARY = getattr(os, "O_BINARY", 0)

# ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION.
_SHARING_VIOLATIONS = frozenset({5, 32, 33})
_SHARING_RETRY_SECONDS = 1.0
_FOLDER_RETRY_SECONDS = 30.0
_FOLDER_DISCARD_SECONDS = 5.0


def is_sharing_violation(error: BaseException) -> bool:
    """True when ``error`` is Windows refusing a path another handle holds."""
    return _sys.platform == "win32" and (
        isinstance(error, PermissionError)
        or getattr(error, "winerror", None) in _SHARING_VIOLATIONS
    )


def retry_sharing_violation(operation, *, seconds: float | None = None):
    """Run ``operation`` through Windows' brief sharing violations.

    Windows refuses to replace, rename, delete or open a file while another
    handle holds it without delete sharing: a reader in this or another
    process, an indexer, or an antivirus scan of the bytes just written. The
    refusal clears within milliseconds, so it is retried for one second (or
    ``seconds``) and then raised. POSIX has no such refusal and runs
    ``operation`` once.
    """
    import time

    deadline = time.monotonic() + (_SHARING_RETRY_SECONDS if seconds is None else seconds)
    delay = 0.002
    while True:
        try:
            return operation()
        except OSError as exc:
            if not is_sharing_violation(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


def replace_file(source, target, *, src_dir_fd=None, dst_dir_fd=None) -> None:
    """Atomically publish ``source`` as ``target``, on every platform.

    ``os.replace`` with the retry Windows needs while ``target`` is open
    elsewhere. Every temp-file-then-rename write of profile state goes
    through here, so a concurrent reader delays a save instead of failing it.
    """
    fd_kwargs: dict[str, int] = {}
    if src_dir_fd is not None:
        fd_kwargs["src_dir_fd"] = src_dir_fd
    if dst_dir_fd is not None:
        fd_kwargs["dst_dir_fd"] = dst_dir_fd
    native_source = source if fd_kwargs else filesystem_path(source)
    native_target = target if fd_kwargs else filesystem_path(target)

    def replace() -> None:
        try:
            os.replace(native_source, native_target, **fd_kwargs)
        except PermissionError:
            # Windows gives the same refusal for a folder in the file's place, which no waiting changes.
            if _sys.platform == "win32" and os.path.isdir(native_target) and not os.path.isdir(native_source):
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), native_target) from None
            raise

    retry_sharing_violation(replace)


def publish_new_file(source, target, *, src_dir_fd=None, dst_dir_fd=None) -> None:
    """Move the finished file ``source`` to ``target`` on the same drive, and never overwrite one there.

    ``FileExistsError`` says that ``target`` exists already. A rename on
    Windows refuses an existing name in one step, on every file system and
    also for a read-only file, whose second name Windows would not delete
    after a hard link. On POSIX a rename replaces an existing file, so a hard
    link refuses it there. Where the drive has none (exFAT, FAT32), an empty
    file made with ``O_EXCL`` takes the name first and the rename replaces
    that file.
    """
    # os.name and not ``_sys.platform``: a POSIX rename overwrites, also where a test names another platform.
    if os.name == "nt":
        native = filesystem_path(source), filesystem_path(target)
        retry_sharing_violation(lambda: os.rename(*native))
        return
    at = {} if src_dir_fd is None and dst_dir_fd is None else {
        "src_dir_fd": src_dir_fd, "dst_dir_fd": dst_dir_fd}
    try:
        if at:
            os.link(source, target, follow_symlinks=False, **at)
        else:
            os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dst_dir_fd))
        try:
            os.rename(source, target, **at)
        except BaseException:
            os.unlink(target, dir_fd=dst_dir_fd)
            raise
    else:
        os.unlink(source, dir_fd=src_dir_fd)


def move_folder(source, target, *, seconds: float = _FOLDER_RETRY_SECONDS) -> None:
    """Rename a finished folder into place; ``target`` does not exist yet.

    Windows refuses to rename a folder while any file below it is open: by a
    scanner going through what was just written, which takes seconds for a
    folder of programs, or by a process that ran from it and is still ending.
    That is waited for, for up to ``seconds``.
    """
    native_source, native_target = filesystem_path(source), filesystem_path(target)

    def rename() -> None:
        try:
            os.replace(native_source, native_target)
        except PermissionError:
            # The same refusal says that the target is there already, which no waiting changes.
            if _sys.platform == "win32" and os.path.lexists(native_target):
                raise FileExistsError(errno.EEXIST, "the folder exists already", native_target) from None
            raise

    retry_sharing_violation(rename, seconds=seconds)


def remove_file(path, *, read_only: bool = False) -> None:
    """Delete a file if it is there, through Windows' brief sharing violations.

    Windows refuses to delete a file that has the read-only attribute.
    ``read_only`` deletes such a file too, as every POSIX system does.
    """
    import stat
    from contextlib import suppress

    native = filesystem_path(path)

    def unlink() -> None:
        try:
            os.unlink(native)
        except PermissionError:
            if not read_only or os.name != "nt":
                raise
            info = os.lstat(native)
            if not stat.S_ISREG(info.st_mode) or not info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                raise
            os.chmod(native, stat.S_IWRITE)
            os.unlink(native)

    with suppress(FileNotFoundError):
        retry_sharing_violation(unlink)


def clone_file(source, target) -> bool:
    """Make ``target``, which does not exist yet, a copy-on-write clone of a file.

    A clone shares the source's disk blocks. Writing to either file gives that
    one blocks of its own, so neither can change the other, and removing one
    leaves the other whole. ``False``, with nothing left at ``target``, where
    the filesystem has no clones: APFS has them, and on Linux Btrfs, XFS and
    others do; ext4 and NTFS do not.
    """
    try:
        if _sys.platform == "darwin":
            import ctypes

            libc = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
            return libc.clonefile(os.fsencode(source), os.fsencode(target), 0) == 0
        if _sys.platform.startswith("linux"):
            import fcntl

            with open(source, "rb") as reader, open(target, "wb") as writer:
                try:
                    fcntl.ioctl(writer.fileno(), 0x40049409, reader.fileno())  # FICLONE
                    return True
                except OSError:
                    pass
            os.unlink(target)
    except (OSError, AttributeError):
        if os.path.lexists(target):
            os.unlink(target)
    return False


def write_json_atomic(
    path,
    value,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    ensure_ascii: bool = True,
    trailing_newline: bool = False,
    durable: bool = False,
    mode: int | None = None,
) -> None:
    """Write ``value`` as JSON to ``path`` through a temporary file and :func:`replace_file`.

    The temporary file sits beside ``path`` so the rename stays on one
    filesystem; it is removed when the write fails. ``durable`` flushes the
    bytes to disk before the rename, and ``mode`` sets the file's permission
    bits (the temporary file starts private to the user).
    """
    import json
    import tempfile

    target = os.fspath(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(target)}.", suffix=".tmp", dir=directory,
    )
    os.close(descriptor)
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            # ``json.dump`` encodes in Python, piece by piece; ``dumps`` without an indent does it in C.
            handle.write(json.dumps(value, indent=indent, sort_keys=sort_keys, ensure_ascii=ensure_ascii))
            if trailing_newline:
                handle.write("\n")
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        replace_file(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json_or_none(path):
    """The JSON value stored at ``path``; ``None`` when it is missing or unreadable.

    Windows refuses to open a file at the moment another one replaces it
    (:func:`replace_file`). That is waited out: such a file is there.
    """
    import json

    native = filesystem_path(path)

    def read() -> bytes:
        with open(native, "rb") as handle:
            return handle.read()

    try:
        return json.loads(retry_sharing_violation(read, seconds=0.25))
    except (OSError, ValueError):
        return None


def sync_directory(path) -> None:
    """Flush a directory entry to disk, where the platform has such a thing.

    Windows has no directory descriptor to sync and raises trying; that is
    not a failure of the write, which has already landed.
    """
    try:
        descriptor = os.open(filesystem_path(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def text_digest(text: str) -> str:
    """The SHA-256 hex digest of ``text`` encoded as UTF-8."""
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


#: The ``mode`` for creating a folder only its owner reads. Python 3.12.4 and
#: later turn 0700 into an ACL on Windows that stops inheritance and names the
#: owner, not the account: what an elevated process creates there belongs to
#: Administrators, and the same user's ordinary processes cannot open it. The
#: profile's inherited ACL is kept instead (:func:`restrict_to_user`).
PRIVATE_DIRECTORY_MODE = 0o777 if os.name == "nt" else 0o700


def make_staging_directory(parent, prefix: str = ".staging-"):
    """A new private folder in ``parent``, whose content is moved to where it stays.

    ``tempfile.mkdtemp`` creates its folder with mode 0700, and on Windows a
    file moved out of it keeps the ACL it was created with there, which is the
    one :data:`PRIVATE_DIRECTORY_MODE` avoids. The caller removes the folder.
    """
    import secrets
    from pathlib import Path

    path = Path(parent) / f"{prefix}{secrets.token_hex(4)}"
    path.mkdir(mode=PRIVATE_DIRECTORY_MODE)
    return path


def inherit_access(folder) -> None:
    """Give all that is in ``folder`` the access Windows gives to what is created there.

    A file moved within a drive keeps the ACL it was created with. pip's
    ``--target`` creates packages in a ``tempfile.mkdtemp`` folder and moves
    them, so they carry the ACL :data:`PRIVATE_DIRECTORY_MODE` avoids. A
    refusal is logged: the files stay as they are. Nothing to do on POSIX.
    """
    if os.name != "nt":
        return
    import ctypes
    import logging
    from ctypes import wintypes

    reset = ctypes.WinDLL("advapi32").TreeResetNamedSecurityInfoW
    reset.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, *[ctypes.c_void_p] * 4,
                      wintypes.BOOL, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    reset.restype = wintypes.DWORD
    # An ACL of revision 2, 8 bytes long, with no entries: only inherited ones remain.
    empty = (ctypes.c_ubyte * 8)(2, 0, 8, 0, 0, 0, 0, 0)
    file_object, invoke_never = 1, 1
    dacl, unprotected_dacl = 0x4, 0x20000000
    error = reset(str(deep_directory(folder)), file_object, dacl | unprotected_dacl,
                  None, None, empty, None, False, None, invoke_never, None)
    if error:
        logging.getLogger(__name__).warning(
            "the access of the files in %s could not be reset: %s", folder, ctypes.FormatError(error).strip())


def container_path(path: str) -> str:
    """Where a folder of this computer mounted into a Linux container is there:
    ``C:\\work`` at ``/mnt/c/work``, a POSIX path at the same path."""
    if path[1:2] != ":" or not path[0].isalpha() or path[2:3] not in ("\\", "/"):
        return path
    return f"/mnt/{path[0].lower()}/{path[3:]}".replace("\\", "/").rstrip("/")


def keep_access(existing, replacement) -> None:
    """Give ``replacement`` the access list that was set on ``existing`` itself.

    For a file written beside another one and renamed over it. Windows gives
    the new file what its folder passes on, so without this a list a person
    narrowed for one file would be gone after the next write. A list that
    only the folder gave stays the folder's. The caller keeps the mode, which
    is all there is on POSIX. A refusal is logged: the replacement then has
    the access of its folder.
    """
    if os.name != "nt":
        return
    import ctypes
    import logging
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    security.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD)]
    security.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    security.GetSecurityDescriptorControl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
                                                      ctypes.POINTER(wintypes.DWORD)]
    security.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                                                   ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    security.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    dacl, dacl_protected, inherited_entry = 0x4, 0x1000, 0x10
    path, needed = filesystem_path(existing), wintypes.DWORD()
    security.GetFileSecurityW(path, dacl, None, 0, ctypes.byref(needed))
    if not needed.value:
        return
    descriptor = ctypes.create_string_buffer(needed.value)
    if not security.GetFileSecurityW(path, dacl, descriptor, needed, ctypes.byref(needed)):
        return
    control, revision = wintypes.WORD(), wintypes.DWORD()
    present, defaulted, entries = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
    if not (security.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision))
            and security.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(entries),
                                                   ctypes.byref(defaulted))
            and present.value and entries.value):
        return
    own, index, entry = bool(control.value & dacl_protected), 0, ctypes.c_void_p()
    while not own and security.GetAce(entries, index, ctypes.byref(entry)):
        # An entry begins with its type and its flags, one byte each.
        own = not ctypes.c_ubyte.from_address(entry.value + 1).value & inherited_entry
        index += 1
    if own and not security.SetFileSecurityW(filesystem_path(replacement), dacl, descriptor):
        logging.getLogger(__name__).warning(
            "the access set on %s could not be kept: %s", existing, ctypes.FormatError(ctypes.get_last_error()).strip())


def restrict_descriptor_to_user(descriptor: int) -> None:
    """Apply POSIX descriptor mode without rewriting inherited Windows ACLs."""
    if _sys.platform != "win32":
        os.fchmod(descriptor, 0o600)


def restrict_to_user(path) -> None:
    """Apply owner-only POSIX mode; preserve inherited ACLs on Windows W1.

    POSIX: ``chmod 0o600`` (owner read/write, nothing for group/other) —
    identical to the bare ``os.chmod(path, 0o600)`` call sites this
    replaces.

    Windows W1 deliberately preserves the inherited NTFS ACL. POSIX mode
    bits have no equivalent there, while rewriting inherited ACLs has made
    state unreadable for domain accounts, OneDrive folders, and managed
    machines. Credential-specific ACL hardening
    therefore remains outside W1; callers still get the normal user-profile
    ACL without a compatibility-breaking mutation.
    """
    p = os.fspath(path)
    if _sys.platform == "win32":
        return
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def restrict_directory_to_user(path) -> None:
    """Apply owner-only POSIX mode; preserve inherited ACLs on Windows W1."""

    p = os.fspath(path)
    if _sys.platform == "win32":
        return
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass


def open_append(path):
    """``path`` opened unbuffered for appending, to hand to a child process as its output.

    Every write lands at the end of the file as it is at that moment, also
    after another process truncated it or wrote to it. On POSIX the open file
    carries that. On Windows Python's append mode is kept by the C runtime of
    the opening process, and a child writes at the position it inherited; a
    handle that may append and not write keeps it in the system.
    """
    if os.name != "nt":
        return open(path, "ab", buffering=0)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    # FILE_APPEND_DATA, FILE_READ_ATTRIBUTES, FILE_WRITE_ATTRIBUTES, READ_CONTROL, SYNCHRONIZE.
    access = 0x4 | 0x80 | 0x100 | 0x20000 | 0x100000
    # Shared for reading, writing and deleting; OPEN_ALWAYS; FILE_ATTRIBUTE_NORMAL.
    handle = create_file(filesystem_path(path), access, 0x7, None, 4, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return open(msvcrt.open_osfhandle(handle, os.O_APPEND | O_BINARY), "ab", buffering=0)


def made_ns(path, info: os.stat_result) -> int | None:
    """When the file at ``path``, whose stat is ``info``, was made, or None where nothing says so.

    Python's stat has that time on macOS and Windows. On Linux only the call
    ``statx`` has it, and a file system may not record it.
    """
    made = getattr(info, "st_birthtime_ns", None)
    if made is None and (seconds := getattr(info, "st_birthtime", None)) is not None:
        made = int(seconds * 1e9)
    return _statx_made_ns(path, info.st_ino) if made is None and _sys.platform == "linux" else made


def _statx_made_ns(path, inode: int) -> int | None:
    import ctypes
    import struct

    try:
        statx = ctypes.CDLL(None).statx
    except (OSError, AttributeError):
        return None  # A C library from before 2018.
    at_fdcwd, no_follow, made = -100, 0x100, 0x800
    answer = ctypes.create_string_buffer(256)
    if statx(at_fdcwd, os.fsencode(path), no_follow, ctypes.c_uint(made), answer) != 0:
        return None
    # struct statx: the fields that were filled in, the inode, and the time as seconds and nanoseconds.
    filled, = struct.unpack_from("=I", answer, 0)
    found, = struct.unpack_from("=Q", answer, 32)
    seconds, nanoseconds = struct.unpack_from("=qI", answer, 80)
    return seconds * 10**9 + nanoseconds if filled & made and found == inode else None


def is_link_metadata(info) -> bool:
    """Recognize POSIX links and Windows directory junction/reparse entries."""
    import stat
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def is_directory_link(path) -> bool:
    """True for a symbolic link and for a Windows junction, whether or not the target exists.

    ``os.path.islink`` does not know a junction. ``os.unlink`` removes both
    and leaves the target alone.
    """
    import stat

    if os.path.islink(path):
        return True
    if _sys.platform != "win32":
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return getattr(info, "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT


def walk(folder, *, onerror=None):
    """``os.walk`` from the top that enters no link; Python's own enters every Windows junction.

    ``onerror`` gets the ``OSError`` of a folder that cannot be listed; without it that folder is passed over.
    """
    for current, folders, files in os.walk(folder, onerror=onerror, followlinks=False):
        folders[:] = [name for name in folders if not is_directory_link(os.path.join(current, name))]
        yield current, folders, files


def link_directory(target, link) -> None:
    """Make ``link`` name the folder ``target``.

    A symbolic link. Creating one on Windows needs a privilege that only
    administrators and Developer Mode have, so any other account gets a
    junction: it needs no privilege, and reaches folders on this computer's
    own drives only. Where neither works the refusal of the symbolic link is
    raised.
    """
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except OSError as refused:
        privilege_not_held = 1314
        if _sys.platform != "win32" or getattr(refused, "winerror", None) != privilege_not_held:
            raise
        import _winapi

        try:
            _winapi.CreateJunction(os.path.abspath(target), os.path.abspath(link))
            if os.path.isdir(link):
                return
        except OSError:
            pass
        # A failed call leaves the empty folder that was to become the junction.
        try:
            os.rmdir(link)
        except OSError:
            pass
        raise


def copy_tree(source, target, *, moved_to=None, independent: bool = False, ignore=None, copy_function=None) -> None:
    """Copy a folder to ``target``, which does not exist yet; a link in it is copied as a link.

    ``shutil.copytree`` with ``symlinks=True`` copies what a Windows junction
    names instead, which never ends in packages whose junctions name each
    other, as npm and pnpm make them in a workspace. A junction holds an
    absolute path. One that leads into ``source`` leads to the same place in
    the copy, so that a change in the copy stays in the copy. ``moved_to`` is
    where the caller renames the finished copy to; the junctions lead there.

    With ``independent`` no write below the copy reaches a folder outside it on
    Windows: a link that leaves ``source`` becomes a copy of what it names,
    made once however many links name it, and a dangling one is left out.
    POSIX keeps every link as it is written. ``ignore`` and ``copy_function``
    are those of ``shutil.copytree``.
    """
    import shutil
    from pathlib import Path

    # Unchanged on POSIX; on Windows files at any depth open.
    source, target = deep_directory(source), deep_directory(target)
    if _sys.platform != "win32":
        shutil.copytree(source, target, symlinks=True, ignore=ignore, copy_function=copy_function or shutil.copy2)
        return
    links: list[tuple[str, str]] = []  # A link, and the place of its copy below ``target``.

    def stays_inside(link, folder) -> bool:
        written = os.readlink(link)
        return not Path(written).anchor and Path(
            os.path.normpath(os.path.join(os.path.dirname(link), written))).is_relative_to(folder)

    def copy_folder(folder: str, place: str) -> None:
        def leave_out(current, names):
            left = set() if ignore is None else set(ignore(current, names))
            for name in names:
                if name in left:
                    continue
                path = os.path.join(current, name)
                if is_directory_link(path):
                    if os.path.islink(path) and (not independent or stays_inside(path, folder)):
                        continue
                    links.append((path, os.path.normpath(os.path.join(place, os.path.relpath(path, folder)))))
                    left.add(name)
                elif name.casefold() == target.name.casefold() and target.exists() and os.path.samefile(path, target):
                    left.add(name)  # A link leads to a folder that holds the copy itself.
            return left

        shutil.copytree(folder, os.path.join(target, place), symlinks=True, ignore=leave_out,
                        copy_function=copy_function or shutil.copy2)

    copy_folder(os.fspath(source), "")
    # Path compares names without regard to case, as Windows does.
    copy = Path(plain_path(target if moved_to is None else moved_to))
    copied = [(Path(plain_path(source)), Path(resolved_path(source)), copy)]
    for link, place in links:  # Grows while the folders outside ``source`` are copied.
        copy_of_link = os.path.join(target, place)
        written = plain_path(os.readlink(link))
        if os.path.islink(link):
            if os.path.isfile(link):
                shutil.copy2(link, copy_of_link)
                continue
            written = plain_path(os.path.normpath(os.path.join(os.path.dirname(link), written)))
        leads_to = resolved = Path(written)
        if leads_to.is_absolute():
            # Another spelling of a folder: through a link, or its 8.3 name.
            resolved = Path(resolved_path(leads_to))
        inside = None
        for root, resolved_root, its_copy in copied:
            if leads_to.is_relative_to(root):
                inside = its_copy / leads_to.relative_to(root)
            elif resolved.is_relative_to(resolved_root):
                inside = its_copy / resolved.relative_to(resolved_root)
            if inside is not None:
                break
        if inside is not None or not independent:
            _make_junction(str(inside or leads_to), copy_of_link)
        elif os.path.isdir(link):
            copied.append((leads_to, resolved, copy / place))
            copy_folder(link, place)


def copy_junction(source, target) -> None:
    """Make ``target`` a junction to the folder the Windows junction ``source`` names."""
    _make_junction(plain_path(os.readlink(source)), target)


def _make_junction(folder: str, link) -> None:
    """Make ``link`` a junction to ``folder``, spelled without the extended-length prefix.

    ``_winapi.CreateJunction`` refuses a folder that is missing and one whose
    path is longer than ``MAX_PATH``. A junction may lead to either.
    """
    import ctypes
    import struct
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                         wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # REPARSE_DATA_BUFFER of a mount point: the path the system opens, then the path that is shown.
    opened, shown = ("\\??\\" + folder).encode("utf-16-le"), folder.encode("utf-16-le")
    names = struct.pack("<4H", 0, len(opened), len(opened) + 2, len(shown)) + opened + b"\0\0" + shown + b"\0\0"
    io_reparse_tag_mount_point, fsctl_set_reparse_point = 0xA0000003, 0x900A4
    data = struct.pack("<L2H", io_reparse_tag_mount_point, len(names), 0) + names
    native = filesystem_path(link)
    os.mkdir(native)
    try:
        # GENERIC_WRITE; OPEN_EXISTING; FILE_FLAG_BACKUP_SEMANTICS and FILE_FLAG_OPEN_REPARSE_POINT.
        handle = kernel32.CreateFileW(native, 0x40000000, 0, None, 3, 0x2200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.DeviceIoControl(handle, fsctl_set_reparse_point, data, len(data), None, 0,
                                            ctypes.byref(wintypes.DWORD()), None):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(handle)
    except BaseException:
        os.rmdir(native)
        raise


def remove_tree(path, *, ignore_errors: bool = False) -> None:
    """Remove owned directories, also with read-only Windows Git objects and with folders nobody may write to."""
    import shutil
    import stat

    refused = []

    def onexc(operation, filename, error):
        try:
            if isinstance(error, PermissionError) and operation in (os.unlink, os.remove):
                info = os.lstat(filename)
                if (stat.S_ISREG(info.st_mode) and not is_link_metadata(info)
                        and getattr(info, "st_file_attributes", 0) & 1):
                    os.chmod(filename, info.st_mode | stat.S_IWRITE)
                    operation(filename)
                    return
        except OSError:
            if not ignore_errors:
                raise
            return
        if os.name == "posix" and not refused and isinstance(error, PermissionError):
            raise _Refused from error
        if not ignore_errors:
            raise error

    # Passing ignore_errors to shutil would bypass the read-only recovery callback.
    # Files past MAX_PATH below ``path`` go too (:func:`deep_directory`).
    path = deep_directory(path) if os.name == "nt" else path
    try:
        shutil.rmtree(path, onexc=onexc)
    except _Refused:
        # A file goes when its folder may be written to: caches of modules and results of builds take that away.
        refused.append(path)
        _open_folders(path)
        shutil.rmtree(path, onexc=onexc)


class _Refused(Exception):
    """A folder that is removed does not let its content go."""


def _open_folders(folder) -> None:
    """Let the owner list and change ``folder`` and every folder in it. No link is followed."""
    import stat

    todo = [os.fspath(folder)]
    while todo:
        current = todo.pop()
        try:
            mode = os.lstat(current).st_mode
            if not stat.S_ISDIR(mode):
                continue
            if mode & 0o700 != 0o700:
                os.chmod(current, stat.S_IMODE(mode) | 0o700)
            with os.scandir(current) as entries:
                todo += [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue    # removing it says what is wrong


def discard_folder(folder, removed) -> None:
    """Take ``folder`` out of its place at once, then delete what can be deleted.

    Windows keeps the file of a loaded library or a running program until its
    process ends, but lets the folder it is in be renamed. So the folder moves
    into ``removed``, a folder on the same drive, and what cannot be deleted
    there waits for :func:`delete_discarded`. Where the folder cannot be moved,
    because a file in it is open, the error is raised and nothing is deleted.
    """
    import secrets
    import time

    target = os.path.join(removed, f"{os.path.basename(os.fspath(folder))}-{secrets.token_hex(4)}")
    deadline = time.monotonic() + _FOLDER_DISCARD_SECONDS
    try:
        while True:
            try:
                os.makedirs(filesystem_path(removed), exist_ok=True)
                move_folder(folder, target, seconds=0)
                break
            except OSError as exc:
                # Another call for the same ``removed`` deletes that folder whenever it is empty.
                deleted = (isinstance(exc, (FileNotFoundError, FileExistsError))
                           and os.path.lexists(filesystem_path(folder)))
                if not (deleted or is_sharing_violation(exc)) or time.monotonic() >= deadline:
                    raise
            time.sleep(0.01)
    finally:
        delete_discarded(removed)


def delete_discarded(removed) -> None:
    """Delete what :func:`discard_folder` left in ``removed`` and nothing holds any more."""
    try:
        names = os.listdir(filesystem_path(removed))
    except OSError:
        return
    for name in names:
        remove_tree(os.path.join(removed, name), ignore_errors=True)
    try:
        os.rmdir(filesystem_path(removed))
    except OSError:
        pass  # A file in it is still in use.


def user_private_metadata(info, *, exact_mode: int | None = None) -> bool:
    """POSIX ownership policy; Windows uses inherited profile ACLs unchanged."""
    import stat
    if _sys.platform == "win32":
        return not bool(getattr(info, "st_file_attributes", 0) & 0x400)
    if info.st_uid != os.getuid():
        return False
    mode = stat.S_IMODE(info.st_mode)
    return mode == exact_mode if exact_mode is not None else not bool(mode & 0o077)


def open_regular_binary(path):
    """Open a stable regular file for streaming, without changing its access policy."""
    import stat

    native = filesystem_path(path)
    before = os.lstat(native)
    if not stat.S_ISREG(before.st_mode) or is_link_metadata(before):
        raise ValueError("not a regular file")
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(native, flags)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or is_link_metadata(info)
                or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError("file changed while opening")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_user_state_bytes(path, *, limit: int) -> bytes:
    """Bounded regular-file read using the host's user-state metadata policy."""
    import stat
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode) or not user_private_metadata(before):
        raise ValueError("invalid user-state file")
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or not user_private_metadata(info)
                or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)
                or info.st_size > limit):
            raise ValueError("invalid user-state file")
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("user-state file exceeds read limit")
        return raw


def directory_handle(path):
    """Open a no-follow directory; path fallback where dir_fd is unavailable.

    The fallback validates ancestors on each operation but cannot provide POSIX
    descriptor-relative atomicity against concurrent directory replacement.
    It deliberately does not alter Windows ACLs or require directory open().
    """
    import stat
    from pathlib import Path

    if _DIRECTORY_FD_SUPPORTED:
        return os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                       | getattr(os, "O_NOFOLLOW", 0))
    # Every name joined to the handle opens too, at any depth.
    target = deep_directory(Path(path).absolute())
    for component in reversed((target, *target.parents)):
        info = component.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise OSError(errno.ELOOP, "directory is a link or not a directory")
    return str(target)


def directory_child(handle, name):
    if isinstance(handle, str):
        return directory_handle(os.path.join(handle, name))
    return os.open(name, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                   | getattr(os, "O_NOFOLLOW", 0), dir_fd=handle)


def directory_close(handle):
    if not isinstance(handle, str):
        os.close(handle)


def directory_duplicate(handle):
    return directory_handle(handle) if isinstance(handle, str) else os.dup(handle)


def directory_read_file(handle, name):
    """Return a binary file descriptor without following a reparse point."""
    import stat

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if not isinstance(handle, str):
        return os.open(name, flags, dir_fd=handle)
    directory_handle(handle)
    path = os.path.join(handle, name)
    before = os.lstat(path)
    if (not stat.S_ISREG(before.st_mode)
            or getattr(before, "st_file_attributes", 0) & 0x400):
        raise OSError(errno.ELOOP, "file is a link or not a regular file")
    fd = os.open(path, flags)
    after = os.fstat(fd)
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        os.close(fd)
        raise OSError(errno.ESTALE, "file changed while opening")
    return fd


#: The media types a browser accepts scripts, styles and pages under.
_WEB_MEDIA_TYPES = {
    ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
    ".html": "text/html", ".htm": "text/html", ".json": "application/json", ".map": "application/json",
    ".svg": "image/svg+xml", ".wasm": "application/wasm", ".woff": "font/woff", ".ttf": "font/ttf",
}


def register_web_media_types() -> None:
    """Make ``mimetypes`` name the files of a web page by their standard types.

    On Windows ``mimetypes`` prefers what the registry says about an
    extension, and any program may have set that: a script served as
    ``text/plain`` with ``nosniff`` does not run. Every server of web files
    calls this before it guesses a type.
    """
    import mimetypes

    mimetypes.add_type("font/woff2", ".woff2")  # Not every system knows it.
    if _sys.platform == "win32":
        for extension, media_type in _WEB_MEDIA_TYPES.items():
            mimetypes.add_type(media_type, extension)


def format_byte_size(n: int) -> str:
    """A byte count as ``512B``, ``1.5KB`` … ``2.0TB``."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}" if isinstance(n, float) else f"{n}{unit}"
        n = n / 1024  # type: ignore[assignment]
    return f"{n:.1f}TB"
