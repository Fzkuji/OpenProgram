"""What the discovery tasks share: JSON schema helpers, a run folder, running a command
with a time limit (everything it started is killed on timeout), and running a
generated analysis script under a guard that keeps it inside its own folder. Plain code.
"""

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from openprogram.programs.host_api import ProcessTreeOwner

OUTPUT_CHARS = 20_000       # characters of a command's output kept


def _str(limit: int, least: int = 1) -> dict:
    return {"type": "string", "minLength": least, "maxLength": limit}


def _arr(items: dict, least: int, most: int) -> dict:
    return {"type": "array", "items": items, "minItems": least, "maxItems": most}


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props), "properties": props}


def _prob() -> dict:
    return {"type": "number", "minimum": 0, "maximum": 1}


def out_folder(paper: Path, out_dir: str, default: str) -> Path:
    base = Path(out_dir).expanduser() if out_dir else paper / "drafts" / default
    out = base / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out.mkdir(parents=True, exist_ok=True)
    return out


def shown(path: Path, paper: Path) -> str:
    """A path relative to the repository when it is inside it, else absolute."""
    try:
        return Path(path).resolve().relative_to(paper).as_posix()
    except ValueError:
        return str(path)


def _text(value) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def run(command, cwd: Path, timeout: float, env: dict | None = None, shell: bool = False,
        encoding: str | None = None) -> dict:
    """Run a command; {output (stdout then stderr, the tail kept), code (None on timeout),
    seconds}. On timeout everything the command started is killed, so children do not linger.
    encoding is what the command writes, the system's own by default."""
    start = time.monotonic()
    tree = ProcessTreeOwner()
    proc = tree.popen(command, cwd=cwd, env=env, shell=shell, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, text=True, encoding=encoding, errors="replace")
    try:
        out, err = proc.communicate(timeout=timeout)
        code = proc.returncode
        tree.release()
    except subprocess.TimeoutExpired:
        if not tree.terminate():
            proc.kill()
        out, err = proc.communicate()
        code = None
    output = _text(out) + ("\n" + _text(err) if err else "")
    if len(output) > OUTPUT_CHARS:
        output = "[… cut]\n" + output[-OUTPUT_CHARS:]
    return {"output": output, "stdout": _text(out)[-OUTPUT_CHARS:], "code": code,
            "seconds": round(time.monotonic() - start, 2)}


# The guard an analysis script runs under: an audit hook installed before the script.
# Reads are allowed in the script's folder and where Python and its libraries live;
# writes only in the script's folder; no sockets, no new processes. The hook sees what Python
# audits: native code that a script calls through ctypes is outside its reach.
GUARD = r'''
import os, runpy, sys

def real(path):
    """The resolved path, in one spelling: Windows may answer with a \\\\?\\ prefix and ignores case."""
    path = os.path.realpath(path)
    if os.name == "nt" and path.startswith("\\\\?\\"):
        path = "\\\\" + path[8:] if path[4:8].upper() == "UNC\\" else path[4:]
    return os.path.normcase(path)

HERE = real(os.getcwd())
SYSTEM = ("/usr", "/System", "/Library/Frameworks", "/dev", "/proc", "/sys", "/etc", "/private/etc",
          "/private/var/db/timezone", "/opt/homebrew/Cellar", "/opt/homebrew/opt", "/opt/homebrew/lib")
PYTHON = [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
PYTHON += [p for p in sys.path if p and os.path.isdir(p) and real(p) != HERE]
ROOTS = tuple({real(p) for p in PYTHON} | {real(p) for p in SYSTEM if os.path.exists(p)})
# The same folders as they are named: a file of a library may resolve to a place outside its
# folder, as in the private AppData that Windows gives a packaged App.
NAMED = tuple({os.path.normcase(os.path.abspath(p)) for p in PYTHON})
DENY = ("socket.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
        "os.forkpty", "os.kill", "os.startfile", "pty.", "webbrowser.",
        "_winapi.CreateProcess", "_winapi.TerminateProcess",
        # Reading this computer's registry stays allowed: mimetypes, platform and dateutil do it.
        "winreg.CreateKey", "winreg.DeleteKey", "winreg.DeleteValue",
        "winreg.DisableReflectionKey", "winreg.EnableReflectionKey", "winreg.LoadKey",
        "winreg.SaveKey", "winreg.SetValue")
# multiprocessing starts a process on macOS and Linux without an audit event of its own;
# it imports one of these modules just before.
STARTERS = ("multiprocessing.popen_spawn_posix", "multiprocessing.popen_forkserver")
WRITES = ("os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.link",
          "os.symlink", "os.truncate", "os.utime", "shutil.",
          "_winapi.CopyFile2", "_winapi.CreateJunction")
busy = []

def below(p, roots):
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)

def inside(path, roots):
    return below(real(os.path.join(HERE, os.fsdecode(path))), roots)

def readable(path):
    named = os.path.normcase(os.path.abspath(os.path.join(HERE, os.fsdecode(path))))
    # A link in the script's own folder counts by where it leads, never by its name.
    return inside(path, (HERE,) + ROOTS) or (below(named, NAMED) and not below(named, (HERE,)))

def hook(event, args):
    if busy:
        return
    busy.append(1)
    try:
        if event.startswith(DENY):
            raise PermissionError(f"not allowed in an analysis script: {event}")
        if event == "winreg.ConnectRegistry" and args[0] is not None:
            raise PermissionError(f"not allowed in an analysis script: {event} to another computer")
        if event == "import" and args[0] in STARTERS:
            raise PermissionError(f"not allowed in an analysis script: {args[0]}")
        if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
            mode = args[1] or "r"
            flags = args[2] or 0
            writing = any(c in str(mode) for c in "wax+") or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
            if not (inside(args[0], (HERE,)) if writing else readable(args[0])):
                raise PermissionError(f"analysis scripts read only their data files: {os.fsdecode(args[0])}")
        elif event == "_winapi.CreateFile":
            # Thread pools connect their queues through local named pipes.
            pipe = args[0].lower().startswith("\\\\.\\pipe\\") and ".." not in args[0]
            if not pipe and not inside(args[0], (HERE,)):
                raise PermissionError(f"analysis scripts open files only through open(): {args[0]}")
        elif event.startswith(WRITES):
            for a in args:
                if isinstance(a, (str, bytes, os.PathLike)) and not inside(a, (HERE,)):
                    raise PermissionError(f"analysis scripts change only their own folder: {event}")
        elif event in ("os.listdir", "os.scandir") and args and isinstance(args[0], (str, bytes, os.PathLike)):
            if not readable(args[0]):
                raise PermissionError(f"analysis scripts list only their own folder: {os.fsdecode(args[0])}")
    finally:
        busy.pop()

script = sys.argv[1]
sys.argv = [script]
sys.addaudithook(hook)
runpy.run_path(script, run_name="__main__")
'''


def run_guarded(script: Path, cwd: Path, timeout: float) -> dict:
    """Run a Python script in cwd under GUARD with a minimal environment, isolated mode."""
    guard = cwd / "_guard.py"
    guard.write_text(GUARD, encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "USERPROFILE": str(cwd), "TMPDIR": str(cwd),
           "LANG": "C.UTF-8", "MPLBACKEND": "Agg", "OMP_NUM_THREADS": "1"}
    # Windows loads its own libraries, the socket ones among them, through this variable.
    env.update({name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ})
    return run([sys.executable, "-I", "-B", "-X", "utf8", str(guard), str(script)], cwd, timeout, env=env, encoding="utf-8")


__all__ = ["GUARD", "OUTPUT_CHARS", "out_folder", "run", "run_guarded", "shown"]
