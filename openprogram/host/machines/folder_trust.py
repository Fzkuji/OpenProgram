"""The review of a folder on another machine, for an outside agent that works there.

An agent on an SSH host or in a WSL distribution reads the files of its folder
as it does on this computer (``state.store.project.folder_trust``). One shell
command through the machine's connection finds them and sends their text; the
answers are kept on this computer, by the machine and the folder. Scripts and
imports that they name are fetched with a second command, and from the next
review on with the first one.

OpenProgram's own loop reads no such file there, so without an outside agent
nothing is looked for and the review says only what the person answered.
Nothing is written on the machine. ``ConnectionError`` says that it cannot be
reached: what is there is not known then, and the agent does not start.
"""
from __future__ import annotations

import hashlib
import secrets
import shlex
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Mapping, Optional

from openprogram.host.machines.remote import connection_mark
from openprogram.state.store.project import folder_look, folder_trust, named_files
from openprogram.state.store.project.steering_places import (
    INSTALLED, INSTRUCTIONS, OWN_PLACES, engine_below, engine_places, named,
)

if TYPE_CHECKING:
    from openprogram.host.machines import Machine

#: The longest a look may take, and the search through all folders there.
SECONDS = 40.0
SEARCH_SECONDS = 3
#: How long what was found is used within one turn, whose steps ask one after another.
FRESH_SECONDS = 10.0
#: A longer file is known by the sum that the machine computes, and shown in part.
MAX_BYTES = 256 * 1024
MAX_FILES = 400
_MAX_NAMES = 2000

#: ``limit N COMMAND`` ends it after N seconds, where a program for that is there.
_LIMIT = """limit() { op_n=$1; shift; if command -v timeout >/dev/null 2>&1; then timeout "$op_n" "$@"
elif command -v perl >/dev/null 2>&1; then perl -e 'alarm shift; exec @ARGV' "$op_n" "$@"; else "$@"; fi; }
"""
#: ``send FILE`` prints a line with its size, its sum where it is long, and its path, then its text and the mark ``$end``.
_SEND = """op_count=0
send() {
  [ -f "$1" ] && [ -r "$1" ] && [ $op_count -lt """ + str(MAX_FILES) + """ ] || return 0
  op_count=$((op_count + 1)); op_size=$(($(wc -c < "$1"))); op_is=
  [ $op_size -le """ + str(MAX_BYTES) + """ ] || op_is=$(op_sum "$1")
  printf 'file:%s:%s:%s\\n' "$op_size" "$op_is" "$1"; head -c """ + str(MAX_BYTES) + """ < "$1"; printf '\\n%s\\n' "$end"
}
"""
#: Goes to the folder ``$1`` and says it, the home folder, the top of the checkout and its main one.
_PLACE = r"""cd -- "$1" 2>/dev/null || exit 21
here=$(pwd -P); home=$(cd 2>/dev/null && pwd -P); top=; at=$here
while [ "$at" != / ] && [ "$at" != "$home" ]; do
  case $home/ in "$at"/*) break;; esac
  [ -e "$at/.git" ] && { top=$at; break; }
  at=${at%/*}; at=${at:-/}
done
top=${top:-$here}; main=$top
if [ -f "$top/.git" ]; then
  op_g=$(sed -n '1s/^gitdir: *//p' "$top/.git"); case $op_g in /*) ;; *) op_g=$top/$op_g;; esac
  op_g=$(cd -- "$op_g" 2>/dev/null && pwd -P)
  case $op_g in */.git/worktrees/*)
    op_b=$(head -n 1 "$op_g/gitdir" 2>/dev/null); case $op_b in /*) ;; *) op_b=$op_g/$op_b;; esac
    [ "$(cd -- "${op_b%/.git}" 2>/dev/null && pwd -P)" = "$top" ] && main=${op_g%/.git/worktrees/*};;
  esac
fi
printf 'here:%s\nhome:%s\ntop:%s\nmain:%s\n' "$here" "$home" "$top" "$main"
IFS='
'
set -f
"""
#: The files whose paths below the top folder come on the standard input.
_NAMED = r"""cd -- "$top" || exit 21
while IFS= read -r op_p; do
  [ -f "$op_p" ] || continue
  case $(cd -- "$(dirname -- "$op_p")" 2>/dev/null && pwd -P)/ in "$top"/*) send "$op_p";; esac
done
"""


@dataclass
class _There:
    """What a look found; paths are below ``top``."""

    here: str = ""
    home: str = ""
    top: str = ""
    main: str = ""
    files: dict[str, folder_trust.Text] = field(default_factory=dict)
    #: The steering files, in the order they were found, with their kind.
    listed: list[tuple[str, str]] = field(default_factory=list)
    #: Folders of installed packages.
    packages: list[str] = field(default_factory=list)
    cut: bool = False
    #: Names that were looked for.
    asked: set[str] = field(default_factory=set)


def _or(tests: list[str]) -> str:
    return "\\( " + " -o ".join(tests) + " \\)"


def _search(engine: str) -> str:
    """The commands that send the files of the places, and those of the folders below."""
    below, packages = engine_below(engine), _or([f"-name {name}" for name in sorted(INSTALLED)])

    def places(some: Any) -> str:
        lines = []
        for place, suffix, _kind, deep in some:
            if not suffix:
                lines.append(f"send \"$d\"/{shlex.quote(place)}")
                continue
            name = shlex.quote(f"*{suffix}" if suffix.startswith(".") else suffix)
            lines.append(
                f"[ -d \"$d\"/{shlex.quote(place)} ] && for f in $(limit 5 find -L \"$d\"/{shlex.quote(place)} -maxdepth {8 if deep else 1} "
                f"-name .git -prune -o -name node_modules -prune -o -type f -iname {name} -print 2>/dev/null | head -n 200); do send \"$f\"; done")
        return "\n".join(lines)

    common = [*((name, "", "", False) for name in INSTRUCTIONS), *OWN_PLACES[1:3], *engine_places(engine)]
    names = [f"-iname {shlex.quote(name)}" for name in below.names]
    names += [f"-path {shlex.quote(f'*/{place}/*')} -iname {shlex.quote(f'*{suffix}' if suffix.startswith('.') else suffix)}"
              for place, suffix, _kind, _deep in below.places if suffix]
    names += [f"-path {shlex.quote(f'*/{place}')}" for place, suffix, _kind, _deep in below.places if not suffix]
    # Words end with a line here (``_PLACE``), as a path can hold a space.
    lines = ['op_all=; d=$here; while :; do op_all="$d\n$op_all"; [ "$d" = "$top" ] && break; d=${d%/*}; done',
             "for d in $op_all; do", places(common), "done"]
    if below.names or below.places:
        lines += [
            f'found=$({{ limit {SEARCH_SECONDS} find "$here" -name .git -prune -o -type d {packages} -prune -print -o -type f '
            f'{_or(names)} -print 2>/dev/null; echo "end:$?"; }} | head -n {MAX_FILES})',
            'for f in $found; do if [ -d "$f" ]; then printf \'package:%s\\n\' "$f"',
            # Claude Code leaves these out; another agent reads them, most of them near the top.
            "" if engine == "claude-code-harness" else
            f'for f in $(limit 1 find "$f" -maxdepth 3 -type f {_or(names)} -print 2>/dev/null | head -n 200); do send "$f"; done',
            'elif [ -f "$f" ]; then send "$f"; fi; done',
            # Ended by the limit, or by ``head`` after the last line it takes.
            'case "\n$found" in *"\nend:0"|*"\nend:1") ;; *) echo cut:;; esac']
    return "\n".join(line for line in lines if line) + "\n"


def _parsed(out: bytes, end: str, there: _There, kinds: Any = None) -> None:
    at = 0
    while at < len(out):
        line, _, _rest = out[at:].partition(b"\n")
        at += len(line) + 1
        key, _, value = line.decode("utf-8", "surrogateescape").partition(":")
        if key in ("here", "home", "top", "main"):
            setattr(there, key, value)
        elif key == "package":
            there.packages.append(value)
        elif key == "cut":
            there.cut = True
        elif key == "file":
            size, _, value = value.partition(":")
            total, _, path = value.partition(":")
            stop = out.find(f"\n{end}\n".encode(), at)
            data = out[at:stop if stop >= 0 else len(out)]
            at += len(data) + len(end) + 2
            if len(data) < int(size):
                sha = total or hashlib.sha256(f"{size}\n".encode() + data).hexdigest()
            else:
                sha = folder_trust.digest(data)
            named_here = not path.startswith("/")
            path = path[len(there.top) + 1:] if path.startswith(f"{there.top}/") else path.removeprefix("./")
            if path not in there.files:
                there.files[path] = folder_trust.Text(sha, data, max(int(size), len(data)))
                if kinds is not None and not named_here:
                    there.listed.append((path, kinds(path)))


def _kind_of(engine: str):
    below = engine_below(engine)
    places = (*OWN_PLACES[1:3], *engine_places(engine), *below.places)

    def kind(path: str) -> str:
        name = path.rsplit("/", 1)[-1]
        for place, suffix, what, _deep in places:
            if f"/{place}/" in f"/{path}" and named(name, suffix) if suffix else f"/{path}".endswith(f"/{place}"):
                return what
        return "instructions"
    return kind


_kept: dict[tuple[str, str, str, str], tuple[float, _There]] = {}
_lock = threading.Lock()


def _look(machine: "Machine", folder: str, engine: str, older: float, computer: str) -> _There:
    from openprogram.host.machines.remote import _SUM, RemoteFS

    key = (machine.id, computer, folder, engine)
    with _lock:
        held = _kept.get(key)
    if held is not None and time.monotonic() - held[0] < older:
        return held[1]
    end = f"end-{secrets.token_hex(16)}"
    fs, begin = RemoteFS(machine), f"end={end}\n{_SUM}\n{_LIMIT}{_SEND}set -- {shlex.quote(folder)}\n{_PLACE}"

    def run(command: str, names: Iterable[str]) -> bytes:
        code, out, err = fs.run(command, "".join(f"{name}\n" for name in names).encode("utf-8", "surrogateescape"), SECONDS)
        if code == 21:
            return b""
        if code:
            raise ConnectionError(err.decode("utf-8", "replace").strip() or f"the look ended with exit code {code}")
        return out

    there = _There(asked=set(held[1].asked) if held is not None else set())
    _parsed(run(begin + _search(engine) + _NAMED, there.asked), end, there, _kind_of(engine))
    for _round in range(named_files.IMPORT_DEPTH + 1):
        wanted = [name for name in dict.fromkeys(_names(there, engine)) if name not in there.asked and name not in there.files]
        if not there.top or not wanted:
            break
        there.asked.update(wanted[:_MAX_NAMES])
        _parsed(run(begin + _NAMED, wanted[:_MAX_NAMES]), end, there)
    there.asked.intersection_update(_names(there, engine))
    with _lock:
        _kept[key] = (time.monotonic(), there)
        while len(_kept) > 64:
            del _kept[next(iter(_kept))]
    return there


def _find(there: _There, engine: str, path: str, kind: str) -> list[named_files.Named]:
    here = there.here[len(there.top) + 1:]
    return named_files.find(path, kind, there.files[path].words, top=there.top, here=here, imports=engine != "codex-harness")


def _names(there: _There, engine: str) -> Iterator[str]:
    """Every file that may be named by one that was found."""
    texts = [(path, kind, 0) for path, kind in there.listed]
    seen = {path for path, _kind, _depth in texts}
    for path, kind, depth in texts:
        for item in _find(there, engine, path, kind):
            for name in item.paths:
                if "\n" in name:
                    continue
                yield name
                if item.text and name in there.files and name not in seen and depth < named_files.IMPORT_DEPTH:
                    seen.add(name)
                    texts.append((name, "instructions", depth + 1))


def place_of(project: Any) -> Optional[tuple["Machine", str]]:
    """The machine and the folder there of a project that is not on this computer; ``None`` for another project, and
    for one whose machine was removed or switched off: no agent works there."""
    from openprogram.host.machines import MachineError, resolve_for_project
    from openprogram.state.store.project.project_store import folder_is_here

    if project is None or not project.path or folder_is_here(project):
        return None
    try:
        machine = resolve_for_project(project)
    except MachineError:
        return None
    return (machine, project.path) if machine.remote_files else None


def review(machine: "Machine", folder: str, engine: str = "", *, older: float = 0.0) -> folder_trust.Review:
    """:func:`folder_trust.review` for ``folder`` on ``machine``, with a look that is at most ``older`` seconds old."""
    computer = connection_mark(machine)
    if not folder_trust.asks():
        return folder_trust.Review(folder, "all", "setting", computer=machine.name)
    at, record = folder_trust.record_there(machine.id, folder, computer)
    if not engine or (record or {}).get("state") == "all":
        return _answered(at or folder, record, machine, engine)
    there = _look(machine, folder, engine, older, computer)
    if not there.top or there.here == there.home:
        return _answered(folder, {"state": "all", "by": "person"} if there.top else None, machine, engine)
    # The checkout can be a worktree, or the folder a link: its record is that of the main checkout.
    above, found = folder_trust.record_there(machine.id, there.main, computer)
    at, record = (above, found) if found is not None else (at, record)
    base = at if record is not None and PurePosixPath(there.main).is_relative_to(at) else there.main
    state = str((record or {}).get("state") or "ask")
    if state == "all":
        return _answered(base, record, machine, engine)
    prefix = there.main[len(base):].strip("/")

    def row(path: str, kind: str) -> folder_trust.Row:
        return f"{prefix}/{path}" if prefix else path, kind, there.files[path], path

    def names(of: folder_trust.Row) -> Iterator[folder_trust.Row]:
        _relative, kind, _there, path = of
        for item in _find(there, engine, path, kind):
            for name in item.paths:
                if name in there.files:
                    yield row(name, "instructions" if item.text else "script")

    pending, declined = folder_trust.sort_out(
        (row(path, kind) for path, kind in there.listed), names, record if state == "ask" else None)
    if state == "off":
        pending, declined = [], pending
    asked = {item.path for item in (*pending, *declined)}
    claude, here = engine == "claude-code-harness", PurePosixPath(there.here)
    look = folder_look.Look(packages=[PurePosixPath(path) for path in there.packages], cut={here: 0} if there.cut else {})
    below = there.here[len(there.top) + 1:]
    found = folder_trust.Review(
        base, state, str((record or {}).get("by") or ""), tuple(pending),
        tuple(sorted(name for name in (record or {}).get("files") or {} if name not in asked)), tuple(declined), engine,
        partial=there.cut or bool(there.packages) and not claude, computer=machine.name,
        here="/".join(part for part in (prefix, below) if part))
    return replace(found, leave_out=(folder_look.everything(PurePosixPath(there.top)),) if found.for_engine() else
                   folder_look.left_out(look, here)) if claude else found


def _answered(folder: str, record: Optional[Mapping[str, Any]], machine: "Machine", engine: str) -> folder_trust.Review:
    kept = record or {}
    return folder_trust.Review(
        folder, str(kept.get("state") or "ask"), str(kept.get("by") or ""), agreed=tuple(sorted(kept.get("files") or {})),
        engine=engine, computer=machine.name)


def decide(machine: "Machine", folder: str, answer: str, files: Mapping[str, str] | None = None,
           declined: Mapping[str, str] | None = None) -> None:
    """:func:`folder_trust.decide` for ``folder`` on ``machine``."""
    computer = connection_mark(machine)
    at, record = folder_trust.record_there(machine.id, folder, computer)
    if record is None or answer != "files":
        with _lock:
            looked = next((key[3] for key in _kept if key[:3] == (machine.id, computer, folder)), "codex-harness")
        there = _look(machine, folder, looked, 600.0, computer)    # it says which folder this is
        if there.top and there.here == there.home:
            raise ValueError("the files of the home folder are the person's own")
        main = there.main or folder
        above, found = folder_trust.record_there(machine.id, main, computer)
        at = above if found is not None and answer == "files" else main
    folder_trust.keep_answer(folder_trust.key_there(machine.id, at), at, answer, files, declined, computer)


__all__ = ["FRESH_SECONDS", "decide", "place_of", "review"]
