"""File access on a machine whose shell keeps files there (``Shell.remote_files`` in ``host.backend``).

File tools in such a conversation read and write that machine's disk.
Every operation is one shell command through the machine's backend, which
takes bytes on stdin and returns them on stdout (``run_bytes``), so nothing
is lost to text decoding.

A file replaced by :meth:`RemoteFS.write_bytes` can be held to the content it had
(``expected``): the command compares the file's SHA-256 on the machine right
before it puts the new one in its place. A file sent by :meth:`RemoteFS.put`
arrives in pieces and takes its name only when all of it is there. One read
by :meth:`RemoteFS.get` comes in pieces too, whatever its size.

Read-before-edit protection works like the local one: a successful
read records the file's SHA-256 for the session, and a later edit or
overwrite is refused when the file was never read or has changed since.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import threading
from dataclasses import dataclass
from typing import NoReturn, Optional

from openprogram.host import file_changes
from openprogram.host._platform.language import Both
from openprogram.host.machines import Machine, MachineError, current_environment, get_environment


#: The largest file read at once; as large as a document opened on this computer may be.
MAX_READ_BYTES = 64 * 1024 * 1024
_MODE = re.compile(r"[0-7]{3,4}")
_CACHE_MAX_ENTRIES = 512
_workdirs: dict[tuple[str, str], str] = {}
_workdirs_lock = threading.Lock()
_seen: dict[tuple[str, str, str], str] = {}
_seen_lock = threading.Lock()


def _bounded_set(cache: dict, key, value) -> None:
    cache[key] = value
    while len(cache) > _CACHE_MAX_ENTRIES:
        oldest = next(iter(cache))
        del cache[oldest]

NEVER_READ = "never_read"
STALE = "stale"
FRESH = "fresh"


def _q(path: str) -> str:
    return shlex.quote(path)


def connection_mark(machine: Machine) -> str:
    """Changes when the machine is reached another way: what was read or answered before is about another computer."""
    raw = machine.connection.raw() if machine.connection is not None else {}
    return hashlib.sha256(json.dumps(raw, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def _out_of_reach(label: str, why: str) -> Both:
    return Both(f"machine {label} cannot be reached: {why or 'connection error'}", f"无法连接机器 {label}：{why or '连接出错'}")


class ChangedThere(OSError):
    """The file on the machine does not have the content it was expected to have."""


class TooLarge(OSError):
    """The file is larger than what is read at once."""


class SumUnavailable(OSError):
    """The machine has no program that computes a SHA-256."""


#: ``expected`` of a file that is not there.
ABSENT = "absent"


def version(content: bytes | None) -> str:
    """What names a state of a file: the SHA-256 of its content, or :data:`ABSENT` without a file."""
    return ABSENT if content is None else hashlib.sha256(content).hexdigest()


#: What the commands here exit with.
_CHANGED, _NO_SUM, _EXISTS, _NO_FOLDER, _CUT_OFF = 31, 32, 33, 34, 35
#: ``op_sum FILE`` prints the SHA-256 of a file, or nothing where no program computes one.
_SUM = ('op_sum() { { sha256sum < "$1" || shasum -a 256 < "$1" || openssl dgst -sha256 -r < "$1"; } '
        "2>/dev/null | cut -c1-64; }; ")
#: ``op_new FROM TO`` gives a finished file a name that is free, in one step; it fails when the name is taken.
#: Where the drive has no hard links, an empty file takes the name first and is then replaced.
_NEW = ('op_new() { ln -- "$1" "$2" 2>/dev/null && { rm -f -- "$1"; return 0; }; '
        '{ [ -e "$2" ] || [ -L "$2" ]; } && return 1; '
        '( set -C; : > "$2" ) 2>/dev/null && mv -f -- "$1" "$2"; }; ')


def _still(expected: str) -> str:
    """Shell that ends the command unless ``$p`` has the content ``expected`` (a SHA-256)."""
    return (f'[ -f "$p" ] || exit {_CHANGED}; op_is=$(op_sum "$p"); [ -n "$op_is" ] || exit {_NO_SUM}; '
            f'[ "$op_is" = {_q(expected)} ] || exit {_CHANGED}; ')


def _raise_unexpected(code: int, path: str) -> None:
    if code == _CHANGED:
        raise ChangedThere(Both(f"{path} changed on its machine meanwhile; nothing was written",
                                f"{path} 在它的机器上同时被更改了，没有写入任何内容"))
    if code == _NO_SUM:
        raise SumUnavailable(Both(f"no program there computes the SHA-256 of {path}",
                                  f"那台机器上没有能计算 {path} 的 SHA-256 的程序"))


@dataclass
class RemoteStat:
    exists: bool
    is_dir: bool = False
    size: int = 0


class RemoteFS:
    """Byte-level file operations on one machine, through its shell."""

    def __init__(self, machine: Machine) -> None:
        from openprogram.host.backend import backend_for
        self.machine = machine
        self.backend = backend_for(machine)

    @property
    def label(self) -> str:
        """How results name the machine: its id, as the environment block names it."""
        return self.machine.id

    def _run(self, command: str, data: bytes | None = None,
             timeout: float = 60.0) -> tuple[int, bytes, bytes]:
        from openprogram.host.machines.status import note
        code, out, err = self.backend.run_bytes(command, data=data, timeout=timeout)
        if code == 255:
            message = _out_of_reach(self.machine.id, err.decode("utf-8", "replace").strip())
            note(self.machine, False, message)
            raise ConnectionError(message)
        if code in (-1, 127):
            message = err.decode("utf-8", "replace").strip()
            note(self.machine, False, message)
            raise ConnectionError(message)
        note(self.machine, True)
        return code, out, err

    def run(self, command: str, data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        """One command with raw bytes in and out. Raises ConnectionError when the machine cannot be reached."""
        return self._run(command, data, timeout)

    def stat(self, path: str) -> RemoteStat:
        code, out, _ = self._run(
            f"if [ -d {_q(path)} ]; then echo d; "
            f"elif [ -e {_q(path)} ]; then echo f; wc -c < {_q(path)}; "
            f"else echo n; fi")
        lines = out.decode("utf-8", "replace").split()
        if not lines or lines[0] == "n":
            return RemoteStat(False)
        if lines[0] == "d":
            return RemoteStat(True, is_dir=True)
        size = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 0
        return RemoteStat(True, size=size)

    def read_bytes(self, path: str) -> bytes:
        qp = _q(path)
        code, out, err = self._run(
            f"if [ -d {qp} ]; then exit 21; "
            f"elif [ ! -e {qp} ]; then exit 22; fi; "
            f"sz=$(wc -c < {qp}) || exit 23; "
            f"sz=$(printf '%s' \"$sz\" | tr -d '[:space:]'); "
            f"if [ \"$sz\" -gt {MAX_READ_BYTES} ]; then echo \"$sz\" >&2; exit 24; fi; "
            f"cat -- {qp}",
            timeout=240,
        )
        if code == 21:
            raise IsADirectoryError(path)
        if code == 22:
            raise FileNotFoundError(path)
        if code == 24:
            size_str = err.decode("utf-8", "replace").strip() or f">{MAX_READ_BYTES}"
            raise TooLarge(f"{path} is {size_str} bytes; the remote read limit is {MAX_READ_BYTES} bytes")
        if code != 0:
            raise OSError(err.decode("utf-8", "replace").strip() or f"cat exited {code}")
        return out

    def write_bytes(self, path: str, data: bytes, mode: str = "", *, expected: str | None = None) -> None:
        """Replace the file, which keeps its mode and stays the target of a link to it. ``mode`` is the
        octal mode of one that is not there.

        With ``expected`` (the SHA-256 of its content, or ``ABSENT``) the command that writes also
        compares, and :class:`ChangedThere` says that the file is another one now. A machine
        without a program for the SHA-256 has the file compared here, before the write.
        """
        if expected is None or expected == ABSENT:
            return self._write_bytes(path, data, mode, expected)
        try:
            self._write_bytes(path, data, mode, expected)
        except SumUnavailable:
            self._compare_here(path, expected)
            self._write_bytes(path, data, mode, None)

    def _compare_here(self, path: str, expected: str) -> None:
        try:
            current = hashlib.sha256(self.read_bytes(path)).hexdigest()
        except FileNotFoundError:
            current = ABSENT
        if current != expected:
            _raise_unexpected(_CHANGED, path)

    def _write_bytes(self, path: str, data: bytes, mode: str, expected: str | None) -> None:
        # Into a file beside it, which takes the name when all bytes are there. A connection that drops
        # ends the input of ``cat`` as the last byte does, so their number tells the two apart.
        tmp = f"{path}.openprogram-tmp-{os.getpid()}-{secrets.token_hex(4)}"
        if mode and not _MODE.fullmatch(mode):
            raise ValueError(f"{mode!r} is no file mode")
        if "/" in path:
            parent = path.rsplit("/", 1)[0] or "/"
            mkdir_cmd = f"[ -d {_q(parent)} ] || echo new; mkdir -p -- {_q(parent)} && "
        else:
            mkdir_cmd = ""
        code, new_folders, err = self._run(
            """trap 'rm -f -- "$t"' EXIT; trap 'exit 1' HUP INT TERM; """
            f"t={_q(tmp)}; {mkdir_cmd}p={_q(path)}; "
            "if [ -L \"$p\" ]; then r=$(readlink -f -- \"$p\" 2>/dev/null) && [ -n \"$r\" ] && p=$r; fi; "
            f"if [ -f \"$p\" ]; then cp -p -- \"$p\" {_q(tmp)}"
            + (f"; else : > {_q(tmp)} && chmod {mode} {_q(tmp)}" if mode else "")
            # A file that its owner may not write is made writable for the length of the write.
            + f"; fi && op_ro= && {{ [ ! -e {_q(tmp)} ] || [ -w {_q(tmp)} ] || {{ op_ro=1; chmod u+w {_q(tmp)}; }}; }} && cat > {_q(tmp)} && "
            + f"{{ [ \"$(($(wc -c < {_q(tmp)})))\" -eq {len(data)} ] || exit {_CUT_OFF}; }} && "
            + f"{{ [ -z \"$op_ro\" ] || chmod u-w {_q(tmp)}; }} && "
            + (f"mv -f -- {_q(tmp)} \"$p\"" if expected is None
               else f'{{ {_NEW}op_new {_q(tmp)} "$p" || {{ [ -e "$p" ] && exit {_CHANGED}; exit 1; }}; }}' if expected == ABSENT
               else f"{{ {_SUM}{_still(expected)}mv -f -- {_q(tmp)} \"$p\"; }}"),
            data=data, timeout=120)
        if code != 0:
            self._run(f"rm -f -- {_q(tmp)}")
            _raise_unexpected(code, path)
            if code == _CUT_OFF:
                raise ConnectionError(f"the connection to {self.label} ended before all of {path} was there")
            raise OSError(err.decode("utf-8", "replace").strip() or f"write exited {code}")
        file_changes.written(path, machine=self.label, new_folders=bool(new_folders))

    def mode(self, path: str) -> str:
        """The octal mode of a file, "" when it is not known."""
        code, out, _err = self._run(f"stat -L -c %a -- {_q(path)} 2>/dev/null || stat -L -f %Lp -- {_q(path)}")
        said = out.decode("utf-8", "replace").strip()
        return said if code == 0 and _MODE.fullmatch(said) else ""

    def delete(self, path: str, *, expected: str | None = None) -> None:
        """Remove the file; with ``expected`` (a SHA-256) only while it has that content, as ``write_bytes``."""
        check = "" if expected is None else f"p={_q(path)}; {_SUM}{_still(expected)}"
        code, _, err = self._run(f"{check}rm -f -- {_q(path)}")
        if code == _NO_SUM and expected is not None:
            self._compare_here(path, expected)
            return self.delete(path)
        if code != 0:
            _raise_unexpected(code, path)
            raise OSError(err.decode("utf-8", "replace").strip())
        file_changes.written(path, machine=self.label)

    def put(self, path: str, size: int, *, replace: str | None = None) -> "Incoming":
        """Start sending a file of ``size`` bytes to ``path``, whose missing folders are made.

        It takes the name only when all of it has arrived, and never one that is taken, unless
        ``replace`` is given: a shell command that puts the file ``$p`` that is there away.
        """
        parent = path.rsplit("/", 1)[0] or "/"
        tmp = f"{parent.rstrip('/')}/.openprogram-upload-{secrets.token_hex(8)}"
        taken = f'{{ [ -e "$p" ] || [ -L "$p" ]; }} && exit {_EXISTS}; '
        # A folder is never replaced by a file.
        there = taken if replace is None else f'[ -d "$p" ] && exit {_EXISTS}; '
        command = (
            f"p={_q(path)}; t={_q(tmp)}; {_NEW}"
            f"mkdir -p -- {_q(parent)} || exit {_NO_FOLDER}; {there}"
            """trap 'rm -f -- "$t"' EXIT; trap 'exit 1' HUP INT TERM; """
            f'cat > "$t" || exit 1; [ "$(($(wc -c < "$t")))" -eq {int(size)} ] || exit {_CUT_OFF}; '
            + ("" if replace is None else f'if [ -e "$p" ] || [ -L "$p" ]; then ( {replace}\n) || exit 1; fi; ')
            + f'op_new "$t" "$p" || {{ {taken}exit 1; }}')
        try:
            return Incoming(self, path, self._feed(command))
        except (RuntimeError, OSError) as exc:
            raise ConnectionError(str(exc)) from exc

    def get(self, path: str, first: int | None = None, last: int | None = None) -> "Outgoing":
        """Start reading a file, whole or from byte ``first`` to byte ``last``; without ``first``, its
        ``last`` last bytes. One command tells its size and sends the bytes, or a command for each piece
        where a machine answers only at the end of one (``Backend.answer_bytes``).

        Raises as :meth:`read_bytes`, but for no size.
        """
        most = getattr(self.backend, "answer_bytes", 0)
        if most:
            return OutgoingPieces(self, path, first, last, most)
        try:
            client = self._feed(self._range(path, first, last))
        except (RuntimeError, OSError) as exc:
            raise ConnectionError(str(exc)) from exc
        outgoing = Outgoing(self, client)
        try:
            outgoing.begin(path)
        except BaseException:
            outgoing.close()
            raise
        return outgoing

    @staticmethod
    def _range(path: str, first: int | None, last: int | None, most: int = 0) -> str:
        """The command of :meth:`get`: a line with the size and the range, then its bytes, the first ``most``
        of them where that is given."""
        start = f"a={int(first)}" if first is not None else f"a=$((s - {int(last)})); [ $a -ge 0 ] || a=0" \
            if last is not None else "a=0"
        end = f"e={int(last)}; [ $e -lt $s ] || e=$((s - 1))" if first is not None and last is not None else "e=$((s - 1))"
        count = "n=$((e - a + 1))" + (f"; [ $n -le {most} ] || n={most}" if most else "")
        return (f"p={_q(path)}; [ -d \"$p\" ] && exit 21; [ -e \"$p\" ] || exit 22; "
                f's=$(($(wc -c < "$p"))) && [ -r "$p" ] || exit 23; {start}; {end}; echo "$s $a $e"; '
                f'[ $a -gt $e ] || {{ {count}; '
                f'if [ -f "$p" ] && command -v dd >/dev/null 2>&1; then '
                f'b=$((a / 65536)); r=$((a % 65536)); c=$(((r + n + 65535) / 65536)); '
                f'dd if="$p" bs=65536 skip=$b count=$c 2>/dev/null | tail -c +$((r + 1)) | head -c $n; '
                f'else tail -c +$((a + 1)) -- "$p" | head -c $n; fi; }}')

    def _feed(self, command: str) -> subprocess.Popen:
        return self.backend.feed(command)

    def _note(self, reachable: bool, message: str = "") -> None:
        from openprogram.host.machines.status import note
        note(self.machine, reachable, *([message] if message else []))

    def shell(self, command: str, timeout: float = 60.0) -> tuple[int, str, str]:
        code, out, err = self._run(command, timeout=timeout)
        return code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


class Outgoing:
    """Bytes ``first`` to ``last`` of a file of ``size`` bytes on their way from a machine (:meth:`RemoteFS.get`)."""

    def __init__(self, fs: RemoteFS, client: subprocess.Popen) -> None:
        self.fs, self._client = fs, client
        self.size, self.first, self.last = 0, 0, -1

    def begin(self, path: str) -> None:
        with contextlib.suppress(OSError):
            self._client.stdin.close()
        head = self._client.stdout.readline().split()
        if len(head) == 3:
            self.size, self.first, self.last = (int(value) for value in head)
            self.fs._note(True)
            return
        said = self._client.stderr.read().decode("utf-8", "replace").replace("\0", "").strip()
        code = self._client.wait()
        if code in (255, -1, 127, 0xFFFFFFFF):
            message = _out_of_reach(self.fs.label, said)
            self.fs._note(False, message)
            raise ConnectionError(message)
        self._refused(code, said, path)

    @staticmethod
    def _refused(code: int, said: str, path: str) -> NoReturn:
        if code == 21:
            raise IsADirectoryError(path)
        if code == 22:
            raise FileNotFoundError(path)
        raise OSError(said or f"the read exited {code}")

    def read(self, most: int = 256 * 1024) -> bytes:
        """The next bytes, as soon as there are some; none at the end, also when the connection was lost."""
        try:
            return self._client.stdout.read1(most)
        except (OSError, ValueError):
            return b""

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._client.kill()
        self._client.wait()
        for stream in (self._client.stdin, self._client.stdout, self._client.stderr):
            with contextlib.suppress(OSError, ValueError):
                stream.close()


class OutgoingPieces(Outgoing):
    """:class:`Outgoing` where each command answers once, at its end: the next piece is asked for when it is read."""

    def __init__(self, fs: RemoteFS, path: str, first: int | None, last: int | None, most: int) -> None:
        self.fs, self._path, self._most = fs, path, most
        (self.size, self.first, self.last), self._held = self._ask(first, last)
        self._at = self.first + len(self._held)

    def _ask(self, first: int | None, last: int | None) -> tuple[tuple[int, int, int], bytes]:
        code, out, err = self.fs.run(self.fs._range(self._path, first, last, self._most), None, 120)
        head, _, data = out.partition(b"\n")
        numbers = head.split()
        if code or len(numbers) != 3:
            self._refused(code, err.decode("utf-8", "replace").strip(), self._path)
        size, first, last = (int(number) for number in numbers)
        return (size, first, last), data

    def read(self, most: int = 256 * 1024) -> bytes:
        if not self._held and self._at <= self.last:
            try:
                (size, _first, _last), self._held = self._ask(self._at, self.last)
            except OSError:
                return b""
            if size != self.size:  # Another file has the name now.
                self._held = b""
            self._at = self._at + len(self._held) if self._held else self.last + 1
        given, self._held = self._held[:most], self._held[most:]
        return given

    def close(self) -> None:
        self._held, self._at = b"", self.last + 1


class Incoming:
    """A file on its way to a machine (:meth:`RemoteFS.put`). Ended early, it leaves nothing there."""

    def __init__(self, fs: RemoteFS, path: str, client: subprocess.Popen) -> None:
        self.fs, self.path, self._client = fs, path, client

    def write(self, chunk: bytes) -> bool:
        """Send the next bytes. False when the machine takes no more: :meth:`finish` then says why."""
        try:
            self._client.stdin.write(chunk)
        except (OSError, ValueError):
            return False
        return True

    def finish(self, timeout: float = 120.0) -> None:
        """Wait until the file has its name.

        ``FileExistsError``: the name is taken. ``NotADirectoryError``: its folder cannot be made.
        ``ConnectionError``: the machine is out of reach, or not every byte arrived. Any other
        ``OSError`` is the machine's own refusal.
        """
        try:
            _out, err = self._client.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            self.cancel()
            raise ConnectionError(Both(f"machine {self.fs.label} did not answer in {timeout:.0f}s",
                                       f"机器 {self.fs.label} 在 {timeout:.0f} 秒内没有响应")) from exc
        except (OSError, ValueError):
            err = b""
            self._client.wait()
        code, said = self._client.returncode, err.decode("utf-8", "replace").replace("\0", "").strip()
        if code in (255, -1, 127, 0xFFFFFFFF):
            message = _out_of_reach(self.fs.label, said)
            self.fs._note(False, message)
            raise ConnectionError(message)
        self.fs._note(True)
        if code == _EXISTS:
            raise FileExistsError(self.path)
        if code == _NO_FOLDER:
            raise NotADirectoryError(said or self.path)
        if code == _CUT_OFF:
            raise ConnectionError(Both(f"the connection to {self.fs.label} ended before the whole file was there",
                                       f"与 {self.fs.label} 的连接在文件传输完成之前中断了"))
        if code:
            raise OSError(said or f"the write exited {code}")

    def cancel(self) -> None:
        """End the transfer. The machine removes what has arrived: it is not the whole file."""
        with contextlib.suppress(OSError):
            self._client.kill()
        for stream in (self._client.stdin, self._client.stdout, self._client.stderr):
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        self._client.wait()


class RefusedFS(RemoteFS):
    """The conversation's machine can't be used (removed, switched off, without a shell): every operation
    refuses with the reason, so a file tool reports it and never touches this computer's disk."""

    def __init__(self, reason: str) -> None:
        self.machine = None
        self.backend = None
        self.reason = reason

    @property
    def label(self) -> str:
        return "unavailable"

    def _run(self, command: str, data: bytes | None = None,
             timeout: float = 60.0) -> tuple[int, bytes, bytes]:
        raise ConnectionError(self.reason)

    def _feed(self, command: str) -> subprocess.Popen:
        raise ConnectionError(self.reason)


def remote_fs() -> Optional[RemoteFS]:
    """The remote filesystem the current tool call must use, or None when
    file tools act on this computer's disk (its own shell, or a shell
    that mounts the working directories). A conversation whose machine
    can't be used gets a :class:`RefusedFS`: None would mean this computer."""
    try:
        machine = current_environment()
    except MachineError as exc:
        return RefusedFS(Both.of(exc))
    return RemoteFS(machine) if machine.remote_files else None


def remote_workdir(machine: Machine) -> Optional[str]:
    """Absolute folder on ``machine`` where choosing a project folder there starts.

    ``~`` and an empty setting resolve through the machine's shell once per
    process. Returns None when the machine can't be reached.
    """
    wanted = machine.connection.get("workdir") or "~"
    # The whole connection is in the key: an edited target is another folder, though the id stays.
    key = (machine.id, json.dumps(machine.connection.raw(), sort_keys=True, default=str))
    with _workdirs_lock:
        cached = _workdirs.get(key)
    if cached:
        return cached
    if wanted.startswith("/"):
        resolved = wanted
    else:
        from openprogram.host.backend import backend_for
        result = backend_for(machine).run("pwd", timeout=20)
        line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
        if result.exit_code != 0 or not line.startswith("/"):
            return None
        resolved = line
    with _workdirs_lock:
        _bounded_set(_workdirs, key, resolved)
    return resolved


# ---- undo ----------------------------------------------------------------------


def file_uri(machine: Machine, path: str) -> str:
    """How the undo record of a turn names the file at the absolute ``path`` on ``machine``."""
    return f"machine://{machine.id}{path}"


def _named(uri: str) -> tuple[RemoteFS, str]:
    machine_id, _, path = uri.removeprefix("machine://").partition("/")
    machine = get_environment(machine_id)
    if machine is None or not machine.remote_files:
        raise ConnectionError(Both(f"machine {machine_id!r} is not there or runs no commands",
                                   f"机器 {machine_id!r} 不存在，或不能运行命令"))
    return RemoteFS(machine), f"/{path}"


def checkpoint_inspect(uri: str) -> dict:
    """The present state of a recorded file, as ``CheckpointStore`` compares it."""
    fs, path = _named(uri)
    try:
        data = fs.read_bytes(path)
    except FileNotFoundError:
        return {"kind": "mesh_absent"}
    except OSError:
        return {"kind": "unavailable"}
    return {"kind": "mesh_file", "digest": f"sha256:{hashlib.sha256(data).hexdigest()}", "size": len(data),
            "raw_bytes": data}


def checkpoint_apply(uri: str, payload: bytes | None, mode: str = "") -> None:
    """Put a recorded file back as it was: its bytes, or None for a file that was not there."""
    fs, path = _named(uri)
    if payload is None:
        fs.delete(path)
    else:
        fs.write_bytes(path, payload, mode)


# ---- folders, for choosing a project's -------------------------------------

#: Most subfolders one listing returns; a folder with more is listed in part.
MAX_FOLDERS = 2000


def own_path(machine: Machine, path: str) -> str:
    """``path`` as ``machine`` names it: a WSL distribution also takes one spelled the Windows way."""
    if machine.method != "wsl":
        return path
    from openprogram.host.backend.wsl import path_there
    return path_there(str(machine.connection.get("distro")), path) or path


def _cd(path: str) -> str:
    """A ``cd`` to ``path``: ``~`` and ``~/…`` expand on the machine, anything else is quoted."""
    if not path or path == "~":
        return "cd"
    if path.startswith("~/"):
        return f"cd ~/{_q(path[2:])}"
    return f"cd -- {_q(path)}"


def resolve_folder(machine: Machine, path: str) -> Optional[str]:
    """The absolute, symlink-free path of a folder on ``machine``, or None when it is not a folder there.

    Raises ConnectionError when the machine cannot be reached.
    """
    code, out, _ = RemoteFS(machine).shell(f"{_cd(own_path(machine, path.strip()))} && pwd -P", timeout=30)
    line = out.strip().splitlines()[-1] if out.strip() else ""
    return line if code == 0 and line.startswith("/") else None


def list_folders(machine: Machine, path: str = "") -> tuple[Optional[str], list[str]]:
    """``(folder, subfolders)`` on ``machine``: the folder resolved and its subfolders' names, sorted.

    An empty ``path`` starts where :func:`remote_workdir` says. The folder is
    None when ``path`` is not a folder there. Raises ConnectionError when the
    machine cannot be reached.
    """
    start = own_path(machine, path.strip()) or remote_workdir(machine) or "~"
    code, out, _ = RemoteFS(machine).shell(
        f"{_cd(start)} && pwd -P && find . -mindepth 1 -maxdepth 1 -type d -print 2>/dev/null "
        f"| head -n {MAX_FOLDERS}", timeout=30)
    lines = out.splitlines()
    if code != 0 or not lines or not lines[0].startswith("/"):
        return None, []
    names = sorted((line[2:] for line in lines[1:] if line.startswith("./") and line[2:]),
                   key=lambda name: (name.startswith("."), name.lower()))
    return lines[0], names


# ---- read-before-edit tracking -------------------------------------------


def _seen_key(machine: Machine, path: str) -> tuple[str, str, str]:
    from openprogram.state.facts.execution import current_session_id
    return current_session_id() or "", machine.id, path


def _machine_key(machine: Machine) -> str:
    return f"machine:{machine.id}"


def mark_seen(machine: Machine, path: str, data: bytes) -> None:
    """Record what was read on the machine. Inside a turn the record
    goes on the branch's history, as a local read's does
    (``read_tracking.record_baseline``); outside one only this process
    remembers it."""
    from openprogram.state.store.snapshot.read_tracking import record_read
    record_read(functools.partial(_remember, machine, path, hashlib.sha256(data).hexdigest(), len(data)))


def _remember(machine: Machine, path: str, digest: str, size: int) -> None:
    with _seen_lock:
        _bounded_set(_seen, _seen_key(machine, path), digest)
    from openprogram.state.facts.execution import current_session_id
    from openprogram.state.store.snapshot.read_tracking import record_baseline
    session_id = current_session_id()
    if session_id:
        record_baseline(session_id, _machine_key(machine), path, digest, size)


def check_fresh(machine: Machine, path: str, data: bytes) -> str:
    from openprogram.state.facts.execution import current_session_id
    from openprogram.state.store.snapshot.read_tracking import branch_baseline
    session_id = current_session_id()
    tracked, entry = branch_baseline(session_id, _machine_key(machine), path) if session_id else (False, None)
    if tracked:
        known = entry.get("hash") if entry is not None else None
    else:
        with _seen_lock:
            known = _seen.get(_seen_key(machine, path))
    if known is None:
        return NEVER_READ
    return FRESH if known == hashlib.sha256(data).hexdigest() else STALE


def stale_message(path: str, state: str) -> str:
    if state == NEVER_READ:
        return (f"Error: read {path} before changing it, so edits are made "
                "against its current content.")
    return (f"Error: {path} changed on its machine since it was last read. "
            "Read it again before changing it.")


__all__ = [
    "ABSENT",
    "ChangedThere",
    "Incoming",
    "Outgoing",
    "TooLarge",
    "checkpoint_apply",
    "checkpoint_inspect",
    "file_uri",
    "FRESH",
    "MAX_READ_BYTES",
    "NEVER_READ",
    "RemoteFS",
    "RemoteStat",
    "STALE",
    "check_fresh",
    "list_folders",
    "mark_seen",
    "own_path",
    "remote_fs",
    "remote_workdir",
    "resolve_folder",
    "stale_message",
]
