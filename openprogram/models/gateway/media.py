"""The gateway's image, video, embedding and rerank models: listed and served.

After yetone/magpie ``internal/gateway/gateway.go`` (``listKinds``,
``cherryStudio``, ``drawerObjects``, ``videomakerObjects``,
``retrievalObjects``), ``draw.go`` (``images``, ``viaFor``, ``drawImages``,
``drawChat``, ``drawGemini``, ``pointsAway``), ``video.go``
(``videosCreate``, ``videosGet``, ``videosContent``, ``customVideoID``,
``videoMaker``), ``embeddings.go`` (``retrieve``, ``retrieveOpen``,
``retrievedTokens``), ``draw_minimax.go`` (``minimaxDrawModels``,
``minimaxH3Size``, ``minimaxH3Body``, ``minimaxShape``, ``minimaxDrawBody``,
``minimaxDrawWhy``, ``readMiniMaxDrawing``), ``draw_modelscope.go``
(``drawModelScope``, ``modelScopeTask``) and ``internal/catalog/catalog.go``
(``ServesOf``, ``DrawsID``, ``ImagesAPI``, ``FilmsID``, ``draws``) (MIT
License, Copyright (c) yetone).

The models are each enabled provider's that OpenProgram holds a credential
for, as its model list (the one the provider settings fetched, else the
catalogue's) names them, by ``provider/model``: one whose id says it makes
embeddings or reranks (``text-embedding-3-small``, ``bge-reranker-v2-m3``),
one whose catalogue row says it makes images or whose id names an image
model (``gpt-image-1``, ``imagen``, ``flux``, ``gemini-*-image``), one that
makes videos (``sora``; an xAI key's ``grok-imagine-video``, a Volcengine
Ark key's Seedance, a MiniMax key's H3, a DashScope Token Plan's Wan 3.0 and
HappyHorse, ``videos.py``), the image models every MiniMax API key draws
with, which its model list leaves out, and the image, video, speech and
transcription models a DashScope Token Plan makes, which its model list
leaves out too (``dashscope.py``). ``/v1/models`` lists them beside the chat models
when ``?kind=`` names their kind (:func:`list_kinds`), each marked
``"kind"``, and always to Cherry Studio, which tells an image or embedding
model from a chat one itself and sends them to its Paintings page and
knowledge bases.

They are served on OpenAI's shapes, with OpenProgram's own API key for the
provider (a sign-in token never goes out), at the provider's OpenAI-style
base URL (Google AI Studio's ``…/v1beta/openai``):

* ``POST /v1/embeddings`` and ``POST /v1/rerank`` go to the provider as the
  client sent them, the model id the provider's own, and its answer comes
  back as it said it;
* ``POST /v1/images/generations`` and ``POST /v1/images/edits`` (the
  images to work from as a form's ``image``/``image[]`` and ``mask``, or a
  JSON body's ``images``) draw on the provider's images API (a
  model named for one), on chat completions asking for an image (OpenRouter's
  and others' image chat models), or on Gemini's own ``generateContent`` (a
  Gemini image model at Google), the other of the first two asked when the
  provider doesn't serve the one tried or its refusal names the other; the
  answer is OpenAI's: ``data[].b64_json`` or ``url``. xAI's images API
  takes an edit as JSON, the images as data URLs (magpie ``drawsGrok``);
  DashScope's Qwen-Image, Wan 2.7 image and Z-Image models draw on
  DashScope's own multimodal-generation API (``dashscope.py``); MiniMax's
  image-01 and image-01-live on its ``/v1/image_generation`` (the images as
  ``subject_reference`` portraits) and its H3 image models on its own
  images API, at the MiniMax key's host whichever API its provider speaks;
  a ModelScope API-Inference provider's on its asynchronous images API, a
  task started and asked after until it is drawn, one image of a key's at a
  time and again after a short wait while it is busy;
* the Videos API is ``videos.py``'s, speech and transcription ``audio.py``'s.

Each call is counted in the usage ledger as the agent's. Not served:
anything a provider serves only to a signed-in plan (WorkBuddy's images and
videos), which OpenProgram holds no key for.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import time
from typing import Any, Optional
from urllib.parse import quote, urlparse

from .conversion import REF_PREFIX, GatewayError

#: The kinds of model ``/v1/models`` lists (magpie ``listKind``).
KINDS = ("chat", "image", "video", "embedding", "rerank")
#: How many images one request may ask for (magpie ``maxDrawings``).
MAX_DRAWINGS = 4
#: How long a vendor is given to draw, and to answer an embeddings or
#: rerank call (magpie ``drawTimeout``, ``retrieveTimeout``).
DRAW_SECONDS = 300.0
RETRIEVE_SECONDS = 180.0
#: The routes each retrieval kind is served on, and new-api's word for it,
#: which Cherry Studio's new-api provider reads a model's kind from.
RETRIEVAL = {"embedding": ("/embeddings", "embeddings"), "rerank": ("/rerank", "jina-rerank")}
_GOOGLE_HOST = "generativelanguage.googleapis.com"
_OPENAI_APIS = frozenset({"openai-completions", "openai-responses", "google-generative-ai"})
#: The fields of an images request read here; the rest go to an images API
#: as they came (magpie ``drawingRead``).
_DRAWING_READ = frozenset({"model", "prompt", "size", "quality", "complexity", "background", "output_format",
                           "response_format", "n", "image", "image[]", "images", "mask", "markup", "user",
                           "resolution"})


# Which kind a model is

def serves_of(model_id: str) -> str:
    """The API a model's id says it is made for, other than chat, images or
    video (magpie ``catalog.ServesOf``): ``rerank``, ``embedding``,
    ``transcription``, ``speech``, else ``""``. Voyage AI names its embedding
    models ``voyage-*``, with no "embed" in the id."""
    name = model_id.lower().rsplit("/", 1)[-1]
    if "rerank" in name:
        return "rerank"
    if "embed" in name or name.startswith("bge-") or name.startswith("voyage-"):
        return "embedding"
    if "whisper" in name or "transcribe" in name:
        return "transcription"
    if name.startswith("tts-") or "-tts" in name:
        return "speech"
    return ""


def films_id(model_id: str) -> bool:
    """An id that names a video model (magpie ``FilmsID``)."""
    return "sora" in model_id.lower()


#: The family of xAI's video models (magpie ``grokVideoFamily``).
GROK_VIDEO = "grok-imagine-video"
#: MiniMax's video models a MiniMax API key makes (magpie
#: ``minimaxVideoModels``): its model list names none of them.
MINIMAX_VIDEO_MODELS = (("MiniMax-H3", "MiniMax H3"), ("MiniMax-H3-Highspeed", "MiniMax H3 Highspeed"),
                        ("MiniMax-H3-Lite", "MiniMax H3 Lite"), ("MiniMax-H3-Max", "MiniMax H3 Max"))
_MINIMAX_HOSTS = ("api.minimax.io", "api.minimaxi.com", "api.minimax.cn")
#: The image models every MiniMax API key draws with (magpie
#: ``minimaxDrawModels``): image-01 from a prompt or a portrait as its
#: subject reference, image-01-live the same in a style, and the H3 image
#: models on an images API of their own.
MINIMAX_DRAW_MODELS = (("image-01", "MiniMax Image-01"), ("image-01-live", "MiniMax Image-01 Live"),
                       ("MiniMax-H3-Image", "MiniMax H3 Image"),
                       ("MiniMax-H3-Image-Highspeed", "MiniMax H3 Image Highspeed"))
#: The aspect ratios image_generation takes, each with the size it draws;
#: 21:9 is image-01's alone (magpie ``minimaxDrawRatios``).
MINIMAX_DRAW_RATIOS = {"1:1": "1024x1024", "16:9": "1280x720", "4:3": "1152x864", "3:2": "1248x832",
                       "2:3": "832x1248", "3:4": "864x1152", "9:16": "720x1280", "21:9": "1344x576"}
#: ModelScope's API-Inference host (magpie ``isModelScope``).
MODELSCOPE_HOST = "api-inference.modelscope.cn"
#: How often a ModelScope image task is asked after, and the waits before
#: asking again while it is busy (magpie ``modelScopePoll``, ``modelScopeBusy``).
MODELSCOPE_POLL = 2.0
MODELSCOPE_BUSY = (3.0, 8.0, 15.0)


def vendor(provider: str) -> str:
    """Whose own media API a provider's key reaches, by its host: ``xai``,
    ``ark`` (Volcengine Ark, BytePlus ModelArk), ``minimax``, ``dashscope``
    (Alibaba's, magpie ``dashScope``), else ``""``."""
    host = _host(native_base(provider))
    if host == "api.x.ai":
        return "xai"
    if host.endswith(("volces.com", "bytepluses.com")):
        return "ark"
    if host in _MINIMAX_HOSTS:
        return "minimax"
    from . import dashscope
    if dashscope.is_dashscope(provider):
        return "dashscope"
    return ""


def draws_minimax(provider: str, model_id: str) -> bool:
    """One of a MiniMax API key's image models, drawn on MiniMax's own APIs
    (magpie ``drawsMiniMax``)."""
    return vendor(provider) == "minimax" and any(model_id.lower() == known.lower() for known, _ in MINIMAX_DRAW_MODELS)


def is_modelscope(provider: str) -> bool:
    """A provider at ModelScope's API-Inference, a preset's or one added by
    hand (magpie ``isModelScope``)."""
    return _host(native_base(provider)) == MODELSCOPE_HOST


def makes_video(provider: str, row: dict[str, Any]) -> bool:
    """A model the provider makes videos with: one its list marks so or
    whose id says it (:func:`kind_of`), an xAI key's ``grok-imagine-video*``
    (magpie ``filmsXAI``), an Ark key's Seedance (``arkVideoModel``), a
    MiniMax key's H3 models (``minimaxVideoModels``), a DashScope Token
    Plan's video models (``makesDashScopeVideo``)."""
    model_id = str(row.get("id") or "")
    found = vendor(provider)
    if found == "dashscope":
        from . import dashscope
        if dashscope.films(provider, model_id):
            return True
    if found == "xai" and model_id.startswith(GROK_VIDEO):
        return True
    if found == "ark" and "seedance" in model_id.lower():
        return True
    if found == "minimax" and any(model_id == known for known, _ in MINIMAX_VIDEO_MODELS):
        return True
    return kind_of(row) == "video"


def _names_video(model_id: str) -> bool:
    words = re.split(r"[^a-z0-9]+", model_id.lower())
    return any(word in ("video", "t2v", "i2v") for word in words)


def draws_id(model_id: str) -> bool:
    """An id that names an image model (magpie ``DrawsID``): never one that
    names a video."""
    name = model_id.lower()
    if films_id(name) or _names_video(name):
        return False
    return any(word in name for word in ("image", "imagen", "imagine", "dall-e", "flux", "seedream", "cogview",
                                         "stable-diffusion", "sdxl", "wanx", "kolors", "hidream", "banana",
                                         "sensenova-u1"))


def images_api(model_id: str) -> bool:
    """A model that draws on an images API rather than answering in chat
    with pictures (magpie ``ImagesAPI``): gpt-image, dall-e, imagen, flux…,
    not gemini-*-image or gpt-5-image, which chat."""
    name = model_id.lower()
    if films_id(name) or _names_video(name):
        return False
    bare = name.rsplit("/", 1)[-1]
    if bare == "z-image" or bare.startswith("z-image-"):
        return True
    return any(word in name for word in ("gpt-image", "chatgpt-image", "dall-e", "imagen", "imagine", "qwen-image",
                                         "wanx", "wan2", "seedream", "cogview", "flux", "stable-diffusion", "sdxl",
                                         "kolors", "hidream", "sensenova-u1", "hy-image", "h3-image"))


def _outputs(row: dict[str, Any]) -> list[str]:
    return [str(kind) for kind in row.get("output_modalities") or [] if kind]


def _draws(row: dict[str, Any]) -> bool:
    """A model that makes images (magpie ``draws``): one whose only output is
    images, or that answers in text and images and is named for them, never
    a text model that can put a chart in its answer; by its id alone when
    nothing says what it gives."""
    model_id = str(row.get("id") or "")
    outputs = _outputs(row)
    if not outputs:
        return draws_id(model_id)
    if "image" not in outputs:
        return False
    name = model_id.lower()
    if "deep-research" in name or name.endswith("/auto"):
        return False
    return "text" not in outputs or draws_id(model_id)


def kind_of(row: dict[str, Any]) -> str:
    """The kind of model a provider's model list row is, other than chat:
    ``embedding``, ``rerank``, ``video``, ``image``, or ``""``."""
    model_id = str(row.get("id") or "")
    serves = serves_of(model_id)
    if serves in RETRIEVAL:
        return serves
    if serves:
        return ""
    if "video" in _outputs(row) or films_id(model_id):
        return "video"
    if _draws(row):
        return "image"
    return ""


# Which kinds a list asks for

def cherry_studio(agent: str, user_agent: str) -> bool:
    """A request of Cherry Studio's: with its own key, or by its User-Agent,
    Electron's with the app's name in it (magpie ``cherryStudio``)."""
    return agent == "cherry_studio" or "CherryStudio/" in (user_agent or "")


def list_kinds(values: Optional[list[str]], *, cherry: bool = False, text_format: bool = False) -> set[str]:
    """Which kinds of model a ``/v1/models`` call lists (magpie
    ``listKinds``): the chat models alone unless ``?kind=`` names others
    (``values``, each comma separated; ``all`` for every one). OpenAI's own
    list puts its image models among its chat models, and the clients that
    offer every id listed as a model to chat with would offer an image or
    embedding model in their chat pickers. Cherry Studio, which can't ask
    and sorts them itself, is listed every kind; a list of ids pasted
    somewhere (``?format=text``) stays chat models. A kind not known is
    refused, not read as none."""
    if values is None:
        return set(KINDS) if cherry and not text_format else {"chat"}
    kinds: set[str] = set()
    for value in values:
        for kind in value.split(","):
            word = kind.strip().lower()
            if word == "all":
                kinds |= set(KINDS)
            elif word in KINDS:
                kinds.add(word)
            else:
                raise GatewayError(400, "invalid_request",
                                   f"kind {json.dumps(kind)}: /v1/models lists the kinds chat, image, video, "
                                   "embedding and rerank (or all), comma separated")
    return kinds


# The providers and their models

def _providers() -> list[str]:
    """The enabled providers OpenProgram holds a credential for."""
    from openprogram.models.providers.catalog.metadata import (
        credential_status_snapshot,
        is_configured,
    )
    from openprogram.models.providers.settings.storage import _read_providers_cfg
    out = []
    with credential_status_snapshot():
        for provider, config in _read_providers_cfg().items():
            if isinstance(config, dict) and config.get("enabled"):
                try:
                    if is_configured(provider):
                        out.append(provider)
                except Exception:  # noqa: BLE001 - a provider that can't say isn't one
                    continue
    return out


def _provider_rows(provider: str) -> list[dict[str, Any]]:
    """The provider's model list as the provider settings last read it: no
    network call on a listing."""
    from openprogram.models.listing.listing import list_models_for_provider
    try:
        return list_models_for_provider(provider, cached_only=True)
    except Exception:  # noqa: BLE001 - a list that can't be read lists nothing
        return []


def _provider_label(provider: str) -> str:
    try:
        from openprogram.models.providers.catalog.metadata import label_for
        return label_for(provider)
    except Exception:  # noqa: BLE001 - its id then
        return provider


_MINIMAX_VIDEO_IDS = frozenset(model_id for model_id, _ in MINIMAX_VIDEO_MODELS)
_MINIMAX_DRAW_IDS_LOWER = frozenset(model_id.lower() for model_id, _ in MINIMAX_DRAW_MODELS)


def _makes_video_cached(row: dict[str, Any], provider_vendor: str, video_plan: frozenset[str]) -> bool:
    model_id = str(row.get("id") or "")
    if provider_vendor == "dashscope" and model_id in video_plan:
        return True
    if provider_vendor == "xai" and model_id.startswith(GROK_VIDEO):
        return True
    if provider_vendor == "ark" and "seedance" in model_id.lower():
        return True
    if provider_vendor == "minimax" and model_id in _MINIMAX_VIDEO_IDS:
        return True
    return kind_of(row) == "video"


def _is_kind_cached(
    row: dict[str, Any],
    kind: str,
    provider_vendor: str,
    kind_plan: frozenset[str],
    video_plan: frozenset[str],
) -> bool:
    model_id = str(row.get("id") or "")
    if kind == "video":
        return _makes_video_cached(row, provider_vendor, video_plan)
    if kind in ("speech", "transcription"):
        if serves_of(model_id) == kind:
            return True
        if provider_vendor != "dashscope":
            return False
        if model_id in kind_plan:
            return True
        name = model_id.lower()
        return name.startswith("qwen-audio") and ("-tts" if kind == "speech" else "-asr") in name
    if kind == "image":
        if model_id in kind_plan:
            return True
        if provider_vendor == "minimax" and model_id.lower() in _MINIMAX_DRAW_IDS_LOWER:
            return True
    return kind_of(row) == kind and not _makes_video_cached(row, provider_vendor, video_plan)


def _is_kind(provider: str, row: dict[str, Any], kind: str) -> bool:
    model_id = str(row.get("id") or "")
    if kind == "video":
        return makes_video(provider, row)
    if kind in ("speech", "transcription"):
        from . import dashscope
        return serves_of(model_id) == kind or dashscope.audio(provider, model_id, kind)
    if kind == "image":
        from . import dashscope
        if model_id in dashscope.plan_models(provider, kind) or draws_minimax(provider, model_id):
            return True
    return kind_of(row) == kind and not makes_video(provider, row)


def media_models(kind: str) -> list[dict[str, Any]]:
    """The models of ``kind`` OpenProgram serves (``image``, ``video``,
    ``embedding``, ``rerank``, ``speech``, ``transcription``): ``{"id",
    "provider", "model", "name", "row"}``, each provider's in its list's
    order, only of providers with an OpenAI-style API (and Google's, which
    draws on its own), a MiniMax key's image and video models whatever API
    its provider speaks (magpie ``minimaxDrawers``, ``minimaxVideomakers``),
    and a DashScope Token Plan's media models (magpie ``planMedia``)."""
    from . import dashscope
    out = []
    for provider in _providers():
        rows = _provider_rows(provider)
        kind_plan_tuple = dashscope.plan_models(provider, kind)
        kind_plan = frozenset(kind_plan_tuple)
        video_plan = kind_plan if kind == "video" else frozenset(dashscope.plan_models(provider, "video"))
        rows = rows + [{"id": model_id, "name": model_id} for model_id in kind_plan_tuple]
        provider_vendor = vendor(provider)
        minimax = provider_vendor == "minimax"
        if not openai_base(provider):
            if kind not in ("video", "image") or not minimax:
                continue
            rows = []
        if minimax and kind in ("video", "image"):
            rows = rows + [{"id": model_id, "name": name}
                           for model_id, name in (MINIMAX_VIDEO_MODELS if kind == "video" else MINIMAX_DRAW_MODELS)]
        seen: set[str] = set()
        for row in rows:
            model_id = str(row.get("id") or "")
            if not model_id or model_id in seen or not _is_kind_cached(row, kind, provider_vendor, kind_plan, video_plan):
                continue
            seen.add(model_id)
            out.append({"id": f"{provider}/{model_id}", "provider": provider, "model": model_id,
                        "name": str(row.get("name") or model_id), "row": row})
    return out


def _object(found: dict[str, Any], kind: str) -> dict[str, Any]:
    provider, row = found["provider"], found["row"]
    entry: dict[str, Any] = {"id": found["id"], "object": "model", "type": "model", "kind": kind, "created": 0,
                             "owned_by": provider, "display_name": found["name"],
                             "openprogram_label": f"{found['name']} · {_provider_label(provider)}"}
    inputs = [str(k) for k in row.get("input_modalities") or [] if k] or ["text"]
    if kind == "image":
        # output_modalities restates the kind in the field OpenAI-compatible
        # clients read to tell a runner from a chat model; it never names text
        entry["output_modalities"] = ["image"]
        entry["modalities"] = {"input": ["text", "image"] if "image" in inputs else ["text"], "output": ["image"]}
        entry["supported_endpoint_types"] = ["image-generation"]
    elif kind == "video":
        entry["output_modalities"] = ["video"]
        entry["modalities"] = {"input": ["text", "image"], "output": ["video"]}
        entry["supported_endpoint_types"] = ["openai-video"]
    else:
        path, word = RETRIEVAL[kind]
        entry["native_endpoints"] = ["/v1" + path]
        entry["supported_endpoint_types"] = [word]
        window = int(row.get("context_window") or 0)
        if window > 0:
            entry["context_window"] = window
    return entry


def media_objects(kinds: set[str]) -> list[dict[str, Any]]:
    """The rows ``/v1/models`` lists of each kind of ``kinds`` but chat, in
    magpie's order: image, video, embedding, rerank."""
    out = []
    for kind in ("image", "video", "embedding", "rerank"):
        if kind in kinds:
            out.extend(_object(found, kind) for found in media_models(kind))
    return out


def resolve(ref: Any, kind: str, verb: str) -> tuple[str, str]:
    """``(provider, model id)`` a request names: a listed model by
    ``provider/model``, or by its bare id when one provider serves it; a
    model not in the list asked of an enabled provider by ``provider/model``
    goes to it as named. ``verb`` says what it was asked for, in the 404."""
    if not isinstance(ref, str) or not ref.strip():
        raise GatewayError(400, "invalid_request",
                           'name the model: "model" is an OpenProgram model id, as /v1/models lists them')
    value = ref.strip().removeprefix(REF_PREFIX)
    found = media_models(kind)
    for model in found:
        if model["id"] == value:
            return model["provider"], model["model"]
    if "/" in value:
        provider, model_id = value.split("/", 1)
        if provider in _providers() and model_id:
            return provider, model_id
    else:
        for model in found:
            if model["model"] == value:
                return model["provider"], model["model"]
    raise GatewayError(404, "not_found", f"OpenProgram knows no model {value!r} to {verb}")


# The provider's API and key

def native_base(provider: str) -> str:
    """The provider's base URL as its settings give it."""
    from openprogram.models.providers.settings.storage import _resolve_base_url
    return (_resolve_base_url(provider) or "").rstrip("/")


def _api(provider: str) -> str:
    from openprogram.models.providers.catalog.metadata import default_api_for
    return default_api_for(provider) or "openai-completions"


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def openai_base(provider: str) -> str:
    """The root of the provider's OpenAI-style API (magpie
    ``Provider.OpenAIBase``): its base URL for one that speaks Chat
    Completions or Responses, Google AI Studio's ``/openai`` beside its own;
    ``""`` for one with none (Anthropic's Messages alone)."""
    if _api(provider) not in _OPENAI_APIS:
        return ""
    base = native_base(provider)
    if base and _host(base) == _GOOGLE_HOST and not base.endswith("/openai"):
        base += "/openai"
    return base


def _key(provider: str) -> str:
    """OpenProgram's API key for the provider; ``""`` for a local one that
    takes none. A sign-in token never goes out on these APIs."""
    from openprogram.models.auth.resolver import resolve_store_api_key_sync
    key = resolve_store_api_key_sync(provider) or ""
    if key:
        return key
    from openprogram.models.providers.catalog.local import is_local_provider
    if is_local_provider(provider):
        return ""
    raise GatewayError(400, "invalid_request",
                       f"OpenProgram holds no API key for {provider}: only an API key is sent on this API")


def key_mark(key: str) -> str:
    """A short mark of the key a video was started with (magpie ``keyMark``):
    the vendor keeps a video for the key that started it."""
    return "k" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10] if key else "0"


async def _send(method: str, url: str, *, headers: dict[str, str], json_body: Any = None,
                data: Optional[dict[str, str]] = None, files: Optional[list[tuple]] = None,
                params: Optional[dict[str, str]] = None, timeout: float = RETRIEVE_SECONDS) -> tuple[int, bytes, str]:
    """One call to a vendor: ``(status, body, content type)``."""
    import httpx

    from openprogram.host.security.safe_http import safe_async_client
    from openprogram.host.security.url_policy import normalize_origin
    async with safe_async_client("provider.configured_api", configured_origin=normalize_origin(url),
                                 timeout=httpx.Timeout(timeout, connect=30.0), overall_timeout=timeout) as client:
        try:
            reply = await client.request(method, url, headers=headers, json=json_body, data=data, files=files,
                                         params=params)
        except httpx.TimeoutException as exc:
            raise GatewayError(504, "api_error", f"{_host(url)} didn't answer in {int(timeout)} s") from exc
        except httpx.HTTPError as exc:
            raise GatewayError(502, "api_error", f"{_host(url)} could not be reached: {exc}") from exc
    return reply.status_code, reply.content, reply.headers.get("content-type", "")


def _said(body: bytes) -> str:
    """What a vendor's error answer says, after a colon; ``""`` for nothing."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        text = (body or b"").decode("utf-8", "replace").strip()
        return f": {text[:300]}" if text else ""
    if isinstance(data, dict):
        error = data.get("error")
        message = error.get("message") if isinstance(error, dict) else error if isinstance(error, str) else None
        message = message or data.get("message") or data.get("detail")
        if isinstance(message, str) and message:
            return f": {message}"
    return ""


def vendor_error(provider: str, url: str, status: int, body: bytes) -> GatewayError:
    """A vendor's refusal as the gateway's error (magpie ``retrieveOpen``):
    its status and message; a refused credential is OpenProgram's, so it is
    no 401 that would send the client to its own sign-in."""
    from http import HTTPStatus
    try:
        reason = HTTPStatus(status).phrase
    except ValueError:
        reason = ""
    said = _said(body)
    if status in (401, 403):
        return GatewayError(502, "api_error", f"OpenProgram's credential for {provider} was refused{said}")
    hint = f" — {provider} may not serve this API" if status in (404, 405) else ""
    kind = {400: "invalid_request", 404: "not_found", 429: "rate_limit", 413: "invalid_request"}.get(status, "api_error")
    return GatewayError(status if 400 <= status < 600 else 502, kind,
                        f"{_host(url)}: {status} {reason}{said}{hint}".replace("  ", " "))


def _json(body: bytes, provider: str, what: str) -> dict[str, Any]:
    try:
        data = json.loads(body or b"null")
    except ValueError as exc:
        raise GatewayError(502, "api_error", f"{provider}'s answer isn't {what}: {exc}") from exc
    if not isinstance(data, dict):
        raise GatewayError(502, "api_error", f"{provider}'s answer isn't {what}")
    return data


def _record(provider: str, model_id: str, base: str, harness: str, input_tokens: int, output_tokens: int) -> None:
    """The call in the usage ledger, as the agent's."""
    try:
        from openprogram.models.providers.types import AssistantMessage, Model, Usage
        from openprogram.models.usage import usage_scope
        from openprogram.models.usage.context import current_usage_context
        from openprogram.models.usage.recorder import record_message
        model = Model(id=model_id, name=model_id, api="openai-completions", provider=provider, base_url=base or "")
        counts = Usage(input=max(int(input_tokens), 0), output=max(int(output_tokens), 0),
                       tokens_reported=bool(input_tokens or output_tokens))
        message = AssistantMessage(content=[], api=model.api, provider=provider, model=model_id, usage=counts,
                                   stop_reason="stop", timestamp=int(time.time() * 1000))
        cur_kind = current_usage_context().call_kind
        eff_kind = "batch" if cur_kind == "batch" else "harness"
        with usage_scope(call_kind=eff_kind, call_label=harness):
            record_message(model, message)
    except Exception:  # noqa: BLE001 - the ledger is best effort
        return


# Embeddings and rerank

def retrieved_tokens(body: bytes) -> int:
    """The tokens an answer says it counted (magpie ``retrievedTokens``):
    OpenAI's prompt_tokens, Jina's and Voyage's total_tokens, or Cohere's
    billed input tokens."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return 0
    if not isinstance(data, dict):
        return 0
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    billed = ((data.get("meta") or {}).get("billed_units") or {}) if isinstance(data.get("meta"), dict) else {}
    for value in (usage.get("prompt_tokens"), usage.get("input_tokens"), usage.get("total_tokens"),
                  billed.get("input_tokens") if isinstance(billed, dict) else None):
        if isinstance(value, int) and value > 0:
            return value
    return 0


async def retrieve(body: Any, kind: str, *, harness: str) -> tuple[int, bytes]:
    """``POST /v1/embeddings`` or ``/v1/rerank`` (``kind``): the body to the
    model's provider as the client sent it, the model id the provider's own,
    and the provider's answer as it said it (magpie ``retrieve``)."""
    if not isinstance(body, dict):
        raise GatewayError(400, "invalid_request", "the body isn't a JSON object")
    path, _ = RETRIEVAL[kind]
    provider, model_id = resolve(body.get("model"), kind, "embed with" if kind == "embedding" else "rerank with")
    base = openai_base(provider)
    if not base:
        raise GatewayError(400, "invalid_request", f"{provider} has no OpenAI-style API for /v1{path}")
    key = _key(provider)
    url = base + path
    status, answer, _ = await _send("POST", url, headers=_bearer(key), json_body={**body, "model": model_id},
                                    timeout=RETRIEVE_SECONDS)
    if status >= 400:
        raise vendor_error(provider, url, status, answer)
    _record(provider, model_id, base, harness, retrieved_tokens(answer), 0)
    return status, answer


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"} if key else {}


# Images

def _via(provider: str, model_id: str, row: dict[str, Any]) -> str:
    """Where a model is best asked to draw at a provider (magpie ``viaFor``):
    ``gemini`` (Google's own generateContent), ``images`` or ``chat``."""
    base = native_base(provider)
    if _host(base) == _GOOGLE_HOST and "gemini" in model_id.lower():
        return "gemini"
    if _host(base) == "openrouter.ai":
        outputs = _outputs(row)
        if images_api(model_id) or ("image" in outputs and "text" not in outputs):
            return "images"
        return "chat"
    return "images" if images_api(model_id) else "chat"


def _points_away(via: str, status: int, message: str) -> bool:
    """A vendor turning a drawing away with words that send it to the other
    API (magpie ``pointsAway``)."""
    if status not in (400, 422):
        return False
    text = message.lower()
    return "images/generations" in text if via == "chat" else "chat/completions" in text


def picture_of(value: Any) -> Optional[dict[str, Any]]:
    """An image a request sends to work from: ``{"mime", "data"}`` of a data
    URL, ``{"url"}`` of a web address; an ``image_url`` object's as its URL's.
    ``None`` for anything else."""
    if isinstance(value, dict):
        value = value.get("image_url") if "image_url" in value else value.get("url")
        if isinstance(value, dict):
            value = value.get("url")
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("data:"):
        head, _, data = value.partition(",")
        if ";base64" not in head or not data:
            return None
        try:
            raw = base64.b64decode(data, validate=False)
        except ValueError:
            return None
        return {"mime": head[5:].split(";", 1)[0] or "image/png", "data": raw}
    if value.startswith(("http://", "https://")):
        return {"url": value}
    return None


def data_url(picture: dict[str, Any]) -> str:
    """A picture as the data URL (or web address) vendors take it by."""
    if picture.get("url"):
        return picture["url"]
    return f"data:{picture.get('mime') or 'image/png'};base64,{base64.b64encode(picture['data']).decode('ascii')}"


def pictures_of(body: dict[str, Any]) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """The images a JSON images request works from (``images``, ``image``)
    and its mask."""
    found: list[dict[str, Any]] = []
    for field in ("images", "image"):
        value = body.get(field)
        for item in value if isinstance(value, list) else [value] if value else []:
            picture = picture_of(item)
            if picture is None:
                raise GatewayError(400, "invalid_request",
                                   f"{field}: each image is a data URL or a web address, or an image_url object")
            found.append(picture)
    mask = picture_of(body.get("mask")) if body.get("mask") else None
    return found, mask


def _held(picture: dict[str, Any], vendor_name: str) -> dict[str, Any]:
    if picture.get("url"):
        raise GatewayError(400, "invalid_request",
                           f"{vendor_name} takes the image itself: send it as a file or a data URL, not a web address")
    return picture


_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}


def _picture(src: str) -> Optional[dict[str, str]]:
    """An image a vendor gave: ``{"b64_json", "mime_type"}`` of a data URL, or ``{"url"}``."""
    if not isinstance(src, str) or not src:
        return None
    if src.startswith("data:"):
        head, _, data = src.partition(",")
        if ";base64" not in head or not data:
            return None
        return {"b64_json": data, "mime_type": head[5:].split(";", 1)[0] or "image/png"}
    if src.startswith(("http://", "https://")):
        return {"url": src}
    return None


async def _draw_images(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
                       pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    if is_modelscope(provider):
        return await _draw_modelscope(provider, model_id, body, key, n, pictures, mask)
    base = openai_base(provider)
    request = {k: v for k, v in body.items() if k not in _DRAWING_READ}
    request.update({"model": model_id, "prompt": body["prompt"], "n": n})
    for field in ("size", "quality", "background", "output_format", "complexity"):
        if isinstance(body.get(field), str) and body[field]:
            request[field] = body[field]
    if "dall-e" in model_id.lower():
        # only dall-e gives a URL unless asked; gpt-image turns the field away
        request["response_format"] = "url" if body.get("response_format") == "url" else "b64_json"
    send: dict[str, Any] = {"json_body": request}
    url = base + "/images/generations"
    if pictures and vendor(provider) == "xai":
        # xAI's images API takes an edit as JSON, each image a data URL
        url = base + "/images/edits"
        request["images"] = [{"url": data_url(p), "type": "image_url"} for p in pictures]
    elif pictures:
        # OpenAI's edits take a form: the images as image (image[] for
        # several), the mask as mask (magpie ``drawImages``)
        url = base + "/images/edits"
        field = "image[]" if len(pictures) > 1 else "image"
        files = [(field, (f"image{i}{_EXTENSIONS.get(p['mime'], '')}", p["data"], p["mime"]))
                 for i, p in enumerate(_held(p, provider) for p in pictures)]
        if mask is not None:
            held = _held(mask, provider)
            files.append(("mask", (f"mask{_EXTENSIONS.get(held['mime'], '')}", held["data"], held["mime"])))
        send = {"data": {k: str(v) for k, v in request.items() if not isinstance(v, (dict, list))}, "files": files}
    status, answer, _ = await _send("POST", url, headers=_bearer(key), timeout=DRAW_SECONDS, **send)
    if status >= 400:
        raise vendor_error(provider, url, status, answer)
    return _images_answer(provider, answer)


def _images_answer(provider: str, answer: bytes) -> dict[str, Any]:
    """The images of an OpenAI-shaped images API's answer (magpie ``readImagesAnswer``)."""
    data = _json(answer, provider, "an images API's")
    out: dict[str, Any] = {"images": [], "text": "", "revised": "", "input": 0, "output": 0}
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        if item.get("b64_json"):
            out["images"].append({"b64_json": item["b64_json"],
                                  "mime_type": item.get("mime_type") or item.get("media_type") or "image/png"})
        elif item.get("url"):
            out["images"].append({"url": item["url"]})
        if item.get("revised_prompt"):
            out["revised"] = item["revised_prompt"]
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    out["input"] = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out["output"] = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    return out


def _draw_prompt(body: dict[str, Any]) -> str:
    """The prompt a chat model is asked to draw (magpie ``drawPrompt``)."""
    prompt = str(body["prompt"])
    if body.get("background") == "transparent":
        prompt += " Transparent background."
    return prompt


async def _draw_chat(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
                     pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    url = openai_base(provider) + "/chat/completions"
    content: list[dict[str, Any]] = [{"type": "text", "text": _draw_prompt(body)}]
    content += [{"type": "image_url", "image_url": {"url": data_url(p)}} for p in pictures]
    if mask is not None:
        content += [{"type": "text", "text": "The next image is the mask: change only where it is transparent."},
                    {"type": "image_url", "image_url": {"url": data_url(mask)}}]
    request = {"model": model_id, "stream": False, "modalities": ["image", "text"],
               "messages": [{"role": "user", "content": content}]}
    out: dict[str, Any] = {"images": [], "text": "", "revised": "", "input": 0, "output": 0}
    for _ in range(n):
        status, answer, _ = await _send("POST", url, headers=_bearer(key), json_body=request, timeout=DRAW_SECONDS)
        if status >= 400:
            raise vendor_error(provider, url, status, answer)
        data = _json(answer, provider, "chat completions'")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        out["input"] += int(usage.get("prompt_tokens") or 0)
        out["output"] += int(usage.get("completion_tokens") or 0)
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            continue
        message = choices[0].get("message") or {}
        sources = [(im.get("image_url") or {}).get("url") for im in message.get("images") or []
                   if isinstance(im, dict) and isinstance(im.get("image_url"), dict)]
        for part in message.get("multi_mod_content") or []:
            inline = (part or {}).get("inline_data") or {}
            if inline.get("data"):
                sources.append(f"data:{inline.get('mime_type') or 'image/png'};base64,{inline['data']}")
        content = message.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                text += str(part.get("text") or "")
                image = part.get("image_url")
                sources.append(image.get("url") if isinstance(image, dict) else image)
        if not [s for s in sources if s]:
            # a model that puts the image in its text, as markdown
            sources = ["data:image/" + piece.split(")", 1)[0] for piece in text.split("(data:image/")[1:]
                       if ")" in piece]
        out["text"] = (out["text"] + " " + text.strip()).strip()
        out["images"].extend(p for p in (_picture(s) for s in sources if s) if p)
    return out


async def _draw_gemini(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
                       pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    base = native_base(provider).removesuffix("/openai")
    url = f"{base}/models/{model_id.removeprefix('models/')}:generateContent"
    parts: list[dict[str, Any]] = [{"text": _draw_prompt(body)}]
    for picture in pictures + ([mask] if mask is not None else []):
        held = _held(picture, "Gemini")
        parts.append({"inlineData": {"mimeType": held["mime"], "data": base64.b64encode(held["data"]).decode("ascii")}})
    request = {"contents": [{"role": "user", "parts": parts}],
               "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    out: dict[str, Any] = {"images": [], "text": "", "revised": "", "input": 0, "output": 0}
    for _ in range(n):
        status, answer, _ = await _send("POST", url, headers={"x-goog-api-key": key}, json_body=request,
                                        timeout=DRAW_SECONDS)
        if status >= 400:
            raise vendor_error(provider, url, status, answer)
        data = _json(answer, provider, "Gemini's")
        usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
        out["input"] += int(usage.get("promptTokenCount") or 0)
        out["output"] += int(usage.get("candidatesTokenCount") or 0)
        for candidate in data.get("candidates") or []:
            for part in ((candidate or {}).get("content") or {}).get("parts") or []:
                if not isinstance(part, dict) or part.get("thought"):
                    continue
                inline = part.get("inlineData")
                if isinstance(inline, dict) and inline.get("data"):
                    out["images"].append({"b64_json": inline["data"], "mime_type": inline.get("mimeType") or "image/png"})
                elif part.get("text"):
                    out["text"] += part["text"]
    out["text"] = out["text"].strip()
    return out


# MiniMax's own image APIs (magpie draw_minimax.go)

def _minimax_root(provider: str) -> str:
    """The MiniMax key's host, whichever of its APIs the provider speaks (magpie ``minimaxHost``)."""
    parsed = urlparse(native_base(provider))
    return f"{parsed.scheme}://{parsed.netloc}"


def minimax_h3_image(model_id: str) -> bool:
    """One of MiniMax's H3 image models, which draw on an OpenAI-shaped
    images API of their own (magpie ``minimaxH3Image``)."""
    return model_id.lower() in ("minimax-h3-image", "minimax-h3-image-highspeed")


def _ratio_within(ratio: str) -> bool:
    """An X:Y H3-Image takes: 1 to 300 each, within 1:3 and 3:1 (magpie ``ratioWithin``)."""
    a, _, b = ratio.partition(":")
    try:
        x, y = int(a), int(b)
    except ValueError:
        return False
    return 1 <= x <= 300 and 1 <= y <= 300 and x <= 3 * y and y <= 3 * x


def minimax_h3_size(request: dict[str, Any], size: Any) -> None:
    """An images API size put into ``request`` as H3-Image takes it (magpie
    ``minimaxH3Size``): a WIDTHxHEIGHT of 655,360 to 20,000,000 pixels within
    1:3 and 3:1 as it is; else a tier (1K, 2K, 4K) as the tier, a ratio as
    the ratio, and a pixel size it can't draw as its ratio and the tier
    nearest it. Nothing asked is the vendor's own: auto at 4K."""
    size = str(size or "").strip().lower()
    if size in ("", "auto"):
        return
    if size in ("1k", "2k", "4k"):
        request["area"] = size.upper()
        return
    if ":" in size:
        if _ratio_within(size):
            request["aspect_ratio"] = size
        return
    w, sep, h = size.partition("x")
    try:
        x, y = int(w.strip()), int(h.strip())
    except ValueError:
        return
    if not sep or x <= 0 or y <= 0:
        return
    area = x * y
    if 655360 <= area <= 20000000 and x <= 3 * y and y <= 3 * x:
        request["size"] = f"{x}x{y}"
        return
    if x > 3 * y:
        request["aspect_ratio"] = "3:1"
    elif y > 3 * x:
        request["aspect_ratio"] = "1:3"
    else:
        g = math.gcd(x, y)
        request["aspect_ratio"] = f"{x // g}:{y // g}"
    request["area"] = "1K" if area <= 1024 * 1024 else "2K" if area <= 2048 * 2048 else "4K"


def _tier(body: dict[str, Any]) -> str:
    """The resolution a request asks (1K, 2K, 4K), ``""`` for the model's own."""
    value = str(body.get("resolution") or "").strip().upper()
    return value if value in ("1K", "2K", "4K") else ""


def minimax_h3_body(model_id: str, body: dict[str, Any], n: int, pictures: list[dict[str, Any]],
                    mask: Optional[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """A request as H3-Image's images API takes it, and the path it is
    asked at (magpie ``minimaxH3Body``): the images of an edit as
    ``images[].image_url``, no mask, no markup layer."""
    if mask is not None:
        raise GatewayError(400, "invalid_request", "MiniMax-H3-Image takes no mask: say in the prompt what to change")
    if body.get("markup"):
        raise GatewayError(400, "invalid_request",
                           "MiniMax-H3-Image takes no markup layer: say in the prompt what to change")
    if len(pictures) > 16:
        raise GatewayError(400, "invalid_request", "MiniMax-H3-Image takes at most 16 reference images")
    request: dict[str, Any] = {"model": model_id, "prompt": body["prompt"], "n": min(max(n, 1), 10)}
    minimax_h3_size(request, body.get("size"))
    if _tier(body) and "size" not in request:
        request["area"] = _tier(body)
    fmt = str(body.get("output_format") or "").lower()
    if fmt in ("png", "jpeg", "jpg", "webp"):
        request["output_format"] = fmt
    if not pictures:
        return request, "/v1/images/generations"
    request["images"] = [{"image_url": data_url(p)} for p in pictures]
    return request, "/v1/images/edits"


def minimax_shape(model_id: str, size: Any) -> dict[str, Any]:
    """The size field as image_generation takes it (magpie ``minimaxShape``):
    a ratio it lists (by the ratio, or the size it draws for one), else for
    image-01 a WIDTHxHEIGHT it can draw (512 to 2048, each a multiple of 8),
    else the nearest of its ratios; ``{}`` for none asked, the vendor's 1:1."""
    from .videos import aspect_among
    size = str(size or "").strip().lower()
    if size in ("", "auto"):
        return {}
    ratios = []
    for ratio, drawn in MINIMAX_DRAW_RATIOS.items():
        if ratio == "21:9" and model_id != "image-01":
            continue
        if size in (ratio, drawn):
            return {"aspect_ratio": ratio}
        ratios.append(ratio)
    ratios.sort()
    w, sep, h = size.partition("x")
    if sep and model_id == "image-01":
        try:
            x, y = int(w), int(h)
        except ValueError:
            x = y = 0
        if all(512 <= v <= 2048 and v % 8 == 0 for v in (x, y)):
            return {"width": x, "height": y}
    found = aspect_among(size, tuple(ratios))
    return {"aspect_ratio": found} if found in ratios else {}


def minimax_draw_body(model_id: str, body: dict[str, Any], n: int, pictures: list[dict[str, Any]],
                      mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A request as image_generation takes it (magpie ``minimaxDrawBody``):
    the images as portraits it draws (``subject_reference``), MiniMax's own
    fields as the caller set them; a mask or markup layer refused before
    the vendor is asked."""
    if mask is not None:
        raise GatewayError(400, "invalid_request",
                           "MiniMax's image models take no mask: say in the prompt what to change")
    if body.get("markup"):
        raise GatewayError(400, "invalid_request",
                           "MiniMax's image models take no markup layer: say in the prompt what to change")
    request: dict[str, Any] = {"model": model_id, "prompt": body["prompt"], "n": max(n, 1),
                               "response_format": "base64"}
    request.update(minimax_shape(model_id, body.get("size")))
    if pictures:
        # a portrait the image is drawn of: MiniMax's only kind of reference
        request["subject_reference"] = [{"type": "character", "image_file": data_url(p)} for p in pictures]
    for field in ("seed", "prompt_optimizer", "aigc_watermark", "style"):
        if field in body:
            request[field] = body[field]
    return request


def minimax_draw_why(code: str, status: int) -> tuple[str, int]:
    """What a MiniMax error code means for a drawing, and the status it is
    answered with; ``""`` for one that says enough itself (magpie
    ``minimaxDrawWhy``). A refused key is OpenProgram's, so it is no 401."""
    if code in ("1004", "2049") or not code and status == 401:
        return ("MiniMax turned the API key away: it is wrong, or was deleted. "
                "Put a working key in the MiniMax provider"), 502
    if code == "1008" or not code and status == 402:
        return "the MiniMax account is out of balance: top it up on MiniMax's platform", 402
    if code == "1026":
        return "MiniMax refused the prompt as sensitive content: change what the image asks for", 400
    if code == "1002" or not code and status == 429:
        return "MiniMax was asked for images too often: try again shortly", 429
    if code == "2013":
        return "", 400
    return "", 0


_RATE_WORDS = re.compile(r"rate.?limit|too many|quota|usage limit|used up|exhausted", re.I)
_CREDIT_WORDS = re.compile(r"balance|credit|insufficient|arrears|payment", re.I)
_STATUS_KINDS = {400: "invalid_request", 402: "api_error", 404: "not_found", 429: "rate_limit"}


def _said_status(message: str) -> int:
    """The status a vendor's words in a 200 call for (magpie ``saidStatus``)."""
    if _RATE_WORDS.search(message):
        return 429
    if _CREDIT_WORDS.search(message):
        return 402
    return 502


def _sniff(raw: bytes) -> str:
    """An image's type by its first bytes."""
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"GIF8"):
        return "image/gif"
    return "image/png"


def read_minimax_drawing(url: str, answer: bytes) -> dict[str, Any]:
    """Every image of an image_generation answer (magpie
    ``readMiniMaxDrawing``): its ``base_resp`` says a failure in a 200, and
    an answer with no image says why, the vendor's words or that its safety
    check held them all back."""
    host = _host(url)
    try:
        data = json.loads(answer or b"null")
    except ValueError as exc:
        raise GatewayError(502, "api_error", f"{host}'s answer isn't MiniMax's: {exc}") from exc
    if not isinstance(data, dict):
        raise GatewayError(502, "api_error", f"{host}'s answer isn't MiniMax's")
    base = data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}
    said = str(base.get("status_msg") or "")
    code = base.get("status_code")
    if code not in (None, 0, "0"):
        code = str(code)
        message = f"{host}: MiniMax: {said}" + ("" if said.strip().endswith(f"({code})") else f" ({code})")
        why, status = minimax_draw_why(code, 0)
        if why:
            message = f"{why} — {message}"
        status = status or _said_status(said)
        raise GatewayError(status, _STATUS_KINDS.get(status, "api_error"), message)
    images: list[dict[str, Any]] = []
    found = data.get("data") if isinstance(data.get("data"), dict) else {}
    for encoded in found.get("image_base64") or []:
        if not isinstance(encoded, str) or not encoded.strip():
            continue
        try:
            raw = base64.b64decode(encoded.strip(), validate=False)
        except ValueError:
            continue
        if raw:
            images.append({"b64_json": encoded.strip(), "mime_type": _sniff(raw)})
    images += [{"url": u} for u in found.get("image_urls") or [] if isinstance(u, str) and u]
    if not images:
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        try:
            failed = int(str(metadata.get("failed_count") or 0).strip('"'))
        except ValueError:
            failed = 0
        if failed > 0:
            raise GatewayError(400, "invalid_request", f"{host} answered with no image: MiniMax held back {failed} "
                                                       "as sensitive content; change what the image asks for")
        raise GatewayError(502, "api_error", f"{host} answered with no image" + (f": {said[:300]}" if said else ""))
    return {"images": images, "text": "", "revised": "", "input": 0, "output": 0}


async def _draw_minimax(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
                        pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A MiniMax key's image model, drawn on MiniMax's own API (magpie ``drawMiniMax``)."""
    from .videos import minimax_said
    if minimax_h3_image(model_id):
        request, path = minimax_h3_body(model_id, body, n, pictures, mask)
        url = _minimax_root(provider) + path
        status, answer, _ = await _send("POST", url, headers=_bearer(key), json_body=request, timeout=DRAW_SECONDS)
        if status >= 400:
            raise vendor_error(provider, url, status, answer)
        return _images_answer(provider, answer)
    request = minimax_draw_body(model_id, body, n, pictures, mask)
    url = _minimax_root(provider) + "/v1/image_generation"
    status, answer, _ = await _send("POST", url, headers=_bearer(key), json_body=request, timeout=DRAW_SECONDS)
    if status >= 400:
        error = vendor_error(provider, url, status, answer)
        why, _ = minimax_draw_why(minimax_said(answer)[1], status)
        if why:
            error = GatewayError(error.status, error.kind, f"{why} — {error.message}")
        raise error
    return read_minimax_drawing(url, answer)


# ModelScope's own images API (magpie draw_modelscope.go)

#: One image task at a time per ModelScope key (magpie ``modelScopeQueues``),
#: by the event loop it runs on.
_MODELSCOPE_QUEUES: dict[tuple[int, str, str], asyncio.Lock] = {}


def _modelscope_queue(provider: str, key: str) -> asyncio.Lock:
    slot = (id(asyncio.get_running_loop()), provider, key)
    lock = _MODELSCOPE_QUEUES.get(slot)
    if lock is None:
        lock = _MODELSCOPE_QUEUES[slot] = asyncio.Lock()
    return lock


def _vendor_said(answer: bytes) -> str:
    """What a vendor's answer says, ModelScope's ``errors.message`` first (magpie ``vendorMessage``)."""
    try:
        data = json.loads(answer or b"null")
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("errors"), dict):
        message = data["errors"].get("message")
        if isinstance(message, str) and message.strip():
            return f": {message.strip()[:300]}"
    return _said(answer)


def _modelscope_pictures(data: dict[str, Any]) -> list[dict[str, str]]:
    """Where ModelScope puts its images: ``output_images`` on a task,
    ``images[].url`` on a sync answer (magpie ``modelScopeResult``)."""
    out = [{"url": u} for u in data.get("output_images") or [] if isinstance(u, str) and u]
    out += [{"url": im["url"]} for im in data.get("images") or []
            if isinstance(im, dict) and isinstance(im.get("url"), str) and im["url"]]
    return out


async def _modelscope_task(provider: str, base: str, request: dict[str, Any], key: str) -> list[dict[str, str]]:
    """One image drawn (magpie ``modelScopeTask``): the task started, asked
    again after a short wait while ModelScope is busy, then asked after
    until it is drawn or fails."""
    url = base + "/images/generations"
    for i in range(len(MODELSCOPE_BUSY) + 1):
        status, answer, _ = await _send("POST", url, headers={**_bearer(key), "X-ModelScope-Async-Mode": "true"},
                                        json_body=request, timeout=DRAW_SECONDS)
        busy = status == 429 or status >= 400 and b"queue is full" in (answer or b"").lower()
        if not busy or i >= len(MODELSCOPE_BUSY):
            break
        await asyncio.sleep(MODELSCOPE_BUSY[i])
    if status >= 400:
        raise vendor_error(provider, url, status, answer)
    started = _json(answer, provider, "ModelScope's images API's")
    pictures = _modelscope_pictures(started)
    task = started.get("task_id")
    if pictures or not task:
        # a sync answer, or none to wait for
        if not pictures:
            raise GatewayError(502, "api_error", f"{provider} started no image task{_vendor_said(answer)}")
        return pictures
    asked = f"{base}/tasks/{quote(str(task), safe='')}"
    headers = {**_bearer(key), "X-ModelScope-Task-Type": "image_generation"}
    until = time.monotonic() + DRAW_SECONDS
    wait, busy = MODELSCOPE_POLL, 0
    while True:
        if time.monotonic() + wait > until:
            raise GatewayError(504, "api_error", f"{provider} didn't finish drawing in {int(DRAW_SECONDS)} s")
        await asyncio.sleep(wait)
        status, answer, _ = await _send("GET", asked, headers=headers, timeout=RETRIEVE_SECONDS)
        if status in (429, 503):
            # a busy answer to the status check hasn't failed the task
            wait = MODELSCOPE_BUSY[min(busy, len(MODELSCOPE_BUSY) - 1)]
            busy += 1
            continue
        if status >= 400:
            raise vendor_error(provider, asked, status, answer)
        wait, busy = MODELSCOPE_POLL, 0
        state = _json(answer, provider, "ModelScope's task answer")
        found = str(state.get("task_status") or "").upper()
        if found in ("SUCCEED", "SUCCEEDED", "SUCCESS"):
            pictures = _modelscope_pictures(state)
            if pictures:
                return pictures
            raise GatewayError(502, "api_error", f"{provider} finished the task with no image{_vendor_said(answer)}")
        if found in ("FAILED", "FAILURE", "CANCELED", "CANCELLED"):
            raise GatewayError(502, "api_error", f"{provider}'s image task failed{_vendor_said(answer)}")


async def _draw_modelscope(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
                           pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A ModelScope API-Inference provider's image model (magpie
    ``drawModelScope``): one image at a time, the images to work from by
    URL; some drawn before one fails is an answer."""
    request: dict[str, Any] = {"model": model_id, "prompt": body["prompt"]}
    size = body.get("size")
    if isinstance(size, str) and size and size != "auto":
        request["size"] = size
    if pictures:
        # its edit models take the images by URL
        request["image_url"] = [data_url(p) for p in pictures]
    base = native_base(provider)
    out: dict[str, Any] = {"images": [], "text": "", "revised": "", "input": 0, "output": 0}
    queue = _modelscope_queue(provider, key)
    for _ in range(max(n, 1)):
        try:
            async with queue:
                drawn = await _modelscope_task(provider, base, request, key)
        except GatewayError:
            if out["images"]:
                break
            raise
        out["images"].extend(drawn)
    return out


_DRAW_ON = {"images": _draw_images, "chat": _draw_chat, "gemini": _draw_gemini}


async def _draw_on(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
                   pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Draws where the model is best asked, the other of the images API and
    chat completions asked when the provider doesn't serve the one tried or
    its refusal names the other."""
    row = next((m["row"] for m in media_models("image") if m["provider"] == provider and m["model"] == model_id), {})
    via = _via(provider, model_id, row)
    try:
        return await _DRAW_ON[via](provider, model_id, body, key, n, pictures, mask)
    except GatewayError as error:
        # not served there, or the vendor named the other API: asked there
        unserved = error.status in (404, 405) and not (via == "images" and _host(native_base(provider)) == "openrouter.ai")
        if via == "gemini" or not (unserved or _points_away(via, error.status, error.message)):
            raise
        other = "images" if via == "chat" else "chat"
        try:
            return await _DRAW_ON[other](provider, model_id, body, key, n, pictures, mask)
        except GatewayError:
            if _points_away(via, error.status, error.message):
                raise
            raise error from None


async def draw(body: Any, *, harness: str, pictures: Optional[list[dict[str, Any]]] = None,
               mask: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """``POST /v1/images/generations`` and ``/v1/images/edits`` (magpie
    ``images``): the images in OpenAI's shape, ``{"created", "model",
    "data", "usage"}``, and what a chat model said besides as ``text``.
    ``pictures`` and ``mask`` are a form's uploads; a JSON body's are read
    from it."""
    if not isinstance(body, dict):
        raise GatewayError(400, "invalid_request", "the body isn't a JSON object")
    if not isinstance(body.get("prompt"), str) or not body["prompt"].strip():
        raise GatewayError(400, "invalid_request", "prompt is required")
    if not body.get("model"):
        raise GatewayError(400, "invalid_request",
                           "no model to draw with: name one, as /v1/models?kind=image lists them")
    try:
        n = int(body.get("n") or 1)
    except (TypeError, ValueError):
        raise GatewayError(400, "invalid_request", "n is the number of images, 1 to 4") from None
    if not 1 <= n <= MAX_DRAWINGS:
        raise GatewayError(400, "invalid_request", f"n is the number of images, 1 to {MAX_DRAWINGS}")
    if pictures is None:
        pictures, mask = pictures_of(body)
    provider, model_id = resolve(body["model"], "image", "draw with")
    minimax = draws_minimax(provider, model_id)
    if not minimax and not openai_base(provider):
        raise GatewayError(400, "invalid_request",
                           f"{provider} can't draw: OpenProgram draws only through an OpenAI-compatible API")
    key = _key(provider)
    from . import dashscope
    if minimax:
        # MiniMax's image_generation, or its H3 images API (magpie viaFor)
        out = await _draw_minimax(provider, model_id, body, key, n, pictures, mask)
    elif dashscope.draws(provider, model_id):
        out = await dashscope.draw(provider, model_id, body, key, n, pictures, mask)
    else:
        out = await _draw_on(provider, model_id, body, key, n, pictures, mask)
    _record(provider, model_id, openai_base(provider) or native_base(provider), harness, out["input"], out["output"])
    if not out["images"]:
        said = f": {out['text']}" if out["text"] else ""
        raise GatewayError(502, "api_error", f"{model_id} drew nothing{said}")
    data = []
    for image in out["images"]:
        entry = dict(image)
        if out["revised"]:
            entry["revised_prompt"] = out["revised"]
        data.append(entry)
    reply: dict[str, Any] = {"created": int(time.time()), "model": f"{provider}/{model_id}", "data": data,
                             "usage": {"input_tokens": out["input"], "output_tokens": out["output"],
                                       "total_tokens": out["input"] + out["output"]}}
    if out["text"]:
        reply["text"] = out["text"]
    return reply
