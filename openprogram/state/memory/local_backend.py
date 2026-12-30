"""Markdown-workspace memory, wired to the agent runtime's hooks.

Turns are not written as they happen. Each one is archived as evidence
and left to accumulate; the model is only asked to fold them into topic
files once there is a batch worth a call. Writing a paragraph per turn
would cost a model call per turn and produce memory shaped like a
transcript rather than like knowledge.
"""

from __future__ import annotations

import logging
from typing import Any

from .backend import (
    MemoryBackend,
    WriteFailure,
    classify_memory_write_failure,
    fence_memory,
)
from .management.config import COMPACTION_BATCH_TOKENS, load_memory_config

logger = logging.getLogger(__name__)

# How much conversation to gather before asking the model to write it up.
# Small enough that a long session is written in several passes rather
# than one oversized call, large enough that a short exchange does not
# trigger one at all.
WRITE_TOKEN_THRESHOLD = 16_000


#: Recall keeps a hit only when it holds at least this share of the
#: message's content words (IDF-weighted, ``coverage`` of a result). Measured on
#: a real 1,500-paragraph memory: hits about the subject asked after sit at
#: 0.46-1.0, unrelated ones that BM25Plus still ranks in the top five at
#: 0-0.30.
RECALL_MIN_COVERAGE = 0.35
#: ... and a score at least this share of the best hit's.
RECALL_RELATIVE_FLOOR = 0.6
#: What one turn's recalled paragraphs may take, labels included.
RECALL_MAX_BYTES = 2_500
#: Seconds a turn waits for changed files to be indexed. A memory that takes
#: longer (the first index of more than about 5,000 paragraphs) is recalled
#: from what is indexed by then, and a thread reads the rest.
RECALL_WAIT = 1.0
_failed_recalls: set[str] = set()


def relevant(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hits worth putting in front of a message, best first.

    A hit is kept when its score is within ``RECALL_RELATIVE_FLOOR`` of the
    best one and, where the lexical ranking scored it, it covers
    ``RECALL_MIN_COVERAGE`` of the message's content words. A hit only the
    embedding ranking found has no coverage and is judged by its score.
    """
    def score(hit: dict[str, Any]) -> float:
        for key in ("final_score", "similarity", "score"):
            if isinstance(hit.get(key), (int, float)):
                return float(hit[key])
        return 0.0

    hits = [hit for hit in hits if hit.get("content")]
    # Each layer scores with its own statistics, so each has its own best.
    top: dict[Any, float] = {}
    for hit in hits:
        layer = hit.get("layer")
        top[layer] = max(top.get(layer, 0.0), score(hit))
    def _passes_quality(hit: dict[str, Any]) -> bool:
        matched_by = hit.get("matched_by") or ()
        if "embedding" in matched_by:
            similarity = hit.get("similarity")
            if isinstance(similarity, (int, float)) and float(similarity) < 0.25:
                return float(hit.get("coverage", 0.0)) >= RECALL_MIN_COVERAGE
            return True
        return float(hit.get("coverage", 1.0)) >= RECALL_MIN_COVERAGE

    return [
        hit for hit in hits
        if score(hit) >= top[hit.get("layer")] * RECALL_RELATIVE_FLOOR
        and _passes_quality(hit)
    ]


def recall_source(hit: dict[str, Any]) -> str:
    """Where a hit is, as Topic files link a paragraph:
    ``topics/<path>#^<block-id>``. An event of one claim of a paragraph is
    ``<block>:<claim>``; the link names the paragraph."""
    block, _, claim = str(hit.get("event_id") or "").rpartition(":")
    if not (block and claim.isdigit()):
        block = str(hit.get("event_id") or "")
    path = str(hit.get("path") or "")
    return f"{path}#^{block}" if block else path


def _render_recall_with_used(
    hits: list[dict[str, Any]], budget: int = RECALL_MAX_BYTES,
) -> tuple[str, list[dict[str, Any]]]:
    """Render hits within ``budget`` bytes and return ``(text, included_hits)``."""
    blocks: list[str] = []
    included: list[dict[str, Any]] = []
    used = 0
    for hit in hits:
        block = f"Source: {recall_source(hit)}\n{str(hit['content']).strip()}"
        size = len(block.encode("utf-8")) + (2 if blocks else 0)
        if used + size > budget:
            if blocks:
                continue
            data = block.encode("utf-8")[: budget - len("…".encode("utf-8"))]
            block = data.decode("utf-8", errors="ignore").rstrip() + "…"
            size = len(block.encode("utf-8"))
        blocks.append(block)
        included.append(hit)
        used += size
    return "\n\n".join(blocks), included


def render_recall(hits: list[dict[str, Any]], budget: int = RECALL_MAX_BYTES) -> str:
    """The hits as labelled paragraphs, in rank order, within ``budget``
    bytes. A paragraph that does not fit is passed over for the next; the
    first is cut to fit rather than leaving the turn with nothing."""
    rendered, _included = _render_recall_with_used(hits, budget)
    return rendered


def _record_injected_recalls(layers: Any, hits: list[dict[str, Any]]) -> None:
    """Record privacy-preserving recall counters for blocks injected into a turn."""
    if not hits:
        return
    from .runtime import recall_usage

    by_root: dict[Any, list[tuple[str, str]]] = {}
    for hit in hits:
        raw_path = str(hit.get("path") or "")
        event_id = str(hit.get("event_id") or "")
        if not raw_path and not event_id:
            continue
        layer_name = hit.get("layer")
        if not getattr(layers, "single", True) and layer_name:
            try:
                layer = layers.resolve(layer_name)
                within = (
                    raw_path[len(layer_name) + 1:]
                    if raw_path.startswith(f"{layer_name}:") else raw_path
                )
            except ValueError:
                layer, within = layers.split(raw_path)
        else:
            layer, within = layers.split(raw_path)
        by_root.setdefault(layer.root, []).append((event_id, within))
    for root, items in by_root.items():
        recall_usage.record_recalls(root, items)


def _core_block(root: Any) -> str:
    """One workspace's ``MEMORY.md`` (its map, then its core), fenced;
    empty when it holds nothing."""
    from .runtime.memory_guide import prompt_text

    try:
        text = prompt_text(root)
    except OSError as exc:
        from .policy import require_or_empty
        require_or_empty(exc)
        return ""
    return fence_memory(text) if text else ""


#: The label each layer's block opens with when a project conversation
#: reads two: whose memory it is, and how the tools name its paths.
LAYER_LABELS = {
    "project": (
        "Project memory: this project's own notes, read first. The tools "
        "name its paths `project:<path>` (e.g. `project:topics/api.md`)."
    ),
    "personal": (
        "Personal memory: the user's own preferences, people and standing "
        "rules, which hold in every project. The tools name its paths "
        "`personal:<path>`."
    ),
}


def _layer_blocks(layers: list[Any]) -> list[str]:
    """Each workspace's ``MEMORY.md`` (its map, then its core), fenced,
    in the order given (narrowest first).

    One layer is shown as it is. Several, as a project conversation reads
    them, each open with their label: the maps share ``GUIDE_MAX_BYTES``,
    the project's fit first and the personal one in what is left, or a
    pointer to it when too little is; each core is shown whole, held to
    its own budget by the render. The same files give the same bytes, so
    the prompt cache holds.
    """
    from .runtime import memory_guide

    if len(layers) == 1:
        block = _core_block(layers[0].root)
        return [block] if block else []
    blocks: list[str] = []
    left = memory_guide.GUIDE_MAX_BYTES
    for layer in layers:
        shown = memory_guide.map_region(layer.root, left)
        left -= len(shown.encode("utf-8"))
        pointer = (
            f"(Its map is left out for space; `memory_get` with path "
            f"`{layer.name}:MEMORY.md` reads it.)"
            if not shown and (layer.root / memory_guide.GUIDE_FILE).is_file()
            else ""
        )
        core = memory_guide.core_text(layer.root)
        body = "\n\n".join(part for part in (shown, pointer, core) if part)
        if body:
            label = LAYER_LABELS.get(layer.name, f"{layer.name} memory:")
            blocks.append(fence_memory(f"{label}\n\n{body}"))
    return blocks


class LocalMemoryBackend(MemoryBackend):
    """File-based memory: topics and the core rendered from them."""

    supports_execution_policy = True

    @property
    def name(self) -> str:
        return "local"

    def initialize(self, *, session_id: str = "", **kwargs: Any) -> None:
        pass  # Execution identity is supplied per call, never cached globally.

    # -- Reading --------------------------------------------------------

    def system_prompt(
        self, *, tier: str | None = None, session_id: str = "",
    ) -> str:
        """``MEMORY.md``, injected into every session.

        Its map says where things are and is kept by the memory agents;
        its core section is rendered from ``topics/core.md``. ``tier``
        is accepted so the caller's resolved authority reaches the
        backend rather than being looked up again here; per-tier
        redaction of the block itself is not yet rendered.

        A project conversation reads two workspaces, the project's and the
        personal one, each in its own labelled block, the project's first
        and given the map budget first (``_layer_blocks``).
        """
        if not load_memory_config().core_inject:
            return ""
        from . import store
        from .project_layer import read_layers

        try:
            # ``root`` rather than ``ensure``: building a prompt should not be
            # what initializes a workspace's Git history.
            layers = read_layers(session_id, personal=store.root()).layers
            return "\n\n".join(_layer_blocks(layers))
        except OSError as exc:
            from .policy import require_or_empty
            require_or_empty(exc)
            return ""

    def search(
        self,
        query: str,
        *,
        session_id: str = "",
        tier: str | None = None,
    ) -> str:
        """Whatever memory bears on the turn about to run."""
        if not query or not query.strip():
            return ""
        from openprogram.state.authority import TIER_CAPABILITIES

        # The tier arrives already resolved by the caller that authorized
        # the turn; this only reads the fixed table, and never re-checks
        # the pairing state, which could have changed since.
        #
        # A turn with no tier at all is the local owner's, the same
        # reading ``render_model_input_from`` applies to a node with no
        # authority record: the envelope exists to attribute *channel*
        # speech, so its absence means nobody but the owner was involved.
        # Every channel turn carries a tier by construction, so this
        # cannot be reached by widening a paired request.
        if tier is not None and "memory.read" not in TIER_CAPABILITIES.get(
            tier, frozenset()
        ):
            return ""
        from .retrieval.bm25 import content_terms

        if not content_terms(query):
            # "ok 继续" names nothing; whatever it matched would be noise.
            return ""
        try:
            from .project_layer import read_layers

            config = load_memory_config()
            if config.retrieval_method == "agent":
                return ""
            layers = read_layers(session_id)
            found = layers.search(
                query,
                method=config.retrieval_method,
                # A wider pool, so the hits the floor drops leave room for
                # the next relevant ones.
                top_k=min(10, config.retrieval_top_k * 2),
                wait=RECALL_WAIT,
            )
        except Exception as exc:  # noqa: BLE001
            # The turn goes on without memory. An empty workspace gives no
            # error, so each kind of failure is told once in a process.
            from .policy import require_or_empty
            require_or_empty(exc)
            kind = getattr(exc, "code", "") or type(exc).__name__
            level = logging.DEBUG if kind in _failed_recalls else logging.WARNING
            _failed_recalls.add(kind)
            logger.log(level, "nothing was recalled from memory: %s", exc)
            return ""
        hits = relevant(found.get("results", []))[: config.retrieval_top_k]
        rendered, included = _render_recall_with_used(hits)
        if included:
            _record_injected_recalls(layers, included)
        return fence_memory(rendered) if rendered else ""

    def record_citations(
        self,
        text_or_ids: str | list[str] | tuple[str, ...],
        *,
        session_id: str = "",
    ) -> str:
        """Consume hidden citation markers (or explicit block IDs) and record usage.

        When given assistant text containing ``<!-- mem-cite:<id> -->``
        markers, records citation hits in the matching layer workspace(s)
        and returns the text with hidden markers stripped.
        """
        from .project_layer import read_layers
        from .runtime import recall_usage

        if isinstance(text_or_ids, str):
            cleaned, block_ids = recall_usage.consume_hidden_citations(text_or_ids)
        else:
            cleaned = ""
            block_ids = [str(item) for item in text_or_ids if item]
        if not block_ids:
            return cleaned
        try:
            layers = read_layers(session_id)
            for layer in layers.layers:
                from .markdown.parser import read_topic_tree

                topics_root = layer.root / "topics"
                if not topics_root.is_dir():
                    continue
                topic_by_block = {
                    unit.memory_id: f"topics/{unit.topic_path}"
                    for unit in read_topic_tree(topics_root).units
                }
                matched = [bid for bid in block_ids if bid in topic_by_block]
                if matched:
                    recall_usage.record_citations(
                        layer.root, matched, topic_by_block=topic_by_block,
                    )
        except Exception as exc:  # noqa: BLE001
            logger.debug("memory citation tracking skipped: %s", exc)
        return cleaned

    # -- Writing --------------------------------------------------------

    def write(
        self,
        messages: list[dict[str, Any]] | None = None,
        *,
        session_id: str = "",
        force: bool = False,
    ) -> WriteFailure | None:
        """Fold the conversation into memory once there is enough of it.

        Per turn, ``force`` False: cheap in the common case — a cadence
        check or node-marker scan and token count, no model call — and it
        writes only when the session has crossed its trigger. At a session
        boundary, ``force`` True: there is no later batch to join, so the
        remainder is written (skipping trivial 1-turn greetings).

        ``messages`` is left out on the per-turn call. The session store
        already holds the conversation, in order, and reading it back
        from there is what lets a restart pick up where it left off; the
        idle watcher already has the list and passes it in.

        Nothing is returned once every turn has landed, and below the
        threshold nothing was owed. Anything still unwritten comes back
        as ``WriteFailure``: an unreachable model or a workspace
        another writer holds is worth another pass, a batch the
        transaction refused is not, and reporting either as finished
        would mark the session done with nothing ever coming back for
        those turns.
        """
        from . import writing

        config = load_memory_config()
        if not config.writer_enabled:
            return None
        due = False
        turn_threshold = 0
        token_threshold = config.write_batch_tokens
        if not force:
            if config.writer_trigger == "compaction":
                # A live conversation is written once its context has been
                # compacted, then a batch per turn until it owes nothing.
                if not writing.write_due(session_id):
                    return None
                due = True
            elif config.writer_trigger == "auto":
                if writing.write_due(session_id):
                    due = True
                    token_threshold = COMPACTION_BATCH_TOKENS
                else:
                    turn_threshold = config.writer_trigger_turns
                    if (
                        messages is None
                        and turn_threshold > 0
                        and not writing.live_turn_due(
                            session_id, turn_threshold=turn_threshold,
                        )
                    ):
                        return None
        try:
            kwargs: dict[str, Any] = {
                "token_threshold": token_threshold,
                "force": force,
                "due": due,
            }
            if turn_threshold:
                kwargs["turn_threshold"] = turn_threshold
            return writing.write(session_id, messages, **kwargs)
        except Exception as exc:  # noqa: BLE001
            # Memory must never take a conversation down with it. Retry only
            # exceptions that explicitly classify themselves as transient;
            # an unknown exception may be a permanent config/auth failure.
            logger.debug("memory write deferred: %s", exc)
            failure = classify_memory_write_failure(exc)
            return WriteFailure(
                str(exc),
                retryable=failure.retryable,
                reason_code=failure.reason_code,
            )

    def reorganize(self, **kwargs: Any) -> dict[str, Any]:
        """Rewrite topic files. Called by the nightly scheduler."""
        from . import writing

        try:
            return writing.reorganize(model=kwargs.get("model"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory reorganize failed: %s", exc)
            return {"status": "failed", "error": str(exc)}
