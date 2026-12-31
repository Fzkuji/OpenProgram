"""Public writing and maintenance operations."""

import json
import re
from pathlib import Path
from typing import Any

from .config import MemoryConfig, load_memory_config
from .agent import (
    _record_trajectory, _run_agent, model_name, render_conversation, usage_label,
)
from .. import chat_references
from ..markdown.parser import read_topic_text
from ..prompts import (
    EXTRACT_MEMORY,
    EXTRACT_SYSTEM,
    EXTRACTED_FACTS,
    ORGANIZE_MEMORY,
    REGROUP_MEMORY,
    WRITE_MEMORY,
)
from ..prompts.write import EXTRACT_MEMORY_SCOPED

FAST_EXTRACT_MODEL_SENTINEL = "auto:fast"


def changed_files_from_audit(audit: list[dict[str, Any]]) -> list[str]:
    """Topic files an agent run committed a change to."""
    return sorted({
        path
        for entry in audit
        if entry.get("tool") == "commit" and entry.get("status") == "ok"
        for path in entry.get("topic_paths") or []
    })


def resolve_writer_agent(
    model: str | None = None,
    *,
    session_model: str | None = None,
    prefer_fast: bool = False,
) -> Any:
    """Resolve a detached writer agent cleanly without circular imports.

    Priority: explicit ``model`` > ``memory.writer.extract_model`` (when
    ``prefer_fast=True``) > ``memory.writer.model`` > cheapest ready ``fast``
    model (when ``prefer_fast=True``, falling back to ``session_model``) >
    ``session_model`` > last used / default Agent model.
    """
    from openprogram.state.user.config import read_config
    from ..writer_agent import writer_agent

    writer_cfg = (read_config().get("memory") or {}).get("writer") or {}
    configured = str(writer_cfg.get("model") or "").strip() or None
    extract_configured = str(writer_cfg.get("extract_model") or "").strip() or None
    if prefer_fast:
        chosen = model or extract_configured or configured
        if chosen:
            return writer_agent(chosen)
        sentinel = (
            f"{FAST_EXTRACT_MODEL_SENTINEL}|{session_model}"
            if session_model else FAST_EXTRACT_MODEL_SENTINEL
        )
        return writer_agent(sentinel)
    return writer_agent(model or configured or session_model or None)


def _render_sessions(sessions: list[dict[str, Any]]) -> str:
    return "\n\n".join(
        f"## Observed {session['observation_date']}\n\n"
        f"{render_conversation(session['turns'], session['refs'])}"
        for session in sessions
    )


def trim_sessions_to_facts(
    sessions: list[dict[str, Any]],
    facts: list[dict[str, Any]] | None,
    *,
    neighbor_window: int = 1,
) -> list[dict[str, Any]]:
    """Keep only cited turns (plus ``neighbor_window`` adjacent turns) for Phase 2.

    Avoids double-sending the entire 16k-32k raw transcript on every Phase-2
    tool-call round once Phase 1 has extracted facts and message refs. Falls
    back to the full ``sessions`` list when ``facts`` is None/empty or none of
    the extracted refs match a turn in ``sessions``.
    """
    if not facts:
        return sessions
    cited_canonical: set[str] = set()
    for fact in facts:
        for raw_ref in fact.get("refs") or ():
            text = str(raw_ref or "").strip()
            if not text:
                continue
            cited_canonical.add(text)
            resolved = chat_references.from_target(text)
            if resolved is not None:
                cited_canonical.add(resolved)
                try:
                    cited_canonical.add(chat_references.link(resolved))
                except ValueError:
                    pass
    if not cited_canonical:
        return sessions

    trimmed: list[dict[str, Any]] = []
    matched_any = False
    for session in sessions:
        turns = list(session.get("turns") or [])
        refs = list(session.get("refs") or [])
        n = min(len(turns), len(refs))
        keep_indices: set[int] = set()
        for idx in range(n):
            ref = refs[idx]
            candidates = {ref}
            try:
                candidates.add(chat_references.link(ref))
            except ValueError:
                pass
            if candidates & cited_canonical:
                matched_any = True
                start = max(0, idx - neighbor_window)
                end = min(n, idx + neighbor_window + 1)
                keep_indices.update(range(start, end))
        if keep_indices:
            ordered = sorted(keep_indices)
            trimmed.append({
                "observation_date": session["observation_date"],
                "turns": [turns[i] for i in ordered],
                "refs": [refs[i] for i in ordered],
            })
    return trimmed if matched_any and trimmed else sessions


def render_writer_task(
    sessions: list[dict[str, Any]],
    *,
    memory_dir: str | Path | None = None,
    facts: list[dict[str, Any]] | None = None,
    layer_context: str = "",
) -> str:
    """Render one writer batch.

    A batch is however much source text fits the input budget. Each part
    carries its own observation date, because relative expressions like
    "yesterday" resolve against the date of the text they appear in.
    ``facts`` is what the extraction pass found (:func:`extract_facts`);
    the writer gets them ahead of the conversation they came from.
    """
    found = EXTRACTED_FACTS.format(facts=_render_facts(facts)) if facts else ""
    body = WRITE_MEMORY.format(sessions=found + _render_sessions(sessions))
    banner = str(layer_context or "").strip()
    return f"{banner}\n\n{body}" if banner else body


def _render_facts(facts: list[dict[str, Any]]) -> str:
    lines = []
    for fact in facts:
        refs = ", ".join(fact.get("refs") or [])
        lines.append(f"- {fact['fact']}" + (f" (refs: {refs})" if refs else ""))
    return "\n".join(lines)


_FENCE = re.compile(r"```[a-zA-Z]*\s*(.*?)```", re.DOTALL)


def parse_facts(text: str) -> list[dict[str, Any]] | None:
    """The facts an extraction reply lists: ``[]`` for none, None when the
    reply cannot be read.

    A weak model wraps its JSON in a code fence or a sentence, answers
    with a bare list, or names the field differently; all of that is
    read. What still makes no sense is None, and the write goes on
    without the extraction rather than losing the batch.
    """
    text = (text or "").strip()
    candidates = [text, *_FENCE.findall(text)]
    for opening, closing in ("{}", "[]"):
        start, end = text.find(opening), text.rfind(closing)
        if 0 <= start < end:
            candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        facts = _facts_of(value)
        if facts is not None:
            return facts
    return None


def _facts_of(value: Any) -> list[dict[str, Any]] | None:
    if isinstance(value, dict):
        value = next(
            (value[key] for key in ("facts", "memories", "items") if key in value),
            None,
        )
    if not isinstance(value, list):
        return None
    facts = []
    for item in value:
        if isinstance(item, str):
            item = {"fact": item}
        if not isinstance(item, dict):
            continue
        text = next((
            item[key] for key in ("fact", "text", "content", "memory")
            if isinstance(item.get(key), str) and item[key].strip()
        ), None)
        if text is None:
            continue
        refs = item.get("refs") or item.get("sources") or []
        if isinstance(refs, str):
            refs = [refs]
        entry: dict[str, Any] = {
            "fact": " ".join(text.split()),
            "refs": [str(ref) for ref in refs if isinstance(ref, (str, int))],
        }
        raw_scope = item.get("scope")
        if isinstance(raw_scope, str) and raw_scope.strip().lower() in ("project", "personal"):
            entry["scope"] = raw_scope.strip().lower()
        facts.append(entry)
    # A list of things none of which is a fact is a misread reply, not a
    # reading that found nothing.
    if value and not facts:
        return None
    return facts


def extract_facts(
    memory_dir: str | Path,
    *,
    agent: Any,
    sessions: list[dict[str, Any]],
    config: MemoryConfig | None = None,
    project_name: str | None = None,
) -> list[dict[str, Any]] | None:
    """Phase one of a write: the facts worth keeping in a batch.

    One model call with no tools and no workspace, so a batch that holds
    nothing worth keeping costs a short prompt instead of the writer's.
    ``[]`` means nothing is worth keeping; None means the reply could not
    be read, and the write runs as if this had not. When ``project_name`` is
    set, asks the extractor to classify each fact's ``scope`` as ``project``
    or ``personal`` so dual-layer routing can land each in the right workspace.
    """
    config = config or load_memory_config()
    rendered = _render_sessions(sessions)
    if project_name:
        prompt = EXTRACT_MEMORY_SCOPED.format(
            project_name=project_name, sessions=rendered,
        )
    else:
        prompt = EXTRACT_MEMORY.format(sessions=rendered)
    model = model_name(agent)
    try:
        with usage_label("extract"):
            result = agent.run(
                prompt=prompt,
                system_prompt=EXTRACT_SYSTEM,
                cwd=memory_dir,
                tools=[],
                max_turns=1,
                max_budget_usd=config.max_budget_usd,
            )
    except BaseException as exc:
        # A model that cannot answer this call cannot answer the write's
        # either: the failure is the write's, classified and retried as
        # one, and the batch stays unmarked.
        _record_trajectory(memory_dir, "extract", EXTRACT_SYSTEM, prompt,
                           error=exc, model=model)
        raise
    _record_trajectory(memory_dir, "extract", EXTRACT_SYSTEM, prompt, result,
                       model=model)
    parsed = parse_facts(getattr(result, "text", "") or getattr(result, "reply", ""))
    if project_name and parsed:
        for item in parsed:
            item.setdefault("scope", "project")
    return parsed


def organize_topics(
    memory_dir: str | Path,
    *,
    agent: Any,
    touched: set[str] | None = None,
    usage_logger: Any | None = None,
    config: MemoryConfig | None = None,
    layer_context: str = "",
) -> list[dict[str, Any]]:
    """Reorganize Topic files. ``touched`` limits the pass to those files.

    Passing None organizes every Topic file, which is the end-of-build pass.

    Files written outside OpenProgram are left off the list: the organizer
    reads them but never rewrites them (see ``ownership``).
    """
    from . import ownership

    config = config or load_memory_config()
    root = Path(memory_dir) / "topics"
    outside = {
        f"topics/{relative}" for relative in ownership.outside_paths(Path(memory_dir))
    }
    if touched is None:
        paths = sorted(
            path.relative_to(memory_dir).as_posix()
            for path in root.rglob("*.md")
        )
    else:
        paths = sorted({
            Path(path).as_posix()
            for path in touched
            if Path(path).as_posix().startswith("topics/")
        })
    paths = [
        path for path in paths
        if not ownership.contains(outside, path)
    ]
    if not paths:
        return []
    # A scoped pass lists the paragraphs of its own files, so the agent
    # edits them without Reading each one first. The whole-workspace pass
    # has no subject to rank by.
    focus = "" if touched is None else _scope_text(Path(memory_dir), paths)
    task = ORGANIZE_MEMORY.format(topic_paths="\n".join(paths))
    banner = str(layer_context or "").strip()
    if banner:
        task = f"{banner}\n\n{task}"
    try:
        from ..runtime.recall_usage import format_usage_guidance

        usage_guidance = format_usage_guidance(Path(memory_dir), paths)
    except Exception:  # noqa: BLE001 - organize proceeds without usage hints
        usage_guidance = ""
    if usage_guidance:
        task = f"{task}\n\n{usage_guidance}"
    return _run_agent(
        memory_dir,
        agent=agent,
        task=task,
        usage_logger=usage_logger,
        config=config,
        stage="organize",
        allowed_new_source_refs=set(),
        focus=focus,
    )


def _scope_text(memory_dir: Path, paths: list[str]) -> str:
    """The paths and text of the files an organize pass is given."""
    parts = []
    for path in paths:
        try:
            text = read_topic_text(memory_dir / path, lossy=True)
        except OSError:
            text = ""
        parts.append(f"{path}\n{text}")
    return "\n\n".join(parts)


def regroup_topics(
    memory_dir: str | Path,
    *,
    agent: Any,
    directory: str,
    usage_logger: Any | None = None,
    config: MemoryConfig | None = None,
) -> list[dict[str, Any]]:
    """File the notes that sit directly in ``directory`` (workspace
    relative, such as ``topics/career``) into folders that follow meaning.

    The agent decides which note is about which thing; the Move tool does
    the moving. Files written outside OpenProgram are on the list: a move
    changes no byte of them.
    """
    from . import filing

    paths = filing.run_notes(Path(memory_dir) / "topics", directory)
    if not paths:
        return []
    return _run_agent(
        memory_dir,
        agent=agent,
        task=REGROUP_MEMORY.format(
            directory=directory, count=len(paths), topic_paths="\n".join(paths),
        ),
        usage_logger=usage_logger,
        config=config or load_memory_config(),
        stage="regroup",
        allowed_new_source_refs=set(),
    )
