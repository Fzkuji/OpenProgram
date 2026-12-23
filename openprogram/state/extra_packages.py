"""Python packages installed on demand beside a runtime that does not carry them.

The packaged runtime is read-only and signed, so a package only some people
need (ONNX Runtime for semantic memory search, sherpa-onnx for telling
speakers apart) is installed with pip into ``<state>/extras/<name>/<interpreter tag>``
and appended to ``sys.path``. Each group is one :class:`ExtraPackages`.

pip puts the packages in a staging folder that is moved into place only once it has
finished, so an interrupted install never leaves half a package where
``activate`` would pick it up; every distribution the runtime ships is pinned
to the version it ships, so a dependency it shares resolves to the same version
in both places.

A dependency several groups need and the runtime does not ship, such as numpy,
is a group of its own that they name in ``needs``: it is installed once, before
the first of them, and deleted with the last.

An installed group keeps a receipt of what it was installed for: its
requirements, the groups it needs and the runtime's versions it borrows. A
new version that pins other versions, or a runtime that no longer ships what
a group borrowed, leaves the group outdated: not available until it is
installed again, which the server does by itself for every group someone
installed (``optional_features.update_outdated``).
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import importlib
import importlib.metadata
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, Iterable, Iterator


def huggingface_model_folder(model_id: str) -> Path:
    """The folder Hugging Face keeps a model's snapshots in.

    Worked out as huggingface_hub does, without importing it: the library is
    often itself among the packages installed here, or being removed.
    """
    import os

    cache = os.environ.get("HF_HUB_CACHE") or os.environ.get("HUGGINGFACE_HUB_CACHE")
    if not cache:
        home = os.environ.get("HF_HOME") or os.path.join(
            os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "huggingface")
        cache = os.path.join(home, "hub")
    return Path(os.path.expanduser(cache)) / ("models--" + model_id.replace("/", "--"))


def _links(folder: Path) -> Iterator[Path]:
    """The symbolic links under a model's snapshots, which point at its blobs."""
    snapshots = folder / "snapshots"
    if snapshots.is_dir():
        yield from (path for path in snapshots.rglob("*") if path.is_symlink())


def huggingface_model_blobs(folder: Path) -> tuple[Path, ...]:
    """The files the model in ``folder`` points to outside it.

    huggingface_hub 2 keeps blobs in one store shared by every model
    (``<hub>/blobs``), so a model's folder holds only links.
    """
    own = folder.resolve()
    blobs = set()
    for link in _links(folder):
        target = link.resolve()
        if target.is_file() and not target.is_relative_to(own):
            blobs.add(target)
    return tuple(sorted(blobs))


def huggingface_snapshot(folder: Path, revision: str) -> Path:
    """Where one pinned revision of the model in ``folder`` is."""
    return folder / "snapshots" / revision


def huggingface_other_revisions(folder: Path, revision: str) -> list[Path]:
    """The snapshots of the model in ``folder`` other than ``revision``: an earlier version's pins."""
    snapshots = folder / "snapshots"
    try:
        return sorted(path for path in snapshots.iterdir() if path.name != revision)
    except OSError:
        return []


@contextmanager
def following_huggingface_download(folder: Path, total_bytes: int, progress, start: float = 0.0,
                                   share: float = 1.0, every: float = 0.5) -> Iterator[None]:
    """While the block downloads into the model's ``folder``, report how far it is.

    huggingface_hub reports no bytes to a caller, so the bytes its blobs
    (unfinished ones included) gained since the block began are measured
    every ``every`` seconds against ``total_bytes``, and ``progress`` is called with
    ``start + share * fraction``. What ``progress`` raises ends the reports,
    not the download.

    The block downloads over plain HTTP, not hf-xet: hf-xet keeps a file
    elsewhere until it is whole (a 90 MB model appeared at once after 24 s),
    while HTTP writes it into its blob as it comes, in the same time.
    """
    if progress is None or total_bytes <= 0:
        yield
        return
    try:
        from huggingface_hub import constants
        from huggingface_hub.utils import logging as huggingface_logging
        constants.HF_HUB_DISABLE_XET = True
        # Over HTTP it warns, to the terminal and the log, that requests without a token are rate limited.
        huggingface_logging.set_verbosity_error()
    except ImportError:
        pass
    blobs = folder / "blobs"

    def size() -> int:
        try:
            return sum(entry.stat().st_size for entry in blobs.iterdir() if entry.is_file())
        except OSError:
            return 0

    before = size()
    stop = threading.Event()

    def watch() -> None:
        # ``start`` itself is the caller's to report; this reports what arrives.
        shown = 0.0
        while not stop.wait(every):
            fraction = min(max(size() - before, 0) / total_bytes, 1.0)
            if fraction > shown:
                shown = fraction
                try:
                    progress(start + share * fraction)
                except BaseException:  # noqa: BLE001 - a stop asked for by the page; the download goes on
                    return

    watcher = threading.Thread(target=watch, name="huggingface-progress", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stop.set()
        watcher.join(2)


def remove_huggingface_other_revisions(folder: Path, revision: str) -> None:
    """Delete the model's snapshots other than ``revision`` and the blobs only they point to."""
    others = huggingface_other_revisions(folder, revision)
    if not others:
        return
    kept = huggingface_snapshot(folder, revision)
    still_used = {link.resolve() for link in kept.rglob("*") if link.is_symlink()} if kept.is_dir() else set()
    if folder.parent.is_dir():
        for other in folder.parent.glob("*--*"):
            if other != folder:
                still_used.update(link.resolve() for link in _links(other))
    blobs = set()
    for snapshot in others:
        blobs.update(link.resolve() for link in snapshot.rglob("*") if link.is_symlink())
        shutil.rmtree(snapshot, ignore_errors=True)
    for blob in blobs - still_used:
        if blob.is_file():
            for path in (blob, blob.with_name(f"{blob.name}.refs"), blob.with_name(f"{blob.name}.lock")):
                path.unlink(missing_ok=True)


def remove_huggingface_model(folder: Path) -> None:
    """Delete the model in ``folder`` and the shared blobs no other model or dataset points to."""
    blobs = set(huggingface_model_blobs(folder))
    if blobs and folder.parent.is_dir():
        for other in folder.parent.glob("*--*"):
            if other != folder:
                blobs.difference_update(link.resolve() for link in _links(other))
    if folder.is_symlink():
        folder.unlink()
    elif folder.exists():
        shutil.rmtree(folder)
    shutil.rmtree(folder.parent / ".locks" / folder.name, ignore_errors=True)
    for blob in blobs:
        # The shared store keeps a blob's references and lock beside it.
        for path in (blob, blob.with_name(f"{blob.name}.refs"), blob.with_name(f"{blob.name}.lock")):
            path.unlink(missing_ok=True)


def runtime_constraints() -> list[str]:
    """Every distribution the runtime ships, pinned to the version it ships."""
    pins = set()
    for dist in importlib.metadata.distributions():
        name = dist.metadata["Name"] if dist.metadata else None
        if name and dist.version:
            pins.add(f"{name}=={dist.version}")
    return sorted(pins)


def _runtime_versions() -> dict[str, str]:
    """Each distribution the runtime itself ships (not one installed here), by normalized name."""
    from openprogram.state.paths import get_state_dir

    extras = (get_state_dir() / "extras").resolve()
    found: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.metadata["Name"] if dist.metadata else None
        if not name or not dist.version:
            continue
        try:
            Path(str(dist.locate_file(""))).resolve().relative_to(extras)
            continue
        except ValueError:
            pass
        found.setdefault(_normalized(name), dist.version)
    return found


def _requirement_name(requirement: str) -> str:
    """The distribution a requirement such as ``onnxruntime==1.23.2; ...`` names, normalized."""
    return _normalized(re.split(r"[\s;<>=!~\[@]", requirement.strip(), maxsplit=1)[0])


def _normalized(name: str) -> str:
    """A distribution name as PEP 503 compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _removed_folder() -> Path:
    """Where a group's folder goes when it is taken out of use, until its files can be deleted."""
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "extras" / ".removed"


def delete_removed() -> None:
    """Delete the files of removed groups that a process still had loaded when they were removed."""
    from openprogram.host._platform.filesystem import delete_discarded

    delete_discarded(_removed_folder())


def _delete_distribution(staging: Path, info: Path) -> None:
    """Delete one distribution pip put in ``staging``: the files its RECORD names, then its metadata."""
    root = staging.resolve()
    try:
        record = (info / "RECORD").read_text(encoding="utf-8").splitlines()
    except OSError:
        record = []
    emptied = set()
    for line in record:
        relative = line.split(",", 1)[0]
        parts = Path(relative).parts
        if parts and parts[0] == "..":
            # A script, which RECORD places beside the interpreter
            # (``../../../bin/x``) and pip --target puts in ``bin/``.
            outside = [part for part in parts if part != ".."]
            if outside and outside[0] in ("bin", "Scripts"):
                relative = str(Path(*outside))
        path = (staging / relative).resolve()
        if relative and path.is_relative_to(root) and path.is_file():
            path.unlink()
            emptied.add(path.parent)
    shutil.rmtree(info, ignore_errors=True)
    # The package's folders the deletions left empty, deepest first.
    for folder in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
        while folder != root and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent


def _drop_distributions(staging: Path, names: tuple[str, ...]) -> None:
    """Delete the named distributions from ``staging``."""
    wanted = {_normalized(name) for name in names}
    if not wanted:
        return
    for info in staging.glob("*.dist-info"):
        try:
            name = importlib.metadata.Distribution.at(info).metadata["Name"]
        except (OSError, KeyError, TypeError):
            continue
        if name and _normalized(name) in wanted:
            _delete_distribution(staging, info)


def _folder_versions(folder: Path) -> dict[str, str]:
    """Each distribution installed in ``folder``, by normalized name."""
    found: dict[str, str] = {}
    for info in folder.glob("*.dist-info"):
        try:
            metadata = importlib.metadata.Distribution.at(info).metadata
            name, version = metadata["Name"], metadata["Version"]
        except (OSError, KeyError, TypeError):
            continue
        if name and version:
            found[_normalized(name)] = version
    return found


def _drop_runtime_copies(staging: Path, shared: dict[str, str] | None = None) -> dict[str, str]:
    """Delete what pip put in ``staging`` that the runtime, or a shared group in ``shared``, has at the same version.

    pip with ``--target`` installs every dependency, even one the
    interpreter already has; the constraints pin those to the versions on
    ``sys.path``, so the copies are identical and, being later on it, never
    imported. numpy alone is about 33 MB. Returns what was deleted, by
    normalized name: what the group now borrows.
    """
    runtime = {**(shared or {}), **_runtime_versions()}
    borrowed: dict[str, str] = {}
    for info in staging.glob("*.dist-info"):
        try:
            metadata = importlib.metadata.Distribution.at(info).metadata
            name, version = metadata["Name"], metadata["Version"]
        except (OSError, KeyError, TypeError):
            continue
        if name and runtime.get(_normalized(name)) == version:
            _delete_distribution(staging, info)
            borrowed[_normalized(name)] = version
    return borrowed


def _listed_versions(folders: Iterable[Path]) -> set[tuple[str, str]]:
    """``(normalized name, version)`` of each distribution in ``folders``, from the
    dist-info folders' names alone: one listing per folder, no metadata read."""
    found: set[tuple[str, str]] = set()
    for folder in folders:
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for entry in entries:
            if entry.endswith(".dist-info"):
                name, _, version = entry[: -len(".dist-info")].partition("-")
                if version:
                    found.add((_normalized(name), version))
    return found


def _runtime_folders() -> list[Path]:
    """The folders on ``sys.path`` that are the runtime's own, not a group's."""
    from openprogram.state.paths import get_state_dir

    extras = get_state_dir() / "extras"
    return [Path(entry) for entry in sys.path
            if entry and not Path(entry).is_relative_to(extras)]


@dataclass(frozen=True)
class ExtraPackages:
    #: The folder under ``<state>/extras``.
    name: str
    #: The requirements handed to pip.
    requirements: tuple[str, ...]
    #: What must import for the group to count as there.
    modules: tuple[str, ...]
    timeout_s: int = 1800
    #: Distributions pip brings that nothing here imports, deleted after the
    #: install, such as ONNX Runtime's sympy (73 MB), used only by its model tools.
    drop: tuple[str, ...] = ()
    #: Groups this one imports from, installed first and shared with the others that name them.
    needs: tuple["ExtraPackages", ...] = ()

    def folder(self) -> Path:
        """Where the packages live, one folder per interpreter."""
        from openprogram.host._platform.architecture import interpreter_architecture
        from openprogram.state.paths import get_state_dir

        tag = (f"py{sys.version_info.major}{sys.version_info.minor}"
               f"-{sys.platform}-{interpreter_architecture()}")
        return get_state_dir() / "extras" / self.name / tag

    def paths(self) -> tuple[Path, ...]:
        """This group's folder after the folders of the groups it needs, as ``sys.path`` takes them."""
        return (*(path for need in self.needs for path in need.paths()), self.folder())

    def activate(self) -> None:
        """Put the installed packages on ``sys.path``, after the runtime's own."""
        for need in self.needs:
            need.activate()
        path = self.folder()
        if str(path) in sys.path or not path.is_dir():
            return
        sys.path.append(str(path))
        importlib.invalidate_caches()

    def _wanted(self) -> dict[str, Any]:
        """What a receipt says this group was installed for, as this version declares it."""
        return {"requirements": list(self.requirements),
                "needs": [need.name for need in self.needs],
                "drop": sorted(_normalized(name) for name in self.drop)}

    def _receipt(self) -> dict[str, Any] | None:
        try:
            receipt = json.loads((self.folder() / RECEIPT_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return receipt if isinstance(receipt, dict) else None

    def current(self) -> bool:
        """Whether the installed packages are the ones this version wants.

        Their receipt names the same requirements, needs and drops, no group
        they need is outdated, and each distribution they borrow is
        still on ``sys.path`` at the same version, in the runtime or in a
        group they need.
        """
        receipt = self._receipt()
        if receipt is None or {key: receipt.get(key) for key in ("requirements", "needs", "drop")} != self._wanted():
            return False
        # A group needed is not outdated: the runtime may provide it, with no folder of its own.
        if any(need.outdated() for need in self.needs):
            return False
        borrowed = receipt.get("borrowed")
        if not isinstance(borrowed, dict):
            return False
        if not borrowed:
            return True
        present = _listed_versions([*_runtime_folders(), *(need.folder() for need in self.needs)])
        return all((name, version) in present for name, version in borrowed.items())

    def outdated(self) -> bool:
        """Installed here, but not for what this version wants: :meth:`install` replaces it."""
        return self.folder().is_dir() and not self.current()

    def available(self) -> bool:
        """Whether every module imports, from the runtime or from the installed packages.

        Packages an earlier version installed for other requirements do not
        count: they are not put on ``sys.path`` until installed again.
        """
        if not all(need.available() for need in self.needs):
            return False
        if self.folder().is_dir() and not self.current():
            return False
        self.activate()
        try:
            return all(importlib.util.find_spec(name) is not None for name in self.modules)
        except (ImportError, ValueError):
            return False

    @contextmanager
    def _installing(self) -> Iterator[None]:
        """Held while this group installs, against another thread or process installing it.

        Settings > Features, the memory settings, first use and the terminal
        can each start the same install; two pips in one staging folder
        would delete each other's files.
        """
        from openprogram.host._platform import locking

        target = self.folder()
        # Beside the groups, not in one: a lock file never deleted is never
        # one two installers open under the same name but lock apart.
        locks = target.parent.parent / ".locks"
        locks.mkdir(parents=True, exist_ok=True)
        with _THREAD_LOCKS_GUARD:
            thread_lock = _THREAD_LOCKS.setdefault(str(target), threading.Lock())
        with thread_lock, open(locks / f"{self.name}-{target.name}", "a+b") as handle:
            locking.flock(handle.fileno(), locking.LOCK_EX)
            try:
                yield
            finally:
                locking.flock(handle.fileno(), locking.LOCK_UN)

    def install(self) -> None:
        """Install the requirements with pip, staged and then moved into place.

        One that finished in another thread or process while this one waited
        is not installed again.
        """
        target = self.folder()
        before = _stamp(target)
        with self._installing():
            if _stamp(target) != before and self.available():
                return
            self._install(target)

    def _install(self, target: Path) -> None:
        from openprogram.host._platform.filesystem import discard_folder, inherit_access, move_folder

        staging = target.with_name(f"{target.name}.installing")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        # Said before the shared groups are installed, so uninstalling another
        # group meanwhile does not delete one this install is about to use.
        if self.needs:
            (staging / NEEDS_FILE).write_text("".join(f"{need.name}\n" for need in self.needs), encoding="utf-8")
        try:
            for need in self.needs:
                if not need.available():
                    need.install()
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        constraints = staging.parent / f"{target.name}.constraints.txt"
        # A distribution the group names itself is pinned by the group, not by
        # whatever version an environment happens to have.
        named = {_requirement_name(requirement) for requirement in self.requirements}
        pins = [pin for pin in runtime_constraints() if _requirement_name(pin) not in named]
        constraints.write_text("\n".join(pins) + "\n", encoding="utf-8")
        try:
            result = subprocess.run(
                [
                    sys.executable, "-I", "-m", "pip", "install",
                    "--disable-pip-version-check", "--no-input", "--quiet",
                    "--target", str(staging), "--constraint", str(constraints),
                    *self.requirements,
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=self.timeout_s,
            )
            if result.returncode != 0:
                tail = (result.stderr or result.stdout).strip().splitlines()[-5:]
                name = _requirement_name(self.requirements[0])
                raise RuntimeError(f"Installing {name} failed: " + " ".join(tail))
            # The shared groups' packages and their dependencies, which pip put here again.
            shared: dict[str, str] = {}
            for folder in self.paths()[:-1]:
                shared.update(_folder_versions(folder))
            borrowed = _drop_runtime_copies(staging, shared)
            _drop_distributions(staging, self.drop)
            (staging / RECEIPT_FILE).write_text(
                json.dumps({**self._wanted(), "borrowed": borrowed}, indent=1, sort_keys=True) + "\n",
                encoding="utf-8")
            inherit_access(staging)
            # Libraries the worker loaded from the group it replaces stay in
            # use on Windows, so that folder is moved away before it is deleted.
            if target.exists():
                discard_folder(target, _removed_folder())
            move_folder(staging, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            constraints.unlink(missing_ok=True)
        self.activate()

    def remove(self) -> None:
        """Delete the installed packages; modules already imported stay until the process restarts.

        The files of a loaded library do too on Windows: they are out of the
        group's folder at once, and :func:`delete_removed` deletes them later.
        """
        from openprogram.host._platform.filesystem import discard_folder, is_directory_link

        target = self.folder()
        for folder in (target, target.with_name(f"{target.name}.installing")):
            if is_directory_link(folder):
                os.unlink(folder)
            elif folder.exists():
                discard_folder(folder, _removed_folder())
        try:
            # The group's folder, once no interpreter's packages are left in it.
            target.parent.rmdir()
        except OSError:
            pass
        if str(target) in sys.path:
            sys.path.remove(str(target))
        importlib.invalidate_caches()
        for need in self.needs:
            # Under the shared group's lock: an install that needs it either
            # said so already or installs it again once this is done.
            with need._installing():
                if not need.needed():
                    try:
                        need.remove()
                    except OSError as exc:
                        # This group is gone; the next removal of one that needs the shared group tries again.
                        logging.getLogger(__name__).warning("the shared packages %s stay: %s", need.name, exc)

    def needed(self) -> bool:
        """Whether a group installed or being installed names this one in its ``needs``."""
        tag = self.folder().name
        extras = self.folder().parent.parent
        for marker in (*extras.glob(f"*/{tag}/{NEEDS_FILE}"), *extras.glob(f"*/{tag}.installing/{NEEDS_FILE}")):
            try:
                if self.name in marker.read_text(encoding="utf-8").split():
                    return True
            except OSError:
                continue
        return False


_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _stamp(folder: Path) -> tuple[int, int] | None:
    """What tells an install that happened meanwhile: the folder's identity and time."""
    try:
        info = folder.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns


#: In a group's folder, the shared groups it needs, one name per line.
NEEDS_FILE = ".openprogram-needs"
#: In a group's folder, what it was installed for (:meth:`ExtraPackages.current`).
RECEIPT_FILE = ".openprogram-installed.json"

#: numpy, which semantic memory search, code search, speaker separation and
#: local speech recognition import and the runtime no longer ships (BM25 is
#: computed without it). The version uv.lock names.
NUMPY = ExtraPackages("numpy", ("numpy==2.4.6",), ("numpy",), timeout_s=600)

#: tokenizers and huggingface_hub (with hf-xet, which downloads for it), which
#: semantic memory search and code search both load models with. The versions
#: uv.lock names.
HUGGINGFACE = ExtraPackages(
    "huggingface", ("tokenizers==0.22.2", "huggingface-hub==1.32.0"),
    ("tokenizers", "huggingface_hub"), timeout_s=600)

#: Every shared group, for what they take on disk together.
SHARED = (NUMPY, HUGGINGFACE)
