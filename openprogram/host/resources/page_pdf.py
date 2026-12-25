"""An HTML page printed to a PDF, by a browser that shows no window.

Chrome, Edge and Chromium print a page from the command line. The user's
installed one is used only as a program to run, with a new empty profile, and
otherwise the Chromium OpenProgram downloaded for its own browser
(``background_browser.py``). One that writes no PDF, as where a company's
policy turns the mode without a window off, is followed by the next. Windows
always has Edge. A computer with none of them raises :class:`NoBrowser`, and
the client prints the same page itself.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from openprogram.host._platform.language import Both
from openprogram.host._platform.own_browser import own_profile_arguments
from openprogram.host._platform.process_ownership import no_window_creation_flags

TIMEOUT_SECONDS = 120.0
_BY_HAND = "Export HTML, open it in a browser and choose Print, then Save as PDF."
_BY_HAND_ZH = "可以先保存为网页，在浏览器中打开后选择“打印”，再存为 PDF。"
#: One at a time: each is a browser of about 200 MB.
_printing = threading.Lock()


class NoBrowser(RuntimeError):
    """No installed program prints a page to a PDF."""

    def __init__(self) -> None:
        self.zh = "生成 PDF 需要 Chrome、Edge 或 Chromium，此电脑上没有安装。" + _BY_HAND_ZH
        super().__init__("A PDF is made with Chrome, Edge or Chromium, and none is installed here. "
                         + _BY_HAND)


def _installed() -> list[str]:
    names: tuple[str, ...]
    places: list[Path]
    if sys.platform == "win32":
        roots = [Path(root) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if (root := os.environ.get(key))]
        names, places = (), [root.joinpath(*parts) for parts in (("Google", "Chrome", "Application", "chrome.exe"),
                                                                 ("Microsoft", "Edge", "Application", "msedge.exe")) for root in roots]
    elif sys.platform == "darwin":
        names = ()
        places = [Path(root, f"{name}.app", "Contents", "MacOS", name)
                  for name in ("Google Chrome", "Microsoft Edge", "Chromium", "Brave Browser")
                  for root in ("/Applications", Path.home() / "Applications")]
    else:
        names, places = ("google-chrome", "google-chrome-stable", "microsoft-edge", "microsoft-edge-stable", "chromium",
                         "chromium-browser", "brave-browser"), []
    return [*(path for name in names if (path := shutil.which(name))), *(str(place) for place in places if place.is_file())]


def _downloaded() -> str:
    from openprogram.host.resources.background_browser import folder

    programs = ("chrome.exe", "chrome-headless-shell.exe", "headless_shell.exe") if sys.platform == "win32" else (
        "Chromium", "Google Chrome for Testing", "chrome", "chrome-headless-shell", "headless_shell")
    try:
        for build in sorted(folder().glob("chromium*"), reverse=True):
            for name in programs:
                found = next((path for path in build.rglob(name) if path.is_file()), None)
                if found is not None:
                    return str(found)
    except OSError:
        pass
    return ""


def browser_programs() -> list[str]:
    """The programs that print, the first to try first."""
    downloaded = _downloaded()
    return [*_installed(), *([downloaded] if downloaded else [])]


def browser_program() -> str:
    """The program that prints, or ``""``."""
    return next(iter(browser_programs()), "")


def _workplace(program: str) -> str | None:
    """Where the program can read the page and write the PDF; ``None`` for the usual temporary folder.
    Ubuntu's Chromium is a snap: it has a ``/tmp`` of its own, and of the home folder sees no hidden one."""
    snap = Path("/snap/bin/chromium")
    if sys.platform != "linux" or not (program.startswith("/snap/") or (Path(program).name.startswith("chromium") and snap.exists())):
        return None
    place = Path.home() / "snap" / "chromium" / "common"
    place.mkdir(parents=True, exist_ok=True)
    return str(place)


def print_pdf(page: str) -> bytes:
    """``page``, a whole HTML document that needs no other file, as a PDF."""
    problem: Exception = NoBrowser()
    for program in dict.fromkeys(browser_programs()):
        try:
            return _print(program, page)
        except TimeoutError:
            raise
        except (OSError, RuntimeError) as exc:
            problem = exc
    raise problem


def _print(program: str, page: str) -> bytes:
    with _printing, tempfile.TemporaryDirectory(prefix="openprogram-pdf-", dir=_workplace(program), ignore_cleanup_errors=True) as folder:
        source, target = Path(folder, "page.html"), Path(folder, "page.pdf")
        source.write_text(page, encoding="utf-8")
        # own_profile_arguments: --use-mock-keychain or --password-store=basic
        command = [program, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
                   *own_profile_arguments(), f"--user-data-dir={Path(folder, 'profile')}",
                   "--no-pdf-header-footer", f"--print-to-pdf={target}"]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            command.append("--no-sandbox")  # Chromium's own sandbox does not start for root, as in a container.
        process = subprocess.Popen(
            [*command, source.as_uri()], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=no_window_creation_flags(), start_new_session=os.name != "nt")
        try:
            process.wait(timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            from openprogram.host._platform.processes import kill_process_tree

            kill_process_tree(process.pid)
            process.wait(timeout=10)
            raise TimeoutError(Both(f"The browser did not finish the PDF within two minutes. {_BY_HAND}",
                                    f"浏览器没有在两分钟内生成 PDF。{_BY_HAND_ZH}")) from None
        try:
            document = target.read_bytes()
        except OSError:
            document = b""
    if not document.startswith(b"%PDF"):
        raise RuntimeError(Both(f"{Path(program).name} wrote no PDF (exit code {process.returncode}). {_BY_HAND}",
                                f"{Path(program).name} 没有写出 PDF（退出码 {process.returncode}）。{_BY_HAND_ZH}"))
    return document


__all__ = ["NoBrowser", "browser_program", "print_pdf"]
