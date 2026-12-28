"""Window-local file references for macOS Live Control. Pointer gestures only observe drops."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import secrets
import stat
import time
from typing import Any, Callable

from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks


@dataclass(frozen=True)
class Identity:
    path: Path
    device: int
    inode: int
    kind: int
    size: int | None
    modified: int | None

    @classmethod
    def read(cls, path: Path) -> Identity:
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        return cls(path, info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
                   None if directory else info.st_size, None if directory else info.st_mtime_ns)


@dataclass(frozen=True)
class Item:
    label: str
    entry: Identity
    parent: Identity
    folder: Identity | None
    read_only: bool


@dataclass(frozen=True)
class Reference:
    pid: int
    window: int
    listing: object
    element: Any
    item: Item
    expires: float


def _folder_handler(app) -> bool:
    """Only accept local file metadata from the OS-selected folder handler."""
    try:
        import AppKit
        import Foundation as f

        folder = f.NSURL.fileURLWithPath_isDirectory_("/", True)
        handler = AppKit.NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(folder)
        return bool(handler and app.bundleURL() == handler and not app.isTerminated())
    except Exception:
        return False


def _item(comp, win, element) -> Item | None:
    """Resolve a live AX file reference, including a directory alias, without mounting anything."""
    import Foundation as f

    attr = comp._attr
    name = attr(element, "AXFilename")
    if not name or attr(element, "AXWindow") != win or attr(element, "AXRole") not in (
            "AXImage", "AXTextField", "AXStaticText"):
        return None
    url = attr(element, "AXURL")
    if not url or not hasattr(url, "isFileURL") or not url.isFileURL() or not url.isFileReferenceURL():
        return None
    url = url.filePathURL()
    if not url:
        return None
    manager = f.NSFileManager.defaultManager()
    if name not in (url.lastPathComponent(), manager.displayNameAtPath_(url.path())):
        return None
    parent = url.URLByDeletingLastPathComponent()
    document = attr(win, "AXDocument")
    if document:
        directory = f.NSURL.URLWithString_(document) if isinstance(document, str) else document
        if not directory or not directory.isFileURL() or directory.filePathURL().path() != parent.path():
            return None
    elif attr(win, "AXTitle") not in (parent.lastPathComponent(), manager.displayNameAtPath_(parent.path())):
        return None
    # Offscreen rows in a scroll view may still be in the accessibility tree.
    bounds, rect = comp._frame(win), comp._frame(element)
    if not rect or not bounds or min(rect[2:]) <= 0 or not all(
            bounds[i] <= rect[i] + rect[i + 2] / 2 < bounds[i] + bounds[i + 2] for i in (0, 1)):
        return None

    def properties(value):
        keys = [f.NSURLVolumeIsLocalKey, f.NSURLVolumeIsReadOnlyKey, f.NSURLIsDirectoryKey,
                f.NSURLIsPackageKey, f.NSURLIsAliasFileKey, f.NSURLIsVolumeKey, f.NSURLIsUbiquitousItemKey]
        values, error = value.resourceValuesForKeys_error_(keys, None)
        if error or not values or not values.get(f.NSURLVolumeIsLocalKey) or values.get(f.NSURLIsUbiquitousItemKey):
            return None
        return values

    values = properties(url)
    if not values or values.get(f.NSURLIsVolumeKey):
        return None
    entry = Identity.read(Path(str(url.path())))
    read_only = bool(values.get(f.NSURLVolumeIsReadOnlyKey))
    if stat.S_ISLNK(entry.kind) or values.get(f.NSURLIsAliasFileKey):
        flags = f.NSURLBookmarkResolutionWithoutUI | f.NSURLBookmarkResolutionWithoutMounting
        url, error = f.NSURL.URLByResolvingAliasFileAtURL_options_error_(url, flags, None)
        if error or not url or not url.isFileURL() or not (values := properties(url)):
            return None
    folder = None
    if values.get(f.NSURLIsDirectoryKey) and not values.get(f.NSURLIsPackageKey):
        folder = Identity.read(Path(str(url.path())).resolve(strict=True))
    return Item(str(name), entry, Identity.read(entry.path.parent), folder, read_only)


def listing(comp, app, win, window: int, nodes, handles) -> tuple[list, dict]:
    """Only display names and short-lived opaque references go to the model."""
    rows, refs = [], {}
    if not _folder_handler(app):
        return rows, refs
    group, seen = object(), set()
    for node, element in zip(nodes, handles):
        if node.role not in ("AXImage", "AXTextField", "AXStaticText"):
            continue
        try:
            item = _item(comp, win, element)
        except Exception:
            continue
        if not item or item.entry in seen:
            continue
        seen.add(item.entry)
        key = secrets.token_hex(8)
        refs[key] = Reference(int(app.processIdentifier()), window, group, element, item, time.monotonic() + 45)
        row = {"name": item.label, "ref": key, "kind": "folder" if item.folder else "item"}
        if item.folder and item.folder != item.entry:
            row["resolves_to"] = item.folder.path.name
        if item.read_only:
            row["read_only"] = True
        rows.append(row)
        if len(rows) >= 60:
            break
    return rows, refs


@dataclass(frozen=True)
class Transfer:
    source: Reference
    destination: Reference

    @property
    def pid(self) -> int:
        return self.source.pid

    @property
    def window(self) -> int:
        return self.source.window

    @classmethod
    def select(cls, refs, step: dict) -> Transfer:
        first, second = step.get("ref"), step.get("folder_ref")
        if not isinstance(first, str) or not isinstance(second, str):
            raise ValueError("read the two file references first")
        a, b = refs.get(first), refs.get(second)
        if (not isinstance(a, Reference) or not isinstance(b, Reference) or a.listing is not b.listing
                or a.pid != b.pid or a.window != b.window or step.get("window") != a.window
                or a.item.entry == b.item.entry or not b.item.folder):
            raise ValueError("use an item and a folder from the same window read")
        return cls(refs.pop(first), refs.pop(second))

    def apply(self, comp, app, win, *, move: bool, allowed: Callable, check: Callable) -> dict:
        src, dst = self.source.item, self.destination.item
        folder = dst.folder
        if not folder or src.parent != dst.parent or folder.path.is_relative_to(src.entry.path):
            raise ValueError("invalid destination folder")
        if move and (src.read_only or src.entry.device != folder.device):
            raise ValueError("the source cannot be moved in place; copy instead if requested")

        def current() -> None:
            check()
            if time.monotonic() >= min(self.source.expires, self.destination.expires):
                raise ValueError("file references expired, read the window again")

        current()
        # Claiming the application can yield. Resolve both live items and check the
        # filesystem only after that claim, leaving no UI callbacks before dispatch.
        allowed()
        if (not _folder_handler(app) or comp._ax_window_id(win) != self.window
                or comp._attr(win, "AXSheets") or comp._attr(win, "AXMinimized")):
            raise ValueError("file window changed")
        try:
            for ref in (self.source, self.destination):
                if _item(comp, win, ref.element) != ref.item:
                    raise ValueError("file item or folder changed, read the window again")
            return _transfer(src, dst, move, current)
        except ValueError:
            raise
        except Exception:
            raise ValueError("cannot verify the file operation; inspect the destination before retrying") from None


def _transfer(src: Item, dst: Item, move: bool, check: Callable) -> dict:
    import Foundation as f

    folder = dst.folder
    assert folder
    source = src.entry.path
    target = folder.path / source.name
    manager = f.NSFileManager.defaultManager()
    operation = manager.moveItemAtURL_toURL_error_ if move else manager.copyItemAtURL_toURL_error_
    old, new = f.NSURL.fileURLWithPath_(str(source)), f.NSURL.fileURLWithPath_(str(target))
    if target.exists() or target.is_symlink():
        raise ValueError("destination already contains this name; nothing replaced")
    if any(Identity.read(i.path) != i for i in (src.parent, src.entry, dst.entry, folder)):
        raise ValueError("items changed; read the window again")
    check()
    done, error = operation(old, new, None)
    if not done or error:
        code = int(error.code()) if error else "unknown"
        raise ValueError(f"file operation failed (macOS {code}); inspect the destination")
    landed = Identity.read(target)
    if move:
        ok = ((landed.device, landed.inode) == (src.entry.device, src.entry.inode)
              and not source.exists() and not source.is_symlink())
    else:
        ok = (Identity.read(source) == src.entry and landed.kind == src.entry.kind
              and landed.size == src.entry.size and manager.contentsEqualAtPath_andPath_(str(source), str(target)))
    if not ok or Identity.read(folder.path) != folder:
        raise ValueError("could not verify file delivery; check before attempting further changes")
    effect = "moved" if move else "copied"
    return {"ok": True, "effect": effect, "verified": True,
            "status": f"Item {effect}. Source and destination checked. This does not establish launch."}


@dataclass(frozen=True)
class Drop:
    """Observe a pointer gesture. This path can never transfer files."""

    source_name: str
    folder: Identity
    existed: bool

    def observed(self) -> str | None:
        try:
            if Identity.read(self.folder.path) != self.folder:
                return None
            target = self.folder.path / self.source_name
            if self.existed:
                return "already_present"
            try:
                target.lstat()
            except FileNotFoundError:
                return "absent"
            return "appeared"
        except OSError:
            return None


def observe_drag(comp, pid: int, wid: int, start: tuple, end: tuple) -> Drop | None:
    """Resolve both contacts in the target process only, never through the topmost window."""
    if start == end:
        return None
    try:
        kit, ax, _, _ = frameworks._frameworks()
        if not _folder_handler(kit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)):
            return None
        app = ax.AXUIElementCreateApplication(pid)
        ax.AXUIElementSetMessagingTimeout(app, 0.25)

        def at(point):
            code, element = ax.AXUIElementCopyElementAtPosition(app, *point, None)
            if code or not element:
                return None
            win = comp._attr(element, "AXWindow")
            if not win or comp._ax_window_id(win) != wid:
                return None
            rect = comp._frame(element)
            if not rect or not all(rect[i] <= point[i] < rect[i] + rect[i + 2] for i in (0, 1)):
                return None
            return _item(comp, win, element)

        src, dst = at(start), at(end)
        if not src or not dst or not dst.folder or src.parent != dst.parent:
            return None
        name = src.entry.path.name
        try:
            (dst.folder.path / name).lstat()
        except FileNotFoundError:
            return Drop(name, dst.folder, False)
        return Drop(name, dst.folder, True)
    except Exception:
        # A missing accessibility read must not disable a pointer gesture.
        return None
