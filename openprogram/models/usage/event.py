"""UsageEvent — one immutable record per LLM call.

A UsageEvent is the unit the metering subsystem records and aggregates:
who made the call (session / agent / call_kind), against which model,
how many tokens, at what cost, when. See docs/reference/design/providers/usage-metering.html.

The schema is deliberately FLAT (cost fields not nested) so the SQLite
ledger can column-ize it and ``SUM(cost_total)`` without JSON parsing.
``call_kind`` is a free string, not an Enum, so new call sites can label
themselves without touching this module.
"""
from __future__ import annotations

import os
import uuid
from typing import Optional

from pydantic import BaseModel, Field

SCHEMA_VERSION = 2


# Known call-kind labels. Not enforced: a string, so a new call site only
# picks one. ``CALL_KIND_NAMES`` below has the name each is shown under.
CALL_KIND_CHAT = "chat"            # interactive user turn (engine main path)
CALL_KIND_EXEC = "exec"            # Agent method runtime turn
CALL_KIND_COMPACTION = "compaction"
CALL_KIND_SUMMARIZE = "summarize"
CALL_KIND_MEMORY = "memory"
CALL_KIND_SUBAGENT = "subagent"
CALL_KIND_TOOL = "tool"            # LLM call from inside a tool (e.g. moa)
CALL_KIND_TITLE = "title"
CALL_KIND_PREDICTION = "prediction"  # suggested next message in the composer
CALL_KIND_SIDE_QUESTION = "side_question"  # answered beside a conversation, outside its history
CALL_KIND_CACHE_REFRESH = "cache_refresh"  # a resting conversation's request, sent again to keep its cache
CALL_KIND_PERMISSION = "permission"  # safety check on a tool call
CALL_KIND_DIRECT = "direct"        # code called a model with no turn or Runtime around it
CALL_KIND_BATCH = "batch"          # /v1/batches asynchronous job item (50% pricing tier)

#: What the usage page and ``openprogram usage`` call each kind, in English
#: and Chinese; ``kind:label`` names one label of a kind.
CALL_KIND_NAMES: dict[str, tuple[str, str]] = {
    CALL_KIND_CHAT: ("Conversations", "对话"),
    CALL_KIND_EXEC: ("Programs", "Program"),
    CALL_KIND_COMPACTION: ("Compacting conversations", "压缩对话"),
    CALL_KIND_SUMMARIZE: ("Summaries", "摘要"),
    CALL_KIND_MEMORY: ("Memory", "记忆"),
    "memory:write": ("Memory · writing", "记忆 · 写入"),
    "memory:organize": ("Memory · organizing", "记忆 · 整理"),
    "memory:regroup": ("Memory · regrouping", "记忆 · 重新分组"),
    "memory:verify-retrieve": ("Memory · check: finding", "记忆 · 核对：查找"),
    "memory:verify-judge": ("Memory · check: judging", "记忆 · 核对：判断"),
    "memory:verify-probe": ("Memory · check: probing", "记忆 · 核对：探查"),
    "memory:verify-repair": ("Memory · check: repairing", "记忆 · 核对：修复"),
    CALL_KIND_SUBAGENT: ("Sub-agents", "子 agent"),
    CALL_KIND_TOOL: ("Tools that ask a model", "调用模型的工具"),
    CALL_KIND_TITLE: ("Titles", "标题"),
    CALL_KIND_PREDICTION: ("Suggested next messages", "下一条消息的建议"),
    CALL_KIND_SIDE_QUESTION: ("Side questions", "旁支提问"),
    CALL_KIND_CACHE_REFRESH: ("Keeping the prompt cache", "保持提示词缓存"),
    CALL_KIND_PERMISSION: ("Permission checks", "权限检查"),
    CALL_KIND_DIRECT: ("Direct calls", "直接调用"),
    CALL_KIND_BATCH: ("Batches", "批处理"),
    "advisor": ("Advisor", "顾问模型"),
    "dictation": ("Dictation", "听写"),
    "eval_optimizer": ("Evaluation optimizer", "评测优化"),
    "harness": ("External agents", "外部 agent"),
    "hook": ("Hooks", "Hook"),
    "mcp": ("MCP servers", "MCP 服务器"),
    "project_logo": ("Project logos", "项目图标"),
    "selection": ("Text selected in other programs", "其他程序中选中的文字"),
    "document_translation": ("Translating documents", "翻译文档"),
    "thinking_translate": ("Translating thinking", "翻译思考内容"),
}


def call_kind_name(kind: str, language: int = 0) -> str:
    """The name of ``kind`` or ``kind:label``; ``language`` 0 is English, 1
    Chinese. A label without a name follows its kind's name as it is."""
    names = CALL_KIND_NAMES.get(kind)
    if names:
        return names[language]
    head, colon, label = kind.partition(":")
    names = CALL_KIND_NAMES.get(head)
    return f"{names[language] if names else head} · {label}" if colon else (names[language] if names else kind)


class UsageEvent(BaseModel):
    """A single recorded LLM call. Frozen — events are facts, never edited."""

    model_config = {"frozen": True}

    # identity
    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = 0.0  # unix epoch seconds; stamped by the recorder

    # attribution
    session_id: Optional[str] = None
    parent_session_id: Optional[str] = None
    agent_id: Optional[str] = None
    call_kind: str = CALL_KIND_DIRECT
    call_label: Optional[str] = None
    origin_pid: int = Field(default_factory=os.getpid)
    job_id: Optional[str] = None
    budget_scope_id: Optional[str] = None
    reservation_id: Optional[str] = None
    request_id: Optional[str] = None
    goal_id: Optional[str] = None
    goal_revision: Optional[int] = None
    goal_session_id: Optional[str] = None
    execution_id: Optional[str] = None
    principal_id: Optional[str] = None
    tenant_id: Optional[str] = None
    org_id: Optional[str] = None
    workspace_id: Optional[str] = None
    billing_mode: str = "platform"  # platform | byok
    tokens_known: bool = True

    # model, and the provider credential that answered (its id in the
    # provider's list; models/auth/selection.py)
    provider: str = ""
    api: Optional[str] = None
    model_id: str = ""
    credential_id: Optional[str] = None

    # Token subtotals; tokens_known distinguishes an absent report from zero.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0

    # cost (USD, flattened)
    cost_input: float = 0.0
    cost_output: float = 0.0
    cost_cache_read: float = 0.0
    cost_cache_write: float = 0.0
    cost_total: float = 0.0
    base_cost_total: Optional[float] = None
    cost_source: str = "unknown"  # model_catalog | configured | provider_reported | unknown

    # latency: time to the reply's first content and first text (ms)
    first_token_ms: Optional[int] = None
    first_text_ms: Optional[int] = None

    # prompt cache: the request's prefix hash and, when its cached prefix
    # broke, the first unit that differed, why, and the announced cause
    # that explains it (models/usage/prefix_fingerprint.py)
    prefix_hash: Optional[str] = None
    break_at: Optional[int] = None
    break_cause: Optional[str] = None
    expected: Optional[str] = None

    # provenance
    token_source: str = "provider_usage"  # provider_usage | anthropic_count_api | estimate
    schema_version: int = SCHEMA_VERSION

    def has_tokens(self) -> bool:
        return bool(
            self.input_tokens or self.output_tokens
            or self.cache_read_tokens or self.cache_write_tokens
        )


__all__ = [
    "UsageEvent", "SCHEMA_VERSION",
    "CALL_KIND_CHAT", "CALL_KIND_EXEC", "CALL_KIND_COMPACTION",
    "CALL_KIND_SUMMARIZE", "CALL_KIND_MEMORY", "CALL_KIND_SUBAGENT",
    "CALL_KIND_TOOL", "CALL_KIND_TITLE", "CALL_KIND_PERMISSION", "CALL_KIND_DIRECT",
    "CALL_KIND_BATCH", "CALL_KIND_PREDICTION", "CALL_KIND_SIDE_QUESTION", "CALL_KIND_CACHE_REFRESH",
]
