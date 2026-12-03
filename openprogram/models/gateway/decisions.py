"""OpenAI's Decisions API: ``POST /v1/decisions``.

After yetone/magpie ``internal/gateway/decisions.go`` (``decide``,
``decisionModels``, ``decisionRequest``, ``canDecide``, ``servesDecision``)
and ``decisions_systemone.go`` (``decideBySystemOne``,
``decisionsAsSystemOne``, ``decisionsState``, ``decisionsText``,
``systemOneAsDecision``, ``passTranslated``, ``decisionsUnsent``) (MIT
License, Copyright (c) yetone).

A Decisions request names a model, an input shared by every question (text,
images, a conversation's items) and up to 400 questions, each answered with
a probability (``predicate``), a choice or a score. Like embeddings it is no
chat, so it is not translated: the body goes as the agent sent it, the model
id the provider's own, to a provider that can serve the API (:func:`can_decide`:
OpenAI's own API with an API key, Azure OpenAI on its v1 API, or another
OpenProgram, which routes it on), at its base + ``/decisions``, and the
answer comes back as it said it. A provider serves a model it lists, and an
OpenAI key also ``gpt-6-luna`` (:data:`DECISION_MODELS`), which its list of
chat models leaves out. The API isn't streamed, and bills input tokens only:
the cached and cache-written tokens in ``input_tokens`` are counted apart.

A decision model that answers System One instead (Bailian's
``decision-model-preview``, Ark's, Google's ``gemini-decision-1``, a Jev on
OpenRouter, ``systemone.py``) is asked there, the request and its answer
translated:

    Decisions                       System One
    input: text                     state: the text
    input: messages                 state: {"messages":[{role, content}]}
    input_json part                 its data, as JSON text
    input_image part                images (Google's gemini-decision-1 alone)
    predicate                       noul
    choice, choices[].value         choice, criteria {value: description}
    score, levels[].label           score, criteria [level, ...] least first
    answers [{name, ...}] in order  answers {name: {...}}

What has no counterpart is refused with a 400 that names it, never dropped:
a tool call or its output, an image where the model takes none, an image in
a question's instructions, a field the other API lacks. Prompt-cache hints
and ``safety_identifier`` change no answer and System One has no place for
them, so they alone go unsent. Every call is counted in the usage ledger as
the agent's, with OpenProgram's own API key for the provider.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

from .conversion import REF_PREFIX, GatewayError

#: The models OpenAI's Decisions API takes (magpie ``decisionModels``),
#: served by an OpenAI key even when its list of chat models leaves them out.
DECISION_MODELS = ("gpt-6-luna",)
#: How long a provider may take to answer.
DECIDE_SECONDS = 180.0
#: The Decisions fields that go unsent to System One: hints that change no
#: answer (magpie ``decisionsUnsent``).
UNSENT = ("prompt_cache_key", "prompt_cache_options", "safety_identifier")


# Which providers serve the API

def _key(provider: str) -> str:
    from . import media
    try:
        return media._key(provider)
    except GatewayError:
        return ""


def can_decide(provider: str) -> bool:
    """Whether ``provider`` can serve OpenAI's Decisions API (magpie
    ``canDecide``): OpenAI's own API with an API key (a ChatGPT sign-in's
    backend has no such route), Azure OpenAI, which serves it on its v1 API,
    or another OpenProgram, which routes it on. A relay, whatever models it
    lists, is none."""
    if _azure(provider) or _remote(provider):
        return bool(_key(provider))
    from . import media
    if (urlparse(media.native_base(provider)).hostname or "").lower() != "api.openai.com":
        return False
    return media._api(provider) in ("openai-completions", "openai-responses") and bool(_key(provider))


def _azure(provider: str) -> bool:
    """Azure OpenAI, by its API or its host (magpie ``IsAzure``)."""
    from . import media
    host = (urlparse(media.native_base(provider)).hostname or "").lower()
    return media._api(provider).startswith("azure-") or host.endswith(".openai.azure.com")


def _remote(provider: str) -> bool:
    from . import remote_openprogram
    return remote_openprogram.is_remote_id(provider)


def _lists(provider: str, model_id: str) -> bool:
    from . import media
    return any(str(row.get("id") or "") == model_id for row in media._provider_rows(provider))


def serves(provider: str, model_id: str) -> bool:
    """Whether ``provider`` serves ``model_id`` on the Decisions API (magpie
    ``servesDecision``): it can serve the API and lists the model, or it is
    an OpenAI key asked for a model the API takes. Azure's ids are its
    deployments' and another OpenProgram's its own, so each has the model
    when its list says so."""
    if not can_decide(provider):
        return False
    if _lists(provider, model_id):
        return True
    return model_id in DECISION_MODELS and not _azure(provider) and not _remote(provider)


def _refuses(provider: str) -> str:
    """Why ``provider`` can't be sent the request (magpie ``decisionRequest.refuses``)."""
    return (f"{provider} can't serve OpenAI's Decisions API (/v1/decisions): only an OpenAI API key, Azure OpenAI "
            "and another OpenProgram serve it")


def resolve(asked: str) -> tuple[str, str]:
    """``(provider, model id)`` a Decisions request goes to: ``provider/model``,
    or a bare id the first provider that serves it. 400 for a provider that
    can't serve the API, 404 for a model none serves."""
    from . import media
    model = asked.strip().removeprefix(REF_PREFIX)
    providers = media._providers()
    pid, slash, rest = model.partition("/")
    if slash and rest and pid in providers:
        if not can_decide(pid):
            raise GatewayError(400, "invalid_request", _refuses(pid))
        if serves(pid, rest):
            return pid, rest
        raise GatewayError(404, "not_found", f"{pid} serves no decision model {rest!r}")
    for provider in providers:
        if serves(provider, model):
            return provider, model
    raise GatewayError(404, "not_found",
                       f"OpenProgram knows no model {model!r} to decide with: name it provider/model, as "
                       "/v1/models lists it (OpenAI's Decisions API takes gpt-6-luna on an OpenAI API key)")


def url_of(provider: str) -> str:
    """Where a provider is asked: its OpenAI-style base + ``/decisions``
    (Azure's ``…/openai/v1/decisions``, another OpenProgram's gateway's)."""
    from . import media, remote_openprogram
    base = media.native_base(provider).rstrip("/")
    if _remote(provider):
        pcfg = remote_openprogram.remotes().get(provider) or {}
        at = remote_openprogram.reached(pcfg)
        base = remote_openprogram.gateway_base(at) if at else base
    base = base.removesuffix("/decisions")
    if urlparse(base).path.strip("/") == "":
        base += "/v1"
    return base + "/decisions"


def _headers(provider: str, key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _azure(provider):
        headers["api-key"] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def counted(body: bytes):
    """What a Decisions answer's usage says (magpie ``decisionRequest.counted``):
    ``input_tokens`` has the cached and cache-written tokens in it, told
    apart so each is priced at its rate; no output is billed."""
    from .native import Counted
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return Counted()
    usage = data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
    details = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}

    def number(value: Any) -> int:
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0
    read, write = number(details.get("cached_tokens")), number(details.get("cache_write_tokens"))
    return Counted(input=max(number(usage.get("input_tokens")) - read - write, 0), cache_read=read, cache_write=write,
                   served=str(data.get("model") or "") if isinstance(data, dict) else "")


async def _relay(req: dict[str, Any], asked: str, harness: str) -> tuple[int, bytes]:
    from . import key_scope, media, native
    provider, model_id = await asyncio.to_thread(resolve, asked)
    if await asyncio.to_thread(key_scope.key_allows, None, f"{provider}/{model_id}") == key_scope.DISABLED:
        raise GatewayError(403, "permission", f"{provider}/{model_id} is disabled in OpenProgram")
    key = _key(provider)
    url = await asyncio.to_thread(url_of, provider)
    status, answer, _ = await media._send("POST", url, headers=_headers(provider, key),
                                          json_body={**req, "model": model_id}, timeout=DECIDE_SECONDS)
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    native.record(provider, model_id, harness, counted(answer), base=media.native_base(provider))
    return status, answer


# Asked as System One

@dataclass
class Question:
    """A Decisions question as it went to System One, for its answer to come
    back as Decisions gives one (magpie ``decisionQ``)."""

    name: Optional[str]
    key: str
    kind: str
    order: list[str] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)


def _bad(message: str) -> GatewayError:
    return GatewayError(400, "invalid_request", message)


def _text(raw: Any, where: str, image=None) -> tuple[str, str]:
    """A Decisions content (text, or a list of parts) as one text, and apart
    from it its refusal parts' text (magpie ``decisionsText``): input_text
    and output_text parts as written, input_json parts' data as JSON. An
    image goes to ``image``, or, where there is none, is refused."""
    if raw is None:
        return "", ""
    if isinstance(raw, str):
        return raw, ""
    if not isinstance(raw, list):
        raise _bad(f"{where} is neither text nor a list of parts")
    out: list[str] = []
    refused: list[str] = []
    for j, part in enumerate(raw):
        at = f"{where}[{j}]"
        if not isinstance(part, dict):
            raise _bad(f"{where} is neither text nor a list of parts")
        kind = part.get("type")
        if kind in ("input_text", "output_text"):
            out.append(str(part.get("text") or ""))
        elif kind == "refusal":
            refused.append(str(part.get("refusal") or ""))
        elif kind == "input_json":
            if "data" not in part:
                raise _bad(f"{at} is input_json with no JSON data")
            out.append(json.dumps(part["data"], separators=(",", ":"), ensure_ascii=False))
        elif kind == "input_image":
            if image is None:
                raise _bad(f"{at} is an image (input_image), which System One has no counterpart for in a "
                           "question's instructions")
            image(at, str(part.get("image_url") or ""))
        else:
            raise _bad(f"{at} is a {json.dumps(kind)} part, which System One has no counterpart for")
    return "\n".join(out), "\n".join(refused)


def _state(raw: Any, target: str, takes_images: bool, images: list[str]) -> Any:
    """A Decisions input as System One's state (magpie ``decisionsState``):
    its text, or a conversation's messages, each one's parts as text; a
    message's images put in ``images`` where the model takes them."""
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, list):
        raise _bad('"input" is neither text nor a list of messages')

    def image(where: str, url: str) -> None:
        if not takes_images:
            raise _bad(f"{where} is an image (input_image), which {target} can't take: System One takes images "
                       "only for Google's gemini-decision-1")
        if not url.startswith("data:"):
            raise _bad(f"{where} is an image at a URL; System One takes an image only as a data: URL")
        images.append(url)
    messages = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise _bad('"input" is neither text nor a list of messages')
        kind, role = item.get("type") or "", item.get("role") or ""
        if kind and kind != "message":
            raise _bad(f"input[{i}] is a {kind}, which System One has no counterpart for: it is asked a state, "
                       "not a conversation's tool calls and their outputs")
        if not role:
            raise _bad(f"input[{i}] is a message with no role")
        content, refusal = _text(item.get("content"), f"input[{i}].content", image)
        message = {"role": role, "content": content}
        if refusal:  # an assistant's refusal, kept as what it is
            message["refusal"] = refusal
        messages.append(message)
    return {"messages": messages}


def as_system_one(req: dict[str, Any], asked: str, target: str, takes_images: bool) -> tuple[dict[str, Any], list[Question]]:
    """A Decisions request as System One asks it (magpie
    ``decisionsAsSystemOne``), and its questions in order."""
    for key in sorted(req):
        if key not in ("model", "input", "questions") and key not in UNSENT:
            raise _bad(f"{json.dumps(key)} has no counterpart in System One, which {asked} answers")
    images: list[str] = []
    state = _state(req.get("input"), target, takes_images, images)
    raw = req.get("questions")
    if not isinstance(raw, list) or not raw:
        raise _bad('"questions" is a list of 1 to 400 questions')
    named: set[str] = set()
    for i, q in enumerate(raw):
        if not isinstance(q, dict):
            raise _bad(f"questions[{i}] is not a question")
        name = q.get("name")
        if name is not None:
            if not isinstance(name, str):
                raise _bad(f"questions[{i}] is not a question: its name is not text")
            if name in named:
                raise _bad(f"questions[{i}]: two questions are named {json.dumps(name)}, and System One asks each "
                           "by its name")
            named.add(name)
    questions: dict[str, Any] = {}
    out: list[Question] = []
    for i, q in enumerate(raw):
        name = q.get("name")
        key = name
        if key is None:
            # an unnamed question is named for System One, as no named one is
            n = i + 1
            while f"question_{n}" in named:
                n += 1
            key = f"question_{n}"
            named.add(key)
        d = Question(name, key, str(q.get("type") or ""))
        instructions, refusal = _text(q.get("instructions"), f"questions[{i}].instructions")
        if refusal:
            raise _bad(f"questions[{i}].instructions has a refusal part, which only an assistant's message has")
        if d.kind == "predicate":
            questions[key] = {"type": "noul", "instructions": instructions}
        elif d.kind == "choice":
            criteria: dict[str, Any] = {}
            for j, choice in enumerate(q.get("choices") or []):
                value = choice.get("value") if isinstance(choice, dict) else None
                if isinstance(value, bool):
                    said = "true" if value else "false"
                elif isinstance(value, str):
                    said = value
                else:
                    raise _bad(f"questions[{i}].choices[{j}].value is neither a string nor a boolean")
                if said in d.values:
                    raise _bad(f"questions[{i}].choices[{j}]: {json.dumps(said)} is there twice (as a string and as "
                               "a boolean), and System One names a choice by its text alone")
                d.values[said] = value
                d.order.append(said)
                description = choice.get("description")
                criteria[said] = description if isinstance(description, str) else None
            questions[key] = {"type": "choice", "instructions": instructions, "criteria": criteria}
        elif d.kind == "score":
            levels = []
            for level in q.get("levels") or []:
                level = level if isinstance(level, dict) else {}
                label = str(level.get("label") or "")
                d.order.append(label)
                description = str(level.get("description") or "")
                levels.append(f"{label}: {description}" if description else label)
            questions[key] = {"type": "score", "instructions": instructions, "criteria": levels}
        else:
            raise _bad(f"questions[{i}] is a {json.dumps(d.kind)} question, which System One has no counterpart for "
                       "(it asks predicate, choice and score)")
        out.append(d)
    body: dict[str, Any] = {"model": asked, "state": state, "questions": questions}
    if images:
        body["images"] = images
    return body, out


def _number(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def as_decision(body: bytes, questions: list[Question], asked: str) -> bytes:
    """A System One answer as Decisions answers ``questions`` (magpie
    ``systemOneAsDecision``): each question's answer in their order, one
    System One left out a refusal. ``ValueError`` when it isn't one."""
    from .systemone import confidence as confidence_of
    try:
        data = json.loads(body or b"null")
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        raise ValueError(f"{asked}'s answer is not a System One answer: {(body or b'')[:200].decode('utf-8', 'replace')}")
    answers_in = data["answers"]
    answers: list[dict[str, Any]] = []
    for q in questions:
        refused = {"type": "refusal", "name": q.name}
        x = answers_in.get(q.key)
        if not isinstance(x, dict):
            answers.append(refused)
            continue
        probabilities = {k: v for k, v in (x.get("probabilities") or {}).items()
                         if _number(v) is not None} if isinstance(x.get("probabilities"), dict) else {}
        said_sure = _number(x.get("confidence"))
        sure = said_sure if said_sure is not None else confidence_of(probabilities)
        if q.kind == "predicate":
            p = _number(x.get("noul"))
            if p is None:
                p = _number(x.get("probability"))
            answers.append(refused if p is None else {"type": "predicate", "name": q.name, "probability": p})
        elif q.kind == "choice":
            choice = x.get("choice")
            if isinstance(choice, bool):
                said = "true" if choice else "false"
            elif isinstance(choice, str):
                said = choice
            else:
                answers.append(refused)
                continue
            if said not in q.values:
                raise ValueError(f"{asked} answered {q.key} with {json.dumps(said)}, which is none of its choices")
            ps = [{"value": q.values[k], "probability": probabilities[k]} for k in q.order if k in probabilities]
            answers.append({"type": "choice", "name": q.name, "choice": q.values[said], "confidence": sure,
                            "probabilities": ps})
        elif q.kind == "score":
            score = _number(x.get("score"))
            if score is None:
                answers.append(refused)
                continue
            ps = []
            for index, label in enumerate(q.order):
                # keyed by the level's index, its label, or the label as asked
                for k in (str(index), label):
                    if k in probabilities:
                        ps.append({"label": label, "value": index, "probability": probabilities[k]})
                        break
            answers.append({"type": "score", "name": q.name, "score": score, "confidence": sure,
                            "probabilities": ps})
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens_in = int(_number(usage.get("input_tokens")) or 0)
    tokens_out = int(_number(usage.get("output_tokens")) or 0)
    return json.dumps({"model": data.get("model") or asked, "answers": answers, "usage": {
        "input_tokens": tokens_in,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": tokens_out,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": tokens_in + tokens_out,
    }}, ensure_ascii=False).encode()


def _system_one_target(asked: str):
    """The decision model System One would ask for ``asked`` (magpie
    ``systemOneTargets``), ``None`` for none."""
    from . import systemone
    try:
        return systemone.route(asked)
    except GatewayError:
        return None


async def _by_system_one(req: dict[str, Any], asked: str, found, model_id: str, harness: str) -> tuple[int, bytes]:
    """A Decisions request whose model answers System One: asked there, its
    answer in Decisions' shape (magpie ``decideBySystemOne``)."""
    from . import systemone
    target = f"{found.provider}/{model_id}"
    body, questions = as_system_one(req, asked, target, systemone.takes_images(found, model_id))
    status, answer = await systemone.serve(json.dumps(body, ensure_ascii=False).encode(), harness=harness)
    if status >= 300:
        return status, answer
    try:
        return status, as_decision(answer, questions, asked)
    except ValueError as exc:
        raise GatewayError(502, "api_error", str(exc)) from exc


async def serve(body: bytes, *, harness: str) -> tuple[int, bytes]:
    """``POST /v1/decisions`` (magpie ``decide``): ``(status, JSON answer)``."""
    try:
        req = json.loads(body or b"null")
    except ValueError:
        req = None
    if not isinstance(req, dict):
        raise _bad("the body isn't a JSON object")
    asked = req.get("model")
    if not isinstance(asked, str) or not asked.strip():
        raise _bad('name the model: "model" is an OpenProgram model id, as /v1/models lists them (OpenAI\'s '
                   "Decisions API takes gpt-6-luna)")
    # a decision model that answers System One, not this API: asked there,
    # the request and its answer translated; one a provider serves on this
    # API itself is asked here
    found = await asyncio.to_thread(_system_one_target, asked)
    if found is not None and not await asyncio.to_thread(can_decide, found[0].provider):
        return await _by_system_one(req, asked, found[0], found[1], harness)
    return await _relay(req, asked, harness)
