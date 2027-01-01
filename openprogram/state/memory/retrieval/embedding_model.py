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

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit, urlunsplit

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


@dataclass(frozen=True)
class EmbeddingModelSpec:
    """Configuration for one local ONNX or local HTTP sentence-embedding model."""

    alias: str
    model_id: str
    revision: str | None = None
    files: tuple[str, ...] = ("onnx/model.onnx", "tokenizer.json")
    max_seq_length: int = MAX_SEQ_LENGTH
    pooling: str = "mean"  # "mean" or "cls"
    query_prefix: str = ""
    passage_prefix: str = ""
    multilingual: bool = False
    min_similarity: float = 0.45
    score_margin: float = 0.10
    local_dir: Path | None = None
    backend: str = "onnx"  # "onnx" or "openai_compat"
    base_url: str | None = None
    remote_model: str | None = None
    provider_id: str | None = None


_BUILTIN_LOCAL_EMBED_PORTS: dict[str, int] = {
    "ollama": 11434,
    "lmstudio": 1234,
    "vllm": 8000,
    "llamacpp": 8080,
    "local": 8000,
}


DEFAULT_MODEL_SPEC = EmbeddingModelSpec(
    alias="all-minilm",
    model_id=MODEL_ID,
    revision=MODEL_REVISION,
    files=MODEL_FILES,
    max_seq_length=MAX_SEQ_LENGTH,
    pooling="mean",
    multilingual=False,
    min_similarity=0.45,
    score_margin=0.10,
)

#: Built-in local ONNX presets. Multilingual/bilingual presets can be selected
#: via ``memory.retrieval.embedding_model`` without code changes.
EMBEDDING_MODEL_PRESETS: dict[str, EmbeddingModelSpec] = {
    "all-minilm": DEFAULT_MODEL_SPEC,
    "multilingual-e5-small": EmbeddingModelSpec(
        alias="multilingual-e5-small",
        model_id="intfloat/multilingual-e5-small",
        files=("onnx/model.onnx", "tokenizer.json"),
        max_seq_length=512,
        pooling="mean",
        query_prefix="query: ",
        passage_prefix="passage: ",
        multilingual=True,
        min_similarity=0.88,
        score_margin=0.03,
    ),
    "bge-small-zh": EmbeddingModelSpec(
        alias="bge-small-zh",
        model_id="BAAI/bge-small-zh-v1.5",
        files=("onnx/model.onnx", "tokenizer.json"),
        max_seq_length=512,
        pooling="cls",
        query_prefix="为这个句子生成表示以用于检索相关文章：",
        passage_prefix="",
        multilingual=True,
        min_similarity=0.55,
        score_margin=0.08,
    ),
    "paraphrase-multilingual-minilm": EmbeddingModelSpec(
        alias="paraphrase-multilingual-minilm",
        model_id="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        files=("onnx/model.onnx", "tokenizer.json"),
        max_seq_length=128,
        pooling="mean",
        multilingual=True,
        min_similarity=0.48,
        score_margin=0.10,
    ),
}

_MULTILINGUAL_HINTS = (
    "multilingual", "bilingual", "e5", "bge-m3", "bge-small-zh",
    "bge-base-zh", "bge-large-zh", "-zh", "_zh", "cjk", "xlm",
)
_ONNX_CANDIDATES = (
    "onnx/model.onnx",
    "model.onnx",
    "onnx/model_quantized.onnx",
    "model_quantized.onnx",
)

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


def _find_onnx_file(root: Path) -> Path | None:
    for relative in _ONNX_CANDIDATES:
        candidate = root / relative
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _snapshot_has_onnx(snapshot: str | Path) -> bool:
    root = Path(snapshot)
    tok = root / "tokenizer.json"
    return (
        _find_onnx_file(root) is not None
        and tok.is_file()
        and tok.stat().st_size > 0
    )


def _snapshot_is_complete(snapshot: str | Path) -> bool:
    root = Path(snapshot)
    return all(
        (root / relative).is_file() and (root / relative).stat().st_size > 0
        for relative in MODEL_FILES
    )


def configured_model_id() -> str:
    """Configured ``memory.retrieval.embedding_model`` setting, or ``""``."""
    try:
        from ..management.config import load_memory_config

        cfg = load_memory_config()
        model = cfg.retrieval_embedding_model.strip()
        base = cfg.retrieval_embedding_base_url.strip()
        if base and model and "#" not in model and "://" not in model:
            return f"openai-compat:{base}#{model}"
        return model
    except Exception:  # noqa: BLE001 - unreadable config falls back to default
        return ""


def _configured_embedding_base_url() -> str:
    try:
        from ..management.config import load_memory_config

        return load_memory_config().retrieval_embedding_base_url.strip()
    except Exception:  # noqa: BLE001
        return ""


def _normalize_embed_base_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    parts = urlsplit(cleaned)
    if parts.path in ("", "/"):
        return urlunsplit((parts.scheme, parts.netloc, "/v1", "", ""))
    return cleaned


def _ollama_env_embed_url() -> str | None:
    raw = (os.environ.get("OLLAMA_BASE_URL") or os.environ.get("OLLAMA_HOST") or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://127.0.0.1{raw}" if raw.startswith(":") else f"http://{raw}"
    parts = urlsplit(raw)
    host = parts.hostname or ""
    if host in ("0.0.0.0", "::", "*"):
        netloc = f"127.0.0.1:{parts.port}" if parts.port else "127.0.0.1"
        raw = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        parts = urlsplit(raw)
    elif parts.port is None and not parts.path:
        host_fmt = f"[{host}]" if ":" in host else host
        raw = urlunsplit((parts.scheme, f"{host_fmt}:11434", "", "", ""))
    return _normalize_embed_base_url(raw)


def _resolve_local_provider_embed_url(provider_id: str) -> str | None:
    """Resolve the OpenAI-compatible base URL for a local provider without importing models."""
    try:
        from openprogram.state.user import config as user_config

        providers = user_config.read_config().get("providers", {})
        pcfg = providers.get(provider_id) if isinstance(providers, dict) else None
    except Exception:
        pcfg = None

    if isinstance(pcfg, dict) and isinstance(pcfg.get("base_url"), str) and pcfg["base_url"].strip():
        return _normalize_embed_base_url(pcfg["base_url"])

    if provider_id == "ollama":
        env_url = _ollama_env_embed_url()
        if env_url:
            return env_url

    if provider_id in _BUILTIN_LOCAL_EMBED_PORTS:
        return f"http://localhost:{_BUILTIN_LOCAL_EMBED_PORTS[provider_id]}/v1"

    return None


def _is_configured_custom_local_provider(provider_id: str) -> bool:
    try:
        from openprogram.state.user import config as user_config

        providers = user_config.read_config().get("providers", {})
        pcfg = providers.get(provider_id) if isinstance(providers, dict) else None
        return isinstance(pcfg, dict) and pcfg.get("source") == "custom" and pcfg.get("local") is True
    except Exception:
        return False


def _parse_http_embedding_spec(raw: str, explicit_base_url: str = "") -> EmbeddingModelSpec | None:
    """Parse ``provider/model``, ``http(s)://base#model``, or ``openai-compat:base#model``."""
    text = raw.strip()
    if not text:
        return None

    base_url: str | None = None
    remote_model: str | None = None
    provider_id: str | None = None

    if text.startswith("openai-compat:"):
        rest = text[len("openai-compat:"):].strip()
        if "#" in rest:
            b, m = rest.rsplit("#", 1)
            base_url, remote_model = _normalize_embed_base_url(b), m.strip()
    elif text.startswith(("http://", "https://")) and "#" in text:
        b, m = text.rsplit("#", 1)
        base_url, remote_model = _normalize_embed_base_url(b), m.strip()
    elif explicit_base_url:
        base_url = _normalize_embed_base_url(explicit_base_url)
        remote_model = text
    elif "/" in text:
        prefix, rest = text.split("/", 1)
        cand = prefix.strip().lower()
        if rest.strip() and (cand in _BUILTIN_LOCAL_EMBED_PORTS or _is_configured_custom_local_provider(cand)):
            provider_id = cand
            remote_model = rest.strip()
            base_url = _resolve_local_provider_embed_url(cand)

    if not base_url or not remote_model:
        return None

    min_sim, margin = _calibrated_thresholds(remote_model)
    multilingual = _looks_multilingual(remote_model) or any(
        hint in remote_model.lower()
        for hint in ("qwen3-embed", "qwen", "nomic-embed", "mxbai", "snowflake-arctic", "jina")
    )
    canonical_id = f"{provider_id}/{remote_model}" if provider_id else f"{base_url}#{remote_model}"
    return EmbeddingModelSpec(
        alias=canonical_id,
        model_id=canonical_id,
        max_seq_length=512,
        pooling="mean",
        multilingual=multilingual,
        min_similarity=min_sim,
        score_margin=margin,
        backend="openai_compat",
        base_url=base_url,
        remote_model=remote_model,
        provider_id=provider_id,
    )


def _looks_multilingual(name: str) -> bool:
    lowered = name.lower()
    return any(hint in lowered for hint in _MULTILINGUAL_HINTS)


def _calibrated_thresholds(name: str) -> tuple[float, float]:
    lowered = name.lower()
    if "e5" in lowered:
        return 0.88, 0.03
    if "bge" in lowered:
        return 0.55, 0.08
    if "paraphrase-multilingual" in lowered:
        return 0.48, 0.10
    return 0.45, 0.10


def resolve_model_spec(configured: str | None = None) -> EmbeddingModelSpec:
    """Resolve a preset alias, local HTTP embedding spec, HF repo ID, or local ONNX path."""
    explicit_base = "" if configured is not None else _configured_embedding_base_url()
    raw = configured_model_id() if configured is None else str(configured).strip()
    if not raw or raw.lower() in {"default", "all-minilm", MODEL_ID.lower()}:
        return DEFAULT_MODEL_SPEC
    http_spec = _parse_http_embedding_spec(raw, explicit_base_url=explicit_base)
    if http_spec is not None:
        return http_spec
    lowered = raw.lower()
    for alias, spec in EMBEDDING_MODEL_PRESETS.items():
        if lowered in {alias.lower(), spec.model_id.lower()}:
            return spec
    expanded = Path(raw).expanduser()
    looks_like_path = (
        expanded.is_dir()
        or expanded.is_absolute()
        or raw.startswith(("~", "./", "../", ".\\", "..\\"))
    )
    min_sim, margin = _calibrated_thresholds(raw)
    if looks_like_path:
        return EmbeddingModelSpec(
            alias=expanded.name or raw,
            model_id=str(expanded.resolve()),
            max_seq_length=512,
            pooling="cls" if "bge" in lowered else "mean",
            query_prefix="query: " if "e5" in lowered else "",
            passage_prefix="passage: " if "e5" in lowered else "",
            multilingual=_looks_multilingual(raw),
            min_similarity=min_sim,
            score_margin=margin,
            local_dir=expanded.resolve(),
        )
    return EmbeddingModelSpec(
        alias=raw,
        model_id=raw,
        max_seq_length=512 if _looks_multilingual(raw) else MAX_SEQ_LENGTH,
        pooling="cls" if "bge" in lowered else "mean",
        query_prefix="query: " if "e5" in lowered else "",
        passage_prefix="passage: " if "e5" in lowered else "",
        multilingual=_looks_multilingual(raw),
        min_similarity=min_sim,
        score_margin=margin,
    )


def active_model_is_multilingual(configured: str | None = None) -> bool:
    """Whether the active embedding model supports multilingual/CJK queries."""
    return resolve_model_spec(configured).multilingual


def _cached_snapshot_for(spec: EmbeddingModelSpec) -> Path | None:
    if spec.local_dir is not None:
        return spec.local_dir if _snapshot_has_onnx(spec.local_dir) else None
    folder = huggingface_model_folder(spec.model_id)
    if spec.revision:
        candidate = huggingface_snapshot(folder, spec.revision)
        if spec.model_id == MODEL_ID:
            return candidate if _snapshot_is_complete(candidate) else None
        return candidate if _snapshot_has_onnx(candidate) else None
    snapshots = folder / "snapshots"
    if not snapshots.is_dir():
        return None
    for entry in sorted(snapshots.iterdir(), reverse=True):
        if entry.is_dir() and _snapshot_has_onnx(entry):
            return entry
    return None


def _snapshot(*, local_files_only: bool, spec: EmbeddingModelSpec | None = None) -> Path:
    spec = spec or DEFAULT_MODEL_SPEC
    if spec.local_dir is not None:
        return spec.local_dir
    if local_files_only and spec.model_id != MODEL_ID:
        cached = _cached_snapshot_for(spec)
        if cached is not None:
            return cached
    activate_packages()
    from huggingface_hub import snapshot_download

    kwargs: dict[str, Any] = {
        "allow_patterns": spec.files,
        "local_files_only": local_files_only,
    }
    if spec.revision:
        kwargs["revision"] = spec.revision
    return Path(snapshot_download(spec.model_id, **kwargs))


def default_model_is_cached() -> bool:
    """Whether every file of the pinned revision is on disk, read without huggingface_hub."""
    return _snapshot_is_complete(huggingface_snapshot(model_cache_folder(), MODEL_REVISION))


def model_is_cached(configured: str | None = None) -> bool:
    """Whether the active embedding model is ready locally (cached ONNX or local HTTP endpoint)."""
    spec = resolve_model_spec(configured)
    if spec.backend == "openai_compat":
        return bool(spec.base_url and spec.remote_model)
    if spec.model_id == MODEL_ID and spec.local_dir is None:
        return default_model_is_cached()
    return _cached_snapshot_for(spec) is not None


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
    """Whether semantic recall can run: local HTTP endpoint configured, or ONNX files + packages present.

    Checks local configuration and model files first so offline environments
    without a downloaded model return False immediately without invoking
    package spec lookups.
    """
    spec = resolve_model_spec()
    if spec.backend == "openai_compat":
        return bool(spec.base_url and spec.remote_model)
    return model_is_cached() and packages_available()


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
    paths: list[Path] = []
    seen: set[Path] = set()
    folders = [model_cache_folder()]
    spec = resolve_model_spec()
    if spec.local_dir is None and spec.model_id != MODEL_ID:
        folders.append(huggingface_model_folder(spec.model_id))
    for folder in folders:
        for item in (folder, *huggingface_model_blobs(folder)):
            if item not in seen:
                seen.add(item)
                paths.append(item)
    return tuple(paths)


def remove() -> None:
    """Delete what an install brought: its packages and the encoder's files.

    Modules already imported stay in this process until it restarts.
    User-managed local ONNX directories are never deleted.
    """
    EMBEDDING_PACKAGES.remove()
    remove_huggingface_model(model_cache_folder())
    spec = resolve_model_spec()
    if spec.local_dir is None and spec.model_id != MODEL_ID:
        remove_huggingface_model(huggingface_model_folder(spec.model_id))


def install_default_model(progress=None, *, start: float = 0.0, model: str | None = None) -> None:
    """Download and verify the active encoder snapshot.

    Uses the pinned :data:`MODEL_ID` / :data:`MODEL_REVISION` snapshot when no
    alternate ``memory.retrieval.embedding_model`` is configured, or downloads
    the configured Hugging Face preset/repo snapshot. User-managed local ONNX
    directories are verified without downloading a different model.

    ``progress`` gets ``start`` to 1 as the files arrive.
    """
    spec = resolve_model_spec(model)
    if spec.backend == "openai_compat":
        if progress is not None:
            progress(1.0)
        return
    if spec.local_dir is not None:
        if not _snapshot_has_onnx(spec.local_dir):
            raise OSError(
                f"Configured local embedding directory is missing ONNX/tokenizer files: {spec.local_dir}"
            )
        if progress is not None:
            progress(1.0)
        return

    activate_packages()
    from huggingface_hub.utils import disable_progress_bars

    # The bars would go to the Worker's log; Settings shows the download.
    disable_progress_bars()
    if spec.model_id == MODEL_ID:
        with following_huggingface_download(model_cache_folder(), MODEL_BYTES, progress, start, 1.0 - start):
            snapshot = _snapshot(local_files_only=False)
        if not _snapshot_is_complete(snapshot):
            raise OSError("Embedding model download is incomplete")
        remove_huggingface_other_revisions(model_cache_folder(), MODEL_REVISION)
        return

    folder = huggingface_model_folder(spec.model_id)
    with following_huggingface_download(folder, MODEL_BYTES, progress, start, 1.0 - start):
        snapshot = _snapshot(local_files_only=False, spec=spec)
    if not _snapshot_has_onnx(snapshot):
        raise OSError(f"Embedding model download is incomplete for {spec.model_id}")


class OnnxEncoder:
    """``encode(texts)`` -> one normalized vector per text, as sentence-transformers gives."""

    def __init__(
        self,
        snapshot: str | Path,
        *,
        spec: EmbeddingModelSpec | None = None,
    ):
        import onnxruntime
        from tokenizers import Tokenizer

        root = Path(snapshot)
        active = spec or DEFAULT_MODEL_SPEC
        self.model_id = active.model_id
        self.model_name = active.model_id
        self.multilingual = active.multilingual
        self.min_similarity = active.min_similarity
        self.score_margin = active.score_margin
        self.pooling = active.pooling
        self.query_prefix = active.query_prefix
        self.passage_prefix = active.passage_prefix

        length = active.max_seq_length
        for cfg_name, key in (
            ("sentence_bert_config.json", "max_seq_length"),
            ("config.json", "max_position_embeddings"),
        ):
            try:
                config = json.loads((root / cfg_name).read_text(encoding="utf-8"))
                parsed = int(config.get(key) or 0)
                if parsed > 0:
                    length = min(parsed, active.max_seq_length) if cfg_name == "config.json" else parsed
                    break
            except (OSError, ValueError, TypeError):
                continue

        onnx_path = _find_onnx_file(root)
        if onnx_path is None:
            raise OSError(f"ONNX model file not found under {root}")
        self._tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self._tokenizer.enable_truncation(length)
        self._tokenizer.enable_padding()
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        self._session = onnxruntime.InferenceSession(
            str(onnx_path), options, providers=["CPUExecutionProvider"])
        self._inputs = {item.name for item in self._session.get_inputs()}

    def encode(
        self,
        texts: Sequence[str],
        batch_size: int = 32,
        *,
        prefix: str = "",
    ) -> Any:
        import numpy as np

        items = [f"{prefix}{text}" for text in texts] if prefix else list(texts)
        batches = []
        for start in range(0, len(items), batch_size):
            encoded = self._tokenizer.encode_batch(items[start:start + batch_size])
            ids = np.array([item.ids for item in encoded], dtype=np.int64)
            mask = np.array([item.attention_mask for item in encoded], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feeds["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, feeds)[0]
            if self.pooling == "cls":
                pooled = hidden[:, 0, :].astype(np.float32)
            else:
                weights = mask[..., None].astype(np.float32)
                pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            batches.append(pooled / np.clip(norms, 1e-12, None))
        if not batches:
            return np.zeros((0, 384), dtype=np.float32)
        return np.concatenate(batches).astype(np.float32)

    def encode_queries(self, texts: Sequence[str], batch_size: int = 32) -> Any:
        return self.encode(texts, batch_size=batch_size, prefix=self.query_prefix)

    def encode_passages(self, texts: Sequence[str], batch_size: int = 32) -> Any:
        return self.encode(texts, batch_size=batch_size, prefix=self.passage_prefix)


class LocalHttpEmbeddingEncoder:
    """``encode(texts)`` backed by a local OpenAI-compatible ``/v1/embeddings`` server.

    Supports Ollama (``/v1/embeddings`` with ``/api/embed`` fallback), LM Studio,
    llama.cpp, vLLM, and any custom local OpenAI-compatible embeddings endpoint.
    """

    def __init__(self, spec: EmbeddingModelSpec, *, timeout: float = 30.0) -> None:
        if not spec.base_url or not spec.remote_model:
            raise ValueError("Local HTTP embedding encoder requires base_url and remote_model")
        self.spec = spec
        self.base_url = spec.base_url.rstrip("/")
        self.remote_model = spec.remote_model
        self.model_id = spec.model_id
        self.model_name = spec.model_id
        self.multilingual = spec.multilingual
        self.min_similarity = spec.min_similarity
        self.score_margin = spec.score_margin
        self.query_prefix = spec.query_prefix
        self.passage_prefix = spec.passage_prefix
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.spec.provider_id:
            env_name = self.spec.provider_id.upper().replace("-", "_") + "_API_KEY"
            key = (os.environ.get(env_name) or "").strip()
            if key:
                headers["Authorization"] = f"Bearer {key}"
        return headers

    def _request_batch(self, items: list[str]) -> list[list[float]]:
        from openprogram.state.facts import host as host_facts

        headers = self._headers()
        status, payload = host_facts.configured_http_post_json(
            f"{self.base_url}/embeddings",
            configured_base_url=self.base_url,
            headers=headers,
            body={"model": self.remote_model, "input": items},
            timeout=self.timeout,
        )
        if status == 404:
            parts = urlsplit(self.base_url)
            root_path = parts.path.rstrip("/")
            if root_path.endswith("/v1"):
                root_path = root_path[: -len("/v1")]
            root = urlunsplit((parts.scheme, parts.netloc, root_path, "", "")).rstrip("/")
            status, payload = host_facts.configured_http_post_json(
                f"{root}/api/embed",
                configured_base_url=self.base_url,
                headers=headers,
                body={"model": self.remote_model, "input": items},
                timeout=self.timeout,
            )
            if status == 404:
                raise RuntimeError(f"Local embeddings endpoint not found at {self.base_url}/embeddings")

        if not isinstance(payload, dict):
            raise RuntimeError("Local embeddings endpoint returned a non-object JSON payload")
        if isinstance(payload.get("data"), list):
            rows = sorted(
                (row for row in payload["data"] if isinstance(row, dict) and isinstance(row.get("embedding"), list)),
                key=lambda row: int(row.get("index", 0)),
            )
            vectors = [row["embedding"] for row in rows]
        elif isinstance(payload.get("embeddings"), list):
            vectors = [vec for vec in payload["embeddings"] if isinstance(vec, list)]
        elif isinstance(payload.get("embedding"), list) and len(items) == 1:
            vectors = [payload["embedding"]]
        else:
            raise RuntimeError("Local embeddings endpoint returned an unrecognized response shape")

        if len(vectors) != len(items):
            raise RuntimeError(
                f"Local embeddings endpoint returned {len(vectors)} vector(s) for {len(items)} input(s)"
            )
        return vectors

    def encode(
        self,
        texts: Sequence[str],
        batch_size: int = 32,
        *,
        prefix: str = "",
    ) -> Any:
        import numpy as np

        items = [f"{prefix}{text}" for text in texts] if prefix else list(texts)
        if not items:
            return np.zeros((0, 0), dtype=np.float32)
        batches = []
        for start in range(0, len(items), batch_size):
            raw = self._request_batch(items[start : start + batch_size])
            arr = np.asarray(raw, dtype=np.float32)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            batches.append(arr / np.clip(norms, 1e-12, None))
        return np.concatenate(batches).astype(np.float32)

    def encode_queries(self, texts: Sequence[str], batch_size: int = 32) -> Any:
        return self.encode(texts, batch_size=batch_size, prefix=self.query_prefix)

    def encode_passages(self, texts: Sequence[str], batch_size: int = 32) -> Any:
        return self.encode(texts, batch_size=batch_size, prefix=self.passage_prefix)


def load_encoder(
    *,
    local_files_only: bool = True,
    model: str | None = None,
) -> OnnxEncoder | LocalHttpEmbeddingEncoder:
    """The active encoder: local HTTP embeddings endpoint or ONNX Runtime snapshot."""
    spec = resolve_model_spec(model)
    if spec.backend == "openai_compat":
        return LocalHttpEmbeddingEncoder(spec)
    activate_packages()
    try:
        import onnxruntime  # noqa: F401
    except ImportError as exc:
        raise ImportError("semantic memory is unavailable because ONNX Runtime is not installed") from exc
    if spec.model_id == MODEL_ID and spec.local_dir is None:
        snapshot = _snapshot(local_files_only=local_files_only)
        if not _snapshot_is_complete(snapshot):
            raise OSError("Embedding model files are incomplete")
        return OnnxEncoder(snapshot, spec=spec)
    snapshot = _snapshot(local_files_only=local_files_only, spec=spec)
    if not _snapshot_has_onnx(snapshot):
        raise OSError(f"Embedding model files are incomplete for {spec.model_id}")
    return OnnxEncoder(snapshot, spec=spec)
