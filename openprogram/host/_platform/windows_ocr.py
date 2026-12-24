"""Text in an image, read by the OCR engine Windows ships (``Windows.Media.Ocr``).

It needs no download: Windows Media OCR reads the languages of the user's
profile whose recognizer is installed (Chinese on a Chinese Windows,
English everywhere). PowerShell 5.1, present on every Windows 10 and 11,
reaches the WinRT API without any Python binding.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result }
$engines = @([Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages())
if ($env:OPENPROGRAM_OCR_LANGUAGES -eq 'all') {
  foreach ($language in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
    if ($engines.Count -lt 4 -and -not ($engines | Where-Object { $_ -and $_.RecognizerLanguage.LanguageTag -eq $language.LanguageTag })) {
      $engines += [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
    }
  }
}
$engines = @($engines | Where-Object { $_ })
if ($engines.Count -eq 0) { exit 3 }
foreach ($path in $env:OPENPROGRAM_OCR_IMAGES -split '\|') {
try {
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$result = $null
foreach ($engine in $engines) {
  $one = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
  # A recognizer reads another script as a few wrong letters: the one that finds clearly more text is the right one.
  if ($null -eq $result -or $one.Text.Length -gt 1.3 * $result.Text.Length) { $result = $one }
}
$lines = @(foreach ($line in $result.Lines) {
  $r = @($line.Words | ForEach-Object { $_.BoundingRect })
  $x0 = ($r | Measure-Object -Property X -Minimum).Minimum
  $y0 = ($r | Measure-Object -Property Y -Minimum).Minimum
  $x1 = ($r | ForEach-Object { $_.X + $_.Width } | Measure-Object -Maximum).Maximum
  $y1 = ($r | ForEach-Object { $_.Y + $_.Height } | Measure-Object -Maximum).Maximum
  [pscustomobject]@{ text = $line.Text; box = @($x0, $y0, ($x1 - $x0), ($y1 - $y0)) }
})
ConvertTo-Json -InputObject $lines -Compress -Depth 4
} catch { '[]' } finally { if ($stream) { $stream.Dispose(); $stream = $null } }
}
"""

# Windows Media OCR puts a space between every CJK character of a line.
_CJK_GAP = re.compile(r"(?<=[　-鿿가-힯＀-￯]) (?=[　-鿿가-힯＀-￯])")


def tidy(text: str) -> str:
    return _CJK_GAP.sub("", " ".join(str(text).split()))


def lines_from_json(output: str) -> list[dict]:
    """The script's JSON as ``[{text, box: [x, y, w, h]}]``, blank lines dropped."""
    try:
        found = json.loads(output or "[]")
    except ValueError:
        return []
    if isinstance(found, dict):
        found = [found]
    out = []
    for item in found if isinstance(found, list) else []:
        box = item.get("box") if isinstance(item, dict) else None
        text = tidy(item.get("text", "")) if isinstance(item, dict) else ""
        if text and isinstance(box, list) and len(box) == 4:
            out.append({"text": text, "box": [float(v or 0) for v in box]})
    return out


def recognize(png: bytes) -> list[dict]:
    """Lines of text in a PNG, in its pixels; empty where the engine is missing."""
    return (recognize_all([png]) or [[]])[0] if png else []


def recognize_all(pngs: list[bytes], *, every_language: bool = False) -> list[list[dict]] | None:
    """The same for several PNGs, read by one process; ``None`` where the engine or its languages are missing.

    ``every_language`` tries each installed recognizer, not only that of the profile's first language.
    """
    paths: list[str] = []
    try:
        for png in pngs:
            handle, path = tempfile.mkstemp(suffix=".png")
            paths.append(path)
            with os.fdopen(handle, "wb") as file:
                file.write(png)
        command = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", command],
            capture_output=True, timeout=60 + 10 * len(paths),
            env={**os.environ, "OPENPROGRAM_OCR_IMAGES": "|".join(paths), "OPENPROGRAM_OCR_LANGUAGES": "all" if every_language else ""},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        found = done.stdout.decode("utf-8", "replace").splitlines()
        return [lines_from_json(line) for line in found] if done.returncode == 0 and len(found) == len(paths) else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass


__all__ = ["lines_from_json", "recognize", "recognize_all", "tidy"]
