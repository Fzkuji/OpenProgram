"""What this computer downloads only when asked, and what it found already there.

No installer carries these features: each is large and only some people use
it. A row per feature says whether it is there, how much a download brings or
how much disk it takes, and what is used meanwhile. Settings > Features lists
the rows, starts a download, cancels one and uninstalls a feature
(``routes/settings/features.py``); ``openprogram features`` does the same from
a terminal.

A download started from Settings runs on a thread of the worker and outlives
the page that started it. Its state (``installing`` with the fraction done, or
``failed`` with the reason) is kept here and every change is announced on the
``settings`` topic, so an open Settings page follows it.

The report also lists the user's own browsers found on this computer and
whether the Agent can reach each (``programs/applications/browser/extension``):
nothing is downloaded for those, they are detected.

A new feature is one :class:`Feature`: how to tell it is there, how to
download it, how to delete it and which folders it fills. The host's own are
in :data:`FEATURES`. An application or plugin adds its own by providing a
service named ``feature.<id>`` (``ctx.provide``) whose object has the same
fields (``label``, ``label_zh``, ``description``, ``description_zh``,
``probe``, ``install``, ``remove``, ``folders``, and optionally
``cancellable``, ``group`` and ``order``); disposing it removes the row.

Rows are grouped by what they serve (:data:`GROUPS`), in the order of the
Settings sidebar, so a feature sits beside the others used in the same place. The Office
editor's row comes this way (``programs/applications/office_editor/feature.py``).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import platform
import stat
import sys
import threading
import time
from typing import Any, Callable

from openprogram.host._platform.language import Both, said

_log = logging.getLogger(__name__)

Progress = Callable[[float], None]

INSTALLED = "installed"
NOT_INSTALLED = "not_installed"
INSTALLING = "installing"
FAILED = "failed"


class UnknownFeature(KeyError):
    """No feature has this id, or it is not offered on this computer."""


class NotRemovable(RuntimeError):
    """The feature is not OpenProgram's to delete, or cannot be deleted now."""


#: Where a feature is used, in the order of the Settings sidebar: id, English, Chinese.
GROUPS: tuple[tuple[str, str, str], ...] = (
    ("agent", "Agent", "Agent"),
    ("memory", "Memory", "记忆"),
    ("voice", "Voice", "语音"),
    ("apps", "Applications", "应用"),
)
_GROUP_IDS = tuple(group[0] for group in GROUPS)


class Cancelled(BaseException):
    """The download was cancelled; raised from the progress callback.

    A ``BaseException``, like ``asyncio.CancelledError``: a download's own
    ``except Exception`` turns failures into messages but lets this through.
    """


@dataclass(frozen=True)
class Feature:
    id: str
    label: str
    label_zh: str
    description: str
    description_zh: str
    #: ``{"installed": bool, ...}`` plus any of ``size``, ``size_zh`` (what a
    #: download brings), ``detail``, ``detail_zh`` (what is used meanwhile),
    #: ``unavailable``, ``unavailable_zh`` (why no download is offered),
    #: ``downloading`` (a download something else started, such as the first
    #: use of voice input, is running) with ``progress`` (how far it is, when
    #: known), ``covered`` (what is already on the
    #: computer does the job, so no download is offered; ``detail`` says what)
    #: ``warning``, ``warning_zh`` (what still keeps it from working, such as
    #: system libraries to add) and ``hidden`` (not offered here at all).
    probe: Callable[[], dict[str, Any]]
    install: Callable[[Progress], None]
    #: Deletes what ``install`` brought. Whatever is installed can be uninstalled.
    remove: Callable[[], None]
    #: The folders and files an installed feature takes on disk.
    folders: Callable[[], tuple[Path, ...]]
    #: Whether the download reports progress often enough to stop between two reports.
    cancellable: bool = False
    #: One of :data:`GROUPS`; any other is shown with the applications.
    group: str = "apps"
    #: Where the row sits in its group; lower comes first.
    order: int = 100
    #: Whether what an earlier version installed must be installed again for
    #: this one (:func:`update_outdated` does that by itself).
    outdated: Callable[[], bool] | None = None


def _state_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir())


# -- the browser started in the background ---------------------------------

def _browser_probe() -> dict[str, Any]:
    from openprogram.host.resources import background_browser
    found: dict[str, Any] = _browser_found(background_browser)
    # On Linux, the system libraries Chromium still waits for, downloaded or not.
    missing = background_browser.missing_libraries()
    if missing:
        found["warning"], found["warning_zh"] = background_browser.libraries_warning(missing)
    return found


def _browser_found(background_browser) -> dict[str, Any]:
    # Installed means OpenProgram's own copy, the one it can delete. A Chromium
    # another tool keeps in Playwright's cache is used like the user's Chrome.
    if background_browser.removable():
        return {"installed": True}
    if background_browser.downloaded():
        used, used_zh = "Playwright's Chromium", "Playwright 的 Chromium"
    else:
        used = used_zh = background_browser.installed_program()
    found: dict[str, Any] = {"installed": False, "size": "about 150 MB", "size_zh": "约 150 MB"}
    if used:
        found.update(covered=True, detail=f"Using {used}", detail_zh=f"使用 {used_zh}")
    return found


def _browser_install(progress: Progress) -> None:
    from openprogram.host.resources import background_browser
    background_browser.download(progress)


def _browser_remove() -> None:
    from openprogram.host.resources import background_browser
    if not background_browser.removable():
        raise NotRemovable(Both("This Chromium was not downloaded by OpenProgram.", "这个 Chromium 不是由 OpenProgram 下载的。"))
    background_browser.remove()


def _browser_outdated() -> bool:
    from openprogram.host.resources import background_browser
    return background_browser.outdated()


def _browser_folders() -> tuple[Path, ...]:
    from openprogram.host.resources import background_browser
    return (background_browser.own_folder(),)


# -- what a download brings ---------------------------------------------------

def _shared_megabytes(huggingface: bool = False) -> int:
    """The shared groups a feature's packages download first, when they are not here yet.

    numpy for every model feature: pip picks numpy 2.4.6's macOS 14 wheel
    (5 to 7 MB) on macOS 14 or later and the older, larger one before that;
    Windows' is 10 to 12 MB, Linux's 16 to 18. With ``huggingface``, also
    tokenizers, huggingface_hub and hf-xet, about 6 MB.
    """
    from openprogram.state.extra_packages import HUGGINGFACE, NUMPY
    megabytes = 6 if huggingface and not HUGGINGFACE.available() else 0
    if NUMPY.available():
        return megabytes
    if sys.platform == "darwin":
        release = platform.mac_ver()[0]
        return megabytes + (6 if release and int(release.split(".")[0]) >= 14 else 16)
    return megabytes + (12 if sys.platform == "win32" else 17)


def _about(megabytes: int) -> dict[str, str]:
    """``size`` and ``size_zh`` for a download of about ``megabytes``."""
    amount = f"{megabytes / 1000:.1f} GB" if megabytes >= 1000 else f"{megabytes} MB"
    return {"size": f"about {amount}", "size_zh": f"约 {amount}"}


# -- semantic memory search ---------------------------------------------------

def _embedding_probe() -> dict[str, Any]:
    from openprogram.state.memory.retrieval import embedding_model
    if embedding_model.semantic_available():
        return {"installed": True}
    # ONNX Runtime is about 21 MB of the download when it is not here yet.
    if embedding_model.packages_available():
        return {"installed": False, **_about(90)}
    return {"installed": False, **_about(108 + _shared_megabytes(huggingface=True))}


def _embedding_install(progress: Progress) -> None:
    from openprogram.state.memory.retrieval import embedding_model
    start = 0.0
    if not embedding_model.packages_available():
        # ONNX Runtime and what it shares are about a fifth of the bytes; pip reports none.
        embedding_model.install_packages()
        start = 0.25
        progress(start)
    embedding_model.install_default_model(progress, start=start)
    if not embedding_model.semantic_available():
        raise RuntimeError(Both("The embedding model could not be verified after the download.", "下载后无法验证嵌入模型。"))


def _embedding_remove() -> None:
    from openprogram.state.memory.retrieval import embedding, embedding_model
    embedding_model.remove()
    embedding.forget_default_encoder()


def _embedding_outdated() -> bool:
    from openprogram.state.memory.retrieval import embedding_model
    return embedding_model.EMBEDDING_PACKAGES.outdated() or embedding_model.model_outdated()


def _embedding_folders() -> tuple[Path, ...]:
    from openprogram.state.memory.retrieval import embedding_model
    return (embedding_model.packages_dir(), *embedding_model.model_files())


# -- searching code by meaning -------------------------------------------------

def _code_search_probe() -> dict[str, Any]:
    from openprogram.programs.tools.code.semble import shared as code_search
    package = code_search.installed()
    if package and code_search.model_ready():
        return {"installed": True}
    if code_search.downloading():
        return {"installed": False, "downloading": True, "progress": code_search.download_fraction()}
    # semble and what it needs beyond the shared groups are about 47 MB of it when not here yet.
    return {"installed": False, **_about(32 if package else 79 + _shared_megabytes(huggingface=True))}


def _code_search_install(progress: Progress) -> None:
    from openprogram.programs.tools.code.semble import shared as code_search
    code_search.install(progress)


def _code_search_remove() -> None:
    from openprogram.programs.tools.code.semble import shared as code_search
    code_search.remove()


def _code_search_outdated() -> bool:
    from openprogram.programs.tools.code.semble import shared as code_search
    return code_search.PACKAGES.outdated() or code_search.model_outdated()


def _code_search_folders() -> tuple[Path, ...]:
    from openprogram.programs.tools.code.semble import shared as code_search
    return (*code_search.model_files(), code_search.PACKAGES.folder())


# -- speech recognition on this computer ---------------------------------------

def _whisper_model() -> str:
    from openprogram.interfaces.speech import speech_to_text
    return speech_to_text.model_for("local", speech_to_text.read_settings())


def _whisper_probe() -> dict[str, Any]:
    from openprogram.interfaces.speech import speech_to_text
    model = _whisper_model()
    path = speech_to_text.local_model_path(model)
    model_ready = path.is_file() and path.stat().st_size > 0
    runnable = speech_to_text.local_runnable()
    if model_ready and runnable:
        return {"installed": True}
    if speech_to_text.downloading(model) or speech_to_text.local_package_downloading():
        return {"installed": False, "downloading": True, "progress": speech_to_text.download_fraction(model)}
    if not runnable and not speech_to_text.local_package_offered():
        # No whisper.cpp wheel for Intel Macs: only Homebrew's build runs there.
        return {"installed": False,
                "unavailable": "Needs whisper.cpp first: brew install whisper-cpp.",
                "unavailable_zh": "需要先安装 whisper.cpp：brew install whisper-cpp。"}
    # whisper.cpp itself is about 5 MB of the download when it is not here yet.
    megabytes = (0 if model_ready else speech_to_text.LOCAL_MODEL_SIZES.get(model, 0)) + (
        0 if runnable else 5 + _shared_megabytes())
    return {"installed": False, **(_about(megabytes) if megabytes else {})}


def _whisper_install(progress: Progress) -> None:
    from openprogram.interfaces.speech import speech_to_text
    speech_to_text.install_local_package()
    speech_to_text.download_local_model(_whisper_model(), progress)


def _whisper_remove() -> None:
    from openprogram.interfaces.speech import speech_to_text
    # First: it is refused while a file of it is open, and the models then stay too.
    speech_to_text.remove_local_package()
    speech_to_text.remove_local_models()


def _whisper_outdated() -> bool:
    from openprogram.interfaces.speech import speech_to_text
    # Homebrew's whisper-cli is used before the package, which then is never loaded.
    return not speech_to_text.local_cli() and speech_to_text.LOCAL_PACKAGES.outdated()


def _whisper_folders() -> tuple[Path, ...]:
    from openprogram.interfaces.speech import speech_to_text
    return (speech_to_text.local_models_dir(), speech_to_text.LOCAL_PACKAGES.folder())


# -- telling speakers apart in a recorded meeting -------------------------------

def _speakers_probe() -> dict[str, Any]:
    from openprogram.interfaces.speech import diarize
    package = diarize.installed()
    if package and diarize.models_ready():
        return {"installed": True}
    if diarize.downloading():
        return {"installed": False, "downloading": True, "progress": diarize.download_fraction()}
    # sherpa-onnx is about 12 MB of the download when the runtime does not carry it.
    return {"installed": False, **_about(34 if package else 46 + _shared_megabytes())}


def _speakers_install(progress: Progress) -> None:
    from openprogram.interfaces.speech import diarize
    try:
        diarize.install_package()
        diarize.download(progress=progress)
    except diarize.Unavailable as exc:
        raise RuntimeError(str(exc)) from exc


def _speakers_remove() -> None:
    from openprogram.interfaces.speech import diarize
    diarize.remove()


def _speakers_outdated() -> bool:
    from openprogram.interfaces.speech import diarize
    # A model an earlier version picked is left in the models folder.
    return diarize.PACKAGES.outdated() or bool(diarize.earlier_models())


def _speakers_folders() -> tuple[Path, ...]:
    from openprogram.interfaces.speech import diarize
    return (diarize.models_dir(), diarize.PACKAGES.folder())


#: The host's own features; :func:`_features` adds the provided ones.
FEATURES: tuple[Feature, ...] = (
    Feature(
        "background_browser", "Background browser", "后台浏览器",
        "The Agent opens web pages with it while the App is closed. Chrome or Edge on this computer is used instead, with nothing to download.",
        "App 关闭时，Agent 用它打开网页。电脑上有 Chrome 或 Edge 就直接用，不必下载。",
        _browser_probe, _browser_install, _browser_remove, _browser_folders,
        cancellable=True, group="agent", order=10, outdated=_browser_outdated),
    Feature(
        "code_search", "Code search", "代码语义搜索",
        "The Agent finds code by what it does, not only by its exact words. The first search also downloads it.",
        "Agent 按用途找代码，不只按字面。第一次搜索时也会自动下载。",
        _code_search_probe, _code_search_install, _code_search_remove, _code_search_folders,
        group="agent", order=20, outdated=_code_search_outdated),
    Feature(
        "memory_embedding", "Semantic memory search", "记忆语义检索",
        "Memories are found by meaning, not only by their words.",
        "按意思找回记忆，不只按字词。",
        _embedding_probe, _embedding_install, _embedding_remove, _embedding_folders,
        group="memory", order=10, outdated=_embedding_outdated),
    Feature(
        "local_speech", "Local speech recognition", "本地语音识别",
        "Speech becomes text on this computer; recordings never leave it.",
        "在本机把语音转成文字，录音不离开电脑。",
        _whisper_probe, _whisper_install, _whisper_remove, _whisper_folders,
        cancellable=True, group="voice", order=10, outdated=_whisper_outdated),
    Feature(
        "speaker_separation", "Speaker separation", "说话人区分",
        "Tells who is speaking in a recorded meeting.",
        "会议录音里分清谁在说话。",
        _speakers_probe, _speakers_install, _speakers_remove, _speakers_folders,
        cancellable=True, group="voice", order=20, outdated=_speakers_outdated),
)

_lock = threading.Lock()
#: Feature id to its download: ``{"state", "progress", "error", "cancel"}``.
_jobs: dict[str, dict[str, Any]] = {}


def _announce() -> None:
    from openprogram.host._platform import changes
    changes.signal("settings")


def _provided_features() -> tuple[Feature, ...]:
    """The ``feature.*`` services the loaded applications provide (a plugin runs no code)."""
    from openprogram.programs._host import services
    services.load_programs()
    found = []
    for name in services.names():
        if not name.startswith("feature."):
            continue
        offered = services.lookup(name)
        if offered is None:
            continue
        try:
            found.append(Feature(
                name.removeprefix("feature."), offered.label, offered.label_zh,
                offered.description, offered.description_zh,
                offered.probe, offered.install, offered.remove, offered.folders,
                bool(getattr(offered, "cancellable", False)), str(getattr(offered, "group", "apps")),
                int(getattr(offered, "order", 100)), getattr(offered, "outdated", None)))
        except AttributeError:
            _log.warning("the service %s does not describe a feature", name, exc_info=True)
    return tuple(found)


def _group(feature: Feature) -> str:
    return feature.group if feature.group in _GROUP_IDS else "apps"


def _features() -> list[Feature]:
    """Every feature, in the order shown: by group, then by order within it."""
    return sorted((*FEATURES, *_provided_features()),
                  key=lambda feature: (_GROUP_IDS.index(_group(feature)), feature.order))


def _feature(identifier: str) -> Feature:
    for feature in _features():
        if feature.id == identifier:
            return feature
    raise UnknownFeature(identifier)


# -- disk use ----------------------------------------------------------------
# Walking an installed feature takes up to a second (the embedding packages
# hold some 34,000 files), so a size is measured once on a thread and kept,
# here and in the state's cache folder, with the folders' identity and
# modification time: an install, an update or an uninstall changes those.

_sizes: dict[str, dict[str, Any]] | None = None
_measuring: set[str] = set()


def _sizes_file() -> Path:
    return _state_dir() / "cache" / "feature-sizes.json"


def _revision(feature: Feature) -> list[Any]:
    revision: list[Any] = []
    for path in feature.folders():
        try:
            info = path.lstat()
        except OSError:
            revision.append([str(path)])
        else:
            revision.append([str(path), info.st_ino, info.st_mtime_ns, info.st_size])
    return revision


def _disk_bytes(info: os.stat_result) -> int:
    blocks = getattr(info, "st_blocks", None)
    return blocks * 512 if blocks is not None else info.st_size


def _usage(path: Path) -> int:
    try:
        info = path.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(info.st_mode):
        return _disk_bytes(info)
    total = _disk_bytes(info)
    for root, folders, files in os.walk(path, onerror=lambda error: None):
        for name in (*folders, *files):
            try:
                total += _disk_bytes(os.lstat(os.path.join(root, name)))
            except OSError:
                continue
    return total


def _load_sizes() -> dict[str, dict[str, Any]]:
    global _sizes
    if _sizes is None:
        try:
            saved = json.loads(_sizes_file().read_text(encoding="utf-8"))
            _sizes = dict(saved.get("sizes") or {}) if saved.get("version") == 1 else {}
        except (OSError, ValueError, AttributeError):
            _sizes = {}
    return _sizes


def _measure(feature: Feature) -> None:
    from openprogram.host._platform.filesystem import replace_file
    revision = _revision(feature)
    used = sum(_usage(path) for path in feature.folders())
    with _lock:
        sizes = _load_sizes()
        sizes[feature.id] = {"revision": revision, "bytes": used}
        snapshot = {"version": 1, "sizes": dict(sizes)}
    try:
        target = _sizes_file()
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        partial.write_text(json.dumps(snapshot), encoding="utf-8")
        replace_file(partial, target)
    except OSError:
        _log.debug("feature sizes could not be saved", exc_info=True)


def _measure_later(feature: Feature) -> None:
    def run() -> None:
        try:
            _measure(feature)
        except Exception:  # noqa: BLE001 - a size is only shown, never required
            _log.warning("the disk use of %s could not be measured", feature.id, exc_info=True)
        finally:
            with _lock:
                _measuring.discard(feature.id)
        _announce()

    with _lock:
        if feature.id in _measuring:
            return
        _measuring.add(feature.id)
    threading.Thread(target=run, name=f"feature-size-{feature.id}", daemon=True).start()


def _used(feature: Feature, wait: bool) -> int | None:
    """Bytes the installed feature takes, or None until it has been measured.

    ``wait`` measures now, for a terminal that prints the list and ends.
    """
    revision = _revision(feature)
    with _lock:
        known = _load_sizes().get(feature.id) or {}
    if known.get("revision") == revision and isinstance(known.get("bytes"), int):
        return known["bytes"]
    if wait:
        _measure(feature)
        return _used(feature, wait=False)
    _measure_later(feature)
    return None


# -- the report ----------------------------------------------------------------

def _row(feature: Feature, wait: bool = False) -> dict[str, Any] | None:
    try:
        found = feature.probe()
    except Exception as exc:  # noqa: BLE001 - one failed probe must not hide the other rows
        _log.warning("feature %s could not be checked", feature.id, exc_info=True)
        found = {"installed": False, "unavailable": f"This could not be checked ({type(exc).__name__})."}
    if found.get("hidden"):
        return None
    with _lock:
        job = dict(_jobs.get(feature.id) or {})
    installed = bool(found.get("installed"))
    state = INSTALLED if installed else job.get("state") or NOT_INSTALLED
    if job.get("state") == INSTALLING:
        state = INSTALLING
    # A download this page did not start shows as running, without a Cancel.
    elsewhere = not installed and state != INSTALLING and bool(found.get("downloading"))
    if elsewhere:
        state = INSTALLING
    unavailable = "" if installed or state == INSTALLING else str(found.get("unavailable") or "")
    try:
        outdated = state != INSTALLING and feature.outdated is not None and bool(feature.outdated())
    except Exception:  # noqa: BLE001 - an update is looked for again at the next start
        _log.warning("whether %s is outdated could not be checked", feature.id, exc_info=True)
        outdated = False
    return {
        "id": feature.id, "group": _group(feature),
        "label": feature.label, "label_zh": feature.label_zh,
        "description": feature.description, "description_zh": feature.description_zh,
        "state": state,
        "covered": state == NOT_INSTALLED and bool(found.get("covered")),
        # A download something else started reports through the probe, when it can.
        "progress": (found.get("progress") if elsewhere else job.get("progress")) if state == INSTALLING else None,
        # Downloading again what an earlier version installed, which no one asked for here.
        "updating": state == INSTALLING and bool(job.get("update")),
        # An earlier version's files, downloaded again when the server starts.
        "outdated": outdated,
        "cancellable": feature.cancellable and not elsewhere,
        "error": said(job.get("error") or "") if state == FAILED else "",
        "size": str(found.get("size") or ""), "size_zh": str(found.get("size_zh") or ""),
        "used": _used(feature, wait) if state == INSTALLED else None,
        "detail": str(found.get("detail") or ""), "detail_zh": str(found.get("detail_zh") or ""),
        "unavailable": unavailable,
        "warning": "" if state == INSTALLING else str(found.get("warning") or ""),
        "warning_zh": "" if state == INSTALLING else str(found.get("warning_zh") or found.get("warning") or ""),
        "unavailable_zh": str(found.get("unavailable_zh") or unavailable) if unavailable else "",
    }


def _browsers() -> list[dict[str, Any]]:
    from openprogram.programs._host import services
    browser = services.lookup("browser")
    if browser is None:
        return []
    try:
        return list(browser.extension.status())
    except Exception:  # noqa: BLE001 - detection reads other programs' folders
        _log.warning("the user's browsers could not be listed", exc_info=True)
        return []


def _shared_packages() -> Feature:
    """The packages several features share (numpy, tokenizers...), measured once for the total.

    No row counts them: uninstalling one of those features leaves them for
    the others, and the last one takes them along.
    """
    from openprogram.state.extra_packages import SHARED
    return Feature(
        "shared_packages", "Shared packages", "共用的包", "", "",
        probe=lambda: {"installed": any(group.folder().is_dir() for group in SHARED)},
        install=lambda progress: None, remove=lambda: None,
        folders=lambda: tuple(group.folder() for group in SHARED))


def report(wait_for_sizes: bool = False) -> dict[str, Any]:
    """Every feature and every browser found here, checked now."""
    rows = [row for row in (_row(feature, wait_for_sizes) for feature in _features()) if row is not None]
    shown = {row["group"] for row in rows}
    groups = [{"id": group, "label": label, "label_zh": label_zh}
              for group, label, label_zh in GROUPS if group in shown]
    shared = _shared_packages()
    shared_used = _used(shared, wait_for_sizes) if shared.probe()["installed"] else 0
    return {"schema": 3, "groups": groups, "features": rows, "browsers": _browsers(),
            "shared_used": shared_used}


# -- downloading and uninstalling ----------------------------------------------

def _offered(identifier: str) -> tuple[Feature, dict[str, Any]]:
    feature = _feature(identifier)
    row = _row(feature)
    if row is None:
        raise UnknownFeature(identifier)
    return feature, row


def row(identifier: str) -> dict[str, Any]:
    """One feature's row as Settings > Features shows it, checked now."""
    return _offered(identifier)[1]


def download_now(identifier: str, progress: Progress | None = None, *, update: bool = False) -> bool:
    """Download a feature on this thread; False when it was already there and this is no ``update``.

    For a terminal: Settings starts the same download on a thread with
    :func:`install` and follows it through :func:`report`.
    """
    feature, row = _offered(identifier)
    if row["state"] == INSTALLED and not update:
        return False
    if row["unavailable"]:
        raise RuntimeError(row["unavailable"])
    feature.install(progress or (lambda fraction: None))
    _measure(feature)
    return True


def _run(feature: Feature) -> None:
    announced = [0.0]

    def progress(fraction: float) -> None:
        with _lock:
            job = _jobs.get(feature.id)
            if job is None or job.get("state") != INSTALLING:
                return
            if job.get("cancel"):
                raise Cancelled()
            job["progress"] = max(0.0, min(float(fraction), 1.0))
        # One frame per five percent is enough for a progress bar.
        if fraction - announced[0] >= 0.05 or fraction >= 1:
            announced[0] = fraction
            _announce()

    try:
        feature.install(progress)
    except Cancelled:
        with _lock:
            _jobs.pop(feature.id, None)
    except Exception as exc:  # noqa: BLE001 - the reason is shown beside the feature
        _log.warning("feature %s could not be installed", feature.id, exc_info=True)
        with _lock:
            # ``exception`` for :func:`install_and_wait`, whose page may tell one failure from another.
            _jobs[feature.id] = {"state": FAILED, "progress": None, "error": Both.of(exc) or type(exc).__name__,
                                 "exception": exc}
    else:
        with _lock:
            _jobs.pop(feature.id, None)
        try:
            _measure(feature)
        except Exception:  # noqa: BLE001 - measured again when the list is read
            _log.warning("the disk use of %s could not be measured", feature.id, exc_info=True)
    _announce()


def install(identifier: str, *, update: bool = False) -> None:
    """Start downloading a feature. One that is downloading, or already there unless this is an ``update``, is left alone.

    An update (:func:`update_outdated`) shows as one on the page.
    """
    feature, row = _offered(identifier)
    if row["unavailable"]:
        raise RuntimeError(row["unavailable"])
    with _lock:
        if (row["state"] == INSTALLED and not update) or (_jobs.get(identifier) or {}).get("state") == INSTALLING:
            return
        _jobs[identifier] = {"state": INSTALLING, "progress": None, "error": "", "cancel": False, "update": update}
    threading.Thread(target=_run, args=(feature,), name=f"feature-{identifier}", daemon=True).start()
    _announce()


def update_outdated() -> list[str]:
    """Download again each installed feature an earlier version installed for other packages.

    A new version can pin other versions of a feature's packages, or stop
    shipping one they borrowed from the runtime; the feature then is no
    longer loaded, and is installed again here as a download of the Features
    page, shown there while it runs. Returns the ids started.
    """
    started = []
    for feature in _features():
        try:
            if feature.outdated is None or not feature.outdated():
                continue
            # Again even when it counts as there: what is outdated may be only
            # an earlier version's files beside this one's, deleted by the install.
            install(feature.id, update=True)
        except Exception:  # noqa: BLE001 - one feature's update must not stop the others
            _log.warning("feature %s could not be updated", feature.id, exc_info=True)
            continue
        started.append(feature.id)
    if started:
        _log.info("updating features installed by an earlier version: %s", ", ".join(started))
    return started


#: How long after the server starts :func:`update_outdated_later` looks.
UPDATE_DELAY_S = 30.0


def update_outdated_later() -> None:
    """:func:`update_outdated` on a thread, once the server has started and settled.

    Before it, what an uninstall had to leave because the worker had it loaded is deleted.
    """
    def run() -> None:
        from openprogram.state.extra_packages import delete_removed
        time.sleep(UPDATE_DELAY_S)
        delete_removed()
        update_outdated()

    threading.Thread(target=run, name="feature-updates", daemon=True).start()


def install_and_wait(identifier: str) -> None:
    """Download a feature as Settings > Features does, and return when it is done.

    For another page with its own button for the same download: the
    download is the Features page's job, shown there while it runs, and a
    second request joins it instead of starting another. Raises what the
    download raised; returns as well when it was cancelled on the Features page.
    """
    install(identifier)
    while True:
        with _lock:
            job = dict(_jobs.get(identifier) or {})
        if job.get("state") != INSTALLING:
            break
        time.sleep(0.25)
    if job.get("state") == FAILED:
        failure = job.get("exception")
        if isinstance(failure, Exception):
            raise failure
        raise RuntimeError(job.get("error") or Both("The download failed.", "下载失败。"))


def cancel(identifier: str) -> None:
    """Stop a download at its next progress report; what it fetched so far is deleted."""
    feature = _feature(identifier)
    if not feature.cancellable:
        raise NotRemovable(Both(f"{feature.label} cannot be stopped once it has started.", f"{feature.label} 开始后不能停止。"))
    with _lock:
        job = _jobs.get(identifier)
        if job is None or job.get("state") != INSTALLING:
            return
        job["cancel"] = True


def uninstall(identifier: str) -> None:
    """Delete a downloaded feature from this computer."""
    feature = _feature(identifier)
    with _lock:
        if (_jobs.get(identifier) or {}).get("state") == INSTALLING:
            raise NotRemovable(Both(f"{feature.label} is still downloading.", f"{feature.label} 仍在下载。"))
    try:
        feature.remove()
    except OSError as exc:
        raise NotRemovable(Both(f"{feature.label} could not be removed: {exc.strerror or exc}", f"无法移除 {feature.label}：{exc.strerror or exc}")) from exc
    with _lock:
        _jobs.pop(identifier, None)
        _load_sizes().pop(identifier, None)
    _announce()
