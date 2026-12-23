"""Refuse a write below the person's own folders and the checkout's ``.git``.

One rule for the test process (``tests/support/host_guard.py``) and for the
Python processes it starts (``sitecustomize.py`` beside this file). A starting
interpreter loads this module, so it imports only what is loaded by then.
"""
import os
import sys

#: Names the file ``Folders.save`` wrote, for the processes a test starts.
VARIABLE = "TESTS_REAL_FOLDERS"

#: Set by a run of the suite inside a process a test started (an xdist worker, a nested pytest): its own guard decides.
taken_over = False

WINDOWS = os.name == "nt"
_WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


class RealStateWrite(PermissionError):
    """A test reached for the real repository or one of the person's own folders."""


def variants(path):
    """``path`` as it is named and as it resolves, or nothing for no path."""
    if path is None:
        return ()
    raw = os.path.abspath(str(path))
    return tuple(dict.fromkeys((raw, os.path.realpath(raw))))


def _comparable(path):
    return (path.lower() if WINDOWS else path).rstrip(os.sep) + os.sep


class Folders:
    """The folders tests may not write, and the ones below them that they may.

    The longest folder that holds a path decides, so a stand-in home below the
    temporary folder is refused although the temporary folder is allowed.
    """

    def __init__(self, refused=(), allowed=()):
        self._refused = {}  # folder -> whether a write there is refused
        for path in allowed:
            self._add(path, False)
        for path in refused:
            self._add(path, True)

    def _add(self, path, refused):
        for name in variants(path or None):
            self._refused[_comparable(name)] = refused
        self._order = sorted(self._refused.items(), key=lambda item: -len(item[0]))

    def allow(self, path):
        self._add(path, False)

    def refused(self):
        return [folder for folder, refused in self._refused.items() if refused]

    def hit(self, path):
        """The absolute path when a write to ``path`` is refused, else ``None``."""
        if path is None or isinstance(path, int):
            return None
        try:
            text = os.fsdecode(path)
        except TypeError:
            return None
        if WINDOWS and text.startswith("\\\\?\\"):
            text = text[4:]
        text = os.path.abspath(text)
        decision = self._decide(text)
        if decision is None and WINDOWS and "~" in text:  # a short name, PERSON~1
            decision = self._decide(os.path.realpath(text))
        # Python keeps compiled files beside the sources it imports, wherever those are.
        return text if decision and "__pycache__" not in text else None

    def _decide(self, text):
        text = _comparable(text)
        for folder, refused in self._order:
            if text.startswith(folder):
                return refused
        return None

    def save(self, file):
        with open(file, "w", encoding="utf-8") as out:
            out.writelines(("-" if refused else "+") + folder + "\n" for folder, refused in self._refused.items())


def load(file):
    """The folders ``Folders.save`` wrote to ``file``, or ``None``."""
    try:
        with open(file, encoding="utf-8") as saved:
            lines = saved.read().splitlines()
    except OSError:
        return None
    return Folders([line[1:] for line in lines if line[0] == "-"], [line[1:] for line in lines if line[0] == "+"])


# -- the paths an audit event writes ---------------------------------------


def _opened(args):
    path, mode, flags = (tuple(args) + (None, None, None))[:3]
    if (isinstance(mode, str) and any(ch in mode for ch in "wax+")) or (isinstance(flags, int) and flags & _WRITING):
        return (path,)
    return ()


def _in(path, dir_fd):
    # A name relative to an open directory (``shutil.rmtree`` walks a tree
    # that way) is not relative to the working directory. -1 is no directory.
    if dir_fd in (None, -1) or isinstance(path, int) or os.path.isabs(os.fsdecode(path)):
        return (path,)
    return ()


def _first(args):  # (path, ..., dir_fd)
    return _in(args[0], args[-1] if len(args) > 1 and isinstance(args[-1], int) else None)


def _both(args):  # (src, dst, src_dir_fd, dst_dir_fd)
    args = tuple(args) + (None, None)
    return _in(args[0], args[2]) + _in(args[1], args[3])


def _linked(args):  # (src, dst, src_dir_fd, dst_dir_fd) or (src, dst, dir_fd)
    return _in(args[1], args[-1] if len(args) > 2 else None)


def _database(args):
    path = args[0] if args else None
    if isinstance(path, str) and path.startswith("file:"):
        from urllib.parse import unquote, urlsplit

        parts = urlsplit(path)
        if "mode=ro" in parts.query or "immutable=1" in parts.query:
            return ()
        path = unquote(parts.path)
        if WINDOWS and path[2:3] == ":":
            path = path[1:]
    return (path,)


def _windows_file(args):  # (path, access, share, creation, flags)
    generic_all, generic_write, delete, write_data, append_data = 0x10000000, 0x40000000, 0x10000, 2, 4
    if args[1] & (generic_all | generic_write | delete | write_data | append_data) or args[3] != 3:  # OPEN_EXISTING
        return (args[0],)
    return ()


WRITTEN = {
    "open": _opened,
    "os.rename": _both,
    "os.link": _linked,
    "os.symlink": _linked,
    "os.remove": _first,
    "os.rmdir": _first,
    "os.mkdir": _first,
    "os.chmod": _first,
    "os.chown": _first,
    "os.utime": _first,
    "os.truncate": lambda args: args[:1],
    "shutil.rmtree": _first,
    "sqlite3.connect": _database,
    "_winapi.CopyFile2": lambda args: args[1:2],
    "_winapi.CreateFile": _windows_file,
}


def install(file):
    """Refuse the writes of this process, and note each one for the test that started it."""
    folders = load(file)
    if folders is None:
        return
    from _thread import _local

    busy, written = _local(), WRITTEN.get

    def hook(event, args):
        paths = written(event)
        if paths is None or taken_over or getattr(busy, "on", False):
            return
        busy.on = True
        try:
            for path in paths(args):
                hit = folders.hit(path)
                if hit is not None:
                    command = " ".join(getattr(sys, "orig_argv", sys.argv))[:200]
                    what = "%s: `%s`: %s would change %s" % (
                        os.environ.get("PYTEST_CURRENT_TEST", "a test"), command, event, hit)
                    with open(file + ".writes", "a", encoding="utf-8") as notes:
                        notes.write(what.replace("\n", " ") + "\n")
                    raise RealStateWrite("test isolation: %s would change %s (see tests/support/host_guard.py)" % (event, hit))
        finally:
            busy.on = False

    sys.addaudithook(hook)
