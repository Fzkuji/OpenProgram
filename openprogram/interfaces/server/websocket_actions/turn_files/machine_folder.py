"""The Review of a folder on a machine that keeps its own files (an SSH host, a WSL distribution).

Git runs there and the changed files are read there, each through the
machine's shell. A connection takes time to set up, and Windows' ``ssh`` sets
one up for every command, so the files are read by one command, and so is
what a listing asks Git first (:meth:`MachineFolder.problem`). A diff comes
from the listing that is kept; one command says whether the file still is as
it was listed (:meth:`MachineFolder.now`). What the Review does with the
answers is the same as for a folder on this computer.
"""
from __future__ import annotations

import hashlib
import posixpath
import secrets
import shlex
from pathlib import PurePosixPath
from typing import Any, Iterable

from openprogram.host._platform.git_locks import READ_WITHOUT_LOCKS
from openprogram.host._platform.language import Both

#: A command there has the time a connection takes as well.
_LEAST_SECONDS = 30.0
_READ_SECONDS = 120.0

# One header line for each file named on standard input, then its bytes and a
# line end when it is small enough. $0 is the largest file read, $1 how much is
# read in all; larger files are told apart by a checksum.
_READ_FILES = r"""limit=$0; left=$1; shift
for f; do
  if [ -L "$f" ]; then echo "symlink 0 0 0 0"
  elif [ ! -e "$f" ]; then echo "absent 0 0 0 0"
  elif [ ! -f "$f" ]; then echo "other 0 0 0 0"
  elif ! size=$(wc -c < "$f" 2>/dev/null); then echo "unavailable 0 0 0 0"
  else
    size=$((size)); mode=$(stat -c "%a %Y" -- "$f" 2>/dev/null || stat -f "%Lp %m" -- "$f" || echo "0 0")
    if [ $size -le $limit ] && [ $size -le $left ]; then
      left=$((left - size)); echo "regular $size $mode 0"
      if [ $size -gt 0 ]; then head -c $size < "$f"; fi; echo
    else echo "large $size $mode $(cksum < "$f" | tr " " -)"; fi
  fi
done"""


class MachineFolder(PurePosixPath):
    """An absolute path on the machine of ``fs`` (``host.machines.remote.RemoteFS``)."""

    fs: Any = None
    _answers: dict[tuple[str, ...], bytes] = {}

    @classmethod
    def on(cls, fs: Any, path: str) -> "MachineFolder":
        folder = cls(posixpath.normpath(path))
        folder.fs = fs
        return folder

    def problem(self, asked: Iterable[tuple[str, ...]] = ()) -> tuple[str, str] | None:
        """Why the folder has no Review: the reason the pane gives, and the error.

        ``asked`` are the arguments of git calls that follow: they are answered by the same
        command, each for the first :meth:`git` with these arguments.
        """
        quoted, asked = shlex.quote(str(self)), list(asked)
        code, answers, err = self._together(
            [self._git_line(args) for args in asked], timeout=_READ_SECONDS if asked else _LEAST_SECONDS,
            first=f"[ -d {quoted} ] || exit 3; LC_ALL=C git -C {quoted} rev-parse --git-dir >/dev/null || exit 4")
        if code == 4 and b"dubious ownership" in err:
            return "git_refused", err.decode("utf-8", errors="replace").strip()
        # One that failed is asked again by itself, which says why.
        self._answers = {args: out for args, (failed, out) in zip(asked, answers) if not failed}
        return {3: ("no_folder", "the folder is not on its machine"),
                4: ("no_repository", "workspace is not a Git repository")}.get(code)

    def _git_line(self, args: Iterable[str]) -> str:
        settings = " ".join(f"{name}={shlex.quote(value)}" for name, value in READ_WITHOUT_LOCKS.items())
        return f"{settings} {shlex.join(['git', '-C', str(self), *args])}"

    def _together(self, lines: list[str], *, first: str = ":", data: bytes | None = None, timeout: float,
                  ) -> tuple[int, list[tuple[int, bytes]], bytes]:
        """``lines`` in one command: its exit code, the exit code and the output of each, and the errors.

        ``first`` may end the command. The last line reads ``data``.
        """
        mark = secrets.token_hex(16)
        script = [first]
        for index, line in enumerate(lines):
            script.append(f"( {line}\n)" + ("" if data is not None and index == len(lines) - 1 else " </dev/null")
                          + f"; printf '{mark}%s\\n' $?")
        code, out, err = self.fs.run("\n".join(script), data, timeout)
        answers = []
        while (at := out.find(mark.encode())) >= 0:
            end = out.index(b"\n", at)
            answers.append((int(out[at + len(mark):end]), out[:at]))
            out = out[end + 1:]
        if not code and len(answers) != len(lines):
            raise ConnectionError("the connection ended before every answer was there")
        return code, answers, err

    def git(self, *args: str, timeout: float, input_data: bytes | None = None) -> bytes:
        """What git prints there. ``OSError`` with its error output when it fails."""
        if input_data is None and args in self._answers:
            return self._answers.pop(args)
        # 127 and 255 mean a failed connection to the shell; here they are git's.
        command = f"{self._git_line(args)}\nc=$?; case $c in 127|255) exit 1;; esac; exit $c"
        code, out, err = self.fs.run(command, input_data, max(timeout, _LEAST_SECONDS))
        if code:
            raise OSError(err.decode("utf-8", errors="replace").strip() or f"git exited {code}")
        return out

    def contents(self, rels: list[str], *, largest: int, most: int) -> dict[str, tuple[dict, bytes | None]]:
        """Each file's state and, up to ``largest`` bytes and ``most`` in all, its bytes."""
        if not rels:
            return {}
        code, out, err = self.fs.run(self._contents_line(largest, most), self._names(rels), _READ_SECONDS)
        if code:
            raise OSError(err.decode("utf-8", errors="replace").strip() or "the changed files could not be read")
        return self._read(out, rels)

    def _contents_line(self, largest: int, most: int) -> str:
        return f"cd -- {shlex.quote(str(self))} && xargs -0 sh -c {shlex.quote(_READ_FILES)} {largest} {most}"

    @staticmethod
    def _names(rels: list[str]) -> bytes:
        return b"".join(f"./{rel}".encode("utf-8") + b"\0" for rel in rels)

    def now(self, rel: str, *, largest: int) -> tuple[str, bytes, dict]:
        """The commit checked out, the file's records in the index (``ls-files --stage -z``) and the state of
        the file, up to ``largest`` bytes, by one command."""
        code, answers, err = self._together([
            self._git_line(("rev-parse", "--revs-only", "HEAD")),
            self._git_line(("--literal-pathspecs", "ls-files", "--stage", "-z", "--", rel)),
            self._contents_line(largest, largest),
        ], data=self._names([rel]), timeout=_READ_SECONDS)
        if code or any(failed for failed, _out in answers):
            raise OSError(err.decode("utf-8", errors="replace").strip() or "the file could not be read")
        head, index, content = (out for _code, out in answers)
        return head.decode().strip(), index, self._read(content, [rel])[rel][0]

    @staticmethod
    def _read(out: bytes, rels: list[str]) -> dict[str, tuple[dict, bytes | None]]:
        """What ``_READ_FILES`` printed for ``rels``."""
        found: dict[str, tuple[dict, bytes | None]] = {}
        position = 0
        for rel in rels:
            end = out.find(b"\n", position)
            fields = out[position:end].split() if end >= 0 else []
            if len(fields) != 5:
                raise OSError("the changed files could not be read")
            kind, size, mode, mtime, checksum = (field.decode("ascii", "replace") for field in fields)
            position = end + 1
            if kind not in {"regular", "large"}:
                found[rel] = {"kind": kind}, None
                continue
            state = {"kind": "regular", "size": int(size), "mtime_ns": int(mtime) * 1_000_000_000,
                     "mode": mode.rjust(4, "0")}
            if kind == "large":
                found[rel] = {**state, "digest": f"cksum:{checksum}"}, None
                continue
            content = out[position:position + int(size)]
            position += int(size)
            if len(content) != int(size) or out[position:position + 1] != b"\n":
                raise OSError("a file changed while it was read")
            position += 1
            found[rel] = {**state, "digest": f"sha256:{hashlib.sha256(content).hexdigest()}"}, content
        return found


def project_folder(session_id: str, path: str = "") -> MachineFolder | None:
    """The folder of the conversation's project, or ``path``, on the machine that keeps it; None when
    the project's folder is on this computer."""
    from openprogram.host.machines import MachineError, resolve_for_project
    from openprogram.host.machines.remote import RefusedFS, RemoteFS
    from openprogram.state.store.project.project_store import folder_is_here, project_for_session

    project = project_for_session(session_id)
    if project is None or not project.path or folder_is_here(project):
        return None
    try:
        machine = resolve_for_project(project)
        fs = RemoteFS(machine) if machine.remote_files else RefusedFS(
            Both(f"{machine.name} does not keep the project's files", f"{machine.name} 不保存项目的文件"))
    except MachineError as exc:
        fs = RefusedFS(Both.of(exc))
    return MachineFolder.on(fs, path or project.path)


def name_in_project(uri: str) -> str:
    """The file of an undo record (``machine://<id>/<path>``) as its project names it, else its last name."""
    from openprogram.state.store.project.project_store import list_projects

    machine_id, _, rest = uri.removeprefix("machine://").partition("/")
    path = PurePosixPath("/", rest)
    folders = [PurePosixPath(project.path) for project in list_projects()
               if project.path and str(getattr(project, "machine_id", "") or "") == machine_id]
    inside = [folder for folder in folders if path.is_relative_to(folder)]
    return str(path.relative_to(max(inside, key=lambda folder: len(folder.parts)))) if inside else path.name


__all__ = ["MachineFolder", "name_in_project", "project_folder"]
