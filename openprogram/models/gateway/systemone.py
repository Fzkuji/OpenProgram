"""Decision models and magpie's System One API: ``POST /v1/systemone``.

After yetone/magpie ``internal/provider/decide.go`` (``bailianDecides``,
``arkDecides``, ``arkSystemOne``, ``googleDecides``, ``googleDecisions``,
``openaiDecides``, ``vendorDecision``, ``DecideHeaders``,
``openRouterDecisions``, ``openRouterVariant``, ``DecideVia``, ``Jev``,
``decideFactOf``, ``decideListed``, ``DecideURL``, ``DecideProtocol``,
``OfferedDeciders``, ``RouteDecider``, ``resolveDecideModel``, ``jevID``),
``decide_wire.go`` (``DecideAsk``, ``DecideAnswer``, ``googleAsk``,
``googleBlock``, ``DecideResult``, ``Confidence``), ``decisions_wire.go``
(``SystemOneAsDecisions``, ``DecisionAsSystemOne``), ``ollama_decide.go``
(``ollamaDecisions``, ``listedOllamaDecide``), ``presets.go`` (the decision
bases of OpenRouter, OpenCode Zen and Go, Ollama and Ollama Cloud),
``internal/catalog/live.go`` (a row typed ``decision``) and
``internal/gateway/decide.go`` (``serveSystemOne``, ``serveSystemOneBody``,
``postDecideSent``, ``maxSystemOneBody``), ``decisions_systemone.go``
(``takesImages``, ``takesAudio``, ``SystemOneTakesImages``,
``systemOneAudio``, ``noAudioError``, ``systemOneByDecisions``) and
``decisions.go`` (``canDecide``, ``decisionModels``) (MIT License, Copyright
(c) yetone).

A decision model answers typed questions about a state (a text, or a
conversation's messages) with how likely each answer is: a ``noul`` with a
probability, a ``choice`` among named criteria and a ``score`` on levels,
each with its probabilities and confidence. TypeSafe's System One API asks
them, and the gateway serves it on OpenProgram's own providers, by the
address each one's settings give it, as magpie's presets define them:

* Alibaba Cloud Bailian and the Qwen AI platform (``*.maas.aliyuncs.com``,
  ``maas.qianwenaiapi.com``, a Token Plan's host among them) answer
  ``decision-model-preview`` at ``…/compatible-mode/v1/systemone``;
* Volcengine Ark's pay as you go (``ark.<region>.volces.com/api/v3``)
  answers ``doubao-seed-2-1-lite-260915`` at ``/api/v1/systemone``, behind
  its beta header; its Coding and Agent Plans' paths answer none;
* the Gemini Developer API (``generativelanguage.googleapis.com``, an AI
  Studio key) answers ``gemini-decision-1`` on Google's own Decisions API,
  the request put in Google's shape (the state as text, the images and
  audio as blocks) and its answer back in System One's;
* OpenRouter answers the decision models it lists apart from its chat
  models (``/models?output_modalities=decisions``), Jev until that list is
  read; OpenCode Zen and Go the models their list types ``decision``, Go at
  its own System One base; Ollama, local or its cloud, the models its
  ``/api/tags`` gives the ``decision`` capability.

A list read from a provider is kept an hour (a failed read five minutes)
and read again on the next look after that. ``/v1/systemone`` takes the
model as ``provider/model``, a provider alone (its first decision model), or
a bare id one provider serves; a model no decision provider serves that
OpenAI's Decisions API does (``gpt-6-luna`` on an OpenAI API key) is asked
there, the request and its answer translated. Audio goes only to a model
that reads it (Google's); every call is counted in the usage ledger as the
agent's, with OpenProgram's own API key for the provider (a sign-in token
never goes out).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

from . import media
from .conversion import REF_PREFIX, GatewayError

#: Bailian's decision model (magpie ``BailianDecision``).
BAILIAN_DECISION = "decision-model-preview"
#: Volcengine Ark's (magpie ``ArkDecision``), and the header its beta System
#: One is turned on by (``ArkSystemOneHeader``).
ARK_DECISION = "doubao-seed-2-1-lite-260915"
ARK_HEADER = "ark-beta-systemone-api"
#: Google's (magpie ``GoogleDecision``), at the Gemini Developer API's base.
GOOGLE_DECISION = "gemini-decision-1"
AI_STUDIO = "https://generativelanguage.googleapis.com/v1beta"
#: The model OpenAI's Decisions API answers (magpie ``OpenAIDecision``,
#: ``decisionModels``).
OPENAI_DECISION = "gpt-6-luna"
#: Jev as OpenRouter names it, and TypeSafe's latest (magpie ``OpenRouterJev``, ``JevLatest``).
OPENROUTER_JEV = "~typesafe/jev-latest"
JEV_LATEST = "jev-latest"
#: OpenCode Go's System One base (magpie's opencode-go preset).
OPENCODE_GO_DECIDE = "https://opencode.ai/inference/go/systemone/v1"
#: The window Ollama's docs give a System One model in its cloud (magpie ``ollamaCloudContext``).
OLLAMA_CLOUD_CONTEXT = 65_536
#: The most a System One request may be (magpie ``maxSystemOneBody``): a
#: Clef's may carry four images.
MAX_BODY = 16 << 20
#: How long a provider's list of decision models is kept, and a failed read.
LIST_SECONDS = 3600.0
LIST_FAILED_SECONDS = 300.0
LIST_TIMEOUT = 8.0
DECIDE_SECONDS = 180.0
#: The ways a decision API is asked (magpie ``ViaSystemOne``, ``ViaGoogle``, ``ViaOpenAI``).
VIA_SYSTEMONE, VIA_GOOGLE, VIA_OPENAI = "systemone", "google", "openai"
#: The fields of a System One request Decisions has a place for (magpie ``systemOneFields``).
_SYSTEMONE_FIELDS = ("model", "state", "questions", "images")
#: The audio formats Google's Decisions API takes, by extension (magpie ``googleAudioTypes``).
_GOOGLE_AUDIO = {"wav": "audio/wav", "mp3": "audio/mp3", "aif": "audio/aiff", "aiff": "audio/aiff",
                 "aac": "audio/aac", "ogg": "audio/ogg", "oga": "audio/ogg", "flac": "audio/flac",
                 "m4a": "audio/m4a", "opus": "audio/opus", "webm": "audio/webm"}


# Which providers decide, and where

def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def jev_id(model_id: str) -> bool:
    """An id that names Jev, in any segment (magpie ``jevID``)."""
    return any(seg == "jev" or seg.startswith("jev-") for seg in model_id.lower().split("/"))


def bailian_decides(base: str) -> bool:
    """Bailian's host or the Qwen AI platform's (magpie ``bailianDecides``)."""
    host = _host(base)
    return host.endswith(".maas.aliyuncs.com") or host == "maas.qianwenaiapi.com" \
        or host.endswith(".maas.qianwenaiapi.com")


def ark_decides(base: str) -> bool:
    """Volcengine Ark's own API host, ``ark.<region>.volces.com`` (magpie ``arkDecides``)."""
    host = _host(base)
    return host.startswith("ark.") and host.endswith(".volces.com")


def google_decides(base: str) -> bool:
    """The Gemini Developer API's host (magpie ``googleDecides``)."""
    return _host(base) == "generativelanguage.googleapis.com"


def openai_decides(base: str) -> bool:
    """OpenAI's own API host (magpie ``openaiDecides``)."""
    return _host(base) == "api.openai.com"


@dataclass(frozen=True)
class Decider:
    """A provider's decision API: where it is asked (``base``), how
    (``via``), and where its models come from (``lists``: ``vendor`` for a
    vendor's one model, ``openrouter``, ``opencode`` or ``ollama`` for a list
    read from the provider)."""

    provider: str
    base: str
    via: str
    lists: str
    list_url: str = ""


def decider(provider: str) -> Optional[Decider]:
    """The provider's decision API by the address its settings give it,
    ``None`` for one with none (magpie's presets, ``arkSystemOne``,
    ``googleDecisions``)."""
    base = media.native_base(provider).rstrip("/")
    if not base:
        return None
    host = _host(base)
    path = urlparse(base).path.rstrip("/")
    if google_decides(base):
        return Decider(provider, AI_STUDIO, VIA_GOOGLE, "vendor")
    if bailian_decides(base):
        # at the host's compatible-mode base, also for a provider given its
        # Anthropic one (magpie's presets: …/compatible-mode/v1)
        parsed = urlparse(base)
        return Decider(provider, f"{parsed.scheme}://{parsed.netloc}/compatible-mode/v1", VIA_SYSTEMONE, "vendor")
    if ark_decides(base):
        # pay as you go alone: the plans' paths answer System One nothing
        if path != "/api/v3":
            return None
        parsed = urlparse(base)
        return Decider(provider, f"{parsed.scheme}://{parsed.netloc}/api/v1", VIA_SYSTEMONE, "vendor")
    if host == "openrouter.ai":
        return Decider(provider, base, VIA_SYSTEMONE, "openrouter", base + "/models?output_modalities=decisions")
    if host == "opencode.ai":
        go = "/go/" in path + "/"
        return Decider(provider, OPENCODE_GO_DECIDE if go else base, VIA_SYSTEMONE, "opencode", base + "/models")
    if provider == "ollama" or host == "ollama.com":
        root = base[:-3] if base.endswith("/v1") else base
        return Decider(provider, base, VIA_SYSTEMONE, "ollama", root + "/api/tags")
    return None


def deciders() -> list[Decider]:
    """The decision APIs of the enabled providers OpenProgram holds a
    credential for, in their order."""
    out = []
    for provider in media._providers():
        found = decider(provider)
        if found is not None:
            out.append(found)
    return out


# Their models

def _fact(model_id: str) -> tuple[int, bool]:
    """A decision model's window and whether it reads images, as its vendor's
    docs give them (magpie ``decideFactOf``): Jev 32,000 and text alone,
    Cloudflare's Clefs 65,536 and images, Bailian's 65,536, Google's 262,144
    and images; ``(0, False)`` when not known."""
    last = model_id.rsplit("/", 1)[-1].lower().lstrip("~")
    if jev_id(model_id):
        return 32_000, False
    if last in ("clef", "clef-flash"):
        return 65_536, True
    if last == BAILIAN_DECISION:
        return 65_536, False
    if last == GOOGLE_DECISION:
        return 262_144, True
    return 0, False


def _model(model_id: str, name: str = "", context: int = 0, images: Optional[bool] = None) -> dict[str, Any]:
    """A decision model, its window and images filled in where a list left
    them unsaid (magpie ``withDecideFacts``)."""
    known_context, known_images = _fact(model_id)
    return {"id": model_id, "name": name or model_id, "context": context or known_context,
            "images": known_images if images is None else images}


def _vendor_model(found: Decider) -> Optional[dict[str, Any]]:
    """A vendor's one decision model, which its model list never names (magpie ``vendorDecision``)."""
    if found.via == VIA_GOOGLE:
        return _model(GOOGLE_DECISION, "Gemini Decision 1")
    if bailian_decides(found.base):
        return _model(BAILIAN_DECISION, "Decision model (preview)")
    if ark_decides(found.base):
        return _model(ARK_DECISION, "Doubao Seed 2.1 Lite")
    return None


_LISTS: dict[str, tuple[float, Optional[list[dict[str, Any]]]]] = {}
_LISTS_LOCK = threading.Lock()


def forget_lists() -> None:
    """Forget every list read, so the next look reads them again."""
    with _LISTS_LOCK:
        _LISTS.clear()


def _key_or_none(provider: str) -> str:
    try:
        return media._key(provider)
    except GatewayError:
        return ""


def _fetch(url: str, key: str) -> Optional[bytes]:
    """A provider's list, ``None`` when it couldn't be read."""
    import httpx

    from openprogram.host.security.safe_http import safe_client
    from openprogram.host.security.url_policy import normalize_origin
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        with safe_client("provider.configured_api", configured_origin=normalize_origin(url),
                         timeout=httpx.Timeout(LIST_TIMEOUT, connect=5.0), overall_timeout=LIST_TIMEOUT) as client:
            reply = client.get(url, headers=headers)
    except Exception:  # noqa: BLE001 - a list that can't be read lists nothing yet
        return None
    return reply.content if reply.status_code == 200 else None


def _rows(body: bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return []
    rows = data.get("data") if isinstance(data, dict) else data
    return [row for row in rows or [] if isinstance(row, dict)] if isinstance(rows, list) else []


def parse_openrouter(body: bytes) -> list[dict[str, Any]]:
    """OpenRouter's decision models, each with its window and whether it reads images."""
    out = []
    for row in _rows(body):
        model_id = str(row.get("id") or "")
        if not model_id:
            continue
        arch = row.get("architecture") if isinstance(row.get("architecture"), dict) else {}
        inputs = arch.get("input_modalities") or row.get("input_modalities")
        images = "image" in inputs if isinstance(inputs, list) else None
        out.append(_model(model_id, str(row.get("name") or ""), int(row.get("context_length") or 0), images))
    return out


def parse_opencode(body: bytes) -> list[dict[str, Any]]:
    """The models OpenCode's list types ``decision`` (magpie ``catalog`` live
    lists: ``"type": "decision"`` or ``"kind": "decision"``)."""
    out = []
    for row in _rows(body):
        model_id = str(row.get("id") or "")
        if model_id and ("decision" in (str(row.get("kind") or "").lower(), str(row.get("type") or "").lower())):
            out.append(_model(model_id, str(row.get("name") or "")))
    return out


def parse_ollama(body: bytes, base: str) -> list[dict[str, Any]]:
    """The models Ollama's ``/api/tags`` gives the ``decision`` capability
    (magpie ``listedOllamaDecide``): ``vision`` says it reads images, the
    window is its GGUF's, else in Ollama's cloud the cloud's."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return []
    models = data.get("models") if isinstance(data, dict) else None
    cloud = _host(base) == "ollama.com"
    out = []
    for row in models if isinstance(models, list) else []:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("model") or row.get("name") or "")
        caps = row.get("capabilities") or []
        if not model_id or "decision" not in caps:
            continue
        details = row.get("details") if isinstance(row.get("details"), dict) else {}
        context = int(details.get("context_length") or 0)
        if context <= 0 and (cloud or row.get("remote_host")):
            context = OLLAMA_CLOUD_CONTEXT
        out.append({"id": model_id, "name": model_id, "context": context, "images": "vision" in caps})
    return out


def _read_list(found: Decider) -> Optional[list[dict[str, Any]]]:
    body = _fetch(found.list_url, _key_or_none(found.provider))
    if body is None:
        return None
    if found.lists == "openrouter":
        return parse_openrouter(body)
    if found.lists == "opencode":
        return parse_opencode(body)
    return parse_ollama(body, found.base)


def _listed(found: Decider) -> Optional[list[dict[str, Any]]]:
    """The provider's list as last read, read again once it is old; ``None``
    when it has never been read."""
    now = time.time()
    with _LISTS_LOCK:
        kept = _LISTS.get(found.list_url)
    if kept is not None:
        at, models = kept
        if now - at < (LIST_SECONDS if models is not None else LIST_FAILED_SECONDS):
            return models
    models = _read_list(found)
    with _LISTS_LOCK:
        if models is None and kept is not None and kept[1] is not None:
            # a read that failed keeps the list read before, tried again later
            _LISTS[found.list_url] = (now - LIST_SECONDS + LIST_FAILED_SECONDS, kept[1])
            return kept[1]
        _LISTS[found.list_url] = (now, models)
    return models


def models_of(found: Decider) -> list[dict[str, Any]]:
    """A decision provider's models (magpie ``decideListed``): a vendor's own
    one; OpenRouter's list, Jev until it is read; OpenCode's and Ollama's,
    none until theirs is."""
    if found.lists == "vendor":
        own = _vendor_model(found)
        return [own] if own else []
    listed = _listed(found)
    if listed:
        return listed
    if found.lists == "openrouter":
        return [_model(OPENROUTER_JEV, "Jev")]
    return []


def takes_images(found: Decider, model_id: str) -> bool:
    """Whether ``/v1/systemone`` carries a request's images to the model
    (magpie ``SystemOneTakesImages``): Google's does; Cloudflare's Clefs do
    on Workers AI, which no provider here is."""
    return found.via == VIA_GOOGLE


def takes_audio(found: Decider) -> bool:
    """Whether the model reads a request's audio (magpie ``takesAudio``): Google's alone."""
    return found.via == VIA_GOOGLE


def decision_models() -> list[dict[str, Any]]:
    """The decision models the gateway serves (magpie ``OfferedDeciders``):
    ``{"id": "provider/model", "provider", "model", "name", "label",
    "context", "images"}``, each provider's in its order; ``images`` says the
    gateway carries a request's images to it."""
    out = []
    for found in deciders():
        label = media._provider_label(found.provider)
        for model in models_of(found):
            out.append({"id": f"{found.provider}/{model['id']}", "provider": found.provider, "model": model["id"],
                        "name": model["name"], "label": f"{model['name']} · {label}", "context": model["context"],
                        "images": bool(model["images"]) and takes_images(found, model["id"])})
    return out


# Which model a request names

def _openrouter_variant(found: Decider, model_id: str, ids: list[str]) -> bool:
    """One of OpenRouter's decision models with a variant after it (magpie ``openRouterVariant``)."""
    if found.lists != "openrouter":
        return False
    at = model_id.rfind(":")
    if at <= 0 or at == len(model_id) - 1 or "/" in model_id[at:]:
        return False
    return model_id[:at] in ids


def _resolve_model(found: Decider, name: str) -> str:
    """The model the provider is asked with for ``name``, ``""`` for none (magpie ``resolveDecideModel``)."""
    ids = [m["id"] for m in models_of(found)]
    if name in ids or _openrouter_variant(found, name, ids):
        return name
    return ""


def route(asked: Any) -> tuple[Decider, str]:
    """The decision provider a System One request names and the model it is
    asked with (magpie ``RouteDecider``): ``provider/model``; a provider
    alone, its first decision model; a bare id the one provider that serves
    it. 400 for a model named badly or by more than one provider, 404 for
    none."""
    if not isinstance(asked, str) or not asked.strip():
        raise GatewayError(400, "invalid_request", "a System One request names no model")
    model = asked.strip().removeprefix(REF_PREFIX)
    on = deciders()
    by_id = {found.provider: found for found in on}
    pid, slash, rest = model.partition("/")
    if slash and rest and pid in by_id:
        resolved = _resolve_model(by_id[pid], rest)
        if not resolved:
            raise GatewayError(400, "invalid_request", f"{rest} is not a decision model of {pid}")
        return by_id[pid], resolved
    if model in by_id:
        ms = models_of(by_id[model])
        if not ms:
            raise GatewayError(400, "invalid_request", f"{model} lists no decision models")
        return by_id[model], ms[0]["id"]
    hits = [(found, model) for found in on if _resolve_model(found, model)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        names = " or ".join(sorted(f"{found.provider}/{model}" for found, _ in hits))
        raise GatewayError(400, "invalid_request",
                           f"{model} is served by more than one decision provider; name it {names}")
    if not on:
        raise GatewayError(404, "not_found", "OpenProgram has no provider with decision models")
    first = models_of(on[0])
    example = f"{on[0].provider}/{first[0]['id']}" if first else on[0].provider
    raise GatewayError(404, "not_found",
                       f"OpenProgram knows no decision model {model!r}; name the provider before it, like {example}")


def decisions_provider(asked: str) -> Optional[tuple[str, str]]:
    """The provider OpenAI's Decisions API is asked a model on, and the model
    (magpie ``canDecide``, ``servesDecision``): an OpenAI API key's provider
    at api.openai.com, for ``gpt-6-luna`` or a model its list names, by
    ``provider/model`` or the bare id; ``None`` for none."""
    model = (asked or "").strip().removeprefix(REF_PREFIX)
    providers = [p for p in media._providers()
                 if openai_decides(media.native_base(p)) and _key_or_none(p)]
    pid, slash, rest = model.partition("/")
    if slash and pid in providers:
        providers, model = [pid], rest
    for provider in providers:
        if model == OPENAI_DECISION or any(row.get("id") == model for row in media._provider_rows(provider)):
            return provider, model
    return None


# The request and answer in each API's shape

def _with_model(body: dict[str, Any], model: str) -> dict[str, Any]:
    return {**body, "model": model}


def google_block(kind: str, url: str) -> dict[str, Any]:
    """An image or audio URL as a block of Google's input (magpie ``googleBlock``)."""
    if url.startswith("data:"):
        meta, sep, data = url[5:].partition(",")
        if sep and meta.endswith(";base64"):
            return {"type": kind, "data": data, "mime_type": meta[:-len(";base64")]}
    block = {"type": kind, "uri": url}
    if kind == "audio":
        last = url.split("#", 1)[0].split("?", 1)[0].rsplit("/", 1)[-1]
        ext = last.rsplit(".", 1)[1].lower() if "." in last else ""
        if ext in _GOOGLE_AUDIO:
            block["mime_type"] = _GOOGLE_AUDIO[ext]
    return block


def google_ask(q: dict[str, Any]) -> dict[str, Any]:
    """A System One request as Google's Decisions API takes it (magpie
    ``googleAsk``): the state as the input's text (an object or list as its
    JSON), the images and audio as blocks after it, a choice's option with no
    description an empty one, and a noul's ``true``/``false`` criteria as
    ``true_description``/``false_description``."""
    if "state" not in q:
        return q
    q = dict(q)
    state = q.pop("state")
    text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    blocks: list[Any] = [{"type": "text", "text": text}]
    for field, kind in (("images", "image"), ("audio", "audio")):
        values = q.get(field)
        if not isinstance(values, list):
            continue
        q.pop(field)
        blocks.extend(google_block(kind, value) for value in values if isinstance(value, str) and value)
    q["input"] = blocks if len(blocks) > 1 else text
    questions = q.get("questions")
    if isinstance(questions, dict):
        q["questions"] = questions = {k: dict(v) if isinstance(v, dict) else v for k, v in questions.items()}
        for question in questions.values():
            if not isinstance(question, dict) or not isinstance(question.get("criteria"), dict):
                continue
            criteria = question["criteria"] = dict(question["criteria"])
            if question.get("type") == "choice":
                for name, said in list(criteria.items()):
                    if said is None:
                        criteria[name] = ""
            elif question.get("type") == "noul":
                for word, field in (("true", "true_description"), ("false", "false_description")):
                    if word in criteria:
                        criteria.setdefault(field, criteria[word])
                        del criteria[word]
    return q


def _objects(value: Any) -> bool:
    """What Decisions' ``input_json`` takes: an object, or a list of objects (magpie ``isJSONObjects``)."""
    if isinstance(value, dict):
        return True
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) for item in value)


def _criteria(options: Any) -> tuple[list[str], list[str]]:
    """A question's criteria: a list of names, or names to descriptions (magpie ``criteriaOf``)."""
    if isinstance(options, list) and options and all(isinstance(item, str) for item in options):
        return list(options), [""] * len(options)
    if isinstance(options, dict) and options:
        descriptions = [said if isinstance(said, str) else "" if said is None
                        else json.dumps(said, separators=(",", ":")) for said in options.values()]
        return list(options), descriptions
    raise ValueError("its criteria are neither a list of names nor an object of them")


def system_one_as_decisions(q: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """A System One request as OpenAI's Decisions API asks it, and its
    questions' names in order (magpie ``SystemOneAsDecisions``). A field
    Decisions has no place for is refused with a 400 naming it."""
    for key in sorted(q):
        if key not in _SYSTEMONE_FIELDS:
            raise GatewayError(400, "invalid_request",
                               f"{json.dumps(key)} has no counterpart in OpenAI's Decisions API, which the model answers")
    images = q.get("images", [])
    if not isinstance(images, list) or not all(isinstance(item, str) for item in images):
        raise GatewayError(400, "invalid_request", '"images" is a list of image URLs')
    if "state" not in q or q["state"] is None:
        raise GatewayError(400, "invalid_request",
                           "a System One request with no state: Decisions asks its questions of an input")
    state = q["state"]
    text = state if isinstance(state, str) else ""
    if isinstance(state, str):
        parts: list[dict[str, Any]] = [{"type": "input_text", "text": state}]
    elif _objects(state):
        parts = [{"type": "input_json", "data": state}]
    else:
        parts = [{"type": "input_text", "text": json.dumps(state, separators=(",", ":"))}]
    parts.extend({"type": "input_image", "image_url": image} for image in images)
    given: Any = text if not images and text else [{"type": "message", "role": "user", "content": parts}]
    questions = q.get("questions")
    if not isinstance(questions, dict) or not questions:
        raise GatewayError(400, "invalid_request", '"questions" is an object of questions by name')
    asked = []
    for name, question in questions.items():
        if not isinstance(question, dict):
            raise GatewayError(400, "invalid_request", f"questions.{name} is not a question")
        out: dict[str, Any] = {"name": name, "instructions": question.get("instructions") or ""}
        options = question.get("criteria") if question.get("criteria") is not None else question.get("choices")
        kind = question.get("type")
        try:
            if kind in ("noul", "boolean"):
                out["type"] = "predicate"
            elif kind == "choice":
                names, said = _criteria(options)
                out["type"] = "choice"
                out["choices"] = [{"value": n, **({"description": d} if d else {})} for n, d in zip(names, said)]
            elif kind == "score":
                names, said = _criteria(options)
                out["type"] = "score"
                out["levels"] = [{"label": n, **({"description": d} if d else {})} for n, d in zip(names, said)]
            else:
                raise GatewayError(400, "invalid_request",
                                   f"questions.{name} is a {json.dumps(kind)} question, which OpenAI's Decisions API "
                                   "has no counterpart for (it asks predicate, choice and score)")
        except ValueError as exc:
            raise GatewayError(400, "invalid_request", f"questions.{name}: {exc}") from exc
        asked.append(out)
    return {"model": q.get("model"), "input": given, "questions": asked}, list(questions)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def decision_as_system_one(answer: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    """A Decisions answer as System One gives it (magpie
    ``DecisionAsSystemOne``): each answer under its question's name, a
    refusal as its type alone."""
    answers_in = answer.get("answers")
    if not isinstance(answers_in, list):
        raise ValueError("the answer is not a Decisions answer")
    answers: dict[str, Any] = {}
    for i, item in enumerate(answers_in):
        if not isinstance(item, dict):
            continue
        name = item.get("name") if item.get("name") is not None else keys[i] if i < len(keys) else ""
        kind = item.get("type")
        probabilities = [p for p in item.get("probabilities") or [] if isinstance(p, dict)]
        if kind == "predicate":
            answers[name] = {"type": "noul", "noul": item.get("probability") or 0}
        elif kind == "choice":
            answers[name] = {"type": "choice", "choice": _text(item.get("choice")),
                             "confidence": item.get("confidence") or 0,
                             "probabilities": {_text(p.get("value")): p.get("probability") or 0 for p in probabilities}}
        elif kind == "score":
            answers[name] = {"type": "score", "score": item.get("score") or 0,
                             "confidence": item.get("confidence") or 0,
                             "probabilities": {str(p.get("label") or ""): p.get("probability") or 0
                                               for p in probabilities}}
        else:
            answers[name] = {"type": kind}
    usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
    return {"model": answer.get("model") or "", "answers": answers,
            "usage": {"input_tokens": usage.get("input_tokens") or 0, "output_tokens": usage.get("output_tokens") or 0}}


def confidence(probabilities: dict[str, Any]) -> float:
    """How sure probabilities are of the likeliest, as System One gives it
    (magpie ``Confidence``): 0 with every option as likely, 1 with one certain."""
    values = [float(v) for v in probabilities.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(values) < 2:
        return 1.0
    even = 1 / len(values)
    return max(0.0, (max(values) - even) / (1 - even))


def decide_ask(via: str, q: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """A System One request as ``via`` takes it (magpie ``DecideAsk``), and the
    question names an answer in a list is read back by."""
    if via == VIA_GOOGLE:
        return google_ask(q), []
    if via == VIA_OPENAI:
        return system_one_as_decisions(q)
    return q, []


def decide_result(via: str, status: int, body: bytes, keys: list[str]) -> tuple[int, bytes]:
    """A decision API's answer as System One gives it (magpie
    ``DecideResult``, ``DecideAnswer``): Google's usage named as System
    One's, an input its filters blocked a 400; OpenAI's list of answers by
    name."""
    if status >= 300 or via == VIA_SYSTEMONE:
        return status, body
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return status, body
    if not isinstance(data, dict):
        return status, body
    if via == VIA_GOOGLE:
        feedback = data.get("prompt_feedback") if isinstance(data.get("prompt_feedback"), dict) else {}
        if feedback.get("block_reason") and not data.get("answers"):
            message = f"Google blocked the input ({feedback['block_reason']})"
            if feedback.get("block_reason_message"):
                message += f": {feedback['block_reason_message']}"
            return 400, json.dumps({"error": {"code": feedback["block_reason"], "message": message}}).encode()
        if not isinstance(data.get("answers"), dict):
            return status, body
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        out: dict[str, Any] = {"answers": data["answers"],
                               "usage": {"input_tokens": usage.get("total_input_tokens") or 0,
                                         "output_tokens": usage.get("total_output_tokens") or 0}}
        if data.get("model"):
            out["model"] = data["model"]
        return status, json.dumps(out, ensure_ascii=False).encode()
    try:
        return status, json.dumps(decision_as_system_one(data, keys), ensure_ascii=False).encode()
    except ValueError:
        return status, body


def _url(found: Decider) -> str:
    """Where a question is posted (magpie ``DecideURL``)."""
    base = found.base.rstrip("/")
    if found.via == VIA_GOOGLE:
        return base.removesuffix("/decisions") + "/decisions"
    if found.via == VIA_OPENAI:
        base = base.removesuffix("/decisions")
        if urlparse(base).path.strip("/") == "":
            base += "/v1"
        return base + "/decisions"
    return base + "/systemone"


def _headers(found: Decider, key: str) -> dict[str, str]:
    """The key as each API takes it (Google's as ``x-goog-api-key``, magpie
    ``DecideProtocol``), and Ark's beta switch (``DecideHeaders``)."""
    headers = {"Content-Type": "application/json"}
    if key:
        headers.update({"x-goog-api-key": key} if found.via == VIA_GOOGLE else {"Authorization": f"Bearer {key}"})
    if ark_decides(found.base):
        headers[ARK_HEADER] = "true"
    return headers


def audio_of(q: dict[str, Any]) -> bool:
    """Whether a System One request carries audio; a 400 when its ``audio``
    is not a list of URLs (magpie ``systemOneAudio``)."""
    audio = q.get("audio")
    if audio is None:
        return False
    if not isinstance(audio, list) or not all(isinstance(item, str) for item in audio):
        raise GatewayError(400, "invalid_request",
                           '"audio" is a list of audio URLs (data: URLs, or URLs the model fetches)')
    return bool(audio)


def _usage(body: bytes) -> tuple[str, int, int]:
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return "", 0, 0
    if not isinstance(data, dict):
        return "", 0, 0
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return str(data.get("model") or ""), int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


async def _ask(found: Decider, model: str, q: dict[str, Any], harness: str) -> tuple[int, bytes]:
    key = media._key(found.provider)
    request, keys = decide_ask(found.via, _with_model(q, model))
    url = _url(found)
    status, answer, _ = await media._send("POST", url, headers=_headers(found, key), json_body=request,
                                          timeout=DECIDE_SECONDS)
    status, answer = decide_result(found.via, status, answer, keys)
    if status >= 400:
        raise media.vendor_error(found.provider, url, status, answer)
    _, input_tokens, output_tokens = _usage(answer)
    media._record(found.provider, model, found.base, harness, input_tokens, output_tokens)
    return status, answer


async def serve(body: bytes, *, harness: str) -> tuple[int, bytes]:
    """``POST /v1/systemone`` (magpie ``serveSystemOne``): the request to the
    decision model it names, in that API's shape, and its answer as System
    One gives it."""
    if len(body or b"") > MAX_BODY:
        raise GatewayError(413, "invalid_request", f"a System One request is at most {MAX_BODY >> 20} MiB")
    try:
        q = json.loads(body or b"null")
    except ValueError:
        q = None
    if not isinstance(q, dict):
        raise GatewayError(400, "invalid_request", "not a System One request")
    asked = q.get("model")
    try:
        found, model = await asyncio.to_thread(route, asked)
    except GatewayError as error:
        # no decision model by that name, but one OpenAI's Decisions API
        # serves: asked there, the request and its answer translated
        openai = await asyncio.to_thread(decisions_provider, asked) if error.status == 404 else None
        if openai is None:
            raise
        provider, model = openai
        found = Decider(provider, media.native_base(provider).rstrip("/"), VIA_OPENAI, "vendor")
    # audio goes only to a model that reads it: any other is told so, never
    # asked the question without what it was about
    if audio_of(q) and not takes_audio(found):
        raise GatewayError(400, "invalid_request",
                           f"{asked} can't take audio: OpenProgram's System One carries \"audio\" only to Google's "
                           "gemini-decision-1. Ask that model, or send the request without audio")
    return await _ask(found, model, q, harness)
