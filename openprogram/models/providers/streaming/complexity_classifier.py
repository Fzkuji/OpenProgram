"""Zero-overhead semantic prompt complexity classifier for bandit & cascade routing."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re

FEATURE_DIM = 8

_SCAN_LIMIT = 32_768

_REASONING_RE = re.compile(
    r"(?:\b(?:prove|proof|theorem|lemma|architect\w*|design|diagnos\w*|debug|refactor\w*|"
    r"optimi[sz]\w*|trade-?off\w*|audit|security|exploit|concurren\w*|deadlock|race condition|"
    r"distributed|consensus|step[- ]by[- ]step|reason\w*|analy[sz]\w*|compar\w*|synthesi[sz]\w*|"
    r"derive|derivation|verify|formal)\b|推导|证明|架构|分析|对比|优化|并发|死锁|安全|审计|逐步)",
    re.IGNORECASE,
)

_CODE_RE = re.compile(
    r"(?:```|\b(?:def|class|async def|function|interface|struct|impl|SELECT|CREATE TABLE|"
    r"INSERT INTO|pytest|traceback|Exception|TypeError|asyncio|docker|kubernetes|terraform|"
    r"import|export|const|let|return|lambda|match|enum)\b|=>|->|::)",
    re.IGNORECASE,
)

_DOMAIN_RE = re.compile(
    r"(?:\b(?:cryptograph\w*|hkdf|x25519|aes-gcm|hmac|oauth|saml|oidc|abac|rbac|"
    r"postgres\w*|sqlite|mvcc|wal|linucb|thompson|bandit|bayes\w*|gradient|transformer|"
    r"attention|compiler|ast|bytecode|ebpf|seccomp|firecracker|virtio|criu|consensus|raft|"
    r"paxos|crdt|merkle|b-tree|lsm)\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ComplexityFeatures:
    """Normalized 8-dimensional feature vector and scalar complexity bucket."""

    score: float
    bucket: str
    vector: tuple[float, ...]
    signals: dict[str, float]
    est_tokens: int


def classify_prompt_complexity(
    prompt_text: str,
    *,
    tools_count: int = 0,
    has_structured_output: bool = False,
    attachments_count: int = 0,
    conversation_turns: int = 1,
) -> ComplexityFeatures:
    """Extract an 8-dim feature vector and complexity score in [0.0, 1.0]."""
    sample = str(prompt_text or "")[:_SCAN_LIMIT]
    char_len = len(sample)
    est_tokens = max(1, (char_len + 3) // 4) if char_len else 0

    # Feature 0: length_norm (log-scaled up to ~16k chars / ~4k tokens)
    length_norm = min(1.0, math.log1p(char_len) / math.log1p(16_384))

    # Feature 1: code_density
    code_hits = len(_CODE_RE.findall(sample))
    fenced_blocks = sample.count("```") // 2
    code_density = min(1.0, (code_hits / 8.0) + (0.25 * fenced_blocks))

    # Feature 2: reasoning_signal
    reasoning_hits = len(_REASONING_RE.findall(sample))
    question_marks = sample.count("?") + sample.count("？")
    multi_part = 1.0 if ("1." in sample and "2." in sample) else 0.0
    reasoning_signal = min(1.0, (reasoning_hits / 4.5) + min(0.25, question_marks * 0.08) + 0.15 * multi_part)

    # Feature 3: tool_and_schema_pressure
    tc = max(0, int(tools_count or 0))
    tool_pressure = min(1.0, (tc / 6.0) + (0.45 if has_structured_output else 0.0))

    # Feature 4: multimodal_signal
    att = max(0, int(attachments_count or 0))
    multimodal_signal = min(1.0, att / 3.0)

    # Feature 5: conversation_depth_norm
    turns = max(1, int(conversation_turns or 1))
    conv_depth = min(1.0, max(0, turns - 1) / 8.0)

    # Feature 6: domain_specificity
    domain_hits = len(_DOMAIN_RE.findall(sample))
    domain_specificity = min(1.0, domain_hits / 4.0)

    # Feature 7: constant bias term
    bias = 1.0

    # Calibrate scalar complexity score from non-bias features
    raw_score = (
        0.16 * length_norm
        + 0.24 * code_density
        + 0.25 * reasoning_signal
        + 0.14 * tool_pressure
        + 0.06 * multimodal_signal
        + 0.05 * conv_depth
        + 0.18 * domain_specificity
    )
    score = round(max(0.0, min(1.0, raw_score)), 4)

    if score < 0.25:
        bucket = "trivial"
    elif score < 0.50:
        bucket = "moderate"
    elif score < 0.75:
        bucket = "complex"
    else:
        bucket = "frontier"

    vector = (
        round(length_norm, 6),
        round(code_density, 6),
        round(reasoning_signal, 6),
        round(tool_pressure, 6),
        round(multimodal_signal, 6),
        round(conv_depth, 6),
        round(domain_specificity, 6),
        bias,
    )
    signals = {
        "length_norm": vector[0],
        "code_density": vector[1],
        "reasoning_signal": vector[2],
        "tool_and_schema_pressure": vector[3],
        "multimodal_signal": vector[4],
        "conversation_depth_norm": vector[5],
        "domain_specificity": vector[6],
    }
    return ComplexityFeatures(
        score=score,
        bucket=bucket,
        vector=vector,
        signals=signals,
        est_tokens=est_tokens,
    )


__all__ = [
    "ComplexityFeatures",
    "FEATURE_DIM",
    "classify_prompt_complexity",
]
