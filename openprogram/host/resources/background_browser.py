"""The browser the runtime starts itself, with no window, when no App window can open a page.

A page an agent opens goes into the App when one of its windows is there: the
user sees it and it has the App's sign-ins. With the App closed, or in a
process the App cannot be reached from, the tab driver starts a browser of its
own (``programs/applications/browser/tabs.py``). This module answers whether
one can be started here, and starts it: Playwright's Chromium when it has been
downloaded, else the user's installed Chrome or Edge as a program, with a
fresh profile and none of the user's data.

No installer carries the Chromium (about 150 MB to download, 340 MB on disk).
:func:`download` fetches the build the installed Playwright drives into
:func:`own_folder`, a folder of the state directory that outlasts every update
of the runtime; :func:`remove` deletes it again. Settings lists it among the
optional components.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator

from openprogram.host._platform.filesystem import discard_folder
from openprogram.host._platform.language import Both

_ENVIRONMENT = "PLAYWRIGHT_BROWSERS_PATH"
# What a finished browser folder holds; a download that stopped half way has none.
_COMPLETE = "INSTALLATION_COMPLETE"
# Playwright's progress lines: "|■■■■      |  40% of 141.9 MiB".
_PROGRESS = re.compile(r"(\d{1,3})% of")

# Playwright's own Chromium first: the full browser, then the default headless shell.
_LAUNCHES: tuple[dict[str, str], ...] = ({"channel": "chromium"}, {}, {"channel": "chrome"}, {"channel": "msedge"})
_found: bool | None = None


def own_folder() -> Path:
    """Where a downloaded Chromium is kept: with the state, not with the runtime."""
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "extras" / "playwright"


def _default_cache() -> Path:
    """Where Playwright keeps browsers when nothing names a folder."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "ms-playwright"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / "ms-playwright"
    return Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache") / "ms-playwright"


def _wanted() -> list[set[str]]:
    """The folders the installed Playwright starts Chromium from, one set of
    acceptable names per browser (``chromium-1223``, ``chromium_headless_shell-1223``).

    Empty when Playwright's ``browsers.json`` cannot be read: any Chromium then counts.
    """
    try:
        import playwright
        listed = json.loads((Path(playwright.__file__).parent / "driver" / "package" / "browsers.json")
                            .read_text(encoding="utf-8"))["browsers"]
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return []
    wanted = []
    for browser in listed:
        if not isinstance(browser, dict) or browser.get("name") not in ("chromium", "chromium-headless-shell"):
            continue
        # A platform's own revision, when it has one, is as good as the default.
        revisions = {str(browser.get("revision")), *map(str, (browser.get("revisionOverrides") or {}).values())}
        wanted.append({f"{str(browser['name']).replace('-', '_')}-{revision}" for revision in revisions})
    return wanted


def _complete(folder: Path) -> set[str]:
    """The Chromium folders in ``folder`` whose download finished."""
    try:
        return {browser.name for browser in folder.glob("chromium*") if (browser / _COMPLETE).is_file()}
    except OSError:
        return set()


def _holds_chromium(folder: Path) -> bool:
    """Whether ``folder`` has a Chromium this Playwright starts, not only one an earlier one did.

    Either build will do: :data:`_LAUNCHES` tries the full browser, then the headless shell.
    """
    complete = _complete(folder)
    wanted = _wanted()
    return any(names & complete for names in wanted) if wanted else bool(complete)


def outdated() -> bool:
    """OpenProgram's own folder holds only a Chromium an earlier Playwright started.

    Downloading again fetches this one's, and Playwright deletes the earlier
    build no installed Playwright uses any more.
    """
    own = own_folder()
    return folder() == own and bool(_complete(own)) and not _holds_chromium(own)


def folder() -> Path:
    """The folder Playwright's driver is pointed at, and a download goes to.

    A folder the environment names wins. Otherwise it is :func:`own_folder`,
    except on a machine whose only Chromium sits in Playwright's own cache (a
    source checkout after ``playwright install``): there that cache is used.
    """
    named = os.environ.get(_ENVIRONMENT, "").strip()
    if named and named != "0":
        return Path(named)
    own = own_folder()
    cache = _default_cache()
    return cache if not _holds_chromium(own) and _holds_chromium(cache) else own


@contextlib.contextmanager
def driver_environment() -> Iterator[None]:
    """Start Playwright's driver inside this: it then reads browsers from :func:`folder`.

    The driver takes the folder from its environment once, when it starts, so a
    Chromium downloaded later is found without restarting it.
    """
    if os.environ.get(_ENVIRONMENT, "").strip():
        yield
        return
    os.environ[_ENVIRONMENT] = str(folder())
    try:
        yield
    finally:
        os.environ.pop(_ENVIRONMENT, None)


def downloaded() -> bool:
    """Whether Playwright's Chromium is in :func:`folder`."""
    return _holds_chromium(folder())


def removable() -> bool:
    """Only a Chromium in OpenProgram's own folder is its to delete."""
    return folder() == own_folder() and downloaded()


def installed_program() -> str:
    """The user's Chrome or Edge, used only as a program to run: its name, or ``""``."""
    if sys.platform == "darwin":
        for name in ("Google Chrome", "Microsoft Edge"):
            if any(Path(root, f"{name}.app").exists() for root in ("/Applications", Path.home() / "Applications")):
                return name
        return ""
    if os.name == "nt":
        roots = [os.environ.get(key) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for name, parts in (("Google Chrome", ("Google", "Chrome", "Application", "chrome.exe")),
                            ("Microsoft Edge", ("Microsoft", "Edge", "Application", "msedge.exe"))):
            if any(Path(root, *parts).exists() for root in roots if root):
                return name
        return ""
    for name, programs in (("Google Chrome", ("google-chrome", "google-chrome-stable")),
                           ("Microsoft Edge", ("microsoft-edge",))):
        if any(shutil.which(program) for program in programs):
            return name
    return ""


def _installed() -> bool:
    return bool(installed_program())


#: The shared libraries Playwright's Chromium links against on Linux, with the
#: Debian package that brings each; ``True`` marks the packages Ubuntu 24.04 and
#: Debian 13 renamed with a ``t64`` suffix. The installer checks the same list
#: (``scripts/release/install-release.sh``).
_LINUX_LIBRARIES: tuple[tuple[str, str, bool], ...] = (
    ("libnss3.so", "libnss3", False), ("libnspr4.so", "libnspr4", False),
    ("libatk-1.0.so.0", "libatk1.0-0", True), ("libatk-bridge-2.0.so.0", "libatk-bridge2.0-0", True),
    ("libcups.so.2", "libcups2", True), ("libglib-2.0.so.0", "libglib2.0-0", True),
    ("libdrm.so.2", "libdrm2", False), ("libdbus-1.so.3", "libdbus-1-3", False),
    ("libxkbcommon.so.0", "libxkbcommon0", False), ("libXcomposite.so.1", "libxcomposite1", False),
    ("libXdamage.so.1", "libxdamage1", False), ("libXfixes.so.3", "libxfixes3", False),
    ("libXrandr.so.2", "libxrandr2", False), ("libgbm.so.1", "libgbm1", False),
    ("libpango-1.0.so.0", "libpango-1.0-0", False), ("libcairo.so.2", "libcairo2", False),
    ("libX11.so.6", "libx11-6", False), ("libxcb.so.1", "libxcb1", False), ("libXext.so.6", "libxext6", False),
    ("libatspi.so.0", "libatspi2.0-0", True), ("libasound.so.2", "libasound2", True),
)


def _linker_cache() -> str:
    """``ldconfig -p``: every shared library the dynamic linker finds, or ``""`` when it cannot be asked."""
    for tool in ("ldconfig", "/sbin/ldconfig", "/usr/sbin/ldconfig"):
        program = shutil.which(tool) if os.sep not in tool else (tool if os.access(tool, os.X_OK) else None)
        if not program:
            continue
        try:
            return subprocess.run([program, "-p"], capture_output=True, text=True, timeout=5,
                                  encoding="utf-8", errors="replace").stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    return ""


def _time64() -> bool:
    """Whether this Debian or Ubuntu names its packages with the 64-bit time suffix."""
    try:
        release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines() if "=" in line)
    except OSError:
        return False
    system = release.get("ID", "").strip('"')
    major = release.get("VERSION_ID", "").strip('"').split(".")[0]
    if not major.isdigit():
        return False
    return (system == "ubuntu" and int(major) >= 24) or (system == "debian" and int(major) >= 13)


def missing_libraries(cache: str | None = None) -> list[str]:
    """The packages to add before Playwright's Chromium starts on this Linux computer.

    Empty elsewhere, with Chrome or Edge installed (their packages bring the
    same libraries and the launch falls back to them), or when the linker
    cannot be asked.
    """
    if not sys.platform.startswith("linux") or _installed():
        return []
    found = _linker_cache() if cache is None else cache
    if not found:
        return []
    suffix = "t64" if _time64() else ""
    return [package + (suffix if renamed else "") for library, package, renamed in _LINUX_LIBRARIES
            if library not in found]


def libraries_command(packages: list[str]) -> str:
    """The command that adds ``packages``: apt where there is apt, else just their names."""
    if shutil.which("apt-get"):
        return "sudo apt-get update && sudo apt-get install -y " + " ".join(packages)
    return " ".join(packages)


def libraries_warning(packages: list[str]) -> tuple[str, str]:
    """What the Features row and the host features say while ``packages`` are missing (English, Chinese)."""
    command = libraries_command(packages)
    if shutil.which("apt-get"):
        return (f"Chromium starts once the system libraries it needs are added: {command}",
                f"补上 Chromium 需要的系统库后才能启动：{command}")
    return (f"Chromium starts once the system libraries it needs are added with your package manager: {command}",
            f"用系统的包管理器补上 Chromium 需要的系统库后才能启动：{command}")


def _has_playwright() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):
        return False


def available() -> bool:
    """Whether a browser can be started here. Found once per process; a miss is looked for again."""
    global _found
    if not _found:
        _found = _has_playwright() and (downloaded() or _installed())
    return bool(_found)


def launch(playwright: Any) -> Any:
    """Start the browser with no window; raises the last failure when none starts."""
    failure: Exception | None = None
    for options in _LAUNCHES:
        try:
            return playwright.chromium.launch(headless=True, **options)
        except Exception as exc:  # noqa: BLE001 - the next browser is tried
            failure = exc
    raise failure if failure is not None else RuntimeError("no browser to start")


class DownloadFailed(RuntimeError):
    """Playwright's Chromium could not be downloaded; the message is for a person."""


def download(progress: Callable[[float], None] | None = None) -> None:
    """Download the Chromium the installed Playwright drives into :func:`folder`.

    ``progress`` is called with the fraction downloaded, 0 to 1. Playwright
    writes a browser folder's completion marker last and clears an unfinished
    one on the next call, so a download that stops leaves nothing in use.
    """
    if not _has_playwright():
        raise DownloadFailed(Both("Playwright is not installed in this runtime.", "当前运行时没有安装 Playwright。"))
    target = folder()
    target.mkdir(parents=True, exist_ok=True)
    # Every launch asks for the full browser first, and on macOS and Windows it
    # always starts. A bare Linux server starts only the headless shell.
    shell = [] if sys.platform.startswith("linux") else ["--no-shell"]
    command = [sys.executable, "-I", "-m", "playwright", "install", "chromium", *shell]
    environment = {**os.environ, _ENVIRONMENT: str(target)}
    tail: list[str] = []
    # Linux downloads the full browser and the headless shell one after the
    # other: each fills its own share of one bar instead of starting it over.
    parts = 1 if shell else 2
    started: list[str] = []
    try:
        process = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise DownloadFailed(Both(f"The download could not be started ({exc}).", f"无法开始下载（{exc}）。")) from exc
    assert process.stdout is not None
    try:
        for line in process.stdout:
            line = line.strip()
            if not line:
                continue
            match = _PROGRESS.search(line)
            if match and progress is not None and "chromium" in "".join(tail[-1:]).lower():
                done = max(len(started) - 1, 0)
                progress(min((done + min(int(match.group(1)), 100) / 100) / parts, 1.0))
            if not match:
                tail = [*tail[-5:], line]
                if line.lower().startswith("downloading") and "chromium" in line.lower() and line not in started:
                    started.append(line)
    except BaseException:
        # ``progress`` raised to stop the download: Playwright clears the
        # unfinished folder the next time it is asked for Chromium.
        process.kill()
        process.wait()
        raise
    if process.wait() != 0 or not _holds_chromium(target):
        reason = next((line for line in reversed(tail) if "error" in line.lower() or "failed" in line.lower()),
                      tail[-1] if tail else "")
        raise DownloadFailed(Both(f"Chromium could not be downloaded. {reason}".strip(), f"无法下载 Chromium。{reason}"))
    global _found
    _found = None


def remove() -> None:
    """Delete the downloaded Chromium. Only :func:`own_folder` is ever deleted."""
    global _found
    own = own_folder()
    if folder() == own and own.is_dir():
        # Beside the packages installed on demand (``state/extra_packages``),
        # whose ``delete_removed`` deletes what a running browser holds.
        discard_folder(own, own.parent / ".removed")
    _found = None
