"""Shared index machinery for the semble tool family.

Wraps the `semble` Python library (tree-sitter chunking + Model2Vec
static embeddings + BM25, fused with reciprocal rank fusion). A repo path
gets one SembleIndex, built on its first call (seconds to minutes). The two
used last are kept, and each call first reads the files that changed since.

The packaged runtime does not carry semble (with its tree-sitter grammars,
tokenizers and Hugging Face client, about 53 MB unpacked) nor its code
model (about 32 MB): both are downloaded on the first search, or from
Settings > Features, where they are the "Code search" row.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from contextlib import contextmanager
import os
from pathlib import Path
import threading
from typing import Any, Callable, Iterator, Optional

from openprogram.state.extra_packages import (
    HUGGINGFACE,
    NUMPY,
    ExtraPackages,
    following_huggingface_download,
    huggingface_model_blobs,
    huggingface_model_folder,
    huggingface_other_revisions,
    huggingface_snapshot,
    remove_huggingface_model,
    remove_huggingface_other_revisions,
)

#: semble and what it pulls in, installed beside the runtime on first use.
#: Pinned to the version in uv.lock: newer semble picks another model and API.
PACKAGES = ExtraPackages(
    "code_search", ("semble==0.5.5",), ("semble",), timeout_s=900, needs=(NUMPY, HUGGINGFACE))
#: That version's default (``semble.utils.DEFAULT_MODEL_NAME``), which
#: ``SEMBLE_MODEL_NAME`` overrides there as here.
MODEL_ID = "minishlab/potion-code-16M-v2"
#: The repository's commit downloaded and loaded, so a later change there
#: reaches no one until a version pins it.
MODEL_REVISION = "e9d2a44ca6a05ac6685f3b23709ea57eb7352d5b"
MODEL_FILES = ("config.json", "model.safetensors", "tokenizer.json", "modules.json")
#: What MODEL_FILES take at MODEL_REVISION, for the download's progress.
MODEL_BYTES = 59 + 32_490_072 + 1_024_340 + 278

_install_lock = threading.Lock()
#: How far the install running now is, 0 to 1.
_fraction: list[float | None] = [None]


def get_repo_code_index(root: str | Path, *, refresh: bool = True):
    """Return a cached incremental AST/call-graph :class:`RepoCodeIndex` for ``root``."""
    from openprogram.programs.tools.code.repo_index import get_pooled_repo_index

    return get_pooled_repo_index(root, refresh=refresh)


def warm_repo_code_index(root: str | Path, *, debounce_s: float | None = None, force: bool = False) -> bool:
    """Schedule a non-blocking background ``RepoCodeIndex`` warm for an eligible project."""
    from openprogram.state.code_index_warmup import schedule_repo_index_warmup

    return schedule_repo_index_warmup(root, debounce_s=debounce_s, force=force)


def clear_repo_code_index_cache() -> None:
    """Close and evict cached :class:`RepoCodeIndex` connections."""
    from openprogram.programs.tools.code.repo_index import close_pooled_repo_indices

    close_pooled_repo_indices()


def model_id() -> str:
    return os.environ.get("SEMBLE_MODEL_NAME", MODEL_ID)


def _pinned() -> bool:
    """Whether the model is this version's own, not one ``SEMBLE_MODEL_NAME`` names."""
    return model_id() == MODEL_ID


def model_snapshot() -> Path:
    """The pinned revision's files."""
    return huggingface_snapshot(model_folder(), MODEL_REVISION)


def model_folder() -> Path:
    """Where Hugging Face keeps the code model's snapshots."""
    return huggingface_model_folder(model_id())


def model_files() -> tuple[Path, ...]:
    """What the code model takes on disk: its folder and the shared blobs it points to."""
    folder = model_folder()
    return (folder, *huggingface_model_blobs(folder))


def installed() -> bool:
    """Whether semble imports, from the runtime or from its on-demand folder."""
    return PACKAGES.available()


def model_ready() -> bool:
    """Whether a complete snapshot of the code model is on disk."""
    if _pinned():
        return all((model_snapshot() / name).is_file() for name in MODEL_FILES)
    snapshots = model_folder() / "snapshots"
    if not snapshots.is_dir():
        return False
    return any((snapshot / "model.safetensors").is_file() for snapshot in snapshots.iterdir())


def model_outdated() -> bool:
    """An earlier version's revision of the code model is here and this version's is not."""
    return _pinned() and bool(huggingface_other_revisions(model_folder(), MODEL_REVISION)) and not model_ready()


def downloading() -> bool:
    """Whether this process is installing semble or fetching its model now."""
    return _install_lock.locked()


def _announce_download() -> None:
    """Tell an open Settings > Features page that a download started or ended."""
    from openprogram.host._platform import changes
    changes.signal("settings")


def install(progress: Callable[[float], None] | None = None) -> None:
    """Install semble and fetch its model, whichever is missing, once at a time."""
    with _install_lock:
        if installed() and model_ready():
            return
        _announce_download()
        shown = [0.0]

        def follow(done: float) -> None:
            # Kept for Settings > Features, which shows a download the first search started.
            _fraction[0] = done
            if done - shown[0] >= 0.05:
                shown[0] = done
                _announce_download()
            if progress is not None:
                progress(done)
        try:
            if not installed():
                PACKAGES.install()
                if not installed():
                    raise RuntimeError("semble was installed but cannot be imported")
            follow(0.4)
            if not model_ready():
                from huggingface_hub import snapshot_download
                from huggingface_hub.utils import disable_progress_bars
                disable_progress_bars()
                if _pinned():
                    with following_huggingface_download(model_folder(), MODEL_BYTES, follow, 0.4, 0.6):
                        snapshot_download(MODEL_ID, revision=MODEL_REVISION, allow_patterns=list(MODEL_FILES))
                    remove_huggingface_other_revisions(model_folder(), MODEL_REVISION)
                else:
                    snapshot_download(model_id(), allow_patterns=list(MODEL_FILES))
            follow(1.0)
        finally:
            _fraction[0] = None
            _announce_download()


def download_fraction() -> float | None:
    """How far this process's install is, or ``None`` when none reported yet."""
    return _fraction[0]


def remove() -> None:
    """Delete the code model and the on-demand semble; built indexes go with them."""
    with _install_lock:
        _index_cache.clear()
        # First: they are refused while a file of theirs is open, and the model then stays too.
        PACKAGES.remove()
        remove_huggingface_model(model_folder())


# The SembleIndex of each repo searched lately, the one used last at the end.
# An index holds the text and embeddings of its whole repo, and building one
# takes seconds for a medium repo; one is built at a time.
_INDEXES_KEPT = 2
_index_cache: "OrderedDict[str, Any]" = OrderedDict()
_build_lock = threading.Lock()
# One for each repo: bringing an index up to date changes it in place, so
# nobody else may search it meanwhile.
_repo_locks: "defaultdict[str, threading.Lock]" = defaultdict(threading.Lock)


def _resolve_path(path: Optional[str]) -> str:
    if path:
        from openprogram.host._platform.filesystem import drive_path
        return os.path.abspath(drive_path(path))
    try:
        from openprogram.state.paths import get_default_workdir
        return get_default_workdir()
    except Exception:
        return os.getcwd()


def _kept_index(path: str) -> Any | None:
    """The index kept for ``path``, from now on the one used last."""
    try:
        _index_cache.move_to_end(path)
        return _index_cache[path]
    except KeyError:
        return None


def _up_to_date(index: Any, path: str) -> Any:
    """``index`` with the files read again that were changed, added or deleted under ``path`` since it was built.

    Unchanged files keep their chunks and embeddings: building the index of a repo of 9,600 files takes two
    minutes, looking for its changes under a second.
    """
    from semble.index.create import create_index_from_path
    from semble.index.file_walker import walk_files
    from semble.index.files import FileStatus, get_extensions, get_file_status
    from semble.index.types import PreviousIndex

    root = Path(path).resolve()
    now: dict[str, int] = {}
    for file in walk_files(root, get_extensions(index.content)):
        try:
            if get_file_status(file, None) == FileStatus.VALID:
                now[str(file.relative_to(root))] = file.stat().st_mtime_ns
        except OSError:    # deleted meanwhile
            continue
    if now == {name: entry.mtime_ns for name, entry in index._manifest.items()}:
        return index
    # The previous parts are changed in place: an index left half changed by an error is not kept.
    _index_cache.pop(path, None)
    bm25, vectors, chunks, manifest = create_index_from_path(
        root, model=index.model, content=index.content, display_root=root,
        previous=PreviousIndex(index.chunks, index._semantic_index.vectors, index._manifest, index._bm25_index))
    return type(index)(index.model, bm25, vectors, chunks, index._model_path, root=root,
                       content=index.content, manifest=manifest)


@contextmanager
def current_index(path: str) -> Iterator[Any]:
    """The index of the files under ``path`` as they are now, for the searches inside the block."""
    # The first search downloads semble and its model.
    try:
        install()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"Code search could not be downloaded ({exc}). "
            "Use grep meanwhile; Settings > Features can download it again."
        ) from exc
    from semble import SembleIndex

    with _repo_locks[path]:
        index = _kept_index(path)
        if index is not None:
            index = _up_to_date(index, path)
        else:
            with _build_lock:
                # The pinned revision's folder: semble would otherwise load whatever
                # the repository's main is when it is online.
                index = SembleIndex.from_path(path, model_path=str(model_snapshot()) if _pinned() else None)
        _index_cache[path] = index
        _index_cache.move_to_end(path)
        if len(_index_cache) > _INDEXES_KEPT:
            _index_cache.popitem(last=False)
        yield index


def _format_results(results: list) -> str:
    if not results:
        return "No matches"
    out: list[str] = []
    for r in results:
        c = r.chunk
        head = f"## {c.file_path}:{c.start_line}-{c.end_line}"
        score = getattr(r, "score", None)
        if score is not None:
            head += f"  [score={score:.3f}]"
        out.append(head)
        out.append("```")
        out.append(c.content)
        out.append("```")
        out.append("")
    return "\n".join(out)
