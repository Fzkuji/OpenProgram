"""What this computer has for Office files, a PDF of a file, and pictures of its pages.

    python convert.py tools
    python convert.py pdf report.docx report.pdf        (or .xlsx, .pptx, .html)
    python convert.py pages report.pdf pages-folder     (one PNG per page, to look at)

Nothing is installed and no window opens. A program that is not present is named in the error.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

TIMEOUT_S = 180
_WORD, _EXCEL, _POWERPOINT = {".docx", ".docm", ".doc", ".rtf", ".odt"}, {".xlsx", ".xlsm", ".xls", ".ods"}, {".pptx", ".pptm", ".ppt", ".odp"}
_LIBRARIES = {"python-docx": "docx", "openpyxl": "openpyxl", "python-pptx": "pptx", "reportlab": "reportlab",
              "pypdf": "pypdf", "Pillow": "PIL", "matplotlib": "matplotlib"}

# Each script takes the files from the environment, so a path needs no quoting.
# Macros in the file do not run, and a program the user has open stays open.
_OFFICE = {
    "Word": """
$app = New-Object -ComObject Word.Application
try {
  $app.Visible = $false; $app.DisplayAlerts = 0; $app.AutomationSecurity = 3
  $file = $app.Documents.Open($env:OFFICE_SOURCE, $false, $true)
  foreach ($table in $file.TablesOfContents) { $table.Update() }
  $file.ExportAsFixedFormat($env:OFFICE_TARGET, 17)
  $file.Close($false)
} finally { if ($app.Documents.Count -eq 0) { $app.Quit() } }
""",
    "Excel": """
$app = New-Object -ComObject Excel.Application
try {
  $app.Visible = $false; $app.DisplayAlerts = $false; $app.AutomationSecurity = 3
  $file = $app.Workbooks.Open($env:OFFICE_SOURCE, 0, $true)
  $app.CalculateFull()
  $file.ExportAsFixedFormat(0, $env:OFFICE_TARGET)
  $file.Close($false)
} finally { if ($app.Workbooks.Count -eq 0) { $app.Quit() } }
""",
    "PowerPoint": """
$app = New-Object -ComObject PowerPoint.Application
try {
  $app.DisplayAlerts = 1; $app.AutomationSecurity = 3
  $file = $app.Presentations.Open($env:OFFICE_SOURCE, -1, 0, 0)
  $file.SaveAs($env:OFFICE_TARGET, 32)
  $file.Close()
} finally { if ($app.Presentations.Count -eq 0) { $app.Quit() } }
""",
}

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
"""


def _run(command: list[str], env: dict[str, str] | None = None) -> None:
    done = subprocess.run(command, env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode:
        raise RuntimeError(f"{Path(command[0]).name} failed ({done.returncode}): {(done.stderr or done.stdout).strip()[-1500:]}")


def _powershell(script: str, env: dict[str, str]) -> None:
    program = shutil.which("powershell")
    if not program:
        raise RuntimeError("Windows PowerShell was not found")
    _run([program, "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference = 'Stop'\n" + script], env)


def _first(names: list[str], places: list[str]) -> str:
    found = next((path for name in names if (path := shutil.which(name))), "")
    return found or next((place for place in places if os.path.isfile(place)), "")


def _program_folders() -> list[str]:
    return [folder for name in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData") if (folder := os.environ.get(name))]


def libreoffice() -> str:
    places = [os.path.join(folder, "LibreOffice", "program", "soffice.exe") for folder in _program_folders()]
    return _first(["soffice", "libreoffice"], [*places, "/Applications/LibreOffice.app/Contents/MacOS/soffice"])


def browser() -> str:
    """Edge, Chrome or Chromium: each prints a page to a PDF without a window."""
    places = [os.path.join(folder, *path) for folder in _program_folders()
              for path in (("Microsoft", "Edge", "Application", "msedge.exe"), ("Google", "Chrome", "Application", "chrome.exe"))]
    places += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    return _first(["google-chrome", "chromium", "chromium-browser", "microsoft-edge", "msedge", "chrome"], places)


def microsoft_office() -> list[str]:
    """The Microsoft Office programs of a Windows computer that can be automated."""
    if sys.platform != "win32":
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
        "page pictures": "Windows.Data.Pdf" if sys.platform == "win32" else shutil.which("pdftoppm") or "",
        "Python libraries": [name for name, module in _LIBRARIES.items() if importlib.util.find_spec(module)],
        "Node": shutil.which("node") or "",
    }


def to_pdf(source: str | Path, target: str | Path) -> str:
    """A PDF of an Office file or an HTML page. Word also updates the table of contents."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower()
    if suffix in (".html", ".htm"):
        _print_page(source, target)
    else:
        kind = next((name for name, held in (("Word", _WORD), ("Excel", _EXCEL), ("PowerPoint", _POWERPOINT)) if suffix in held), "")
        if not kind:
            raise ValueError(f"no PDF of a {suffix or 'file without an extension'}: write it as HTML first")
        failed = ""
        if kind in microsoft_office():
            try:
                _powershell(_OFFICE[kind], {"OFFICE_SOURCE": str(source), "OFFICE_TARGET": str(target)})
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                failed = f" Microsoft {kind}: {exc}"
        if not target.is_file() or failed:
            _with_libreoffice(source, target, kind, failed)
    if not target.is_file():
        raise RuntimeError(f"no PDF was written for {source}")
    return str(target)


def _with_libreoffice(source: Path, target: Path, kind: str, failed: str) -> None:
    program = libreoffice()
    if not program:
        raise RuntimeError(f"a PDF of {source.name} needs Microsoft {kind} on Windows, or LibreOffice; neither did it here.{failed}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        # A profile of its own: with the user's, a LibreOffice that is open takes the job and drops it.
        profile = (Path(folder) / "profile").as_uri()
        _run([program, f"-env:UserInstallation={profile}", "--headless", "--convert-to", "pdf", "--outdir", folder, str(source)])
        made = Path(folder) / f"{source.stem}.pdf"
        if not made.is_file():
            raise RuntimeError(f"LibreOffice wrote no PDF for {source.name}")
        shutil.copyfile(made, target)


def _print_page(source: Path, target: Path) -> None:
    program = browser()
    if not program:
        raise RuntimeError("a PDF of an HTML page needs Edge, Chrome or Chromium; none was found")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        _run([program, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions", f"--user-data-dir={folder}",
              "--no-pdf-header-footer", f"--print-to-pdf={target}", source.as_uri()])


def pages(pdf: str | Path, folder: str | Path, *, dpi: int = 90, limit: int = 40) -> list[str]:
    """PNG pictures of a PDF's pages, ``page-001.png`` and so on, in ``folder``."""
    pdf, folder = Path(pdf).resolve(), Path(folder).resolve()
    if not pdf.is_file():
        raise FileNotFoundError(pdf)
    folder.mkdir(parents=True, exist_ok=True)
    if program := shutil.which("pdftoppm"):
        _run([program, "-png", "-r", str(dpi), "-l", str(limit), str(pdf), str(folder / "page")])
    elif sys.platform == "win32":
        _powershell(_WINDOWS_PAGES, {"OFFICE_SOURCE": str(pdf), "OFFICE_TARGET": str(folder), "OFFICE_DPI": str(dpi), "OFFICE_PAGES": str(limit)})
    else:
        raise RuntimeError("pictures of the pages need pdftoppm (Poppler); it was not found")
    return sorted(str(path) for path in folder.glob("page-*.png"))


def main(arguments: list[str]) -> int:
    if arguments[:1] == ["tools"]:
        for name, value in tools().items():
            print(f"{name}: {', '.join(value) if isinstance(value, list) else value or 'not found'}")
    elif arguments[:1] == ["pdf"] and len(arguments) == 3:
        print(to_pdf(arguments[1], arguments[2]))
    elif arguments[:1] == ["pages"] and len(arguments) == 3:
        print("\n".join(pages(arguments[1], arguments[2])))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
