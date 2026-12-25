"""Raw bytes to and from a command on a paired computer, in pieces that its ``exec`` route carries.

A command goes there as text, one argument of ``/bin/sh``, and Linux takes no argument of more than 131,072
bytes. Of what it prints, the computer sends back the first 131,072 bytes, as text, and says nothing of the
rest. So bytes travel as base64: longer input is first written to a folder there, one command for each piece,
and longer output stays in a file there and is read on. Every answer states the length of the whole output,
so one that was cut or altered on its way is an error and never the content of a file.
"""
from __future__ import annotations

import base64
import contextlib
import shlex
from typing import Callable

from openprogram.host.backend.base import RunResult

#: In every command sent here; ``operations.mesh.remote_ops`` looks for it too.
MARKER = "__OP_BYTES_B64__:"
#: The bytes one command carries, in either direction. As base64 they leave room for the command.
PIECE = 90_000
#: The longest text of one command.
_MAX_TEXT = 128_000

#: Runs ``$_op_in`` and prints the length of its output, its first piece, and the file that has all of it
#: when there is more.
_ANSWER = (
    '_op_out=$(mktemp) || exit 1; ( eval "$_op_in" ) > "$_op_out"; _op_code=$?; _op_size=$(($(wc -c < "$_op_out"))); '
    f"""printf '%s%s:' '{MARKER}' "$_op_size"; head -c {PIECE} "$_op_out" | base64 | tr -d '\\r\\n'; printf ':'; """
    f'if [ "$_op_size" -gt {PIECE} ]; then printf %s "$_op_out"; else rm -f -- "$_op_out"; fi; exit $_op_code')


class Transfer:
    """One command on a paired computer with raw bytes on its standard input and output.

    It stands for the client that ``Backend.feed`` returns, with the part of ``subprocess.Popen`` that a caller
    of ``feed`` uses. The command starts when its input is complete, in :meth:`communicate`.
    """

    def __init__(self, run: Callable[..., RunResult], command: str, timeout: float = 120.0) -> None:
        self._run, self._command, self._timeout = run, command, timeout
        self._held = bytearray()
        #: The folder there with the pieces of the input that were sent.
        self._folder = ""
        self._sent = 0
        self._error = b""
        self.returncode: int | None = None
        self.stdin = self.stdout = self.stderr = self

    def write(self, data: bytes) -> int:
        """Take the next bytes of the input. ``OSError`` when the computer takes no more; :meth:`communicate` then says why."""
        if self.returncode is not None:
            raise BrokenPipeError("the command has ended")
        self._held += data
        while len(self._held) > PIECE:
            self._send()
        return len(data)

    def close(self) -> None:
        """Nothing is open between two commands."""

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        """Run the command with the input written so far; its output and its error output."""
        if self.returncode is not None:
            return b"", self._error
        shell = f"/bin/sh -c {shlex.quote(self._command)}"
        text = f"{shell} </dev/null"
        if self._held and not self._folder:
            text = f"printf %s {base64.b64encode(self._held).decode('ascii')} | base64 -d | {shell}"
        if self._folder or self._held and len(shlex.quote(text)) + len(_ANSWER) > _MAX_TEXT:
            try:
                while self._held:
                    self._send()
            except OSError:
                return b"", self._error
            folder = shlex.quote(self._folder)
            text = f"cat -- {folder}/* | {shell}; _op_end=$?; rm -rf -- {folder}; exit $_op_end"
        code, size, output, rest, error = self._exchange(text, timeout or self._timeout)
        if code in (-1, 255):
            self._remove_input()
        found = [output]
        left = size - len(output)
        while left > 0:
            last = f"; rm -f -- {shlex.quote(rest)}" if left <= PIECE else ""
            ended, _size, output, _rest, said = self._exchange(
                f"tail -c +{size - left + 1} -- {shlex.quote(rest)} | head -c {PIECE}{last}", self._timeout)
            if ended or len(output) != min(left, PIECE):
                self._call(f"rm -f -- {shlex.quote(rest)}")
                self.returncode, self._error = ended or 1, said or b"the output of the command could not be read whole"
                return b"", self._error
            found.append(output)
            left -= len(output)
        self.returncode, self._error = code, error
        return b"".join(found), error

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.communicate(timeout)
        return self.returncode or 0

    def kill(self) -> None:
        """Give up a command that has not started. What was sent of its input is removed."""
        if self.returncode is None:
            self.returncode = -9
            self._remove_input()

    def _send(self) -> None:
        """Write the next piece of the input to the folder there."""
        if not self._folder:
            # The ``mktemp`` of macOS reads ``TMPDIR`` only from a name that is written out.
            code, output, error = self._call('mktemp -d "${TMPDIR:-/tmp}/op.XXXXXX"')
            if code or not output.strip():
                self._give_up(code or 1, error)
            self._folder = output.decode("utf-8").strip()
        piece = base64.b64encode(self._held[:PIECE]).decode("ascii")
        # Each has a file of its own: one that is sent again over another route is not there twice.
        code, _output, error = self._call(
            f"printf %s {piece} | base64 -d > {shlex.quote(f'{self._folder}/{self._sent:08d}')}")
        if code:
            self._give_up(code, error)
        self._sent += 1
        del self._held[:PIECE]

    def _give_up(self, code: int, error: bytes) -> None:
        self.returncode, self._error = code, error or b"the computer did not take the data"
        self._remove_input()
        raise OSError(self._error.decode("utf-8", "replace"))

    def _remove_input(self) -> None:
        folder, self._folder = self._folder, ""
        self._held.clear()
        if folder:
            with contextlib.suppress(OSError):
                self._call(f"rm -rf -- {shlex.quote(folder)}")

    def _call(self, text: str) -> tuple[int, bytes, bytes]:
        code, _size, output, _rest, error = self._exchange(text, self._timeout)
        return code, output, error

    def _exchange(self, text: str, timeout: float) -> tuple[int, int, bytes, str, bytes]:
        """One command there: its exit code, the length of its output, the first piece of that, the file that has
        all of it when there is more, and its error output. The code is 255 when it did not run, -1 when it ran
        out of time."""
        result = self._run(f"_op_in={shlex.quote(text)}; {_ANSWER}", timeout=timeout)
        said, error = result.stdout or "", (result.stderr or "").encode("utf-8")
        start = said.rfind(MARKER)
        if start < 0:
            code = -1 if result.timed_out or result.exit_code == -1 else 255
            return code, 0, b"", "", error or b"the computer did not run the command"
        try:
            length, encoded, rest = said[start + len(MARKER):].split(":", 2)
            size, piece = int(length), base64.b64decode(encoded, validate=True)
            if len(piece) != min(size, PIECE):
                raise ValueError(length)
        except ValueError:
            return 1, 0, b"", "", b"the answer of the computer was cut or altered on its way"
        return result.exit_code, size, piece, rest.strip(), error


__all__ = ["MARKER", "PIECE", "Transfer"]
