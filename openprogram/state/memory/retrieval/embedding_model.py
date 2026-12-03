"""The fixed local embedding model for semantic memory recall, run with ONNX Runtime.

all-MiniLM-L6-v2's own ONNX export (``onnx/model.onnx`` in its Hugging Face
repository) is run with ONNX Runtime, tokenized with the ``tokenizers``
package the runtime already ships, mean-pooled over the attention mask and
normalized: the vectors sentence-transformers gives for the model (cosine 1.0
against it), without torch. A download is ONNX Runtime (about 21 MB) and the
model (about 87 MB) instead of about 1 GB.

ONNX Runtime is installed beside the runtime; tokenizers and huggingface_hub
come from the group code search shares, numpy from the one every model
feature shares. Its declared sympy (73 MB) serves only its model tools and is
deleted after the install.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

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


MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
#: The repository's commit the vectors in memory were made with: a model the
#: repository changes later would give other vectors for the same text.
MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MODEL_FILES = (
    "onnx/model.onnx",
    "tokenizer.json",
    "sentence_bert_config.json",
)
#: What MODEL_FILES take at MODEL_REVISION, for the download's progress.
MODEL_BYTES = 90_405_214 + 466_247 + 53
#: Tokens past this are cut, as sentence-transformers does for this model.
MAX_SEQ_LENGTH = 256

# The ``embedding`` extra in pyproject.toml. 1.23.2 is the last ONNX Runtime
# with wheels for macOS 13 and Intel Macs; Windows on Arm has them from 1.24.
# tokenizers and huggingface-hub are the versions uv.lock names.
ONNX_RUNTIME = (
    "onnxruntime==1.23.2; sys_platform != 'win32' or platform_machine != 'ARM64'",
    "onnxruntime==1.24.4; sys_platform == 'win32' and platform_machine == 'ARM64'",
)
PACKAGES = (*ONNX_RUNTIME, *HUGGINGFACE.requirements)
#: ONNX Runtime here; tokenizers and huggingface_hub in the group code search shares.
EMBEDDING_PACKAGES = ExtraPackages(
    "embedding", ONNX_RUNTIME, ("onnxruntime", "tokenizers", "huggingface_hub"),
    timeout_s=900, drop=("sympy", "mpmath"), needs=(NUMPY, HUGGINGFACE))


def _snapshot_is_complete(snapshot: str | Path) -> bool:
    root = Path(snapshot)
    return all(
        (root / relative).is_file() and (root / relative).stat().st_size > 0
        for relative in MODEL_FILES
    )


def _snapshot(*, local_files_only: bool) -> Path:
    activate_packages()
    from huggingface_hub import snapshot_download

    return Path(snapshot_download(MODEL_ID, revision=MODEL_REVISION, allow_patterns=MODEL_FILES,
                                  local_files_only=local_files_only))


def default_model_is_cached() -> bool:
    """Whether every file of the pinned revision is on disk, read without huggingface_hub."""
    return _snapshot_is_complete(huggingface_snapshot(model_cache_folder(), MODEL_REVISION))


def model_outdated() -> bool:
    """An earlier version's revision of the encoder is here and this version's is not."""
    return bool(huggingface_other_revisions(model_cache_folder(), MODEL_REVISION)) and not default_model_is_cached()


def packages_dir() -> Path:
    """Where the on-demand packages live, one directory per interpreter."""
    return EMBEDDING_PACKAGES.folder()


def activate_packages() -> None:
    """Put installed on-demand packages on ``sys.path``, after the runtime's own."""
    EMBEDDING_PACKAGES.activate()


def packages_available() -> bool:
    """Whether ONNX Runtime, tokenizers and huggingface_hub can be imported."""
    return EMBEDDING_PACKAGES.available()


def semantic_available() -> bool:
    """Whether semantic recall can run: packages and model files both present."""
    return packages_available() and default_model_is_cached()


def install_packages() -> None:
    """Install ONNX Runtime, tokenizers and huggingface_hub beside the runtime."""
    if packages_available():
        return
    EMBEDDING_PACKAGES.install()
    if not packages_available():
        raise RuntimeError("ONNX Runtime was installed but cannot be imported")


def model_cache_folder() -> Path:
    """The folder Hugging Face keeps the encoder's snapshots in."""
    return huggingface_model_folder(MODEL_ID)


def model_files() -> tuple[Path, ...]:
    """What the encoder takes on disk: its folder and the shared blobs it points to."""
    folder = model_cache_folder()
    return (folder, *huggingface_model_blobs(folder))


def remove() -> None:
    """Delete what an install brought: its packages and the encoder's files.

    Modules already imported stay in this process until it restarts.
    """
    EMBEDDING_PACKAGES.remove()
    remove_huggingface_model(model_cache_folder())


def install_default_model(progress=None, *, start: float = 0.0) -> None:
    """Download and verify the fixed encoder snapshot.

    ``progress`` gets ``start`` to 1 as the files arrive.
    """
    activate_packages()
    from huggingface_hub.utils import disable_progress_bars

    # The bars would go to the Worker's log; Settings shows the download.
    disable_progress_bars()
    with following_huggingface_download(model_cache_folder(), MODEL_BYTES, progress, start, 1.0 - start):
        snapshot = _snapshot(local_files_only=False)
    if not _snapshot_is_complete(snapshot):
        raise OSError("Embedding model download is incomplete")
    remove_huggingface_other_revisions(model_cache_folder(), MODEL_REVISION)


class OnnxEncoder:
    """``encode(texts)`` -> one normalized vector per text, as sentence-transformers gives."""

    def __init__(self, snapshot: str | Path):
        import onnxruntime
        from tokenizers import Tokenizer

        root = Path(snapshot)
        try:
            config = json.loads((root / "sentence_bert_config.json").read_text(encoding="utf-8"))
            length = int(config.get("max_seq_length") or MAX_SEQ_LENGTH)
        except (OSError, ValueError, TypeError):
            length = MAX_SEQ_LENGTH
        self._tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self._tokenizer.enable_truncation(length)
        self._tokenizer.enable_padding()
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        self._session = onnxruntime.InferenceSession(
            str(root / "onnx" / "model.onnx"), options, providers=["CPUExecutionProvider"])
        self._inputs = {item.name for item in self._session.get_inputs()}

    def encode(self, texts: Sequence[str], batch_size: int = 32) -> Any:
        import numpy as np

        batches = []
        for start in range(0, len(texts), batch_size):
            encoded = self._tokenizer.encode_batch(list(texts[start:start + batch_size]))
            ids = np.array([item.ids for item in encoded], dtype=np.int64)
            mask = np.array([item.attention_mask for item in encoded], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feeds["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, feeds)[0]
            weights = mask[..., None].astype(np.float32)
            pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            batches.append(pooled / np.clip(norms, 1e-12, None))
        if not batches:
            return np.zeros((0, 384), dtype=np.float32)
        return np.concatenate(batches).astype(np.float32)


def load_encoder(*, local_files_only: bool = True) -> OnnxEncoder:
    """The encoder over the downloaded snapshot (downloading it when allowed)."""
    activate_packages()
    try:
        import onnxruntime  # noqa: F401
    except ImportError as exc:
        raise ImportError("semantic memory is unavailable because ONNX Runtime is not installed") from exc
    snapshot = _snapshot(local_files_only=local_files_only)
    if not _snapshot_is_complete(snapshot):
        raise OSError("Embedding model files are incomplete")
    return OnnxEncoder(snapshot)
