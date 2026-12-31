"""Workdir / folder picker endpoints + history / canvas readers.

Filesystem-side endpoints used by the UI for picking working directories,
listing prior conversation history, and reading the canvas markdown file.
"""
from __future__ import annotations

import atexit
from contextlib import suppress
import json
import os
import select
import subprocess
import sys
import threading

from fastapi import Depends
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import tr
from .limited_callers import refuse_outside_projects

_MACOS_PANEL_HELPER_CODE = r"""
import ctypes, json, os, select, sys

cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
cg.CGSessionCopyCurrentDictionary.argtypes = []
cf.CFRelease.restype = None
cf.CFRelease.argtypes = [ctypes.c_void_p]

sess = cg.CGSessionCopyCurrentDictionary()
if not sess:
    sys.stdout.write(json.dumps({"ready": False, "headless": True}) + "\n")
    sys.stdout.flush()
    sys.exit(0)
cf.CFRelease(sess)

objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
objc.objc_getClass.restype = ctypes.c_void_p
objc.objc_getClass.argtypes = [ctypes.c_char_p]
objc.sel_registerName.restype = ctypes.c_void_p
objc.sel_registerName.argtypes = [ctypes.c_char_p]

msg_ptr_0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
msg_ptr_1ptr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
msg_ptr_1cstr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(("objc_msgSend", objc))
msg_cstr_0 = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
msg_void_0 = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
msg_void_1ptr = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
msg_void_1bool = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
msg_bool_1long = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
msg_long_0 = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

CLS_POOL = objc.objc_getClass(b"NSAutoreleasePool")
CLS_APP = objc.objc_getClass(b"NSApplication")
CLS_PANEL = objc.objc_getClass(b"NSOpenPanel")
CLS_STR = objc.objc_getClass(b"NSString")
CLS_URL = objc.objc_getClass(b"NSURL")

SEL_ALLOC = objc.sel_registerName(b"alloc")
SEL_INIT = objc.sel_registerName(b"init")
SEL_DRAIN = objc.sel_registerName(b"drain")
SEL_SHARED = objc.sel_registerName(b"sharedApplication")
SEL_POLICY = objc.sel_registerName(b"setActivationPolicy:")
SEL_ACTIVATE = objc.sel_registerName(b"activateIgnoringOtherApps:")
SEL_OPEN_PANEL = objc.sel_registerName(b"openPanel")
SEL_CHOOSE_FILES = objc.sel_registerName(b"setCanChooseFiles:")
SEL_CHOOSE_DIRS = objc.sel_registerName(b"setCanChooseDirectories:")
SEL_CREATE_DIRS = objc.sel_registerName(b"setCanCreateDirectories:")
SEL_MULTI = objc.sel_registerName(b"setAllowsMultipleSelection:")
SEL_MSG = objc.sel_registerName(b"setMessage:")
SEL_TITLE = objc.sel_registerName(b"setTitle:")
SEL_DIR_URL = objc.sel_registerName(b"setDirectoryURL:")
SEL_ORDER_FRONT = objc.sel_registerName(b"orderFrontRegardless")
SEL_RUN_MODAL = objc.sel_registerName(b"runModal")
SEL_ORDER_OUT = objc.sel_registerName(b"orderOut:")
SEL_URL = objc.sel_registerName(b"URL")
SEL_PATH = objc.sel_registerName(b"path")
SEL_UTF8 = objc.sel_registerName(b"UTF8String")
SEL_STR_UTF8 = objc.sel_registerName(b"stringWithUTF8String:")
SEL_FILE_URL = objc.sel_registerName(b"fileURLWithPath:")

app = msg_ptr_0(CLS_APP, SEL_SHARED)
# NSApplicationActivationPolicyAccessory (1): no Dock icon, can present key panels.
msg_bool_1long(app, SEL_POLICY, 1)

sys.stdout.write(json.dumps({"ready": True}) + "\n")
sys.stdout.flush()

while True:
    readable, _, _ = select.select([sys.stdin], [], [], 600.0)
    if not readable:
        break
    line = sys.stdin.readline()
    if not line:
        break
    req = json.loads(line)
    if req.get("op") == "ping":
        sys.stdout.write(json.dumps({"ok": True}) + "\n")
        sys.stdout.flush()
        continue
    pool = msg_ptr_0(msg_ptr_0(CLS_POOL, SEL_ALLOC), SEL_INIT)
    try:
        panel = msg_ptr_0(CLS_PANEL, SEL_OPEN_PANEL)
        msg_void_1bool(panel, SEL_CHOOSE_FILES, False)
        msg_void_1bool(panel, SEL_CHOOSE_DIRS, True)
        msg_void_1bool(panel, SEL_CREATE_DIRS, True)
        msg_void_1bool(panel, SEL_MULTI, False)
        prompt = req.get("prompt") or "Select working directory"
        ns_prompt = msg_ptr_1cstr(CLS_STR, SEL_STR_UTF8, prompt.encode("utf-8"))
        msg_void_1ptr(panel, SEL_MSG, ns_prompt)
        msg_void_1ptr(panel, SEL_TITLE, ns_prompt)
        start = req.get("start") or ""
        if start and os.path.isdir(start):
            ns_start = msg_ptr_1cstr(CLS_STR, SEL_STR_UTF8, start.encode("utf-8"))
            ns_url = msg_ptr_1ptr(CLS_URL, SEL_FILE_URL, ns_start)
            msg_void_1ptr(panel, SEL_DIR_URL, ns_url)
        msg_void_1bool(app, SEL_ACTIVATE, True)
        msg_void_0(panel, SEL_ORDER_FRONT)
        resp = msg_long_0(panel, SEL_RUN_MODAL)
        msg_void_1ptr(panel, SEL_ORDER_OUT, None)
        chosen = None
        if resp == 1:
            url = msg_ptr_0(panel, SEL_URL)
            if url:
                ns_path = msg_ptr_0(url, SEL_PATH)
                if ns_path:
                    raw = msg_cstr_0(ns_path, SEL_UTF8)
                    if raw:
                        chosen = raw.decode("utf-8")
                        if chosen != "/":
                            chosen = chosen.rstrip("/")
        sys.stdout.write(json.dumps({"path": chosen}) + "\n")
        sys.stdout.flush()
    finally:
        msg_void_0(pool, SEL_DRAIN)
"""


class _HeadlessMacosError(RuntimeError):
    """Raised when no Aqua GUI session exists on macOS (e.g. headless SSH)."""


class _MacosPanelHelper:
    """Lazy persistent macOS NSOpenPanel helper process.

    Keeps the macOS ``openAndSavePanelService`` XPC connection warm across
    picks (~100 ms per open vs 1.5-3.5 s for ``osascript`` + ``System Events``)
    and needs no macOS Automation TCC permission. Exits automatically after
    10 minutes idle or on worker shutdown.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None

    def close(self) -> None:
        with self._lock:
            self._kill_locked()

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        with suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            with suppress(OSError, subprocess.SubprocessError):
                proc.kill()
                proc.wait(timeout=1.0)

    @staticmethod
    def _readline(proc: subprocess.Popen[str], timeout: float) -> str | None:
        if proc.stdout is None:
            return None
        readable, _, _ = select.select([proc.stdout], [], [], timeout)
        if not readable:
            return None
        return proc.stdout.readline()

    def _ensure_started_locked(self) -> subprocess.Popen[str] | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill_locked()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", _MACOS_PANEL_HELPER_CODE],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError:
            return None
        self._proc = proc
        line = self._readline(proc, 10.0)
        if not line:
            self._kill_locked()
            return None
        try:
            hello = json.loads(line)
        except ValueError:
            self._kill_locked()
            return None
        if hello.get("ready"):
            return proc
        self._kill_locked()
        if hello.get("headless"):
            raise _HeadlessMacosError("no macOS GUI session")
        return None

    def pick(self, start: str, *, timeout: float = 610.0) -> tuple[str | None, bool] | None:
        """Open ``NSOpenPanel`` via the warm helper.

        Returns ``(path_or_None, unsupported)`` when handled, or ``None`` if
        the helper could not run and the caller should fall back to AppleScript.
        """
        with self._lock:
            try:
                proc = self._ensure_started_locked()
            except _HeadlessMacosError:
                return None, True
            if proc is None or proc.stdin is None:
                return None
            request = json.dumps({"start": start, "prompt": tr("Select working directory", "选择工作目录")}) + "\n"
            try:
                proc.stdin.write(request)
                proc.stdin.flush()
            except OSError:
                self._kill_locked()
                return None
            line = self._readline(proc, timeout)
            if not line:
                timed_out = proc.poll() is None
                self._kill_locked()
                return (None, False) if timed_out else None
            try:
                reply = json.loads(line)
            except ValueError:
                self._kill_locked()
                return None
            chosen = reply.get("path")
            if isinstance(chosen, str) and chosen:
                if chosen != "/":
                    chosen = chosen.rstrip("/")
                return (chosen or None), False
            return None, False


_macos_panel_helper = _MacosPanelHelper()
atexit.register(_macos_panel_helper.close)


def _pick_folder_macos_applescript(start: str) -> tuple[str | None, bool]:
    """Fallback macOS picker via ``osascript`` + ``System Events``."""
    location = start or os.path.expanduser("~")
    safe = location.replace("\\", "\\\\").replace('"', '\\"')
    # AppleScript defaults `tell application` blocks to a 120 s AppleEvent
    # timeout (-1712). Extend it to match the subprocess wait so browsing
    # deep or mounted cloud folders does not silently abort at 2 minutes.
    script = (
        'with timeout of 600 seconds\n'
        '  tell application "System Events"\n'
        '    activate\n'
        '    set chosenFolder to choose folder with prompt '
        '"Select working directory" default location '
        f'POSIX file "{safe}"\n'
        '  end tell\n'
        'end timeout\n'
        'return POSIX path of chosenFolder'
    )
    r = subprocess.run(
        ["osascript", "-e", script], capture_output=True, text=True, timeout=610
    )
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if not err or "(-128)" in err or "(-1712)" in err:
            return None, False  # cancelled or timed out
        return None, True  # System Events unavailable or Automation denied
    chosen = r.stdout.strip()
    if chosen != "/":
        chosen = chosen.rstrip("/")
    return (chosen or None), False


def _pick_folder_native(start: str):
    """Open the OS-native directory chooser and block until the user
    picks or cancels.

    Returns ``(chosen_path_or_None, unsupported)``:
      * ``("/abs/path", False)`` — user picked a folder
      * ``(None, False)``        — user cancelled (native dialog ran)
      * ``(None, True)``         — no native dialog available on this OS

    Cross-platform: macOS warm ``NSOpenPanel`` helper (fallback: ``osascript``)
    / Windows ``IFileOpenDialog`` via PowerShell (STA) / Linux ``zenity`` →
    ``kdialog``. In every case we try to bring the dialog to the foreground,
    since the worker is a detached process and its windows otherwise open
    *behind* the browser.
    """
    import base64

    plat = sys.platform
    if plat == "darwin":
        result = _macos_panel_helper.pick(start)
        if result is not None:
            return result
        return _pick_folder_macos_applescript(start)

    if plat == "win32":
        # Modern folder picker. We drive the Vista+ Common Item Dialog
        # (IFileOpenDialog with FOS_PICKFOLDERS) over COM interop, so the
        # user gets the rich Explorer-style chooser — address bar, sidebar,
        # search, quick-access, New folder — instead of the legacy
        # SHBrowseForFolder tree that WinForms FolderBrowserDialog shows
        # under .NET Framework / Windows PowerShell 5.1. This needs no
        # PowerShell 7. A zero-opacity TopMost form owns the dialog so it
        # surfaces above the browser (the worker is a detached process).
        cs = """
using System;
using System.Runtime.InteropServices;
namespace OPFolder {
  [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IFileDialog {
    [PreserveSig] int Show(IntPtr parent);
    void SetFileTypes(uint c, IntPtr p);
    void SetFileTypeIndex(uint i);
    void GetFileTypeIndex(out uint pi);
    void Advise(IntPtr e, out uint c);
    void Unadvise(uint c);
    void SetOptions(uint o);
    void GetOptions(out uint o);
    void SetDefaultFolder(IShellItem psi);
    void SetFolder(IShellItem psi);
    void GetFolder(out IShellItem ppsi);
    void GetCurrentSelection(out IShellItem ppsi);
    void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string n);
    void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string n);
    void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string t);
    void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string t);
    void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string l);
    void GetResult(out IShellItem ppsi);
    void AddPlace(IShellItem psi, int fdap);
    void SetDefaultExtension([MarshalAs(UnmanagedType.LPWStr)] string e);
    void Close(int hr);
    void SetClientGuid(ref Guid g);
    void ClearClientData();
    void SetFilter(IntPtr f);
  }
  [ComImport, Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IShellItem {
    void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
    void GetParent(out IShellItem ppsi);
    void GetDisplayName(uint sigdn, [MarshalAs(UnmanagedType.LPWStr)] out string name);
    void GetAttributes(uint mask, out uint attribs);
    void Compare(IShellItem psi, uint hint, out int order);
  }
  [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
  public class FileOpenDialog { }
  public static class Picker {
    const uint FOS_PICKFOLDERS = 0x20;
    const uint FOS_FORCEFILESYSTEM = 0x40;
    const uint SIGDN_FILESYSPATH = 0x80058000;
    [DllImport("shell32.dll", CharSet=CharSet.Unicode)]
    static extern int SHCreateItemFromParsingName([MarshalAs(UnmanagedType.LPWStr)] string path, IntPtr pbc, ref Guid riid, [MarshalAs(UnmanagedType.Interface)] out IShellItem ppv);
    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr ctx);
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    public static void Dpi() {
      // Render crisp on high-DPI / scaled displays. Per-thread DPI context
      // can be set at runtime (the process-wide call fails once the host
      // already owns windows, e.g. the PowerShell console). -4 =
      // PER_MONITOR_AWARE_V2, -3 = PER_MONITOR_AWARE; fall back to
      // system-DPI awareness on older Windows.
      try {
        IntPtr r = SetThreadDpiAwarenessContext((IntPtr)(-4));
        if (r == IntPtr.Zero) r = SetThreadDpiAwarenessContext((IntPtr)(-3));
        if (r == IntPtr.Zero) SetProcessDPIAware();
      } catch { try { SetProcessDPIAware(); } catch {} }
    }
    public static string Pick(string start, IntPtr owner) {
      IFileDialog dlg = (IFileDialog)(new FileOpenDialog());
      uint opts; dlg.GetOptions(out opts);
      dlg.SetOptions(opts | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM);
      try { dlg.SetTitle("Select working directory"); } catch {}
      if (!String.IsNullOrEmpty(start)) {
        try {
          Guid iid = new Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe");
          IShellItem si;
          if (SHCreateItemFromParsingName(start, IntPtr.Zero, ref iid, out si) == 0 && si != null) dlg.SetFolder(si);
        } catch {}
      }
      int hr = dlg.Show(owner);
      if (hr != 0) return null;
      IShellItem res; dlg.GetResult(out res);
      string p; res.GetDisplayName(SIGDN_FILESYSPATH, out p);
      return p;
    }
  }
}
""".strip("\n")
        ps_script = "\n".join([
            "Add-Type -AssemblyName System.Windows.Forms | Out-Null",
            "Add-Type -TypeDefinition @'",
            cs,
            "'@ -ErrorAction Stop | Out-Null",
            "[OPFolder.Picker]::Dpi()",
            "$t = New-Object System.Windows.Forms.Form",
            "$t.TopMost = $true; $t.ShowInTaskbar = $false; $t.Opacity = 0",
            "$t.Show() | Out-Null; $t.Activate()",
            # Both paths travel as Base64 of their UTF-8 bytes: the console's code page
            # has no letter for every folder name, and a quotation mark ends no string.
            "$start = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
            f"'{base64.b64encode(start.encode('utf-8')).decode('ascii')}'))",
            "$p = [OPFolder.Picker]::Pick($start, $t.Handle)",
            "$t.Close()",
            "if ($p) { [Console]::Out.Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($p))) }",
        ])
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        # IFileOpenDialog is a UI COM object → needs an STA apartment.
        # powershell.exe (always present) renders it richly; pwsh works too.
        for exe in ("powershell.exe", "pwsh.exe"):
            try:
                r = subprocess.run(
                    [exe, "-NoProfile", "-STA", "-EncodedCommand", encoded],
                    capture_output=True, timeout=600,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except FileNotFoundError:
                continue  # this shell isn't installed — try the next
            if r.returncode != 0:
                continue  # this shell errored — try the next
            return (base64.b64decode(r.stdout).decode("utf-8") or None), False
        return None, True  # no usable PowerShell found

    # Linux / other: GTK (zenity) then KDE (kdialog).  A worker commonly
    # runs on a headless Linux server while the Web UI is opened from a
    # different machine.  Merely finding ``zenity`` in PATH does not make a
    # native picker usable there: without an X11 or Wayland display it exits
    # non-zero, which used to look exactly like a user cancellation and kept
    # the Web UI from offering its manual-path fallback.
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None, True

    for cmd in (
        ["zenity", "--file-selection", "--directory",
         "--title=Select working directory", f"--filename={start}/"],
        ["kdialog", "--getexistingdirectory", start],
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except FileNotFoundError:
            continue
        if r.returncode == 0:
            return (r.stdout.strip() or None), False
        # Both tools use exit 1 with no diagnostic for an ordinary Cancel.
        # A different code, or stderr output, means the frontend could not
        # start (missing display plugin, broken DBus session, etc.); try the
        # next desktop integration before declaring native picking absent.
        if r.returncode == 1 and not (r.stderr or "").strip():
            return None, False
    return None, True  # no native chooser found


def register(app):
    @app.post("/api/pick-folder")
    async def pick_folder(body: dict = None):
        """Open the OS-native folder chooser (macOS / Windows / Linux).

        Returns ``{"path": "<chosen>"}`` on success, ``{"path": null}``
        if the user cancelled, or ``{"path": null, "unsupported": true}``
        when no native dialog is available — the UI then falls back to a
        manual path input.  Posting ``manual_path`` validates that fallback
        on the worker host without attempting to open a graphical dialog.
        """
        import asyncio
        import pathlib
        payload = body or {}
        if "manual_path" in payload:
            raw_path = payload.get("manual_path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return JSONResponse(
                    content={"path": None, "error": tr("folder path is required", "需要文件夹路径")},
                    status_code=400,
                )
            raw_path = raw_path.strip()
            # File Explorer's "Copy as path" puts the path in quotation marks.
            if len(raw_path) > 2 and raw_path[0] == raw_path[-1] == '"':
                raw_path = raw_path[1:-1].strip()
            expanded = os.path.expanduser(raw_path)  # noqa: ASYNC240 - path arithmetic, no I/O
            if not os.path.isabs(expanded):
                return JSONResponse(
                    content={"path": None, "error": tr("folder path must be absolute", "文件夹路径必须是绝对路径")},
                    status_code=400,
                )
            path = os.path.abspath(expanded)  # noqa: ASYNC240 - path arithmetic, no I/O
            if not os.path.isdir(path):  # noqa: ASYNC240 - one stat of a local folder
                return JSONResponse(
                    content={"path": None, "error": tr(f"not a directory: {raw_path}", f"不是文件夹：{raw_path}")},
                    status_code=400,
                )
            return JSONResponse(content={"path": path, "unsupported": False})

        raw_start = (payload.get("start") or "").strip() if isinstance(payload.get("start"), str) else ""
        if raw_start:
            candidate = os.path.abspath(os.path.expanduser(raw_start))  # noqa: ASYNC240 - path arithmetic, no I/O
            if os.path.isdir(candidate):  # noqa: ASYNC240 - one stat of a local folder
                start = candidate
            else:
                parent = os.path.dirname(candidate)
                start = parent if parent and os.path.isdir(parent) else str(pathlib.Path.home())  # noqa: ASYNC240
        else:
            # On macOS leaving start empty lets NSOpenPanel open at its
            # remembered folder instead of re-enumerating all home-dir mounts.
            start = "" if sys.platform == "darwin" else str(pathlib.Path.home())
        try:
            # Run the blocking dialog off the event loop so the worker
            # stays responsive while it's open (it can be open for a
            # while).
            loop = asyncio.get_running_loop()
            path, unsupported = await loop.run_in_executor(
                None, _pick_folder_native, start
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                content={"path": None, "error": str(exc), "unsupported": True}
            )
        return JSONResponse(content={"path": path, "unsupported": unsupported})

    @app.get("/api/canvas", dependencies=[Depends(refuse_outside_projects)])
    def get_canvas(path: str = None):
        """Return the current canvas.md content + path + mtime."""
        import os as _os
        from openprogram.programs.tools.interaction.canvas import _resolve_path, _BLOCK_RE
        resolved = _resolve_path(path)
        try:
            st = _os.stat(resolved)
            mtime = int(st.st_mtime * 1000)
            with open(resolved, "r", encoding="utf-8") as f:
                content = f.read()
        except FileNotFoundError:
            return JSONResponse(content={
                "path": resolved, "content": "", "mtime": 0,
                "blocks": [], "exists": False,
            })
        blocks = [
            {"id": m.group("id"), "length": len(m.group("body"))}
            for m in _BLOCK_RE.finditer(content)
        ]
        return JSONResponse(content={
            "path": resolved,
            "content": content,
            "mtime": mtime,
            "blocks": blocks,
            "exists": True,
        })
