"""Stand-ins for the macOS programs that sign, and the scripts run on them.

No test starts the real ``security``, or ``codesign`` with a certificate: both
reach the person's keychains. :class:`Mac` runs a script of the checkout in a
process of its own, in which every such program is this file. Its folder holds
the keychain search list, the keychains and what each call was given, together
with the list as it was during the call.

A keychain here behaves as the real one is documented to, and as the worst case
where the manual pages say nothing: ``create-keychain`` puts it on the list.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback

TOOLS = ("security", "codesign", "xcrun", "ditto", "hdiutil", "spctl", "xattr")
FOLDER = "OPENPROGRAM_TEST_SIGNING"
#: Set for a script that waits between two tries of a call.
WAITS_FOR_NOTHING = "OPENPROGRAM_TEST_NO_WAITING"
WAIT = 30


def _no_signal_ignored() -> None:
    """Tests started with `&` ignore Ctrl-C and those under ``nohup`` the end of a terminal, and so would their children."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)


class Mac:
    """One user's search list, keychains and home."""

    def __init__(self, root: Path) -> None:
        self.folder, self.home = root / "mac", root / "home"
        self.folder.mkdir()
        self.home.mkdir()
        self.login = str(self.home / "Library/Keychains/login.keychain-db")
        self.write(list=[self.login, "/Library/Keychains/Work.keychain"], keychains={})

    def read(self) -> dict:
        return json.loads((self.folder / "state.json").read_text(encoding="utf-8"))

    def write(self, **values) -> None:
        _save(self.folder, {**(self.read() if (self.folder / "state.json").exists() else {}), **values})

    @property
    def list(self) -> list[str]:
        return self.read()["list"]

    def add_keychain(self, path: Path, password: str, *, locked: bool = True) -> str:
        """One an earlier version made: it locks itself, and is locked by now."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keychain", encoding="utf-8")
        path.chmod(0o600)
        self.write(keychains={**self.read()["keychains"],
                              str(path): {"password": password, "locked": locked, "locks_itself": True}})
        return str(path)

    def sleep(self) -> None:
        """What a night does: a keychain that locks itself is locked."""
        keychains = self.read()["keychains"]
        for keychain in keychains.values():
            keychain["locked"] = keychain["locked"] or keychain["locks_itself"]
        self.write(keychains=keychains)

    def prompts(self) -> list[str]:
        """What macOS asks a password for when a program searches the list: the locked keychains on it."""
        state = self.read()
        return [path for path in state["list"] if state["keychains"].get(path, {}).get("locked")]

    def calls(self, tool: str = "", verb: str = "") -> list[dict]:
        try:
            lines = (self.folder / "calls").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        calls = [json.loads(line) for line in lines]
        return [call for call in calls if tool in ("", call["tool"]) and (not verb or verb in call["args"])]

    def forget_calls(self) -> None:
        (self.folder / "calls").unlink(missing_ok=True)

    def signed(self) -> list[dict]:
        """The calls that signed with a certificate."""
        return [call for call in self.calls("codesign", "--sign")
                if call["args"][call["args"].index("--sign") + 1] != "-"]

    # A program that waits or fails

    def hold(self, *words) -> None:
        """The calls with all of ``words`` among their arguments wait until :meth:`release`."""
        (self.folder / "hold").write_text(json.dumps(list(map(str, words))), encoding="utf-8")

    def held(self) -> None:
        """Return once a call waits."""
        deadline = time.monotonic() + WAIT
        while not (self.folder / "held").exists():
            assert time.monotonic() < deadline, "nothing was called that waits"
            time.sleep(0.02)

    def release(self) -> None:
        (self.folder / "hold").unlink()
        (self.folder / "held").unlink()

    def fail(self, verb: str, words: str = "refused") -> None:
        """Every call with ``verb`` among its arguments fails, saying ``words``."""
        (self.folder / f"fail-{verb}").write_text(words, encoding="utf-8")

    def works(self, verb: str) -> None:
        (self.folder / f"fail-{verb}").unlink()

    # Running

    def environment(self, **more: str) -> dict[str, str]:
        kept = {name: os.environ[name] for name in ("PATH", "LANG", "TMPDIR") if name in os.environ}
        return {**kept, "HOME": str(self.home), FOLDER: str(self.folder), **more}

    def start(self, script: Path, *arguments, **environment: str) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-I", "-B", __file__, str(script), *map(str, arguments)],
                                env=self.environment(**environment), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True,
                                preexec_fn=_no_signal_ignored)

    def run(self, script: Path, *arguments, check: bool = True, **environment: str) -> subprocess.CompletedProcess:
        process = self.start(script, *arguments, **environment)
        out, err = process.communicate(timeout=120)
        assert not check or process.returncode == 0, out + err
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def tool(self, name: str, *arguments) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", "-S", __file__, name, *map(str, arguments)],
                              env=self.environment(), capture_output=True, text=True, timeout=60)


def on_stand_ins() -> None:
    """In this process :func:`subprocess.run` starts the stand-ins, and children scripts do the same."""
    real = subprocess.run

    def run(args, *rest, **options):
        args = list(map(os.fspath, args))
        name = os.path.basename(args[0])
        if name in TOOLS and options.get("env") is None:
            # The process of the program is a fork of this one: starting Python for each took most of a test's time.
            options["preexec_fn"] = lambda: _forked(name, args[1:], options.get("pass_fds", ()))
        elif name in TOOLS:
            args = [sys.executable, "-I", "-S", __file__, name, *args[1:]]
        elif args[0] == sys.executable and args[1].endswith(".py"):
            args = [sys.executable, "-I", "-B", __file__, *args[1:]]
        if options.get("env") is not None:
            options["env"] = {**options["env"], FOLDER: os.environ[FOLDER]}
        return real(args, *rest, **options)

    def _forked(tool: str, arguments: list[str], kept: tuple[int, ...]) -> None:
        """Be the program, with its streams and process group already in place, and never return."""
        first = 3  # the caller waits until the pipe that would report a failed start closes
        for descriptor in (*sorted(kept), 256):
            os.closerange(first, descriptor)
            first = descriptor + 1
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) is not signal.SIG_IGN:
                signal.signal(number, signal.SIG_DFL)
        time.sleep = sleep
        status, words = 0, ""
        try:
            os.write(1, _stand_in(tool, arguments).encode())
        except SystemExit as end:
            status, words = 1, f"{end.code}\n"
        except BaseException:
            status, words = 1, traceback.format_exc()
        os.write(2, words.encode())
        os._exit(status)

    sleep = time.sleep
    subprocess.run = run
    sys.platform = "darwin"
    if WAITS_FOR_NOTHING in os.environ:
        time.sleep = lambda _seconds: None


# --- The programs --------------------------------------------------------------


def _save(folder: Path, state: dict) -> None:
    new = folder / f"state.{os.getpid()}"
    new.write_text(json.dumps(state), encoding="utf-8")
    new.replace(folder / "state.json")


def _printed(path: str) -> str:
    """As ``security`` prints a path: with bytes outside ASCII, in hexadecimal and escaped."""
    data = path.encode()
    if all(0x20 <= byte < 0x7F for byte in data):
        return '    "' + path.replace("\\", "\\134") + '"'
    escaped = "".join(chr(byte) if 0x20 <= byte < 0x7F and byte != 0x5C else f"\\{byte:03o}" for byte in data)
    return f'    0x{data.hex().upper()}  "{escaped}"'


def _security(state: dict, args: list[str]) -> str:
    keychains = state["keychains"]
    verb = args[0]
    after = {option: value for option, value in zip(args, args[1:])}

    def opened(path: str) -> dict:
        if path not in keychains:
            raise SystemExit(f"security: {path}: The specified keychain could not be found.")
        if keychains[path]["locked"]:
            raise SystemExit("a prompt: macOS asked for the password of a locked keychain")
        return keychains[path]

    if verb == "list-keychains":
        assert after["-d"] == "user"
        if "-s" not in args:
            return "\n".join(map(_printed, state["list"])) + "\n"
        state["list"] = args[args.index("-s") + 1:]
    elif verb == "create-keychain":
        path = args[-1]
        Path(path).write_text("keychain", encoding="utf-8")
        keychains[path] = {"password": after["-p"], "locked": False, "locks_itself": True}
        state["list"].append(path)
    elif verb == "unlock-keychain":
        if keychains[args[-1]]["password"] != after["-p"]:
            raise SystemExit(f"security: wrong password {after['-p']}")
        keychains[args[-1]]["locked"] = False
    elif verb == "set-keychain-settings":
        opened(args[-1])["locks_itself"] = len(args) > 2
        Path(args[-1]).chmod(0o644)  # Not documented: the file is written again, perhaps with other permissions.
    elif verb == "import":
        opened(after["-k"])
        assert Path(args[1]).is_file()
    elif verb == "set-key-partition-list":
        assert opened(args[-1])["password"] == after["-k"]
    elif verb == "delete-keychain":
        Path(args[-1]).unlink()
        keychains.pop(args[-1])
        state["list"] = [entry for entry in state["list"] if entry != args[-1]]
    else:
        raise SystemExit(f"no stand-in for security {verb}")
    return ""


def _codesign(state: dict, args: list[str]) -> str:
    target = Path(args[-1])
    record = target / "Contents/_CodeSignature/CodeResources" if target.is_dir() else target.with_name(target.name + ".sig")
    signature = json.loads(record.read_text(encoding="utf-8")) if record.exists() else None
    after = {option: value for option, value in zip(args, args[1:])}
    if "--sign" in args:
        identity, certificate = after["--sign"], b""
        if identity != "-":
            keychain = after.get("--keychain", "")
            if keychain not in state["list"] or keychain not in state["keychains"]:
                raise SystemExit(f"{identity}: no identity found")
            if state["keychains"][keychain]["locked"]:
                raise SystemExit("a prompt: macOS asked for the password of a locked keychain")
            found = Path(keychain).with_name("certificate.der")
            certificate = found.read_bytes() if found.exists() else b""
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({"identity": identity, "certificate": certificate.hex(),
                                      "requirement": after.get("--requirements", "=").lstrip("=")}), encoding="utf-8")
        return ""
    if signature is None:
        raise SystemExit("code object is not signed at all")
    if "-r-" in args:
        return signature["requirement"] + "\n"
    if "--verify" in args:
        if "-R" in args and "designated => " + after["-R"][1:] != signature["requirement"]:
            raise SystemExit("test-requirement: code failed to satisfy specified code requirement(s)")
        return ""
    for arg in args:
        if arg.startswith("--extract-certificates="):
            Path(arg.partition("=")[2] + "0").write_bytes(bytes.fromhex(signature["certificate"]))
    if "--verbose=4" in args and signature["identity"] == "-":
        os.write(2, b"Signature=adhoc\n")
    return ""


def _other(tool: str, args: list[str]) -> str:
    if tool == "xcrun" and args[0] == "notarytool":
        return json.dumps({"id": "submission", "status": "Accepted"})
    if tool in ("ditto", "hdiutil"):
        target = Path(args[-1])
        if not target.suffix:
            target.mkdir(exist_ok=True)
        elif target.suffix != ".app":
            target.write_text(tool, encoding="utf-8")
    return ""


def _stand_in(tool: str, args: list[str]) -> str:
    import fcntl

    folder = Path(os.environ[FOLDER])
    with open(folder / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        with open(folder / "calls", "a", encoding="utf-8") as calls:
            calls.write(json.dumps({"tool": tool, "args": args, "list": state["list"]}) + "\n")
    hold = folder / "hold"
    if hold.exists() and set(json.loads(hold.read_text(encoding="utf-8"))) <= set(args):
        (folder / "held").touch()
        deadline = time.monotonic() + WAIT
        while hold.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    with open(folder / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        for arg in args:
            words = folder / f"fail-{arg}"
            if "/" not in arg and words.exists():
                raise SystemExit(words.read_text(encoding="utf-8"))
        said = {"security": _security, "codesign": _codesign}.get(tool, lambda _state, rest: _other(tool, rest))(state, args)
        _save(folder, state)
    return said


if __name__ == "__main__":
    if sys.argv[1] in TOOLS:
        sys.stdout.write(_stand_in(sys.argv[1], sys.argv[2:]))
    else:
        import runpy

        on_stand_ins()
        del sys.argv[0]
        runpy.run_path(sys.argv[0], run_name="__main__")
