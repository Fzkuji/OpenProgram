"""A skill's files on the machine a conversation works on.

A skill lies on this computer. The commands of a conversation on another
machine (an SSH host, a WSL distribution, a container) run there, so the
skill's scripts are copied there when the skill is loaded: into
``~/.cache/openprogram/skills/<name>-<digest>``, once for each version of the
files. The folder can be deleted at any time; the next load writes it again.
"""
from __future__ import annotations

import base64
import hashlib
import io
from pathlib import Path
import re
import shlex
import subprocess
import tarfile

from openprogram.host._platform.filesystem import deep_directory

MAX_BYTES = 8 * 1024 * 1024
#: A paired computer takes a command and its data in one argument.
_MAX_ARGUMENT = 90_000
_TIMEOUT_S = 60.0


def _packed(root: Path, files: list[str]) -> tuple[bytes, str]:
    """A tar.gz of the files, and the digest of their names and content. Hidden files stay here."""
    out, digest, total = io.BytesIO(), hashlib.sha256(), 0
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name in ["SKILL.md", *files]:
            if any(part.startswith(".") for part in name.split("/")):
                continue
            data = (root / name).read_bytes()
            total += len(data)
            if total > MAX_BYTES:
                raise ValueError(f"they are larger than {MAX_BYTES // 1024 // 1024} MiB")
            digest.update(f"{name}\0{len(data)}\0".encode())
            digest.update(data)
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o755 if data.startswith(b"#!") else 0o644
            archive.addfile(entry, io.BytesIO(data))
    return out.getvalue(), digest.hexdigest()[:12]


def _run(backend, command: str, data: bytes | None = None) -> tuple[int, str, str]:
    """One command on the machine, with bytes on its standard input."""
    if hasattr(backend, "run_bytes"):
        if data and not getattr(backend, "spawns", True) and len(data) > _MAX_ARGUMENT:
            raise ValueError("they are too large to send to this machine")
        code, out, err = backend.run_bytes(command, data=data, timeout=_TIMEOUT_S)
        return code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    if data is None:
        result = backend.run(command, timeout=_TIMEOUT_S)
        return result.exit_code, result.stdout, result.stderr
    process = backend.spawn(command.replace("tar -xzf -", "base64 -d | tar -xzf -"))
    try:
        out, _ = process.communicate(base64.b64encode(data).decode("ascii"), timeout=_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    return process.returncode, out or "", ""


def directory(name: str, base: str, files: list[str]) -> tuple[str, str]:
    """``(directory, note)``: where the skill's files are for this conversation's commands, and what to know about it."""
    from openprogram.host.machines import MachineError, current_environment, get_active_backend

    try:
        machine = current_environment()
    except MachineError:
        return base, ""  # every tool of the conversation says why its machine cannot be used
    if not machine.remote_shell or not files:
        return base, ""
    where = f"machine {machine.id}"
    try:
        data, digest = _packed(deep_directory(base), files)
        folder = f'"${{XDG_CACHE_HOME:-$HOME/.cache}}/openprogram/skills/"{shlex.quote(re.sub(r"[^A-Za-z0-9_.-]+", "-", name) + "-" + digest)}'
        backend = get_active_backend()
        # The mark is written last, so files that arrived in part are sent again.
        answer = 'printf "%s\\n" "$d"; command -v python3 || true'
        code, out, err = _run(backend, f'd={folder}; if [ -f "$d/.complete" ]; then {answer}; else echo missing; fi')
        if code == 0 and out.strip() == "missing":
            code, out, err = _run(backend, f'd={folder}; mkdir -p "$d" && tar -xzf - -C "$d" && : > "$d/.complete" && {{ {answer}; }}', data)
        lines = out.split("\n")
        found = next((number for number, line in enumerate(lines) if line.startswith("/") and digest in line), None)
        if code != 0 or found is None:
            raise OSError((err or out).strip().rpartition("\n")[2][:300] or f"the command ended with {code}")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return base, (f"The files of this skill are on this computer only; they could not be copied to {where}: {exc}. "
                      "Do the work there with what that machine has.")
    note = f"The files of this skill were copied to {where}; the directory is there."
    if not any(line.strip() for line in lines[found + 1:]) and any(file.endswith(".py") for file in files):
        note += " python3 was not found there, and the scripts need it."
    return lines[found].strip(), note


__all__ = ["directory"]
