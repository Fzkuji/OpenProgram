"""Which sealed version this process serves files from.

A worker runs the Python code of the version it was started from. The Web
export, the documentation and the terminal UI are only read from disk, so a
newer version that changes nothing else is taken over while the worker keeps
running: ``adopt`` points every reader here at that version's files. The code
stays the one loaded, which is the same in both.

``serving.json`` under the version store says which versions a running worker
still needs, so cleaning up never removes them. The releases of the
development runtime (``dev_releases``) are served and recorded the same way.
"""
from __future__ import annotations

import importlib.metadata
import json
import os
from pathlib import Path
import threading

from . import dev_releases, runtime_layout
from .filesystem import is_directory_link, link_directory, replace_file, resolved_path, write_json_atomic
from .runtime_layout import CurrentRuntime, Layout

RECORD = "serving.json"
DOCS_LINK = "docs"
PACKAGE = Path(__file__).resolve().parents[2]

_lock = threading.Lock()
_docs_link_lock = threading.Lock()
_adopted: list[str] = []


def _is_trial() -> bool:
    return os.environ.get("OPENPROGRAM_TRIAL", "").strip() == "1"


def _bundled_docs_dir() -> Path | None:
    site = package_dir() / "interfaces" / "server" / "_frontend" / "docs"
    return site if (site / "index.html.md").is_file() else None


def _pointed_version(runtime: CurrentRuntime) -> str | None:
    """The version currently named by ``runtime``'s pointer, or ``None`` if unavailable."""
    if isinstance(runtime.layout, dev_releases.Releases):
        return runtime.layout.named()
    try:
        text = runtime.layout.pointer.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key == "version":
            return value if runtime_layout.valid_id(value) else None
    return None


def _unlink_directory_link(link: Path) -> None:
    try:
        os.unlink(link)
    except OSError:
        if os.name == "nt":
            os.rmdir(link)
        else:
            raise


def _sync_docs_link(link: Path, site: Path) -> bool:
    """Ensure ``link`` is a directory link resolving to ``site``."""
    target_real = resolved_path(site)
    with _docs_link_lock:
        try:
            if is_directory_link(link) and resolved_path(link) == target_real and (link / "index.html.md").is_file():
                return True
            if os.path.lexists(link) and not is_directory_link(link):
                return False
            link.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                parent_real = resolved_path(link.parent)
                try:
                    link_target = os.path.relpath(target_real, parent_real) if Path(target_real).is_relative_to(Path(parent_real)) else target_real
                except ValueError:
                    link_target = target_real
                staged = link.with_name(f".{DOCS_LINK}.{os.getpid()}.{threading.get_ident()}.tmp")
                staged.unlink(missing_ok=True)
                try:
                    os.symlink(link_target, staged, target_is_directory=True)
                    replace_file(staged, link)
                finally:
                    staged.unlink(missing_ok=True)
            else:
                if is_directory_link(link):
                    _unlink_directory_link(link)
                link_directory(target_real, link)
            return is_directory_link(link) and resolved_path(link) == target_real and (link / "index.html.md").is_file()
        except OSError:
            return False


def _via_current_symlink(site: Path) -> Path | None:
    """Rewrite ``<root>/versions/<ver>/...`` through a sibling ``<root>/current`` link when present."""
    resolved_site = Path(resolved_path(site))
    for parent in resolved_site.parents:
        if parent.parent.name != "versions":
            continue
        current = parent.parent.parent / "current"
        if not is_directory_link(current):
            continue
        try:
            if resolved_path(current) != resolved_path(parent):
                continue
            candidate = current / resolved_site.relative_to(parent)
            if (candidate / "index.html.md").is_file():
                return candidate
        except (OSError, ValueError):
            continue
    return None


def docs_dir() -> Path | None:
    """Version-invariant path to this install's bundled docs, or ``None`` when absent.

    In a managed runtime (sealed versions or development releases), maintains a
    stable ``<runtime>/docs`` link pointing at the served version's bundled
    docs so deploys and live takeovers never change the system-prompt path.
    Outside a managed runtime, prefers an existing ``current`` symlink beside
    ``versions/<id>`` if present, otherwise returns the package's docs path.
    """
    site = _bundled_docs_dir()
    if site is None:
        return None
    runtime = running()
    if runtime is not None:
        if _is_trial():
            return site
        link = runtime.layout.root / DOCS_LINK
        current = serving()
        serving_version = current.version if current is not None else runtime.version
        pointed = _pointed_version(runtime)
        if pointed not in (None, serving_version):
            # A newer version owns the pointer; keep its stable link intact while draining.
            if is_directory_link(link) and (link / "index.html.md").is_file():
                return link
            return site
        return link if _sync_docs_link(link, site) else site
    return _via_current_symlink(site) or site


def running() -> CurrentRuntime | None:
    """The version whose code this process loads: a sealed version or a development release."""
    return runtime_layout.current_runtime() or dev_releases.running()


def serving() -> CurrentRuntime | None:
    """The version whose files this process serves; ``None`` in a checkout or an App's own runtime."""
    runtime = running()
    if runtime is None or not _adopted:
        return runtime
    return CurrentRuntime(runtime.layout, _adopted[-1])


def package_dir(version: str | None = None) -> Path:
    """The ``openprogram`` package of ``version``, by default of the one being served.

    Every version a process can serve has its base, so the package lies at the
    same place in each.
    """
    if version is None:
        version = _adopted[-1] if _adopted else None
    if version is None:
        return PACKAGE
    runtime = running()
    if runtime is None:
        return PACKAGE
    own = Path(os.path.realpath(runtime.layout.version(runtime.version)))
    return runtime.layout.version(version) / PACKAGE.relative_to(own)


def earlier() -> tuple[str, ...]:
    """Versions this process served before the present one, newest first."""
    runtime = running()
    if runtime is None or not _adopted:
        return ()
    return tuple(dict.fromkeys(reversed([runtime.version, *_adopted[:-1]])))


def release() -> str:
    """The release number of what is being served; ``unknown`` when the package is not installed."""
    try:
        if not _adopted:
            return importlib.metadata.version("openprogram")
        site = str(package_dir().parent)
        return next(iter(importlib.metadata.distributions(name="openprogram", path=[site]))).version
    except (importlib.metadata.PackageNotFoundError, StopIteration):
        return "unknown"


def adopt(version: str) -> None:
    """Serve ``version``'s files from now on. The caller has checked that its code is the code loaded here."""
    runtime = running()
    if runtime is None:
        raise RuntimeError("this process runs from no version that another can replace")
    with _lock:
        if serving().version == version:
            return
        _adopted.append(runtime_layout.require_id(version, "version id"))
        note_running()


def note_running() -> None:
    """Say on disk which versions this worker reads from."""
    runtime = running()
    if runtime is not None:
        current = serving()
        serving_version = current.version if current is not None else runtime.version
        write_json_atomic(runtime.layout.root / RECORD, {
            "pid": os.getpid(), "loaded": runtime.version, "serving": serving_version,
        })
        if not _is_trial():
            site = _bundled_docs_dir()
            if site is not None and _pointed_version(runtime) in (None, serving_version):
                _sync_docs_link(runtime.layout.root / DOCS_LINK, site)


def needed_by_worker(layout: Layout) -> frozenset[str]:
    """The versions a worker that is running still reads from."""
    from .processes import process_alive

    try:
        record = json.loads((layout.root / RECORD).read_text(encoding="utf-8"))
        pid, named = record["pid"], {record["loaded"], record["serving"]}
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()
    if type(pid) is not int or not process_alive(pid):
        return frozenset()
    return frozenset(name for name in named if runtime_layout.valid_id(name))


__all__ = ["DOCS_LINK", "adopt", "docs_dir", "earlier", "needed_by_worker", "note_running", "package_dir", "release", "running", "serving"]
