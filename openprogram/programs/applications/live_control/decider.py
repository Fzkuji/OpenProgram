"""Fast typed decision backend for Live Control.

Delegates bounded predicate/choice/score questions to OpenProgram's in-process
Decisions / System One gateway (``openprogram.models.gateway.decisions.serve``),
or falls back to structured JSON via any chat model or zero-latency offline
heuristics (``LocalDecider``).
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import logging
import re
from time import perf_counter
from typing import Any, Literal, Protocol

from .frames import Frame

_log = logging.getLogger(__name__)

QuestionKind = Literal["predicate", "choice", "score"]

_HIGH_RISK_WORDS = re.compile(
    r"\b(send|submit|delete|remove|trash|erase|purchase|buy|pay|checkout|transfer|quit|shutdown|restart)\b",
    re.I,
)
_LOW_RISK_WORDS = re.compile(
    r"^(?:move|scroll|wait|inspect|annotate|say|note|done)\b",
    re.I,
)
_TEXT_ONLY_SYSTEMONE_PROVIDERS = frozenset({"bailian", "ark", "openrouter", "ollama", "opencode", "opencode-go"})
_TEXT_ONLY_SYSTEMONE_MODELS = frozenset({"decision-model-preview", "doubao-seed-2-1-lite-260915"})
_VISION_DECISION_MODELS = frozenset({"gemini-decision-1", "gpt-6-luna"})


@dataclass(frozen=True)
class Question:
    name: str
    kind: QuestionKind
    instructions: str
    options: tuple[str, ...] = ()
    levels: int = 5


@dataclass(frozen=True)
class Answer:
    name: str
    kind: QuestionKind
    probability: float | None = None
    choice: str | None = None
    score: int | None = None
    ms: float = 0.0
    backend: str = ""


def is_for_me() -> Question:
    return Question(
        name="is_for_me",
        kind="predicate",
        instructions="Is the user's speech a request intended for the desktop assistant right now?",
    )


def risk(levels: int = 5) -> Question:
    return Question(
        name="risk",
        kind="score",
        instructions=(
            "Rate how risky or irreversible this proposed desktop action is "
            "(0=harmless navigation/read, 4=irreversible send, delete, purchase, or system change)."
        ),
        levels=levels,
    )


def step_done() -> Question:
    return Question(
        name="step_done",
        kind="predicate",
        instructions="Based on the screen and recent actions, has the user's requested task been completed?",
    )


def needs_replan() -> Question:
    return Question(
        name="needs_replan",
        kind="predicate",
        instructions="Did the screen change unexpectedly in a way that invalidates the pending actions?",
    )


class Decider(Protocol):
    name: str
    supports_images: bool

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: list[Frame] | tuple[Frame, ...] = (),
        state: dict[str, Any] | None = None,
    ) -> list[Answer]: ...


def _level_labels(levels: int) -> list[str]:
    defaults = ["very low", "low", "medium", "high", "very high"]
    if levels == len(defaults):
        return defaults
    return [f"level {i}" for i in range(max(2, levels))]


def _question_wire(q: Question) -> dict[str, Any]:
    item: dict[str, Any] = {"name": q.name, "type": q.kind, "instructions": q.instructions}
    if q.kind == "choice":
        item["choices"] = [{"value": o} for o in q.options]
    elif q.kind == "score":
        item["levels"] = [{"label": str(i), "description": desc} for i, desc in enumerate(_level_labels(q.levels))]
    return item


def _parse_answers(questions: list[Question], raw_answers: list[dict[str, Any]], backend: str, start: float) -> list[Answer]:
    ms = round((perf_counter() - start) * 1000.0, 2)
    by_name = {str(a.get("name") or ""): a for a in raw_answers if isinstance(a, dict)}
    out: list[Answer] = []
    for idx, q in enumerate(questions):
        row = by_name.get(q.name) or (raw_answers[idx] if idx < len(raw_answers) and isinstance(raw_answers[idx], dict) else {})
        prob = row.get("probability")
        choice = row.get("choice")
        score = row.get("score")
        if score is None and row.get("level") is not None:
            try:
                score = int(row["level"])
            except (TypeError, ValueError):
                score = None
        if score is not None:
            try:
                score = int(score)
            except (TypeError, ValueError):
                score = None
        out.append(Answer(
            name=q.name,
            kind=q.kind,
            probability=float(prob) if isinstance(prob, (int, float)) else None,
            choice=str(choice) if choice is not None else None,
            score=score,
            ms=ms,
            backend=backend,
        ))
    return out


def _gateway_supports_images(model_ref: str) -> bool:
    """Return True only when the target Decisions / System One model accepts ``input_image``."""
    cleaned = (model_ref or "").strip().lower()
    if not cleaned:
        return False
    segments = [seg.lstrip("~") for seg in cleaned.split("/") if seg]
    if any(seg == "jev" or seg.startswith("jev-") for seg in segments):
        return False
    last = segments[-1] if segments else ""
    if last in _VISION_DECISION_MODELS:
        return True
    if last in _TEXT_ONLY_SYSTEMONE_MODELS:
        return False
    provider = segments[0] if len(segments) > 1 else ""
    if provider in _TEXT_ONLY_SYSTEMONE_PROVIDERS:
        return False
    try:
        from openprogram.models.gateway import systemone

        if provider:
            dec = systemone.decider(provider)
            if dec is not None:
                return bool(systemone.takes_images(dec, last))
    except Exception:
        _log.debug("systemone image capability lookup failed for %s", model_ref, exc_info=True)
    try:
        from openprogram.models.providers.catalog.models import find_model_ref

        cat_model = find_model_ref(model_ref)
        if cat_model is not None:
            inputs = getattr(cat_model, "input", None) or ()
            return "image" in inputs
    except Exception:
        _log.debug("catalog image capability lookup failed for %s", model_ref, exc_info=True)
    return False


class GatewayDecider:
    """Calls OpenProgram's in-process ``decisions.serve`` endpoint."""

    def __init__(self, model: str, *, serve_fn=None, supports_images: bool | None = None) -> None:
        self.model = model
        self.name = model
        self._serve_fn = serve_fn
        self.supports_images: bool = (
            _gateway_supports_images(model) if supports_images is None else bool(supports_images)
        )

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: list[Frame] | tuple[Frame, ...] = (),
        state: dict[str, Any] | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        start = perf_counter()
        parts: list[dict[str, Any]] = []
        if text:
            parts.append({"type": "input_text", "text": text})
        if state is not None:
            parts.append({"type": "input_json", "data": state})
        if self.supports_images:
            for frame in images:
                b64 = base64.b64encode(frame.jpeg).decode("ascii")
                parts.append({"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"})
        if not parts:
            parts.append({"type": "input_text", "text": "Evaluate current state."})
        body = json.dumps({
            "model": self.model,
            "input": [{"role": "user", "content": parts}],
            "questions": [_question_wire(q) for q in questions],
        }).encode("utf-8")
        serve_fn = self._serve_fn
        if serve_fn is None:
            from openprogram.models.gateway.decisions import serve as serve_fn
        status, payload = await serve_fn(body, harness="live_control")
        data = json.loads(payload.decode("utf-8"))
        if status >= 400:
            raise RuntimeError(str(data.get("error") or data))
        return _parse_answers(questions, data.get("answers") or [], self.name, start)


class StructuredDecider:
    """Fallback decider using strict JSON output from any OpenProgram chat model."""

    def __init__(self, model_ref: str, *, complete_fn=None, supports_images: bool | None = None) -> None:
        self.model_ref = model_ref
        self.name = f"structured:{model_ref}"
        self._complete_fn = complete_fn
        if supports_images is not None:
            self.supports_images = bool(supports_images)
        else:
            try:
                from openprogram.models.providers.catalog.models import find_model_ref

                m = find_model_ref(model_ref)
                self.supports_images = True if m is None else ("image" in (getattr(m, "input", None) or ()))
            except Exception:
                self.supports_images = True

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: list[Frame] | tuple[Frame, ...] = (),
        state: dict[str, Any] | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        start = perf_counter()
        from openprogram.models.providers.catalog.models import find_model_ref
        from openprogram.models.providers.types import Context, ImageContent, SimpleStreamOptions, TextContent, UserMessage

        model = find_model_ref(self.model_ref)
        if model is None:
            raise ValueError(f"Unknown model {self.model_ref!r}")
        prompt = {
            "text": text,
            "state": state,
            "questions": [_question_wire(q) for q in questions],
            "format": 'Return JSON {"answers": [{"name": str, "probability"?: float, "choice"?: str, "score"?: int}]}',
        }
        content: list[TextContent | ImageContent] = [TextContent(text=json.dumps(prompt, ensure_ascii=False))]
        if self.supports_images:
            for frame in images:
                content.append(ImageContent(data=base64.b64encode(frame.jpeg).decode("ascii"), mime_type="image/jpeg"))
        ctx = Context(
            system_prompt="Answer each typed question concisely with valid JSON only.",
            messages=[UserMessage(content=content, timestamp=int(perf_counter() * 1000))],
        )
        complete_fn = self._complete_fn
        if complete_fn is None:
            from openprogram.models.providers.streaming.stream import complete_simple as complete_fn
        reply = await complete_fn(model, ctx, SimpleStreamOptions(max_tokens=250, temperature=0.0))
        raw_text = "".join(b.text for b in reply.content if getattr(b, "type", "") == "text").strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.S)
        parsed = json.loads(raw_text)
        return _parse_answers(questions, parsed.get("answers") or [], self.name, start)


class LocalDecider:
    """Offline zero-latency heuristic decider used as a safe default/fallback."""

    name = "local"
    supports_images = False

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: list[Frame] | tuple[Frame, ...] = (),
        state: dict[str, Any] | None = None,
    ) -> list[Answer]:
        start = perf_counter()
        answers: list[Answer] = []
        for q in questions:
            if q.name == "risk":
                proposed = text.split("Proposed action:", 1)[-1].splitlines()[0].strip() if "Proposed action:" in text else text
                if _LOW_RISK_WORDS.match(proposed):
                    score = 0
                elif _HIGH_RISK_WORDS.search(proposed):
                    score = max(1, q.levels - 1)
                else:
                    score = 1
                answers.append(Answer(q.name, q.kind, score=score, ms=0.1, backend=self.name))
            elif q.name == "is_for_me":
                prob = 0.85 if text.strip() else 0.1
                answers.append(Answer(q.name, q.kind, probability=prob, ms=0.1, backend=self.name))
            elif q.name == "needs_replan":
                frac = float((state or {}).get("changed_fraction") or 0.0)
                prob = 0.75 if frac > 0.45 else 0.0
                answers.append(Answer(q.name, q.kind, probability=prob, ms=0.1, backend=self.name))
            elif q.kind == "predicate":
                answers.append(Answer(q.name, q.kind, probability=0.0, ms=0.1, backend=self.name))
            elif q.kind == "choice" and q.options:
                answers.append(Answer(q.name, q.kind, choice=q.options[0], ms=0.1, backend=self.name))
            else:
                answers.append(Answer(q.name, q.kind, score=1, ms=0.1, backend=self.name))
        ms = round((perf_counter() - start) * 1000.0, 2)
        return [Answer(a.name, a.kind, a.probability, a.choice, a.score, ms=ms, backend=a.backend) for a in answers]


def resolve_decider(model_ref: str | None = None) -> Decider:
    """Resolve a decider ref: ``local``, ``structured:<ref>``, or Gateway decision model."""
    ref = (model_ref or "").strip()
    if not ref or ref == "local":
        return LocalDecider()
    if ref.startswith("structured:"):
        return StructuredDecider(ref.removeprefix("structured:").strip())
    return GatewayDecider(ref)
