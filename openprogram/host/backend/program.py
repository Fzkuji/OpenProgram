"""A program that runs on a machine for a while and talks over its standard input and output.

A third-party agent (Claude Code, ``codex app-server``, an ACP server) reads
JSON lines and writes JSON lines. On a machine reached through ``ssh`` or
``wsl.exe`` the client carries the three streams: it is the process started
here, and what it writes and reads is the program's.

How the program starts there. The client's command is short and always the
same: a POSIX ``sh`` that reads a script of a given length from its standard
input and runs it (``dd bs=1`` takes not one byte more, so what follows is the
program's own input). No argument, path or key is on a command line that
another user of the machine or a Windows quoting rule could see or change. The
script writes the files the program is started with, exports its environment,
and replaces itself with a login shell and then with the program.

How it ends. Closing its standard input ends an agent, and a connection that
breaks closes it. The end of the client does not end the program by itself, and
an agent's own commands can outlive the agent. So each program carries
``OPENPROGRAM_AGENT=<conversation>.<number>.`` in its environment, which its
descendants inherit: :meth:`Program.end` ends every process with that value
(Linux: ``/proc/<pid>/environ``; elsewhere, as on macOS, the program, its
process group and their descendants, by the process id noted in
``~/.cache/openprogram/agents/<conversation>``; the program leads a group of
its own there, so a command is found after the program itself ended). A
conversation whose last program was left behind, by a Worker that was killed or
a connection that broke, has it ended before the next one starts, since an
agent does not open a session that another process holds.
"""
from __future__ import annotations

import itertools
import logging
import re
import secrets
import shlex
import subprocess
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from openprogram.host.backend.base import Backend, spawned_on

_log = logging.getLogger(__name__)

#: What a script exits with when the folder a program starts in is not there.
NO_FOLDER = 96
#: The environment variable that marks a program and everything it starts.
MARK = "OPENPROGRAM_AGENT"
#: How long ending a program on its machine may take.
END_SECONDS = 15.0

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CHAT = re.compile(r"[A-Za-z0-9]+")

#: ``op_end CHAT MARK`` ends every process whose mark starts with MARK: asked first, forced after two
#: seconds. The noted process id counts only while the process has the start time noted with it.
_END = r"""op_agents="$HOME/.cache/openprogram/agents"
op_find() {
  if [ -r /proc/self/environ ]; then
    grep -lsF "OPENPROGRAM_AGENT=$2" /proc/[0-9]*/environ 2>/dev/null | sed 's|^/proc/||;s|/environ$||'
    return
  fi
  [ -r "$op_agents/$1" ] || return
  while read -r op_m op_p op_s; do
    case "$op_m" in "$2"*) ;; *) continue;; esac
    op_now=$(echo $(LC_ALL=C ps -o lstart= -p "$op_p" 2>/dev/null))
    [ -n "$op_s" ] && [ "${op_now:-$op_s}" = "$op_s" ] || continue
    ps -axo pid=,ppid=,pgid= | awk -v root="$op_p" '{ kids[$2] = kids[$2] " " $1 }
      $1 == root || $3 == root { queue[++count] = $1; seen[$1] = 1 }
      END { for (i = 1; i <= count; i++) { print queue[i]; n = split(kids[queue[i]], found, " ")
              for (j = 1; j <= n; j++) if (!seen[found[j]]++) queue[++count] = found[j] } }'
  done < "$op_agents/$1"
}
op_alive() { for op_a in $1; do kill -0 "$op_a" 2>/dev/null && return 0; done; return 1; }
op_end() {
  op_pids=$(op_find "$1" "$2")
  [ -n "$op_pids" ] || return 0
  kill -TERM $op_pids 2>/dev/null
  op_n=0
  while [ $op_n -lt 10 ] && op_alive "$op_pids"; do sleep 0.2; op_n=$((op_n + 1)); done
  op_alive "$op_pids" && kill -KILL $op_pids 2>/dev/null
  op_pids=$(op_find "$1" "$2")
  [ -z "$op_pids" ] || kill -KILL $op_pids 2>/dev/null
}
"""


#: Notes the shell that runs a command, where the machine does not show a process's environment (macOS).
#: Run by a ``sh`` of its own, so ``$PPID`` is that shell. The last 200 commands are kept.
_NOTE = """umask 077; op_f=$HOME/.cache/openprogram/agents/commands; mkdir -p "${op_f%/*}"
{ tail -n 200 "$op_f" 2>/dev/null; echo "$1 $PPID $(echo $(LC_ALL=C ps -o lstart= -p "$PPID"))"; } > "$op_f.$PPID" &&
mv -f "$op_f.$PPID" "$op_f"; :"""


def marked_command(command: str) -> tuple[str, str]:
    """``command`` for the shell of another machine, carrying a mark of its own, and the script that ends
    there what carries it: the end of the client that started a command does not end the command."""
    mark = f"c{secrets.token_hex(8)}."
    return (f"export {MARK}={mark} && {{ [ -r /proc/self/environ ] || sh -c {shlex.quote(_NOTE)} sh {mark}; }} && {command}",
            f"{_END}op_end commands {mark}")


def reading_shell(script: bytes) -> str:
    """The command line of a POSIX ``sh`` that runs exactly ``script`` from its standard input."""
    return f'eval "$(dd bs=1 count={len(script)} 2>/dev/null)"'


@dataclass
class Program:
    """One program on the machine of ``backend``. ``argv[0]`` and ``cwd`` are absolute paths there."""

    backend: Backend
    argv: Sequence[str]
    cwd: str
    env: Mapping[str, str] = field(default_factory=dict)
    #: The ``PATH`` it runs with; "" keeps the login shell's.
    path: str = ""
    #: Files written before it starts, by absolute path, readable by the account alone.
    files: Mapping[str, str] = field(default_factory=dict)
    #: Hosts it reaches without the machine's proxy.
    direct: Sequence[str] = ()
    #: The conversation it runs for: letters and digits. A program of it that was left behind ends first.
    chat: str = "agent"
    mark: str = ""

    def script(self, *, end_left: bool = True) -> str:
        """What runs on the machine, for a POSIX ``sh``. ``end_left``: no other program of the
        conversation runs, so one found there was left behind."""
        if not _CHAT.fullmatch(self.chat):
            raise ValueError(f"{self.chat!r} is not letters and digits")
        lines = [_END]
        if end_left:
            lines.append(f"op_end {self.chat} {self.chat}. </dev/null >/dev/null 2>&1")
        for path, text in self.files.items():
            folder = shlex.quote(path.rsplit("/", 1)[0] or "/")
            lines.append(f"(umask 077; mkdir -p -- {folder} && printf %s {shlex.quote(text)} > {shlex.quote(path)}) || exit 1")
        lines.append(
            '[ -r /proc/self/environ ] || (umask 077; mkdir -p -- "$op_agents" && '
            f'echo "{self.mark} $$ $(echo $(LC_ALL=C ps -o lstart= -p $$))" '
            f'{">" if end_left else ">>"} "$op_agents/{self.chat}")')
        for name, value in {**self.env, MARK: self.mark}.items():
            if not _NAME.fullmatch(name):
                raise ValueError(f"{name!r} is not the name of an environment variable")
            lines.append(f"{name}={shlex.quote(value)}; export {name}")
        body = [f"cd -- {shlex.quote(self.cwd)} 2>/dev/null || "
                f"{{ echo {shlex.quote('The folder ' + self.cwd + ' is not there.')} >&2; exit {NO_FOLDER}; }}"]
        if self.path:
            body.append(f"PATH={shlex.quote(self.path)}; export PATH")
        if self.direct:
            hosts = shlex.quote(",".join(self.direct))
            body.append(f'NO_PROXY="${{NO_PROXY:-$no_proxy}}"; NO_PROXY="${{NO_PROXY:+$NO_PROXY,}}"{hosts}; '
                        'no_proxy="$NO_PROXY"; export NO_PROXY no_proxy')
        # A line that the profile left open ends here, so the program's first line is whole.
        body.append(f"echo; exec {shlex.join(self.argv)}")
        quoted = shlex.quote("\n".join(body))
        # Its process keeps its id and becomes the first of a group, by which ``op_find`` knows what it started.
        lines.append("if ! [ -r /proc/self/environ ] && command -v perl >/dev/null 2>&1; then "
                     f"exec perl -e 'setpgrp(0, 0); exec @ARGV' \"$(command -v bash || command -v sh)\" -lc {quoted}; fi")
        lines.append(f"if command -v bash >/dev/null 2>&1; then exec bash -lc {quoted}; fi\nexec sh -lc {quoted}")
        return "\n".join(lines)

    def popen(self, **options: Any) -> subprocess.Popen:
        """Start it; ``options`` are ``subprocess.Popen``'s. The returned process is the client:
        its three pipes are the program's, and it exits with the program's exit code.

        ``RuntimeError`` when the machine cannot be used now, ``OSError`` when the client does not start.
        """
        with _lock:
            running = _programs.setdefault(self.chat, weakref.WeakSet())
            beside = any(other.poll() is None for other in running)
            # The closing dot keeps the first program's mark from being the start of the twelfth's.
            self.mark = f"{self.chat}.{next(_numbers)}."
        script = self.script(end_left=not beside).encode("utf-8")
        argv, env = self.backend.program_client(reading_shell(script))
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   **({"env": env} if env else {}), **options)
        with _lock:
            running.add(process)
        spawned_on(self.backend.machine_id, process)
        # Past a text layer, which would write each line end as CRLF on Windows.
        stdin = getattr(process.stdin, "buffer", process.stdin)
        try:
            stdin.write(script)
            stdin.flush()
        except OSError:
            pass  # the client ended first; its exit and its error output say why
        return process

    def end(self) -> None:
        """End the program and everything it started, on its machine."""
        if not self.mark:
            return
        code, _out, err = self.backend.run_bytes(f"{_END}op_end {self.chat} {self.mark}", timeout=END_SECONDS)
        if code:
            _log.info("%s not ended on %s: %s", self.argv[0], self.backend.machine_id,
                      err.decode("utf-8", "replace").strip() or f"exit code {code}")


_lock = threading.Lock()
_numbers = itertools.count(1)
#: The clients running now, by conversation.
_programs: dict[str, "weakref.WeakSet[subprocess.Popen]"] = {}


__all__ = ["END_SECONDS", "MARK", "NO_FOLDER", "Program", "marked_command", "reading_shell"]
