"""Recoverable deletion on a machine reached over SSH or in a Docker container.

A deletion there cannot reach this computer's trash, so the trash is kept
where the file was: under ``$HOME/.openprogram/trash`` on an SSH host, and
in a folder of this computer mounted into a Docker container at its own
path, or below ``/mnt/<drive>`` from Windows
(``recoverable_delete.container_trash_dir``), which outlives the container
being recreated. The layout and the manifest are the ones this
computer uses (``<base>/<owner>/<run>/manifest.jsonl`` and ``items/``).

Every command the backend runs while agent work is bound is prefixed with
:func:`prelude`: POSIX shell that installs the shims once per version
(``<base>/.shims/<version>/``: ``remote_delete.sh`` as rm, rmdir, unlink,
find and git, ``sitecustomize.py`` for Python and ``node_preload.cjs`` for
Node), points PATH, PYTHONPATH and NODE_OPTIONS at them, and names the run's
trash. The prelude needs a POSIX login shell (sh, bash, zsh, ksh, dash,
BusyBox ash), ``cat``, ``mv``, ``od`` and ``awk``.

``openprogram trash list --machine`` and ``restore --machine`` read and
restore an SSH host's trash through its backend; a container's trash is on
this computer and lists with the rest, and restores inside the container.
"""
from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import container_path
from openprogram.host.sandbox import recoverable_delete as rd

#: An SSH host's trash, expanded by its shell.
SSH_TRASH_BASE = '"$HOME/.openprogram/trash"'
_SHIM_DIR = Path(__file__).with_name("shims")
_COMMANDS = rd.SHIMMED_COMMANDS
_EOF = "OPENPROGRAM_SHIM_EOF"


@lru_cache(maxsize=1)
def _payload() -> tuple[str, dict[str, str]]:
    files = {
        "bin/delete": (_SHIM_DIR / "remote_delete.sh").read_text(encoding="utf-8"),
        "python/sitecustomize.py": (_SHIM_DIR / "sitecustomize.py").read_text(encoding="utf-8"),
        "node_preload.cjs": (_SHIM_DIR / "node_preload.cjs").read_text(encoding="utf-8"),
    }
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:12]
    return digest, files


def shim_version() -> str:
    return _payload()[0]


def _install(shims: str) -> str:
    """Shell that writes the shims into ``shims`` unless they are there."""
    version, files = _payload()
    lines = [
        f'if [ ! -x {shims}/bin/delete ]; then',
        f'  _op_tmp={shims}.tmp.$$',
        '  mkdir -p "$_op_tmp/bin" "$_op_tmp/python" &&',
    ]
    for name, content in files.items():
        if _EOF in content:
            raise RuntimeError(f"shim {name} contains the heredoc delimiter")
        lines.append(f"  cat > \"$_op_tmp/{name}\" <<'{_EOF}' &&")
        lines.append(content.rstrip("\n"))
        lines.append(_EOF)
    links = " && ".join(f'ln -sf delete "$_op_tmp/bin/{command}"' for command in _COMMANDS)
    lines += [
        f'  chmod 755 "$_op_tmp/bin/delete" && {links} &&',
        f'  {{ mv "$_op_tmp" {shims} 2>/dev/null || rm -rf "$_op_tmp"; }}',
        # Older versions' shims go; a command still running one keeps its open file.
        f'  for _op_old in "${{_op_s%/*}}"/*; do [ "$_op_old" = {shims} ] || rm -rf "$_op_old"; done',
        'fi',
    ]
    return "\n".join(lines)


def prelude(base: str, scope: rd.TrashScope, *, retention_days: float = 0) -> str:
    """POSIX shell run before a command, so its deletions go to ``base``'s trash.

    ``base`` is shell text (quoted, may name ``$HOME``). With
    ``retention_days`` the machine removes its own runs older than that,
    at most once a day.
    """
    owner, run = scope.segments
    shims = '"$_op_s"'
    parts = [
        f"_op_base={base}",
        f'_op_s="$_op_base/.shims/{shim_version()}"',
    ]
    if retention_days > 0:
        days = int(retention_days)
        parts.append(
            'if [ -z "$(find "$_op_base/.pruned" -mtime -1 2>/dev/null)" ]; then '
            'mkdir -p "$_op_base" && touch "$_op_base/.pruned"; '
            f'find "$_op_base" -mindepth 3 -maxdepth 3 -name manifest.jsonl -mtime +{days} 2>/dev/null '
            '| while IFS= read -r _op_m; do rm -rf "${_op_m%/manifest.jsonl}"; done; fi'
        )
    parts += [
        _install(shims),
        f'export OPENPROGRAM_RECOVERABLE_TRASH="$_op_base/{owner}/{run}"',
        'export OPENPROGRAM_DELETE_SHIMS="$_op_s/bin"',
        'export PATH="$_op_s/bin:$PATH"',
        'export PYTHONPATH="$_op_s/python${PYTHONPATH:+:$PYTHONPATH}"',
        'export NODE_OPTIONS="--require=\\"$_op_s/node_preload.cjs\\"${NODE_OPTIONS:+ $NODE_OPTIONS}"',
        'mkdir -p "$OPENPROGRAM_RECOVERABLE_TRASH"',
    ]
    if scope.origin:
        origin = json.dumps(scope.origin, ensure_ascii=True, sort_keys=True)
        parts.append(f'[ -f "$OPENPROGRAM_RECOVERABLE_TRASH/{rd.ORIGIN_FILE}" ] || '
                     f'printf "%s\\n" {shlex.quote(origin)} > "$OPENPROGRAM_RECOVERABLE_TRASH/{rd.ORIGIN_FILE}"')
    parts.append("unset _op_base _op_s _op_tmp _op_old _op_m")
    return "\n".join(parts) + "\n"


def wrap(command: str, base: str, *, origin: dict[str, Any] | None = None) -> str:
    """``command`` with the prelude in front while agent work is bound, else unchanged."""
    scope = rd.current_trash_scope()
    if scope is None:
        return command
    extra = {key: value for key, value in (origin or {}).items() if value}
    if extra:
        scope = rd.TrashScope(scope.owner, scope.run, {**scope.origin, **extra})
    from openprogram.host.sandbox.trash_retention import Policy

    return prelude(base, scope, retention_days=Policy.from_settings().max_age_days) + command


# -- listing and restoring through a backend ---------------------------------

def _list_script(base: str) -> str:
    return (
        f"_op_base={base}\n"
        'for _op_m in "$_op_base"/*/*/manifest.jsonl; do\n'
        '  [ -f "$_op_m" ] || continue\n'
        '  _op_r=${_op_m%/manifest.jsonl}\n'
        '  printf "@@run %s\\n" "$_op_r"\n'
        '  [ -f "$_op_r/origin.json" ] && { printf "@@origin "; cat "$_op_r/origin.json"; printf "\\n"; }\n'
        '  cat "$_op_m"; printf "\\n"\n'
        '  for _op_i in "$_op_r"/items/*; do\n'
        '    { [ -e "$_op_i" ] || [ -L "$_op_i" ]; } || continue\n'
        '    _op_n=${_op_i##*/}; printf "@@item %s\\n" "${_op_n%%-*}"\n'
        '  done\n'
        'done\n'
    )


def _parse_listing(output: str, where: str) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for line in output.splitlines():
        if line.startswith("@@run "):
            runs.append({"root": line[6:], "origin": {}, "entries": {}, "items": set()})
        elif not runs:
            continue
        elif line.startswith("@@origin "):
            try:
                runs[-1]["origin"] = json.loads(line[9:])
            except ValueError:
                pass
        elif line.startswith("@@item "):
            runs[-1]["items"].add(line[7:])
        elif line.strip():
            try:
                entry = json.loads(line, strict=False)
            except ValueError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                runs[-1]["entries"][entry["id"]] = entry
    records = []
    for run in runs:
        root = run["root"].rstrip("/")
        owner, _, name = root.rpartition("/")
        for entry in run["entries"].values():
            records.append({
                **entry,
                "status": rd.entry_status(entry, lambda _path, e=entry, kept=run["items"]: e["id"] in kept),
                "session": owner.rpartition("/")[2],
                "turn": name,
                "origin": run["origin"],
                "where": where,
                "run_root": root,
            })
    return rd.newest_first(records)


def list_on_machine(backend: Any, *, where: str, base: str = SSH_TRASH_BASE,
                    timeout: float = 60.0) -> list[dict[str, Any]]:
    """The deletions kept in a machine's own trash, read through its backend."""
    # In ``sh``: a login shell that is zsh ends at a pattern that matches no file, and an empty trash has none.
    result = backend.run(f"exec sh -c {shlex.quote(_list_script(base))}", timeout=timeout)
    if result.exit_code != 0:
        raise OSError(result.stderr.strip() or f"listing the trash exited {result.exit_code}")
    return _parse_listing(result.stdout, where)


def _restore_script(record: dict[str, Any]) -> str:
    source = shlex.quote(str(record["trash_path"]))
    destination = shlex.quote(str(record["original_path"]))
    manifest = shlex.quote(f"{record['run_root']}/manifest.jsonl")
    entry = {key: value for key, value in record.items()
             if key not in {"status", "session", "turn", "origin", "where", "run_root"}}
    line = json.dumps({**entry, "restore_status": "complete", "restored_at": time.time()},
                      ensure_ascii=True, separators=(",", ":"))
    return (
        f"if [ -e {destination} ] || [ -L {destination} ]; then echo 'exists' >&2; exit 17; fi\n"
        f"if [ ! -e {source} ] && [ ! -L {source} ]; then echo 'missing' >&2; exit 2; fi\n"
        f'mkdir -p "$(dirname {destination})" && mv -- {source} {destination} && '
        f"printf '%s\\n' {shlex.quote(line)} >> {manifest}\n"
    )


def _raise_for(code: int, stderr: str, record: dict[str, Any]) -> None:
    import errno
    import os

    if code == 17:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(record["original_path"]))
    if code == 2:
        raise FileNotFoundError(errno.ENOENT, "trash item is no longer available", str(record["trash_path"]))
    raise OSError(stderr.strip() or f"restore exited {code}")


def _pick(records: list[dict[str, Any]], entry_id: str) -> dict[str, Any]:
    matches = [record for record in records if record["id"] == entry_id]
    if not matches:
        raise KeyError(entry_id)
    if len(matches) > 1:
        raise RuntimeError(f"duplicate trash entry id: {entry_id}")
    return matches[0]


def restore_on_machine(backend: Any, entry_id: str, *, where: str,
                       base: str = SSH_TRASH_BASE, timeout: float = 120.0) -> str:
    """Restore one deletion on the machine it was made on; returns its path there."""
    record = _pick(list_on_machine(backend, where=where, base=base), entry_id)
    result = backend.run(_restore_script(record), timeout=timeout)
    if result.exit_code != 0:
        _raise_for(result.exit_code, result.stderr, record)
    return str(record["original_path"])


def restore_in_container(container: str, root: Path, entry: dict[str, Any]) -> str:
    """Restore a container's deletion inside the container, started if stopped.

    Its path may exist only in the container; files in the folders mounted
    from this computer come back there too.
    """
    record = {**entry, "trash_path": container_path(str(entry["trash_path"])), "run_root": container_path(str(root))}

    def docker(*argv: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
        from openprogram.host._platform.process_ownership import no_window_creation_flags
        try:
            return subprocess.run(
                ["docker", *argv],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=no_window_creation_flags(),
            )
        except FileNotFoundError as exc:
            raise OSError("docker CLI not on PATH; it is needed to restore inside the container") from exc

    running = docker("inspect", "-f", "{{.State.Running}}", container, timeout=30)
    if running.returncode != 0:
        raise OSError(f"container {container} no longer exists; the deleted item is kept at "
                      f"{entry.get('trash_path')} on this computer")
    if running.stdout.strip() != "true":
        started = docker("start", container)
        if started.returncode != 0:
            raise OSError(f"docker start {container} failed: {started.stderr.strip()}")
    done = docker("exec", "-i", container, "sh", "-c", _restore_script(record))
    if done.returncode != 0:
        _raise_for(done.returncode, done.stderr, record)
    return str(entry["original_path"])


__all__ = [
    "SSH_TRASH_BASE",
    "list_on_machine",
    "prelude",
    "restore_in_container",
    "restore_on_machine",
    "shim_version",
    "wrap",
]
