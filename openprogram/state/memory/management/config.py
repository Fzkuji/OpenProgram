"""Memory writer configuration."""

from dataclasses import dataclass
from typing import Any

WRITER_TRIGGERS = ("auto", "compaction", "tokens")
DEFAULT_WRITER_TRIGGER = "auto"
DEFAULT_WRITER_IDLE_MINUTES = 20
# Unwritten substantive ChatTurns (user + assistant messages; 12 ~= 6 exchanges)
# before ``auto`` mode flushes an uncompacted live conversation.
DEFAULT_WRITER_TRIGGER_TURNS = 12
# Minimum unwritten tokens required before the turn-count trigger fires so
# brief acknowledgements cannot cause redundant background writes.
MIN_TURN_TRIGGER_TOKENS = 120
RETRIEVAL_METHODS = ("auto", "agent", "bm25", "embedding", "hybrid")
DEFAULT_RETRIEVAL_METHOD = "auto"
# A write that waited for compaction has a long backlog; larger batches
# mean fewer writer runs, each of which pays for the workspace again.
COMPACTION_BATCH_TOKENS = 32_000


@dataclass(frozen=True)
class MemoryConfig:
    core_max_tokens: int = 2_000
    few_shot_instructions: bool = False
    recent_limit: int = 50
    max_turns: int = 20
    max_budget_usd: float | None = None
    writer_enabled: bool = True
    writer_extract_model: str = ""
    writer_trigger_tokens: int = 16_000
    # When a live conversation is written: ``auto`` captures promptly by
    # flushing on compaction, every ``writer_trigger_turns`` unwritten turns
    # (with substantive content), or when ``writer_trigger_tokens`` gather;
    # ``compaction`` waits until context compaction; ``tokens`` writes each
    # time ``writer_trigger_tokens`` gather. Either way an idle conversation
    # is written after ``writer_idle_minutes``.
    writer_trigger: str = DEFAULT_WRITER_TRIGGER
    writer_idle_minutes: int = DEFAULT_WRITER_IDLE_MINUTES
    writer_trigger_turns: int = DEFAULT_WRITER_TRIGGER_TURNS
    # Whether turns imported from another tool's history (Claude Code,
    # Codex, ...) are written. Off: only what was said here is.
    writer_imported_sessions: bool = False
    retrieval_method: str = DEFAULT_RETRIEVAL_METHOD
    retrieval_top_k: int = 5
    # Optional ONNX embedding model preset (e.g. ``multilingual-e5-small``,
    # ``bge-small-zh``), Hugging Face repo ID, local snapshot directory, or a
    # local OpenAI-compatible embedding spec (e.g. ``ollama/nomic-embed-text``
    # or ``http://127.0.0.1:11434/v1#nomic-embed-text``). Empty uses the
    # pinned default ONNX encoder.
    retrieval_embedding_model: str = ""
    # Optional OpenAI-compatible embeddings base URL (e.g.
    # ``http://127.0.0.1:11434/v1``) paired with ``retrieval_embedding_model``.
    retrieval_embedding_base_url: str = ""
    # Hybrid recall: how much the embedding ranking counts against BM25,
    # and whether several matches in one Topic lift that Topic's best one.
    hybrid_weighting: str = "auto"
    hybrid_file_boost: bool = True
    # A conversation in a project also reads that project's own memory,
    # and, when project_writes is on, its memories are written there.
    project_layer: bool = True
    project_writes: bool = True
    # After a write, check that one fact from it can be recalled, and
    # repair the Topics when it cannot.
    writer_verify: bool = False
    # Tokens each memory's organizing may spend per local day
    # (budget.py); 0 is no cap.
    organize_daily_tokens: int = 300_000
    core_inject: bool = True

    @property
    def write_batch_tokens(self) -> int:
        """Conversation tokens one writer run is given."""
        if self.writer_trigger == "compaction":
            return COMPACTION_BATCH_TOKENS
        return self.writer_trigger_tokens

    def __post_init__(self) -> None:
        if self.core_max_tokens < 0:
            raise ValueError("core_max_tokens must be non-negative")
        if self.recent_limit < 0:
            raise ValueError("recent_limit must be non-negative")
        if self.max_turns < 1:
            raise ValueError("max_turns must be positive")
        if self.max_budget_usd is not None and self.max_budget_usd <= 0:
            raise ValueError("max_budget_usd must be positive")
        if not isinstance(self.writer_extract_model, str):
            raise ValueError("writer_extract_model must be a string")
        if self.writer_trigger_tokens not in {8_000, 16_000, 32_000}:
            raise ValueError("writer_trigger_tokens must be 8000, 16000 or 32000")
        if self.writer_trigger not in WRITER_TRIGGERS:
            raise ValueError("writer_trigger must be auto, compaction or tokens")
        if not 5 <= self.writer_idle_minutes <= 10_080:
            raise ValueError("writer_idle_minutes must be in 5..10080")
        if self.writer_trigger_turns != 0 and not 4 <= self.writer_trigger_turns <= 200:
            raise ValueError("writer_trigger_turns must be 0 or in 4..200")
        if self.retrieval_method not in RETRIEVAL_METHODS:
            raise ValueError("unsupported retrieval_method")
        if not isinstance(self.retrieval_embedding_model, str):
            raise ValueError("retrieval_embedding_model must be a string")
        if not isinstance(self.retrieval_embedding_base_url, str):
            raise ValueError("retrieval_embedding_base_url must be a string")
        if not 1 <= self.retrieval_top_k <= 10:
            raise ValueError("retrieval_top_k must be in 1..10")
        if self.hybrid_weighting not in HYBRID_WEIGHTINGS:
            raise ValueError("unsupported hybrid_weighting")


# Share of the fused score given to the embedding ranking; BM25 gets the
# rest. ``auto`` leans on keywords for queries with a date, a quoted
# phrase or a proper name, and balances the two otherwise.
HYBRID_WEIGHTINGS = {
    "auto": None,
    "keyword": 0.3,
    "balanced": 0.5,
    "semantic": 0.7,
}


def _section(parent: dict[str, Any], key: str) -> dict[str, Any]:
    value = parent.get(key, {})
    return value if isinstance(value, dict) else {}


def _integer(
    value: Any,
    default: int,
    *,
    allowed: set[int] | None = None,
    minimum: int = 1,
    maximum: int = 500,
) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, float) and not value.is_integer():
        return default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.lstrip("+-").isdigit():
            return default
        value = stripped
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if allowed is not None:
        return parsed if parsed in allowed else default
    return parsed if minimum <= parsed <= maximum else default


def _flag(section: dict[str, Any], key: str, default: bool) -> bool:
    value = section.get(key)
    return value if isinstance(value, bool) else default


def _positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed <= 0 or parsed == float("inf"):
        return None
    return parsed


def load_memory_config(config: dict[str, Any] | None = None) -> MemoryConfig:
    """Resolve live Memory settings, tolerating hand-edited invalid config."""
    if config is None:
        from openprogram.state.user import config as user_config

        config = user_config.read_config()
    if not isinstance(config, dict):
        config = {}
    memory = _section(config, "memory")
    writer = _section(memory, "writer")
    retrieval = _section(memory, "retrieval")
    core = _section(memory, "core")
    recent = _section(memory, "recent")
    hybrid = _section(retrieval, "hybrid")
    layers = _section(memory, "layers")
    weighting = hybrid.get("weighting", "auto")
    if not isinstance(weighting, str) or weighting not in HYBRID_WEIGHTINGS:
        weighting = "auto"
    method = retrieval.get("method", DEFAULT_RETRIEVAL_METHOD)
    if not isinstance(method, str) or method not in RETRIEVAL_METHODS:
        method = DEFAULT_RETRIEVAL_METHOD
    raw_embedding_model = retrieval.get("embedding_model", "")
    embedding_model = (
        raw_embedding_model.strip()
        if isinstance(raw_embedding_model, str) else ""
    )
    raw_embedding_base_url = retrieval.get("embedding_base_url", "")
    embedding_base_url = (
        raw_embedding_base_url.strip()
        if isinstance(raw_embedding_base_url, str) else ""
    )
    raw_trigger_turns = writer.get("trigger_turns")
    if raw_trigger_turns == 0 and not isinstance(raw_trigger_turns, bool):
        trigger_turns = 0
    elif isinstance(raw_trigger_turns, str) and raw_trigger_turns.strip() == "0":
        trigger_turns = 0
    else:
        trigger_turns = _integer(
            raw_trigger_turns, DEFAULT_WRITER_TRIGGER_TURNS,
            minimum=4, maximum=200,
        )
    raw_extract_model = writer.get("extract_model", "")
    extract_model = (
        raw_extract_model.strip()
        if isinstance(raw_extract_model, str) else ""
    )
    raw_core_max_tokens = (
        core.get("max_tokens")
        if "max_tokens" in core else memory.get("core_max_tokens")
    )
    core_max_tokens = _integer(
        raw_core_max_tokens, 2_000, minimum=0, maximum=100_000,
    )
    max_budget_usd = _positive_float(
        writer.get("max_budget_usd") if "max_budget_usd" in writer else memory.get("max_budget_usd")
    )
    return MemoryConfig(
        core_max_tokens=core_max_tokens,
        recent_limit=_integer(recent.get("limit"), 50),
        max_budget_usd=max_budget_usd,
        writer_enabled=(
            writer.get("enabled")
            if isinstance(writer.get("enabled"), bool)
            else True
        ),
        writer_extract_model=extract_model,
        writer_trigger_tokens=_integer(
            writer.get("trigger_tokens"), 16_000,
            allowed={8_000, 16_000, 32_000},
        ),
        writer_trigger=(
            writer.get("trigger")
            if writer.get("trigger") in WRITER_TRIGGERS else DEFAULT_WRITER_TRIGGER
        ),
        writer_idle_minutes=_integer(
            writer.get("idle_minutes"), DEFAULT_WRITER_IDLE_MINUTES,
            minimum=5, maximum=10_080,
        ),
        writer_trigger_turns=trigger_turns,
        writer_imported_sessions=_flag(writer, "imported_sessions", False),
        retrieval_method=method,
        retrieval_top_k=_integer(
            retrieval.get("top_k"), 5, maximum=10,
        ),
        retrieval_embedding_model=embedding_model,
        retrieval_embedding_base_url=embedding_base_url,
        hybrid_weighting=weighting,
        hybrid_file_boost=_flag(hybrid, "file_boost", True),
        project_layer=_flag(layers, "project", True),
        project_writes=_flag(layers, "project_writes", True),
        writer_verify=_flag(writer, "verify", False),
        organize_daily_tokens=_integer(
            _section(memory, "organize").get("daily_tokens"), 300_000,
            minimum=0, maximum=1_000_000_000,
        ),
        core_inject=(
            core.get("inject")
            if isinstance(core.get("inject"), bool)
            else True
        ),
    )
