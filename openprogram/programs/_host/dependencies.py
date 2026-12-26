"""The third-party Python packages user Programs import, in one shared layer.

A Program package or a recorded harness names the packages it imports in
``pyproject.toml`` (``[project].dependencies``; a harness without one may use
``requirements.txt``). ``openprogram programs check`` resolves every Program's
packages together, with each version the runtime ships fixed, and installs
them with pip, wheels only, into a new generation of the layer::

    <state>/program-dependencies/<interpreter>/<generation>/

A generation is installed in a staging folder and renamed into place whole;
``current`` names the one the worker serves, written only once the check
that built it passed. The worker puts it on ``sys.path`` after the runtime's
own folders and the feature extras (:func:`activate`). A generation's name is
a digest of the requirements and the runtime's versions, so a runtime update
that changes what it ships names a new generation, which the worker builds
by itself (:func:`rebuild_if_outdated`).

Design and the frameworks it follows: docs/reference/design/runtime/programs/program-dependencies.html.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host.security import http_proxy
from openprogram.state.files.text_encoding import decoded

logger = logging.getLogger(__name__)

INSTALL_TIMEOUT = 600
RECEIPT_FILE = ".openprogram-layer.json"
CURRENT_FILE = "current"
_KEEP = 3
#: Where a generation goes that is deleted, while a process has a library of it loaded.
_REMOVED = ".removed"
_COMMIT = re.compile(r"[0-9a-f]{40,64}")

_lock = threading.RLock()
#: The generation this process put on ``sys.path``.
_active: Path | None = None
#: Distributions a newer generation changes that this process already imported.
_waiting: list[str] = []
_rebuilding = False


class DependencyError(Exception):
    """The declared packages are malformed or cannot be installed together; ``zh`` says it in Chinese."""

    def __init__(self, message: str, *, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh


def layer_root() -> Path:
    """Every generation for this interpreter."""
    from openprogram.host._platform.architecture import interpreter_architecture
    from openprogram.state.paths import get_state_dir

    tag = f"py{sys.version_info.major}{sys.version_info.minor}-{sys.platform}-{interpreter_architecture()}"
    return Path(get_state_dir()) / "program-dependencies" / tag


# ---------------------------------------------------------------------------
# Declarations
# ---------------------------------------------------------------------------


def _requirement_class():
    try:
        from packaging.requirements import Requirement
    except ImportError:  # the runtime always carries pip, which vendors it
        from pip._vendor.packaging.requirements import Requirement
    return Requirement


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_declaration(pyproject: str | None, requirements_txt: str | None = None) -> list[str]:
    """The requirements a ``pyproject.toml`` (or a ``requirements.txt``) names.

    Raises :class:`DependencyError` for a malformed file or field.
    """
    if pyproject is not None:
        try:
            project = tomllib.loads(pyproject).get("project") or {}
        except tomllib.TOMLDecodeError as exc:
            raise DependencyError(f"pyproject.toml: {exc}") from None
        declared = project.get("dependencies", []) if isinstance(project, dict) else []
        if not isinstance(declared, list) or not all(isinstance(item, str) for item in declared):
            raise DependencyError("pyproject.toml: [project].dependencies must be a list of strings.",
                                  zh="pyproject.toml：[project].dependencies 必须是由字符串组成的列表。")
        return [item.strip() for item in declared if item.strip()]
    if requirements_txt is not None:
        lines = (line.split("#", 1)[0].strip() for line in requirements_txt.splitlines())
        return [line for line in lines if line]
    return []


def problems(requirements: list[str]) -> list[tuple[str, str]]:
    """Why each requirement cannot be installed from PyPI as a wheel, in English and in Chinese."""
    Requirement = _requirement_class()
    found = []
    for text in requirements:
        if text.startswith("-"):
            found.append((f"{text!r}: pip options are not requirements.", f"{text!r}：pip 的选项不是依赖要求。"))
            continue
        try:
            requirement = Requirement(text)
        except Exception as exc:  # packaging's InvalidRequirement, whichever copy
            found.append((f"{text!r}: {exc}", f"{text!r}：{exc}"))
            continue
        if requirement.url:
            found.append((f"{text!r}: only PyPI packages, no URL, Git or path requirements.",
                          f"{text!r}：只能使用 PyPI 上的包，不能使用 URL、Git 或路径。"))
        elif _normalized(requirement.name) == "openprogram":
            found.append((f"{text!r}: OpenProgram itself is not a dependency.", f"{text!r}：OpenProgram 本身不是依赖。"))
    return found


def require_installable(requirements: list[str], of: str = "") -> None:
    """Raise :class:`DependencyError` with every problem of ``requirements``, after the name ``of``."""
    found = problems(requirements)
    if found:
        raise DependencyError((f"{of}: " if of else "") + " ".join(en for en, _zh in found),
                              zh=(f"{of}：" if of else "") + "".join(zh for _en, zh in found))


def declared(directory: Path, commit: str = "") -> list[str]:
    """What the Program in ``directory`` declares: its working copy, or ``commit``."""
    def read(name: str) -> str | None:
        if commit:
            shown = run_with_deadline(["git", "-C", str(directory), "show", f"{commit}:{name}"],
                                      timeout=30)
            return decoded(shown.stdout) if shown.returncode == 0 else None
        try:
            return decoded((directory / name).read_bytes())
        except OSError:
            return None
    pyproject = read("pyproject.toml")
    return parse_declaration(pyproject, None if pyproject is not None else read("requirements.txt"))


def program_declarations(*, exclude: str = "") -> dict[str, list[str]]:
    """Each Program's requirements as it is served: a user package at its
    checked commit, a recorded harness from its clone. A declaration that
    cannot be read is left out: that Program's own check reports it."""
    from openprogram.programs._host.packages import _candidates, _checked_commit, programs_root

    found: dict[str, list[str]] = {}
    for name, directory in _candidates(programs_root()).items():
        commit = _checked_commit(directory)
        if name == exclude or not commit:
            continue
        try:
            requirements = declared(directory, commit)
        except (DependencyError, OSError, subprocess.SubprocessError):
            continue
        if requirements and not problems(requirements):
            found[name] = requirements
    for directory in _harness_directories():
        name = directory.name
        if name == exclude or name in found:
            continue
        try:
            requirements = declared(directory)
        except (DependencyError, OSError):
            continue
        if requirements and not problems(requirements):
            found[name] = requirements
    return found


def _harness_directories() -> list[Path]:
    from openprogram.programs._host.sources import _read_program_sources, _recorded_root

    directories = []
    for row in _read_program_sources():
        root = _recorded_root(row)
        if root and os.path.isdir(root):
            directories.append(Path(root))
    return directories


# ---------------------------------------------------------------------------
# Generations
# ---------------------------------------------------------------------------


def _runtime_versions() -> dict[str, str]:
    """Each distribution the runtime itself ships, by normalized name.

    Neither the feature extras installed nor this layer count, so the same
    runtime gives the same answer in the check process and in the worker.
    """
    import importlib.metadata
    from openprogram.state.paths import get_state_dir

    outside = (Path(get_state_dir()).resolve() / "extras", layer_root().resolve().parent)
    found: dict[str, str] = {}
    for distribution in importlib.metadata.distributions():
        name = distribution.metadata["Name"] if distribution.metadata else None
        if not name or not distribution.version:
            continue
        location = Path(str(distribution.locate_file(""))).resolve()
        if not any(location.is_relative_to(folder) for folder in outside):
            found.setdefault(_normalized(name), distribution.version)
    return found


def _runtime_pins() -> list[str]:
    """The versions a Program cannot change: each distribution the runtime
    itself ships, and the shared feature groups' (numpy, Hugging Face), which
    the worker may put on ``sys.path`` before this layer."""
    from openprogram.state.extra_packages import SHARED, _requirement_name

    pins = {name: f"{name}=={version}" for name, version in _runtime_versions().items()}
    for group in SHARED:
        for requirement in group.requirements:
            pins.setdefault(_requirement_name(requirement), requirement)
    return sorted(pins.values())


def generation_name(by_owner: dict[str, list[str]], pins: list[str] | None = None) -> str:
    """The generation these requirements install as, on this runtime."""
    union = sorted({item for items in by_owner.values() for item in items})
    payload = json.dumps({"requirements": union, "runtime": pins if pins is not None else _runtime_pins()})
    return hashlib.sha256(payload.encode()).hexdigest()[:20]


def _receipt(generation: Path) -> dict | None:
    try:
        receipt = json.loads((generation / RECEIPT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return receipt if isinstance(receipt, dict) else None


def current() -> Path | None:
    """The generation the worker serves, or ``None`` when no Program declares any."""
    root = layer_root()
    try:
        name = (root / CURRENT_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    generation = root / name
    return generation if name and _receipt(generation) is not None else None


def installed_versions(generation: Path) -> dict[str, str]:
    """Each distribution a generation holds itself, by normalized name."""
    return dict((_receipt(generation) or {}).get("installed", {}))


def _top_levels(staging: Path) -> dict[str, str]:
    """``{top-level import name: distribution}`` of what pip put in ``staging``."""
    import importlib.metadata

    found: dict[str, str] = {}
    for info in staging.glob("*.dist-info"):
        try:
            distribution = importlib.metadata.Distribution.at(info)
            name = _normalized(distribution.metadata["Name"])
        except (OSError, KeyError, TypeError):
            continue
        names = (distribution.read_text("top_level.txt") or "").split()
        if not names:
            for entry in distribution.files or ():
                part = entry.parts[0] if entry.parts else ""
                if part and not part.endswith((".dist-info", ".data")) and part not in ("..", "bin", "Scripts"):
                    names.append(part[:-3] if part.endswith(".py") else part)
        for top in names:
            found.setdefault(top, name)
    return found


def build(by_owner: dict[str, list[str]]) -> Path | None:
    """The generation holding ``by_owner``'s requirements, installed if new.

    ``None`` when nothing is declared. Raises :class:`DependencyError` with
    pip's reason when they cannot be installed together.
    """
    by_owner = {owner: list(items) for owner, items in sorted(by_owner.items()) if items}
    if not by_owner:
        return None
    for owner, items in by_owner.items():
        require_installable(items, owner)
    pins = _runtime_pins()
    shipped = {name.split("==", 1)[0]: name.split("==", 1)[1] for name in pins}
    Requirement = _requirement_class()
    for owner, items in by_owner.items():
        for item in items:
            requirement = Requirement(item)
            version = shipped.get(_normalized(requirement.name))
            if version and not requirement.specifier.contains(version, prereleases=True):
                raise DependencyError(f"{owner}: {item} cannot be installed: OpenProgram ships "
                                      f"{requirement.name} {version}, and a Program uses that version.",
                                      zh=f"{owner}：无法安装 {item}：OpenProgram 自带 {requirement.name} {version}，Program 使用这个版本。")
    root = layer_root()
    generation = root / generation_name(by_owner, pins)
    with _lock:
        if _receipt(generation) is not None:
            return generation
        from openprogram.host._platform import locking
        from openprogram.host._platform.filesystem import discard_folder, inherit_access, move_folder
        from openprogram.state.extra_packages import _folder_versions

        root.mkdir(parents=True, exist_ok=True)
        with open(root / ".lock", "a+b") as handle:
            locking.flock(handle.fileno(), locking.LOCK_EX)
            try:
                if _receipt(generation) is not None:
                    return generation
                staging = root / f".{generation.name}.installing"
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir()
                # Binding even for a package a Program names itself: the
                # runtime's copy comes first on sys.path, so another version
                # here would never be the one imported.
                constraints = root / f".{generation.name}.constraints.txt"
                constraints.write_text("\n".join(pins) + "\n", encoding="utf-8")
                union = sorted({item for items in by_owner.values() for item in items})
                try:
                    try:
                        result = subprocess.run(
                            [sys.executable, "-I", "-m", "pip", "install", "--disable-pip-version-check",
                             "--no-input", "--quiet", "--only-binary=:all:", "--target", str(staging),
                             "--constraint", str(constraints), *union],
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=INSTALL_TIMEOUT, env=http_proxy.subprocess_proxy_env())
                    except subprocess.TimeoutExpired:
                        raise DependencyError(f"Installing the Python packages took over {INSTALL_TIMEOUT // 60} minutes.",
                                              zh=f"安装 Python 包的时间超过 {INSTALL_TIMEOUT // 60} 分钟。") from None
                    if result.returncode != 0:
                        tail = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()][-8:]
                        names = [f"{owner}: {' '.join(items)}" for owner, items in by_owner.items()]
                        raise DependencyError(f"The Python packages cannot be installed together ({', '.join(names)}): {' '.join(tail)}",
                                              zh=f"这些 Python 包不能一起安装（{'；'.join(names)}）：{' '.join(tail)}")
                    _drop_runtime_copies(staging, _runtime_versions())
                    receipt = {"requirements": by_owner, "runtime": pins,
                               "installed": _folder_versions(staging), "top_levels": _top_levels(staging)}
                    (staging / RECEIPT_FILE).write_text(json.dumps(receipt, indent=1, sort_keys=True) + "\n",
                                                        encoding="utf-8")
                    inherit_access(staging)
                    # What is there without a receipt is a generation deleted in part.
                    if generation.exists():
                        discard_folder(generation, root / _REMOVED)
                    move_folder(staging, generation)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
                    constraints.unlink(missing_ok=True)
            finally:
                locking.flock(handle.fileno(), locking.LOCK_UN)
    return generation


def _drop_runtime_copies(staging: Path, shipped: dict[str, str]) -> None:
    """Delete what pip put in ``staging`` that the runtime ships at the same
    version: pip with ``--target`` installs every dependency again, and the
    runtime's copy, earlier on ``sys.path``, is the one imported. A shared
    feature group's package (numpy) stays: that group may not be installed."""
    import importlib.metadata
    from openprogram.state.extra_packages import _delete_distribution

    for info in staging.glob("*.dist-info"):
        try:
            metadata = importlib.metadata.Distribution.at(info).metadata
            name, version = metadata["Name"], metadata["Version"]
        except (OSError, KeyError, TypeError):
            continue
        if name and shipped.get(_normalized(name)) == version:
            _delete_distribution(staging, info)


def publish(generation: Path | None) -> None:
    """Make ``generation`` the one the worker serves, and drop old ones."""
    root = layer_root()
    with _lock:
        if generation is None:
            (root / CURRENT_FILE).unlink(missing_ok=True)
        else:
            scratch = root / f".{CURRENT_FILE}-{os.getpid()}-{threading.get_ident()}"
            scratch.write_text(generation.name, encoding="utf-8")
            replace_file(scratch, root / CURRENT_FILE)
        _prune(root, keep={generation, _active})


def _prune(root: Path, keep: set) -> None:
    """Keep the newest generations; a worker still importing from an older one restarts onto the current.

    Such a worker keeps the libraries it loaded in use on Windows: they are
    deleted by a later call, once it has ended.
    """
    from openprogram.host._platform.filesystem import delete_discarded, discard_folder

    delete_discarded(root / _REMOVED)
    try:
        generations = [path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")]
    except OSError:
        return
    generations.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
    for path in generations[_KEEP:]:
        if path not in keep:
            try:
                discard_folder(path, root / _REMOVED)
            except OSError:  # a file in it is open; the next publish tries again
                logger.info("generation %s is in use and was kept", path.name, exc_info=True)


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


def activate() -> None:
    """Put the current generation on ``sys.path``, after the runtime's own.

    A generation that changes the version of a distribution this process
    already imported waits for the next start (:func:`waiting`): a module
    cannot be swapped under the code that imported it.
    """
    global _active, _waiting
    with _lock:
        generation = current()
        if generation == _active:
            return
        if _active is not None:
            changed = _changed_imports(_active, generation)
            if changed:
                _waiting = changed
                return
            if str(_active) in sys.path:
                sys.path.remove(str(_active))
        if generation is not None:
            sys.path.append(str(generation))
        _active, _waiting = generation, []
        importlib.invalidate_caches()


def _changed_imports(old: Path, new: Path | None) -> list[str]:
    before = installed_versions(old)
    after = installed_versions(new) if new is not None else {}
    tops = (_receipt(old) or {}).get("top_levels", {})
    prefix = str(old) + os.sep
    imported = set()
    for module in list(sys.modules.values()):
        origin = getattr(module, "__file__", None) or ""
        if origin.startswith(prefix):
            imported.add(origin[len(prefix):].split(os.sep, 1)[0].removesuffix(".py"))
    changed = {tops[top] for top in imported if top in tops and before.get(tops[top]) != after.get(tops[top])}
    return sorted(f"{name} {after[name]}" if name in after else name for name in changed)


def waiting() -> list[str]:
    """The packages that load at the worker's next start."""
    return list(_waiting)


def outdated() -> bool:
    """Whether the current generation was installed for another runtime."""
    generation = current()
    if generation is None:
        return False
    receipt = _receipt(generation) or {}
    return generation.name != generation_name(receipt.get("requirements", {}))


def rebuild_if_outdated(on_done) -> bool:
    """After a runtime update, install the current requirements again in the background.

    ``on_done`` runs once the new generation is published, so the Programs
    that failed for want of it load again. Returns whether a rebuild started.
    """
    global _rebuilding
    with _lock:
        if _rebuilding or not outdated():
            return False
        _rebuilding = True

    def run() -> None:
        global _rebuilding
        try:
            publish(build(program_declarations()))
        except DependencyError as exc:
            logger.warning("Program packages could not be installed again after an update: %s", exc)
        except Exception:
            logger.exception("Program packages could not be installed again after an update")
        finally:
            with _lock:
                _rebuilding = False
        activate()
        on_done()

    threading.Thread(target=run, name="program-dependencies", daemon=True).start()
    return True


__all__ = [
    "DependencyError", "activate", "build", "current", "declared", "generation_name", "installed_versions",
    "layer_root", "outdated", "parse_declaration", "problems", "program_declarations", "publish",
    "rebuild_if_outdated", "waiting",
]
