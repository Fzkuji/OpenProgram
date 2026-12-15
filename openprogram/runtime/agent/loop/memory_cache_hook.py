"""Native AgentLoop BiTemporalKnowledgeGraph recall/extraction & deterministic semantic response cache."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Mapping, Sequence

from openprogram.models.providers.streaming.response_cache import (
    CacheLookupResult,
    get_gateway_response_cache,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    AssistantMessageEvent,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    Model,
    TextContent,
    Usage,
    UsageCost,
)
from openprogram.state.memory.knowledge_graph import (
    FUNCTIONAL_RELATIONS,
    _canonical_entity_name,
    _detect_memory_poisoning,
    contains_secret_material,
    extract_triples,
    get_dlp_engine,
    get_knowledge_graph,
    has_initialized_knowledge_graph,
)
from openprogram.state.memory.policy import allowed as _memory_allowed
from openprogram.state.memory.policy import current as _memory_policy

_log = logging.getLogger(__name__)

_INJECTED_BLOCK_RE = re.compile(
    r"<(?:recalled_memory|knowledge_graph_facts|distilled_playbooks)\b[^>]*>.*?</(?:recalled_memory|knowledge_graph_facts|distilled_playbooks)>",
    re.DOTALL | re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?\n])\s+")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_EXTRACTED_FACTS_PER_TURN = 6
_REPLAY_CHUNK_SIZE = 48


def resolve_loop_scope(config: Any) -> dict[str, Any]:
    """Extract canonical multi-tenant scope fields from an AgentLoopConfig or options object."""
    meta = getattr(config, "metadata", None)
    m: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}

    def _pick(attr: str, *meta_keys: str) -> str | None:
        val = getattr(config, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
        for mk in meta_keys:
            mv = m.get(mk)
            if isinstance(mv, str) and mv.strip():
                return mv.strip()
        return None

    ws = _pick("workspace_id", "workspace_id") or "default"
    user_id = _pick("user_id", "user_id")
    org_id = _pick("org_id", "org_id")
    project_id = _pick("project_id", "project_id")
    agent_id = _pick("agent_id", "agent_id")
    session_id = _pick("session_id", "session_id")
    principal_scope = _pick("principal_scope", "principal_scope") or user_id or ""
    policy_epoch = _pick("policy_epoch", "policy_epoch") or ""
    return {
        "workspace_id": ws,
        "org_id": org_id,
        "user_id": user_id,
        "project_id": project_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "principal_scope": principal_scope,
        "policy_epoch": policy_epoch,
    }


def _escape_xml_text(text: str) -> str:
    """Neutralize XML/control characters before wrapping untrusted facts inside delimiter tags."""
    cleaned = _CTRL_CHARS_RE.sub("", str(text or ""))
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_xml_attr(value: Any) -> str:
    return _escape_xml_text(str(value or "")).replace('"', "&quot;")


def _strip_injected_blocks(text: str) -> str:
    """Strip recalled prompt prefixes so prior KG/memory blocks are never re-extracted."""
    stripped = _INJECTED_BLOCK_RE.sub(" ", str(text or ""))
    return re.sub(r"\n{3,}", "\n\n", stripped).strip()


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if content is None and isinstance(msg, Mapping):
        content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping):
                if part.get("type") == "text" or "text" in part:
                    t = part.get("text")
                    if isinstance(t, str):
                        parts.append(t)
            else:
                ptype = getattr(part, "type", None)
                t = getattr(part, "text", None)
                if isinstance(t, str) and (ptype in (None, "text")):
                    parts.append(t)
        return "\n".join(p for p in parts if p).strip()
    return ""


def _assistant_text_and_tool_calls(msg: Any) -> tuple[str, bool]:
    content = getattr(msg, "content", None)
    if content is None and isinstance(msg, Mapping):
        content = msg.get("content")
    if isinstance(content, str):
        return content.strip(), False
    if not isinstance(content, list):
        return "", False
    parts: list[str] = []
    has_tools = False
    for part in content:
        ptype = part.get("type") if isinstance(part, Mapping) else getattr(part, "type", None)
        if ptype in ("toolCall", "tool_use", "serverTool", "server_tool"):
            has_tools = True
        elif ptype in (None, "text"):
            t = part.get("text") if isinstance(part, Mapping) else getattr(part, "text", None)
            if isinstance(t, str) and t.strip():
                parts.append(t.strip())
    return "\n".join(parts).strip(), has_tools


def _has_non_text_user_media(msg: Any) -> bool:
    content = getattr(msg, "content", None)
    if not isinstance(content, list):
        return False
    for part in content:
        ptype = part.get("type") if isinstance(part, Mapping) else getattr(part, "type", None)
        if ptype not in (None, "text"):
            return True
    return False


def _kg_recall_allowed(config: Any) -> bool:
    if not getattr(config, "recall", True):
        return False
    if _memory_policy() is not None and not _memory_allowed(write=False):
        return False
    meta = getattr(config, "metadata", None)
    return not (isinstance(meta, Mapping) and meta.get("kg_recall") is False)


def _kg_write_allowed(config: Any) -> bool:
    if not getattr(config, "recall", True):
        return False
    if _memory_policy() is not None and not _memory_allowed(write=True):
        return False
    return True


def prefetch_knowledge_graph_context(
    latest_user_text: str,
    *,
    workspace_id: str = "default",
    user_id: str | None = None,
    project_id: str | None = None,
    agent_id: str | None = None,
    limit: int = 5,
    max_chars: int = 2400,
) -> str:
    """Query active BiTemporalKnowledgeGraph facts for ``latest_user_text`` with strict isolation."""
    from openprogram.state.standalone import is_standalone_run
    query = _strip_injected_blocks(str(latest_user_text or ""))
    # The knowledge graph is the profile owner's memory, not a script's.
    if not query or is_standalone_run() or not has_initialized_knowledge_graph():
        return ""
    if _memory_policy() is not None and not _memory_allowed(write=False):
        return ""
    ws = str(workspace_id or "default").strip() or "default"
    try:
        kg = get_knowledge_graph()
        hits = kg.hybrid_search(
            query,
            workspace_id=ws,
            user_id=user_id,
            project_id=project_id,
            agent_id=agent_id,
            include_invalid=False,
            exclude_user_scoped=not bool(user_id),
            top_k=max(1, min(int(limit) * 2, 20)),
        )
    except Exception:
        _log.debug("knowledge graph prefetch failed for workspace %s", ws, exc_info=True)
        return ""
    if not hits:
        return ""

    rendered_facts: list[str] = []
    seen_contents: set[str] = set()
    used_chars = len("<knowledge_graph_facts>\n</knowledge_graph_facts>")
    eff_limit = max(1, min(int(limit), 20))

    for hit in hits:
        if len(rendered_facts) >= eff_limit:
            break
        mem = hit.get("memory") if isinstance(hit, Mapping) else None
        if not isinstance(mem, Mapping):
            continue
        if mem.get("invalid_at") is not None or mem.get("deleted"):
            continue
        mem_uid = str(mem.get("user_id") or "").strip()
        scope_type = str(mem.get("scope_type") or "").strip()
        if not user_id and (mem_uid or scope_type == "user"):
            continue
        if user_id and mem_uid and mem_uid != user_id:
            continue
        raw_content = str(mem.get("content") or "").strip()
        if not raw_content:
            continue
        norm_key = raw_content.lower()
        if norm_key in seen_contents:
            continue
        if _detect_memory_poisoning(raw_content) or contains_secret_material(raw_content):
            continue
        seen_contents.add(norm_key)

        rel_parts: list[str] = []
        for edge in (hit.get("graph_edges") or ())[:4]:
            if not isinstance(edge, Mapping):
                continue
            subj = str(edge.get("source_name") or edge.get("source_entity_id") or "").strip()
            rel = str(edge.get("relation") or "").strip()
            obj = str(edge.get("target_name") or edge.get("target_entity_id") or "").strip()
            if subj and rel and obj:
                rel_parts.append(f"{subj} {rel} {obj}")

        escaped_body = _escape_xml_text(raw_content)
        if rel_parts:
            escaped_rels = _escape_xml_text("; ".join(rel_parts))
            body_text = f"{escaped_body} [relations: {escaped_rels}]"
        else:
            body_text = escaped_body

        line = (
            f'<fact id="{_escape_xml_attr(mem.get("memory_id"))}" '
            f'type="{_escape_xml_attr(mem.get("memory_type") or "semantic")}" '
            f'score="{_escape_xml_attr(hit.get("score") or 0.0)}">'
            f"{body_text}</fact>"
        )
        if used_chars + len(line) + 1 > max_chars:
            if not rendered_facts:
                budget = max(80, max_chars - used_chars - 64)
                line = f'<fact id="{_escape_xml_attr(mem.get("memory_id"))}">{body_text[:budget]}</fact>'
            else:
                break
        rendered_facts.append(line)
        used_chars += len(line) + 1

    if not rendered_facts:
        return ""
    return "<knowledge_graph_facts>\n" + "\n".join(rendered_facts) + "\n</knowledge_graph_facts>"


def _latest_non_synthetic_user_text(messages: Sequence[Any]) -> str:
    for msg in reversed(list(messages or ())):
        role = getattr(msg, "role", None) or (msg.get("role") if isinstance(msg, Mapping) else None)
        if role != "user":
            continue
        if getattr(msg, "synthetic_note", False):
            continue
        raw = _message_text(msg)
        cleaned = _strip_injected_blocks(raw)
        if cleaned:
            return cleaned
    return ""


def _extract_grounded_fact_candidates(
    user_text: str,
    assistant_text: str,
) -> list[tuple[str, str, list[tuple[str, str, str, str]]]]:
    """Extract per-sentence triple groups from clean turn user and assistant utterances."""
    if _detect_memory_poisoning(user_text) or _detect_memory_poisoning(assistant_text):
        return []
    candidates: list[tuple[str, str, list[tuple[str, str, str, str]]]] = []
    seen_facts: set[str] = set()
    for source_role, raw_text in (("user", user_text), ("assistant", assistant_text)):
        if not raw_text:
            continue
        if _detect_memory_poisoning(raw_text) or contains_secret_material(raw_text):
            continue
        segments = _SENTENCE_SPLIT_RE.split(raw_text.strip())
        for seg in segments:
            fact = seg.strip()
            if len(fact) < 8 or len(fact) > 600:
                continue
            if _detect_memory_poisoning(fact) or contains_secret_material(fact):
                continue
            triples = extract_triples(fact)
            if not triples:
                continue
            key = fact.lower()
            if key in seen_facts:
                continue
            seen_facts.add(key)
            candidates.append((source_role, fact, triples))
            if len(candidates) >= _MAX_EXTRACTED_FACTS_PER_TURN:
                return candidates
    return candidates


def _resolve_functional_supersession(
    kg: Any,
    *,
    workspace_id: str,
    user_id: str | None,
    triples: Sequence[tuple[str, str, str, str]],
) -> tuple[bool, list[str]]:
    """Return ``(already_exact, supersede_memory_ids)`` within the caller's tenant/user scope."""
    supersede_ids: list[str] = []
    seen_supersede: set[str] = set()
    all_triples_already_active = True

    for subj, rel, obj, _ in triples:
        canon_s = _canonical_entity_name(subj)
        canon_o = _canonical_entity_name(obj)
        graph = kg.query_graph(
            workspace_id=workspace_id,
            entity=subj,
            relation=rel,
            hops=1,
            include_invalid=False,
            limit=25,
        )
        matched_exact = False
        for edge in graph.get("edges", ()):
            e_rel = str(edge.get("relation") or "").strip().lower()
            e_src = _canonical_entity_name(str(edge.get("source_name") or ""))
            e_tgt = _canonical_entity_name(str(edge.get("target_name") or ""))
            if e_rel != rel or e_src != canon_s:
                continue
            mid = str(edge.get("memory_id") or "").strip()
            # Never compare against or supersede memories outside the caller's user scope.
            if mid:
                mem_rec = kg.get_memory(mid, workspace_id=workspace_id)
                if mem_rec is None:
                    continue
                mem_uid = mem_rec.get("user_id")
                if user_id:
                    if mem_uid != user_id:
                        continue
                elif mem_uid:
                    continue
            if e_tgt == canon_o:
                matched_exact = True
            elif rel in FUNCTIONAL_RELATIONS and mid and mid not in seen_supersede:
                seen_supersede.add(mid)
                supersede_ids.append(mid)
        if not matched_exact:
            all_triples_already_active = False

    return all_triples_already_active, supersede_ids


def extract_and_persist_turn_knowledge(
    context: Any,
    config: Any,
    *,
    final_message: Any,
    tool_results: Sequence[Any] = (),
) -> list[str]:
    """Extract grounded declarative facts from a completed turn into BiTemporalKnowledgeGraph."""
    del tool_results
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run() or not _kg_write_allowed(config):
        return []
    meta = getattr(config, "metadata", None)
    m: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}
    env_flag = os.environ.get("OPENPROGRAM_KG_AUTO_EXTRACT", "").strip().lower()
    if m.get("kg_auto_extract") is False or env_flag in {"0", "false", "no", "off"}:
        return []
    if not (
        has_initialized_knowledge_graph()
        or m.get("kg_auto_extract") is True
        or env_flag in {"1", "true", "yes", "on"}
    ):
        return []

    stop_reason = str(getattr(final_message, "stop_reason", "") or "")
    if stop_reason in ("error", "aborted"):
        return []
    assistant_text, has_tools = _assistant_text_and_tool_calls(final_message)
    if has_tools:
        return []

    user_text = _latest_non_synthetic_user_text(getattr(context, "messages", ()) or ())
    if not user_text and not assistant_text:
        return []

    scope = resolve_loop_scope(config)
    turn_digest = hashlib.sha256(
        f"{scope['workspace_id']}|{scope['user_id'] or ''}|{scope['session_id'] or ''}|{user_text}|{assistant_text}".encode(
            "utf-8", errors="ignore"
        )
    ).hexdigest()
    seen_turns: set[str] | None = getattr(context, "_extracted_kg_hashes", None)
    if isinstance(seen_turns, set):
        if turn_digest in seen_turns:
            return []
        if len(seen_turns) >= 256:
            seen_turns.clear()
        seen_turns.add(turn_digest)

    candidates = _extract_grounded_fact_candidates(user_text, assistant_text)
    if not candidates:
        return []

    kg = get_knowledge_graph()
    created_ids: list[str] = []
    now = time.time()
    try:
        dlp_engine = get_dlp_engine()
        dlp_active = bool(dlp_engine.is_active(workspace_id=scope["workspace_id"]))
    except Exception:
        dlp_engine = None
        dlp_active = False

    for source_role, fact_text, triples in candidates:
        try:
            if dlp_active and dlp_engine is not None:
                decision = dlp_engine.inspect_text(
                    fact_text,
                    direction="memory_write",
                    tool_name="agent_loop",
                    workspace_id=scope["workspace_id"],
                    record_audit=True,
                )
                if decision.blocked or decision.matched:
                    continue
            already_active, supersede_ids = _resolve_functional_supersession(
                kg,
                workspace_id=scope["workspace_id"],
                user_id=scope["user_id"],
                triples=triples,
            )
            if already_active and not supersede_ids:
                continue
            primary_supersede = supersede_ids[0] if supersede_ids else None
            node = kg.add_memory(
                fact_text,
                workspace_id=scope["workspace_id"],
                org_id=scope["org_id"],
                scope_type="user" if scope["user_id"] else "workspace",
                scope_id=scope["user_id"] or scope["workspace_id"],
                user_id=scope["user_id"],
                agent_id=scope["agent_id"],
                session_id=scope["session_id"],
                project_id=scope["project_id"],
                memory_type="semantic",
                tags=("auto_extracted", source_role),
                triples=[(s, r, o) for s, r, o, _ in triples],
                supersedes_memory_id=primary_supersede,
                actor="agent_loop",
            )
            created_ids.append(node.memory_id)
            for extra_mid in supersede_ids[1:]:
                try:
                    kg.update_memory(
                        extra_mid,
                        workspace_id=scope["workspace_id"],
                        invalid_at=now,
                        actor="agent_loop",
                    )
                except Exception:
                    _log.debug("secondary supersession update failed for %s", extra_mid, exc_info=True)
        except (ValueError, PermissionError) as exc:
            _log.debug("skipped unsafe/invalid extracted turn fact: %s", exc)
        except Exception:
            _log.debug("unexpected error persisting turn fact to KG", exc_info=True)

    return created_ids


@dataclass(frozen=True)
class LoopCacheContext:
    """Canonical key & security partition for a deterministic AgentLoop response cache lookup/store."""

    workspace_id: str
    org_id: str | None
    principal_scope: str
    policy_epoch: str
    endpoint: str
    model_key: str
    prompt_text: str
    temperature: float | None
    cache_control: str | None
    extra_key: dict[str, Any]
    ttl_s: float | None = None


def _digest_json(obj: Any) -> str:
    try:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        raw = repr(obj)
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()


def _serialize_message_for_hash(msg: Any) -> dict[str, Any]:
    if hasattr(msg, "model_dump"):
        data = msg.model_dump(exclude_none=True)
    elif isinstance(msg, Mapping):
        data = dict(msg)
    else:
        data = {"role": getattr(msg, "role", None), "content": _message_text(msg)}
    data.pop("timestamp", None)
    return data


def _extract_header_cache_control(headers: Any, meta: Mapping[str, Any]) -> str | None:
    if isinstance(headers, Mapping):
        for k, v in headers.items():
            if str(k).strip().lower() == "cache-control" and isinstance(v, str) and v.strip():
                return v.strip()
    cc = meta.get("cache_control")
    if isinstance(cc, str) and cc.strip():
        return cc.strip()
    return None


def build_loop_cache_context(
    config: Any,
    llm_context: Any,
    stream_opts: Any,
    raw_messages: Sequence[Any] = (),
) -> LoopCacheContext | None:
    """Build deterministic semantic cache descriptor for an AgentLoop call, or None when ineligible."""
    env_flag = os.environ.get("OPENPROGRAM_LOOP_SEMANTIC_CACHE", "").strip().lower()
    if env_flag in {"0", "false", "no", "off"}:
        return None
    meta_raw = getattr(config, "metadata", None)
    meta: Mapping[str, Any] = meta_raw if isinstance(meta_raw, Mapping) else {}
    if meta.get("semantic_cache") is False:
        return None

    cache = get_gateway_response_cache()
    if not cache.enabled:
        return None

    temp = getattr(stream_opts, "temperature", None)
    if isinstance(temp, bool):
        return None
    if temp is None and meta.get("semantic_cache_allow_default_temperature") is not True:
        return None
    max_temp = 0.0
    raw_max_temp = meta.get("semantic_cache_max_temperature")
    if raw_max_temp is not None and not isinstance(raw_max_temp, bool):
        try:
            max_temp = max(0.0, min(0.2, float(raw_max_temp)))
        except (TypeError, ValueError):
            max_temp = 0.0
    tf: float | None = None
    if temp is not None:
        try:
            tf = float(temp)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(tf) or tf < 0.0 or tf > max_temp:
            return None

    messages = list(getattr(llm_context, "messages", ()) or ())
    if not messages:
        return None
    last_msg = messages[-1]
    if getattr(last_msg, "role", None) != "user":
        return None
    if _has_non_text_user_media(last_msg):
        return None
    rendered_prompt = _message_text(last_msg)
    if not rendered_prompt:
        return None

    raw_user_text = _latest_non_synthetic_user_text(raw_messages) if raw_messages else ""
    if raw_user_text and rendered_prompt.endswith(raw_user_text):
        prompt_text = raw_user_text
        injected_prefix = rendered_prompt[: len(rendered_prompt) - len(raw_user_text)].strip()
    else:
        prompt_text = _strip_injected_blocks(rendered_prompt) or rendered_prompt
        injected_prefix = rendered_prompt

    scope = resolve_loop_scope(config)
    tools_desc = [
        {
            "name": getattr(t, "name", ""),
            "description": getattr(t, "description", ""),
            "parameters": getattr(t, "parameters", None),
        }
        for t in (getattr(llm_context, "tools", None) or ())
    ]
    tools_desc.sort(key=lambda item: str(item.get("name") or ""))

    history_prefix = [_serialize_message_for_hash(m) for m in messages[:-1]]
    extra_key: dict[str, Any] = {
        "provider": str(getattr(config.model, "provider", "") or ""),
        "api": str(getattr(config.model, "api", "") or ""),
        "system_prompt_sha256": hashlib.sha256(
            str(getattr(llm_context, "system_prompt", None) or "").encode("utf-8", errors="ignore")
        ).hexdigest(),
        "turn_prefix_sha256": hashlib.sha256(injected_prefix.encode("utf-8", errors="ignore")).hexdigest(),
        "history_prefix_sha256": _digest_json(history_prefix),
        "tools_sha256": _digest_json(tools_desc),
        "reasoning": getattr(stream_opts, "reasoning", None),
        "temperature": tf,
        "top_p": getattr(stream_opts, "top_p", None),
        "seed": getattr(stream_opts, "seed", None),
        "max_tokens": getattr(stream_opts, "max_tokens", None),
        "stop": getattr(stream_opts, "stop", None),
        "tool_choice": getattr(stream_opts, "tool_choice", None),
        "parallel_tool_calls": getattr(stream_opts, "parallel_tool_calls", None),
        "response_format_sha256": _digest_json(getattr(stream_opts, "response_format", None)),
    }
    cache_control = _extract_header_cache_control(getattr(stream_opts, "headers", None), meta)
    ttl_s: float | None = None
    raw_ttl = meta.get("semantic_cache_ttl_s")
    if raw_ttl is not None and not isinstance(raw_ttl, bool):
        try:
            ttl_s = max(1.0, float(raw_ttl))
        except (TypeError, ValueError):
            ttl_s = None

    return LoopCacheContext(
        workspace_id=scope["workspace_id"],
        org_id=scope["org_id"],
        principal_scope=scope["principal_scope"],
        policy_epoch=scope["policy_epoch"],
        endpoint="agent_loop",
        model_key=f"{getattr(config.model, 'provider', '')}/{getattr(config.model, 'id', '')}",
        prompt_text=prompt_text,
        temperature=tf,
        cache_control=cache_control,
        extra_key=extra_key,
        ttl_s=ttl_s,
    )


def lookup_loop_semantic_cache(cache_ctx: LoopCacheContext) -> CacheLookupResult | None:
    """Lookup deterministic exact or semantic match for ``cache_ctx``."""
    try:
        res = get_gateway_response_cache().lookup(
            workspace_id=cache_ctx.workspace_id,
            org_id=cache_ctx.org_id,
            endpoint=cache_ctx.endpoint,
            model=cache_ctx.model_key,
            prompt_text=cache_ctx.prompt_text,
            temperature=cache_ctx.temperature,
            cache_control=cache_ctx.cache_control,
            extra_key=cache_ctx.extra_key,
            principal_scope=cache_ctx.principal_scope,
            policy_epoch=cache_ctx.policy_epoch,
        )
    except Exception:
        _log.debug("agent loop semantic cache lookup failed", exc_info=True)
        return None
    if not res.hit or not isinstance(res.payload, Mapping):
        return None
    text = res.payload.get("text")
    if not isinstance(text, str) or not text:
        return None
    if contains_secret_material(text):
        return None
    return res


def store_loop_semantic_cache(cache_ctx: LoopCacheContext, final_message: Any) -> str | None:
    """Persist clean text-only assistant output into GatewayResponseCache after safety checks."""
    if str(getattr(final_message, "stop_reason", "") or "") != "stop":
        return None
    text, has_tools = _assistant_text_and_tool_calls(final_message)
    if has_tools or not text:
        return None
    if contains_secret_material(text):
        return None
    try:
        engine = get_dlp_engine()
        if engine.is_active(workspace_id=cache_ctx.workspace_id):
            decision = engine.inspect_text(
                text,
                direction="response_cache",
                tool_name="agent_loop",
                workspace_id=cache_ctx.workspace_id,
                record_audit=True,
            )
            if decision.blocked or decision.matched:
                return None
    except Exception:
        _log.debug("DLP check failed during loop semantic cache store; skipping cache write", exc_info=True)
        return None

    usage = getattr(final_message, "usage", None)
    unit_cost = float(getattr(usage, "provider_cost_usd", 0.0) or 0.0)
    if unit_cost <= 0.0:
        cost_obj = getattr(usage, "cost", None)
        unit_cost = float(getattr(cost_obj, "total", 0.0) or 0.0)
    output_tokens = int(getattr(usage, "output", 0) or 0)

    payload = {
        "text": text,
        "output_tokens": max(0, output_tokens),
        "model": str(getattr(final_message, "model", "") or ""),
        "provider": str(getattr(final_message, "provider", "") or ""),
        "stop_reason": "stop",
    }
    try:
        return get_gateway_response_cache().put(
            workspace_id=cache_ctx.workspace_id,
            org_id=cache_ctx.org_id,
            endpoint=cache_ctx.endpoint,
            model=cache_ctx.model_key,
            prompt_text=cache_ctx.prompt_text,
            payload=payload,
            temperature=cache_ctx.temperature,
            cache_control=cache_ctx.cache_control,
            extra_key=cache_ctx.extra_key,
            principal_scope=cache_ctx.principal_scope,
            policy_epoch=cache_ctx.policy_epoch,
            ttl_s=cache_ctx.ttl_s,
            unit_cost_usd=max(0.0, unit_cost),
        )
    except Exception:
        _log.debug("agent loop semantic cache store failed", exc_info=True)
        return None


def _chunk_text(text: str, *, chunk_size: int = _REPLAY_CHUNK_SIZE) -> list[str]:
    if not text:
        return []
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


async def replay_cached_response_stream(
    hit: CacheLookupResult,
    *,
    model: Model,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """Replay a cached response as standard AssistantMessageEvent frames with zero provider cost."""
    payload = hit.payload if isinstance(hit.payload, Mapping) else {}
    full_text = str(payload.get("text") or "")
    cached_tokens = max(0, int(payload.get("output_tokens") or 0))
    ts_ms = int(time.time() * 1000)

    def _msg(text_so_far: str, *, final: bool = False) -> AssistantMessage:
        blocks = [TextContent(type="text", text=text_so_far)] if (text_so_far or not final) else [TextContent(type="text", text="")]
        usage = Usage(
            tokens_reported=bool(final),
            input=0,
            output=0,
            cache_read=cached_tokens if final else 0,
            total_tokens=cached_tokens if final else 0,
            provider_cost_usd=0.0,
            cost=UsageCost(),
        )
        return AssistantMessage(
            content=blocks,
            api=model.api,
            provider=model.provider,
            model=model.id,
            usage=usage,
            stop_reason="stop",
            timestamp=ts_ms,
        )

    yield EventStart(partial=_msg(""))
    yield EventTextStart(content_index=0, partial=_msg(""))
    acc = ""
    for chunk in _chunk_text(full_text):
        acc += chunk
        yield EventTextDelta(content_index=0, delta=chunk, partial=_msg(acc))
    yield EventTextEnd(content_index=0, content=full_text, partial=_msg(full_text))
    yield EventDone(reason="stop", message=_msg(full_text, final=True))


__all__ = [
    "LoopCacheContext",
    "build_loop_cache_context",
    "extract_and_persist_turn_knowledge",
    "lookup_loop_semantic_cache",
    "prefetch_knowledge_graph_context",
    "replay_cached_response_stream",
    "resolve_loop_scope",
    "store_loop_semantic_cache",
]
