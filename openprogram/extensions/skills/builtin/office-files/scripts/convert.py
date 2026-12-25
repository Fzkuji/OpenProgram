"""What this computer has for Office files, a PDF of a file, pictures of its pages, and old formats made new.

    python convert.py tools
    python convert.py pdf report.docx report.pdf        (or .xlsx, .pptx, .html)
    python convert.py pages report.pdf pages-folder     (one PNG per page, to look at)
    python convert.py modern old.doc new.docx           (also .xls, .ppt, .rtf, .odt, .ods, .odp, .xlsb)
    python convert.py leftovers                         (ends the Office programs of conversions that were ended)

Nothing is installed and no window opens. A program that is not present is named in the error.
"""
from __future__ import annotations

from collections.abc import Iterator
import contextlib
import glob
import importlib.util
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import zlib

TIMEOUT_S = 180
#: How long an Office program has to end after ``Quit``.
QUIT_S = 10
_WORD = {".docx", ".docm", ".dotx", ".dotm", ".doc", ".dot", ".wps", ".rtf", ".odt", ".ott"}
_EXCEL = {".xlsx", ".xlsm", ".xltx", ".xltm", ".xlsb", ".xls", ".xlt", ".et", ".ods", ".ots"}
_POWERPOINT = {".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm", ".ppt", ".pot", ".pps", ".dps", ".odp", ".otp"}
#: The exit code when the computer has no program for the work.
NOTHING_FOUND = 3
_LIBRARIES = {"python-docx": "docx", "openpyxl": "openpyxl", "python-pptx": "pptx", "reportlab": "reportlab",
              "pypdf": "pypdf", "Pillow": "PIL", "matplotlib": "matplotlib"}

# Each script takes the files from the environment, so a path needs no quoting.
# Macros in the file do not run, and a program the user has open stays open, with the settings it had.
# A password is given where the program would ask for one in a window nobody sees; a file without one ignores it.
_OFFICE = {
    "Word": """
try {
  $app.Visible = $false; $app.DisplayAlerts = 0; $app.AutomationSecurity = 3
  $file = $app.Documents.Open($env:OFFICE_SOURCE, $false, $true, $false, 'none')
  foreach ($table in $file.TablesOfContents) { $table.Update() }
  if ($env:OFFICE_MODERN) { $file.SaveAs2($env:OFFICE_TARGET, 16) } else { $file.ExportAsFixedFormat($env:OFFICE_TARGET, 17) }
} finally {
  if ($file) { $file.Close($false) }
  $app.DisplayAlerts = $alerts; $app.AutomationSecurity = $macros
  if ($app.Documents.Count -eq 0) { $app.Quit() }
}
""",
    "Excel": """
try {
  $app.Visible = $false; $app.DisplayAlerts = $false; $app.AutomationSecurity = 3
  $file = $app.Workbooks.Open($env:OFFICE_SOURCE, 0, $true, [Type]::Missing, 'none')
  $app.CalculateFull()
  if ($env:OFFICE_MODERN) { $file.SaveAs($env:OFFICE_TARGET, 51) } else { $file.ExportAsFixedFormat(0, $env:OFFICE_TARGET) }
} finally {
  if ($file) { $file.Close($false) }
  $app.DisplayAlerts = $alerts; $app.AutomationSecurity = $macros
  if ($app.Workbooks.Count -eq 0) { $app.Quit() }
}
""",
    # PowerPoint runs once: with the user's open, $app is that one.
    "PowerPoint": """
try {
  $app.DisplayAlerts = 1; $app.AutomationSecurity = 3
  $file = $app.Presentations.Open($env:OFFICE_SOURCE, -1, 0, 0)
  if ($env:OFFICE_MODERN) { $file.SaveAs($env:OFFICE_TARGET, 24) } else { $file.SaveAs($env:OFFICE_TARGET, 32) }
} finally {
  if ($file) { $file.Close() }
  $app.DisplayAlerts = $alerts; $app.AutomationSecurity = $macros
  if ($app.Presentations.Count -eq 0 -and $before.Count -eq 0) { $app.Quit() }
}
""",
}
_PROCESSES = {"Word": "WINWORD", "Excel": "EXCEL", "PowerPoint": "POWERPNT"}

# Windows starts the Office program for the script, so it is not among the processes the script started
# and goes on when the script is ended. Its process is recorded until the script has closed it. Scripts start
# their programs one after the other, so that the new process is known.
_START_OFFICE = """
$turn = [Threading.Mutex]::new($false, 'OpenProgramStartsOffice')
try { [void]$turn.WaitOne(30000) } catch { }
$before = @(Get-Process -Name $env:OFFICE_PROCESS -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$app = New-Object -ComObject "${env:OFFICE_KIND}.Application"
$started = @(Get-Process -Name $env:OFFICE_PROCESS -ErrorAction SilentlyContinue | Where-Object { $before -notcontains $_.Id })
if ($started.Count -eq 1) {
  [IO.File]::WriteAllText($env:OFFICE_RECORD, "$($started[0].Id) $($started[0].StartTime.ToFileTimeUtc())")
}
try { $turn.ReleaseMutex() } catch { }
$alerts = $app.DisplayAlerts; $macros = $app.AutomationSecurity
"""
# A program can go on without a window after Quit. The record then stays, and end_leftovers ends it.
_OFFICE_ENDED = """
$file = $table = $null
try { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($app) } catch { }
$app = $null; [GC]::Collect(); [GC]::WaitForPendingFinalizers()
$gone = $started.Count -ne 1
if (-not $gone) { $gone = $started[0].WaitForExit([int]$env:OFFICE_QUITS) }
if ($gone) { Remove-Item -LiteralPath $env:OFFICE_RECORD -ErrorAction SilentlyContinue }
"""
# One that shows a window by now is in use: Word opens a document of the user in a program that runs already.
_END_OFFICE = """
$process = Get-Process -Id $env:OFFICE_ID -ErrorAction SilentlyContinue
if ($process -and $process.StartTime.ToFileTimeUtc() -eq [long]$env:OFFICE_SINCE -and $process.MainWindowHandle -eq [IntPtr]::Zero) {
  $process.Kill(); [void]$process.WaitForExit(10000)
}
"""

# Windows has a PDF renderer of its own, Windows.Data.Pdf.
_WINDOWS_PAGES = """
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$methods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 }
$typed = $methods | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
$plain = $methods | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' } | Select-Object -First 1
function Wait-Result($operation, $type) { $task = $typed.MakeGenericMethod($type).Invoke($null, @($operation)); $task.Wait(); $task.Result }
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType = WindowsRuntime]
[void][Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
$file = Wait-Result ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:OFFICE_SOURCE)) ([Windows.Storage.StorageFile])
$pdf = Wait-Result ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
for ($index = 0; $index -lt [Math]::Min($pdf.PageCount, [int]$env:OFFICE_PAGES); $index++) {
  $page = $pdf.GetPage($index)
  $options = New-Object Windows.Data.Pdf.PdfPageRenderOptions
  $options.DestinationWidth = [uint32]($page.Size.Width / 96 * [int]$env:OFFICE_DPI)
  $image = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
  $plain.Invoke($null, @($page.RenderToStreamAsync($image, $options))).Wait()
  $reader = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($image.GetInputStreamAt(0))
  $out = [System.IO.File]::Create((Join-Path $env:OFFICE_TARGET ('page-{0:d3}.png' -f ($index + 1))))
  $reader.CopyTo($out); $out.Dispose(); $reader.Dispose(); $page.Dispose()
}
# Without this the process waits for the objects above and does not end.
[Environment]::Exit(0)
"""


def _run(command: list[str], env: dict[str, str] | None = None) -> None:
    process = subprocess.Popen(command, env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name == "posix")
    try:
        said, failed = process.communicate(timeout=TIMEOUT_S)
    except BaseException:
        _end(process)
        raise
    if process.returncode:
        raise RuntimeError(f"{Path(command[0]).name} failed ({process.returncode}): {(failed or said).strip()[-1500:]}")


def _end(process: subprocess.Popen) -> None:
    """Ends a program with those it started: ``soffice`` and a browser are launchers of the program that works."""
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    else:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
    process.kill()
    process.wait()


#: An error is written as its message alone, in UTF-8 on a system of any language.
_SAY_WHY = """$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
trap { [Console]::Error.WriteLine($_.Exception.GetBaseException().Message); [Environment]::Exit(1) }
"""


def _powershell(script: str, env: dict[str, str]) -> None:
    program = shutil.which("powershell")
    if not program:
        raise RuntimeError("Windows PowerShell was not found")
    _run([program, "-NoProfile", "-NonInteractive", "-Command", _SAY_WHY + script], env)


def _first(names: list[str], places: list[str]) -> str:
    found = next((path for name in names if (path := shutil.which(name))), "")
    return found or next((place for place in places if os.path.isfile(place)), "")


def _program_folders() -> list[str]:
    return [folder for name in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData") if (folder := os.environ.get(name))]


def libreoffice() -> str:
    places = [os.path.join(folder, "LibreOffice", "program", "soffice.exe") for folder in _program_folders()]
    places += ["/Applications/LibreOffice.app/Contents/MacOS/soffice", *sorted(glob.glob("/opt/libreoffice*/program/soffice"))]
    return _first(["soffice", "libreoffice"], places)


def browser() -> str:
    """Edge, Chrome or Chromium: each prints a page to a PDF without a window."""
    places = [os.path.join(folder, *path) for folder in _program_folders()
              for path in (("Microsoft", "Edge", "Application", "msedge.exe"), ("Google", "Chrome", "Application", "chrome.exe"))]
    places += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    return _first(["google-chrome", "chromium", "chromium-browser", "microsoft-edge", "msedge", "chrome"], places)


def microsoft_office() -> list[str]:
    """The Microsoft Office programs of a Windows computer that can be automated.

    None with ``OPENPROGRAM_OFFICE_PROGRAMS=off``, for a computer on which they must not be started.
    """
    if sys.platform != "win32" or os.environ.get("OPENPROGRAM_OFFICE_PROGRAMS", "").lower() == "off":
        return []
    import winreg

    found = []
    for name in _OFFICE:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f"{name}.Application\\CLSID"))
            found.append(name)
        except OSError:
            continue
    return found


def tools() -> dict[str, object]:
    return {
        "Microsoft Office": microsoft_office(),
        "LibreOffice": libreoffice(),
        "browser": browser(),
        "page pictures": [name for name, _draw in _drawers()],
        "Python libraries": [name for name, module in _LIBRARIES.items() if importlib.util.find_spec(module)],
        "Node": shutil.which("node") or "",
    }


class NothingFound(RuntimeError):
    """The computer has no program for the work."""


def _kind(source: Path) -> str:
    suffix = source.suffix.lower()
    return next((name for name, held in (("Word", _WORD), ("Excel", _EXCEL), ("PowerPoint", _POWERPOINT)) if suffix in held), "")


def to_pdf(source: str | Path, target: str | Path) -> str:
    """A PDF of an Office file or an HTML page. Word also updates the table of contents."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix.lower() in (".html", ".htm"):
        _print_page(source, target)
    elif kind := _kind(source):
        _with_office(source, target, kind)
    else:
        raise ValueError(f"no PDF of a {source.suffix or 'file without an extension'}: write it as HTML first")
    if not target.is_file():
        raise RuntimeError(f"no PDF was written for {source}")
    return str(target)


def modern(source: str | Path, target: str | Path) -> str:
    """An old or foreign file as .docx, .xlsx or .pptx, which the other scripts can change.

    A workbook is calculated again on the way, also one that is .xlsx already.
    """
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    kind = _kind(source)
    wanted = {"Word": ".docx", "Excel": ".xlsx", "PowerPoint": ".pptx"}.get(kind, "")
    if not kind or target.suffix.lower() != wanted:
        raise ValueError(f"{source.suffix or 'this file'} becomes {wanted or '.docx, .xlsx or .pptx'}, not {target.suffix or 'a file without an extension'}")
    if source == target:
        raise ValueError("write to a new file; the original stays as it is")
    target.parent.mkdir(parents=True, exist_ok=True)
    _with_office(source, target, kind)
    if not target.is_file():
        raise RuntimeError(f"no {wanted} was written for {source}")
    return str(target)


#: The mark of an encrypted .ppt in its "Current User" stream. PowerPoint would ask for the password in a window.
_ENCRYPTED_PPT = re.compile(rb"\xf6\x0f.{4}\x14\0\0\0\xdf\xc4\xd1\xf3", re.DOTALL)


def _records() -> Path:
    return Path(tempfile.gettempdir()) / "openprogram-office"


@contextlib.contextmanager
def _recorded() -> Iterator[str]:
    """The file in which a script records the Office program it has, which ends with the work done inside."""
    end_leftovers()
    _records().mkdir(exist_ok=True)
    handle, held = tempfile.mkstemp(".held", dir=_records())
    try:
        yield str(Path(held).with_suffix(".txt"))
    finally:
        os.close(handle)
        end_leftovers()


def end_leftovers() -> None:
    """Ends the Office programs of conversions that were ended before they had closed them."""
    for held in _records().glob("*.held"):
        try:
            held.unlink()
        except OSError:  # Windows keeps a file that is open: this conversion goes on
            continue
        record = held.with_suffix(".txt")
        try:
            number, since = record.read_text(encoding="utf-8").split()
        except (OSError, ValueError):  # it had no program, or closed it
            continue
        with contextlib.suppress(OSError, RuntimeError, subprocess.TimeoutExpired):
            _powershell(_END_OFFICE, {"OFFICE_ID": number, "OFFICE_SINCE": since})
        record.unlink(missing_ok=True)


def _with_office(source: Path, target: Path, kind: str) -> None:
    """Writes ``target`` in the format of its suffix with Microsoft Office, or else with LibreOffice."""
    data = source.read_bytes()
    if data.startswith(b"\xd0\xcf\x11\xe0") and ("EncryptedPackage".encode("utf-16-le") in data or _ENCRYPTED_PPT.search(data)):
        raise RuntimeError(f"{source.name} is protected by a password; ask for a copy without one")
    failed = ""
    if kind in microsoft_office():
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            made = Path(folder) / f"made{target.suffix}"
            try:
                with _recorded() as record:
                    _powershell(_START_OFFICE + _OFFICE[kind] + _OFFICE_ENDED, {
                        "OFFICE_SOURCE": str(source), "OFFICE_TARGET": str(made), "OFFICE_KIND": kind,
                        "OFFICE_PROCESS": _PROCESSES[kind], "OFFICE_RECORD": record,
                        "OFFICE_QUITS": str(int(QUIT_S * 1000)),
                        "OFFICE_MODERN": "" if target.suffix.lower() == ".pdf" else "1"})
                if made.is_file():
                    shutil.copyfile(made, target)
                    return
                failed = f" Microsoft {kind} wrote no file."
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                failed = f" Microsoft {kind}: {exc}"
    _with_libreoffice(source, target, kind, failed)


def _with_libreoffice(source: Path, target: Path, kind: str, failed: str) -> None:
    program, form = libreoffice(), target.suffix.lower().lstrip(".")
    if not program:
        kind_of_error = RuntimeError if failed else NothingFound
        raise kind_of_error(f"a .{form} of {source.name} needs Microsoft {kind} on Windows, or LibreOffice (libreoffice.org); "
                            f"neither did it here.{failed}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        # A profile of its own: with the user's, a LibreOffice that is open takes the job and drops it.
        profile = (Path(folder) / "profile").as_uri()
        _run([program, f"-env:UserInstallation={profile}", "--headless", "--convert-to", form, "--outdir", folder, str(source)])
        made = Path(folder) / f"{source.stem}.{form}"
        if not made.is_file():
            raise RuntimeError(f"LibreOffice wrote no .{form} for {source.name}; it may be damaged or protected by a password.{failed}")
        shutil.copyfile(made, target)


def _print_page(source: Path, target: Path) -> None:
    program = browser()
    if not program:
        raise NothingFound("a PDF of an HTML page needs Edge, Chrome or Chromium; none was found")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        _run([*_headless(program, folder), "--no-pdf-header-footer", f"--print-to-pdf={target}", source.as_uri()])


def pages(pdf: str | Path, folder: str | Path, *, dpi: int = 90, limit: int = 40) -> list[str]:
    """PNG pictures of a PDF's pages, ``page-001.png`` and so on, in ``folder``.

    The system draws them on Windows and macOS. Elsewhere Poppler, MuPDF,
    Ghostscript or a browser does; a browser takes about three seconds a page.
    """
    pdf, folder = Path(pdf).resolve(), Path(folder).resolve()
    if not pdf.is_file():
        raise FileNotFoundError(pdf)
    locked = _locked(pdf)
    if locked:
        raise RuntimeError(f"{pdf.name} is protected by a password; ask for a copy without one")
    folder.mkdir(parents=True, exist_ok=True)
    failed = []
    for name, draw in _drawers():
        if locked is None and name == "browser":  # its picture could be that of the question for the password
            failed.append("the PDF may be protected by a password")
            continue
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as made:
                draw(pdf, Path(made), dpi, limit)
                drawn = sorted(Path(made).glob("page-*.png"), key=lambda path: int(path.stem.rpartition("-")[2]))
                if drawn:
                    return [shutil.copyfile(path, str(folder / f"page-{number:03d}.png")) for number, path in enumerate(drawn, 1)]
            failed.append(f"{name}: no picture was written")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            failed.append(f"{name}: {exc}")
    if failed:
        raise RuntimeError("the pages could not be drawn. " + " ".join(failed))
    raise NothingFound("pictures of the pages need Poppler (pdftoppm), MuPDF (mutool), Ghostscript (gs), or Edge, Chrome or Chromium; "
                       "none was found")


def _locked(pdf: Path) -> bool | None:
    """Whether a PDF opens only with a password; None when it is encrypted and nothing here can tell."""
    if b"/Encrypt" not in pdf.read_bytes():
        return False
    try:
        from pypdf import PdfReader

        return not PdfReader(pdf).decrypt("")
    except Exception:  # pypdf is not there, lacks the library for this kind of encryption, or cannot read the file
        return None


def _drawers() -> list:
    """``(name, function)`` of what draws a PDF's pages on this computer, the best first."""
    found = []
    if sys.platform == "win32":
        found.append(("Windows.Data.Pdf", lambda pdf, folder, dpi, limit: _powershell(
            _WINDOWS_PAGES, {"OFFICE_SOURCE": str(pdf), "OFFICE_TARGET": str(folder), "OFFICE_DPI": str(dpi), "OFFICE_PAGES": str(limit)})))
    if program := shutil.which("pdftoppm"):
        found.append(("pdftoppm", lambda pdf, folder, dpi, limit, program=program: _run(
            [program, "-png", "-r", str(dpi), "-l", str(limit), str(pdf), str(folder / "page")])))
    if sys.platform == "darwin" and (program := shutil.which("osascript") or "/usr/bin/osascript"):
        found.append(("PDFKit", lambda pdf, folder, dpi, limit, program=program: _run(
            [program, "-l", "JavaScript", "-e", _MAC_PAGES, str(pdf), str(folder), str(dpi), str(limit)])))
    if program := shutil.which("mutool"):
        found.append(("mutool", lambda pdf, folder, dpi, limit, program=program: _run(
            [program, "draw", "-q", "-r", str(dpi), "-o", str(folder / "page-%03d.png"), str(pdf), f"1-{limit}"])))
    if program := shutil.which("gs"):
        found.append(("Ghostscript", lambda pdf, folder, dpi, limit, program=program: _run(
            [program, "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=png16m", "-dTextAlphaBits=4", "-dGraphicsAlphaBits=4",
             f"-r{dpi}", f"-dLastPage={limit}", "-o", str(folder / "page-%03d.png"), str(pdf)])))
    if program := browser():
        found.append(("browser", lambda pdf, folder, dpi, limit, program=program: _browser_pages(program, pdf, folder, dpi, limit)))
    return found


# macOS draws PDF pages with PDFKit, which osascript reaches without an installation.
_MAC_PAGES = """
ObjC.import('Quartz'); ObjC.import('AppKit');
function run(given) {
  const pdf = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(given[0]));
  if (pdf.isNil() || pdf.isLocked) throw new Error('the PDF is damaged or protected by a password');
  const scale = Number(given[2]) / 72;
  for (let index = 0; index < Math.min(pdf.pageCount, Number(given[3])); index++) {
    const page = pdf.pageAtIndex(index), crop = page.boundsForBox(1).size, turned = page.rotation % 180 !== 0;
    const wide = Math.round((turned ? crop.height : crop.width) * scale), high = Math.round((turned ? crop.width : crop.height) * scale);
    const drawn = page.thumbnailOfSizeForBox($.NSMakeSize(wide, high), 1);
    const image = $.NSBitmapImageRep.imageRepWithData(drawn.TIFFRepresentation);
    const name = given[1] + '/page-' + String(index + 1).padStart(3, '0') + '.png';
    if (!image.representationUsingTypeProperties(4, $()).writeToFileAtomically($(name), true)) throw new Error('cannot write ' + name);
  }
}
"""


def _headless(program: str, folder: str) -> list[str]:
    command = [program, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
               # The profile is new and empty: a fixed key, so the browser asks for no password (macOS, Linux).
               "--use-mock-keychain", "--password-store=basic", f"--user-data-dir={folder}"]
    # Chromium's own sandbox does not start for root, as in a container.
    return [*command, "--no-sandbox"] if hasattr(os, "geteuid") and os.geteuid() == 0 else command


def _pdf_pages(data: bytes) -> tuple[int, float, float]:
    """The number of pages, and the width and height of the first in points."""
    texts = [data]
    for match in re.finditer(rb"/ObjStm\b.*?stream\r?\n", data, re.DOTALL):
        try:
            texts.append(zlib.decompressobj().decompress(data[match.end():]))
        except zlib.error:
            continue
    count = sum(len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", text)) for text in texts)
    box = next((match for text in texts if (match := re.search(
        rb"/MediaBox\s*\[\s*([\d.+-]+)\s+([\d.+-]+)\s+([\d.+-]+)\s+([\d.+-]+)", text))), None)
    left, low, right, high = (float(side) for side in box.groups()) if box else (0, 0, 595, 842)
    turned = any(re.search(rb"/Rotate\s+(90|270)\b", text) for text in texts)
    sides = (abs(right - left) or 595, abs(high - low) or 842)
    return max(1, count), *(sides[::-1] if turned else sides)


def _browser_pages(program: str, pdf: Path, folder: Path, dpi: int, limit: int) -> None:
    """The pages as a browser without a window shows them.

    The browser takes its picture when the page has loaded, and the PDF inside
    the page is drawn after that. So the page also holds an image that arrives
    two seconds later. Only this computer can reach the server, which serves
    this one file while the pictures are taken.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import secrets
    import threading
    import time

    data, secret = pdf.read_bytes(), secrets.token_urlsafe(16)
    count, wide, high = _pdf_pages(data)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            _, key, name = (self.path.split("/") + ["", ""])[:3]
            body, kind, status = b"", "text/plain", 200
            if key != secret:
                status = 404
            elif name == "file.pdf":
                body, kind = data, "application/pdf"
            elif name == "late":
                time.sleep(2)
            else:
                body, kind = (
                    f'<!doctype html><body style="margin:0;overflow:hidden"><embed src="/{secret}/file.pdf#page={int(name)}'
                    '&toolbar=0&navpanes=0&scrollbar=0&view=Fit" type="application/pdf" style="display:block;width:100vw;height:100vh">'
                    f'<img src="/{secret}/late" style="display:none">').encode(), "text/html"
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_values: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            for number in range(1, min(count, limit) + 1):
                _run([*_headless(program, profile), "--hide-scrollbars", f"--window-size={round(wide / 72 * dpi)},{round(high / 72 * dpi)}",
                      f"--screenshot={folder / f'page-{number:03d}.png'}", f"http://127.0.0.1:{server.server_port}/{secret}/{number}"])
    finally:
        server.shutdown()
        server.server_close()


def main(arguments: list[str]) -> int:
    try:
        return _main(arguments)
    except NothingFound as exc:
        print(exc, file=sys.stderr)
        return NOTHING_FOUND
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return 1


def _main(arguments: list[str]) -> int:
    if arguments[:1] == ["tools"]:
        for name, value in tools().items():
            print(f"{name}: {', '.join(value) if isinstance(value, list) else value or 'not found'}")
    elif arguments[:1] == ["pdf"] and len(arguments) == 3:
        print(to_pdf(arguments[1], arguments[2]))
    elif arguments[:1] == ["pages"] and len(arguments) == 3:
        print("\n".join(pages(arguments[1], arguments[2])))
    elif arguments[:1] == ["modern"] and len(arguments) == 3:
        print(modern(arguments[1], arguments[2]))
    elif arguments == ["leftovers"]:
        end_leftovers()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
