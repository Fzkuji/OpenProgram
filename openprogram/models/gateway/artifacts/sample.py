"""An artifact page asking a model: ``sample``.

After yetone/magpie ``internal/gateway/artifacts_sample.go`` (``sampleCall``,
``sampleModel``, ``sampleTierOf``, ``sampleRequest``, ``sampleBlocksOK``,
``sampleImagesOK``, ``sampleQueue``, ``sampleKey``, ``sampleCached``,
``sampleKeep``, ``sampleJSONOK``, ``sampleRound``, ``sampleTryNext``,
``sampleCode``, ``sampleUsageLimit``) (MIT License, Copyright (c) yetone).

A page that declares ``sample`` sends its turns; they go, as a Messages
request, to a model enabled in OpenProgram through the gateway's own
Messages path (``messages.parse_request``, ``stream.UpstreamCall``,
``messages.stream_events``), its usage counted under ``artifacts``. The
answer streams back as NDJSON lines: ``{"text"}`` as it comes, then
``{"end"}``, or ``{"error"}``. A model that can't answer before its first
word (a dead key, a spent plan, a provider down) passes the call to the
next, three at most. Two calls of a page run at once and six wait; a page
asks at most 60 times a minute; an answer without tools is kept five
minutes (``cache.gcTime``, at most a day) for the same call.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import time
from collections import OrderedDict, deque
from typing import Any, AsyncIterator, Optional

from . import store

TEXT_MOST = 256 << 10
BODY_MOST = 48 << 20
TOKENS = 16000
IMAGES = 8
IMAGE_BYTES = 5 << 20
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
TOOLS = 32
TOOL_DESC = 1024
TOOL_SCHEMA = 4096
MOST = 60
RUNNING, WAITING = 2, 6
ROUND = 5 * 60.0
MODELS = 3
KEPT = 256
GC_USUAL, GC_MOST = 5 * 60.0, 24 * 3600.0

FRAMING = ("Your reply is shown on an interactive web page to the person using it. The conversation is what the page "
           "sent: an earlier assistant turn is the page's record of an earlier reply.")
FRAMING_JSON = (" A program reads your reply as JSON: reply with only the JSON value asked for, with no other text.")
FRAMING_TOOLS = (" The tools are the page's own functions. Call them when they help; your last message, after any "
                 "tool use, is the answer.")

_QUICK = re.compile(r"(?i)haiku|flash|(^|[-_/ .:])(mini|nano|lite|small|fast|instant)($|[-_/ .:])")
_COMPLEX = re.compile(r"(?i)opus|(^|[-_/ .:])pro($|[-_/ .:])|(^|[-_/ .:])max($|[-_/ .:])|ultra")
_BALANCED = re.compile(r"(?i)sonnet")
_CLAUDE = re.compile(r"(?i)claude")
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_RANK = {"quick": 0, "default": 1, "complex": 2}


class SampleError(Exception):
    """A call refused: the page's ``code`` and the HTTP status."""

    def __init__(self, status: int, code: str, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.reason = status, code, message, reason

    def body(self) -> dict[str, Any]:
        out = {"code": self.code, "message": self.message}
        if self.reason:
            out["reason"] = self.reason
        return out


def tier_of(name: str) -> str:
    """The tier a model counts as by its name (magpie ``sampleTierOf``)."""
    if _QUICK.search(name):
        return "quick"
    if _COMPLEX.search(name):
        return "complex"
    return "default"


def _models() -> list[dict[str, Any]]:
    from ..conversion import enabled_model_refs
    try:
        return enabled_model_refs()
    except Exception:  # noqa: BLE001 - no catalog: no model
        return []


def _sees(row: dict[str, Any]) -> bool:
    return bool(row.get("vision")) or "image" in (row.get("input") or [])


def pick(rows: list[dict[str, Any]], c: dict[str, Any], images: bool, tried: set[str]) -> tuple[str, str, str]:
    """``(model, tier, named)`` a round goes to (magpie ``sampleModel``):
    the model the call names while it is enabled, else the tier's by its
    name, Claude's first; ``("", "", "")`` when none can."""
    ok = [r for r in rows if (not images or _sees(r)) and r["id"] not in tried
          and "\x00provider:" + str(r.get("provider") or "") not in tried]
    if not ok:
        return "", "", ""
    want = c.get("modelTier") or "default"
    if want == "inherit":
        want = "default"
    named = str(c.get("model") or "")
    if named:
        for r in ok:
            model_id = r["id"].split("/", 1)[-1]
            if named in (r["id"], model_id) or r["id"].endswith("/" + named):
                t = tier_of(r["id"])
                return r["id"], want if _RANK.get(want, 1) > _RANK[t] else t, named
    best, chosen = -1, ok[0]
    for r in ok:
        name = r["id"] + " " + str(r.get("name") or "")
        score = 8
        if tier_of(name) == want:
            score += 2
            if want == "default" and _BALANCED.search(name):
                score += 2
        if _CLAUDE.search(name):
            score += 1
        if score > best:
            best, chosen = score, r
    return chosen["id"], tier_of(chosen["id"] + " " + str(chosen.get("name") or "")), ""


def _blocks_ok(role: str, blocks: list[Any]) -> None:
    for b in blocks:
        kind = b.get("type") if isinstance(b, dict) else None
        if role == "assistant":
            ok = kind in ("text", "thinking", "redacted_thinking", "tool_use")
        else:
            ok = kind == "text" or kind == "tool_result" and (b.get("content") is None or isinstance(b["content"], str))
        if not ok:
            raise SampleError(400, "invalid_request", f"a {role} turn holds no {json.dumps(kind)} block")


def images_ok(images: list[Any]) -> None:
    """The images are of the types a call takes and small enough (magpie ``sampleImagesOK``)."""
    if len(images) > IMAGES:
        raise SampleError(400, "image_rejected", f"a call carries at most {IMAGES} images")
    for i, im in enumerate(images):
        if not isinstance(im, dict) or im.get("type") not in IMAGE_TYPES:
            kind = im.get("type") if isinstance(im, dict) else None
            raise SampleError(400, "image_rejected", f"image {i} is {json.dumps(kind)}; an image is JPEG, PNG, WebP "
                                                     "or GIF")
        try:
            raw = base64.b64decode(str(im.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            raw = b""
        if not raw:
            raise SampleError(400, "image_rejected", f"image {i} isn't one")
        if len(raw) > IMAGE_BYTES:
            raise SampleError(400, "image_rejected", f"image {i} is over {IMAGE_BYTES >> 20} MiB once downsized")


def request_of(c: dict[str, Any], model: str) -> dict[str, Any]:
    """The Messages request a round is (magpie ``sampleRequest``)."""
    turns = c.get("messages")
    if not isinstance(turns, list) or not turns:
        raise SampleError(400, "invalid_request", "the input is empty")
    if not all(isinstance(t, dict) for t in turns) or turns[0].get("role") != "user" or turns[-1].get("role") != "user":
        raise SampleError(400, "invalid_request", "the turns start and end on a user turn")
    text_bytes, msgs, last_text = 0, [], -1
    for i, t in enumerate(turns):
        role, content = t.get("role"), t.get("content")
        if role not in ("user", "assistant"):
            raise SampleError(400, "invalid_request", f"turn {i}'s role is {json.dumps(role)}: a turn is user or "
                                                      "assistant")
        said = ""
        if isinstance(content, str):
            if not content.strip():
                raise SampleError(400, "invalid_request", f"turn {i} is empty")
            text_bytes += len(content.encode())
            said, blocks = content, [{"type": "text", "text": content}]
        elif isinstance(content, list) and content:
            _blocks_ok(role, content)
            blocks = list(content)
        else:
            raise SampleError(400, "invalid_request", f"turn {i}'s content is a string")
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] = msgs[-1]["content"] + blocks
        else:
            msgs.append({"role": role, "content": blocks})
        if said and role == "user":
            last_text = len(msgs) - 1
    if text_bytes > TEXT_MOST:
        raise SampleError(413, "prompt_too_large", f"the input is {text_bytes >> 10} KiB of text; a call takes at most "
                                                   f"{TEXT_MOST >> 10} KiB")
    images = c.get("images") or []
    if images:
        if last_text < 0:
            raise SampleError(400, "invalid_request", "images go with a user turn the page wrote")
        msgs[last_text]["content"] = [{"type": "image", "source": {"type": "base64", "media_type": im["type"],
                                                                    "data": im["data"]}} for im in images] + \
            msgs[last_text]["content"]
    system = FRAMING + (FRAMING_JSON if c.get("json") else "")
    req: dict[str, Any] = {"model": model, "max_tokens": TOKENS, "stream": True, "messages": msgs}
    tools = c.get("tools") or []
    if tools:
        system += FRAMING_TOOLS
        names: set[str] = set()
        out = []
        for i, t in enumerate(tools):
            name = t.get("name") if isinstance(t, dict) else None
            if not isinstance(name, str) or not _TOOL_NAME.match(name) or name in names:
                raise SampleError(400, "invalid_request", f"tools[{i}]'s name is 1-128 of A-Z a-z 0-9 _ -, unique in "
                                                          "the list")
            names.add(name)
            desc = t.get("description")
            if not isinstance(desc, str) or not desc.strip() or len(desc.encode()) > TOOL_DESC:
                raise SampleError(400, "invalid_request", f"tools[{i}] ({name}) needs a description of at most 1 KB")
            schema = t.get("inputSchema")
            if schema is None:
                schema = {"type": "object", "properties": {}}
            elif not isinstance(schema, dict) or schema.get("type") != "object" or len(json.dumps(schema)) > TOOL_SCHEMA:
                raise SampleError(400, "invalid_request", f"tools[{i}] ({name})'s inputSchema is a JSON Schema of type "
                                                          "object, at most 4 KB")
            out.append({"name": name, "description": desc, "input_schema": schema})
        req["tools"] = out
        if c.get("last"):
            req["tool_choice"] = {"type": "none"}
    req["system"] = system
    if c.get("effort") in ("low", "medium", "high"):
        req["output_config"] = {"effort": c["effort"]}
    return req


# The queue, the limit and the kept answers

class _Slots:
    def __init__(self) -> None:
        self.running = 0
        self.waiting: deque[asyncio.Future] = deque()


_slots: dict[str, _Slots] = {}
_calls: dict[str, deque[float]] = {}


async def enter(ident: str):
    """A turn of artifact ``ident``'s calls, or None when too many wait
    (magpie ``sampleQueue.enter``); the function that ends it."""
    s = _slots.setdefault(ident, _Slots())

    def release() -> None:
        while s.waiting:
            nxt = s.waiting.popleft()
            if not nxt.done():
                nxt.set_result(True)
                return
        s.running -= 1
        if s.running <= 0 and not s.waiting:
            _slots.pop(ident, None)
    if s.running < RUNNING:
        s.running += 1
        return release
    if len(s.waiting) >= WAITING:
        return None
    turn = asyncio.get_running_loop().create_future()
    s.waiting.append(turn)
    try:
        await turn
    except asyncio.CancelledError:
        if turn.done() and not turn.cancelled():
            release()  # given the turn as it left: pass it on
        else:
            try:
                s.waiting.remove(turn)
            except ValueError:
                pass
        raise
    return release


def allow(ident: str, now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    calls = _calls.setdefault(ident, deque())
    while calls and now - calls[0] >= 60:
        calls.popleft()
    if len(calls) >= MOST:
        return False
    calls.append(now)
    return True


_kept: "OrderedDict[str, dict[str, Any]]" = OrderedDict()


def key_of(ident: str, c: dict[str, Any]) -> str:
    raw = json.dumps([ident, bool(c.get("json")), c.get("messages"), c.get("modelTier") or "", c.get("model") or "",
                      c.get("effort") or "", c.get("images") or []], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def gc_of(c: dict[str, Any]) -> float:
    cache = c.get("cache") if isinstance(c.get("cache"), dict) else {}
    ms = cache.get("gcTime")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0:
        return min(ms / 1000.0, GC_MOST)
    return GC_USUAL


def cached(key: str, gc: float, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    now = time.time() if now is None else now
    found = _kept.get(key)
    if found is None or now - found["at"] > min(gc, found["gc"]):
        return None
    _kept.move_to_end(key)
    return found


def keep(key: str, answer: dict[str, Any]) -> None:
    _kept[key] = answer
    _kept.move_to_end(key)
    while len(_kept) > KEPT:
        _kept.popitem(last=False)


def json_ok(text: str) -> bool:
    """The reply is JSON, maybe in a fenced block (magpie ``sampleJSONOK``)."""
    s = text.strip()
    fenced = re.match(r"^```[A-Za-z]*\s*\n(.*)\n```$", s, re.DOTALL)
    if fenced:
        s = fenced.group(1).strip()
    try:
        json.loads(s)
    except ValueError:
        return False
    return True


def code_of(status: int, kind: str, message: str) -> str:
    """The page's code for a failed round (magpie ``sampleCode``)."""
    low = message.lower()
    if status == 429 or kind in ("rate_limit", "rate_limit_error"):
        return "rate_limited"
    if status == 413 or kind == "context_length" or any(
            w in low for w in ("prompt is too long", "context length", "context window", "too many tokens")):
        return "prompt_too_large"
    if status == 400 and "image" in low:
        return "image_rejected"
    if status == 400 and ("tool" in low or "schema" in low):
        return "invalid_request"
    return "upstream_error"


def usage_limit(message: str) -> bool:
    low = message.lower()
    return any(w in low for w in ("usage", "quota", "limit reached", "credit"))


def try_next(status: int, code: str) -> bool:
    if code in ("prompt_too_large", "image_rejected", "invalid_request") or status == 504:
        return False
    return status in (401, 402, 403, 404, 429) or status >= 500


def _failed(status: int, kind: str, message: str) -> SampleError:
    code = code_of(status, kind, message)
    return SampleError(status if status >= 400 else 502, code, message,
                       "usage_limit" if code == "rate_limited" and usage_limit(message) else "")


def _line(**what: Any) -> bytes:
    return json.dumps(what, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


async def _open(model_ref: str, body: dict[str, Any]):
    from .. import messages
    from ..conversion import resolve_model
    from ..stream import UpstreamCall
    model = resolve_model(model_ref)
    _, context, options, _ = messages.parse_request(body, model=model)
    return await asyncio.wait_for(UpstreamCall.open(model, context, options, harness="artifacts"), ROUND)


async def _events(call) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    from .. import messages
    async for chunk in messages.stream_events(call):
        text = chunk.decode("utf-8", "replace")
        name, data = "", ""
        for row in text.split("\n"):
            if row.startswith("event: "):
                name = row[7:]
            elif row.startswith("data: "):
                data += row[6:]
        try:
            yield name, json.loads(data) if data else {}
        except ValueError:
            continue


async def start(ident: str, v: store.Version, c: dict[str, Any]):
    """The call checked, its model's round opened: ``(lines, None)`` whose
    NDJSON lines stream the answer, else raises :class:`SampleError`
    (magpie ``artifactSample``)."""
    images = c.get("images") or []
    if not isinstance(images, list):
        raise SampleError(400, "image_rejected", "images is a list")
    if images:
        decl = (v.capabilities or {}).get("sample")
        if not (isinstance(decl, dict) and decl.get("images") is True):
            raise SampleError(403, "images_unavailable", "this version of the page doesn't declare "
                                                         "{sample: {images: true}}")
        images_ok(images)
    if c.get("modelTier") not in (None, "", "default", "complex", "quick", "inherit"):
        raise SampleError(400, "invalid_request", f"modelTier is default, complex or quick, not "
                                                  f"{json.dumps(c.get('modelTier'))}")
    if c.get("effort") not in ("low", "medium", "high"):
        c["effort"] = ""
    tools = c.get("tools") or []
    if not isinstance(tools, list) or len(tools) > TOOLS:
        raise SampleError(400, "invalid_request", f"a call offers at most {TOOLS} tools")
    cache = c.get("cache") if isinstance(c.get("cache"), dict) else {}
    caches = not tools and not cache.get("off")
    key = key_of(ident, c) if caches else ""
    if caches and not cache.get("refresh"):
        found = cached(key, gc_of(c))
        if found is not None:
            async def replay() -> AsyncIterator[bytes]:
                yield _line(text=found["text"])
                end = {"stop": "end_turn", "truncated": found["truncated"], "tier": found["tier"], "cached": True}
                if found["named"]:
                    end["model"] = found["named"]
                yield _line(end=end)
            return replay()
    rows = _models()
    tried: set[str] = set()
    model, tier, named = pick(rows, c, bool(images), tried)
    if not model:
        if images:
            raise SampleError(503, "images_unavailable", "none of the models enabled in OpenProgram takes images")
        raise SampleError(503, "sampling_disabled", "OpenProgram has no model to answer with: enable one in Settings → "
                                                    "Models first")
    body = request_of(c, model)
    if not allow(ident):
        raise SampleError(429, "rate_limited", f"a page asks at most {MOST} times a minute")
    release = await enter(ident)
    if release is None:
        raise SampleError(429, "rate_limited", f"{RUNNING} calls of this page are running and {WAITING} waiting")
    from ..conversion import GatewayError
    first: Optional[SampleError] = None
    tries = 0
    try:
        while True:
            try:
                call = await _open(model, body)
                break
            except asyncio.TimeoutError:
                failed = SampleError(504, "upstream_error", f"the model wrote nothing in {int(ROUND // 60)} minutes")
            except GatewayError as exc:
                failed = _failed(exc.status, exc.kind, exc.message)
            except Exception as exc:  # noqa: BLE001 - the provider's failure is the page's
                failed = SampleError(502, "upstream_error", str(exc) or type(exc).__name__)
            tried.add(model)
            tries += 1
            first = first or failed
            if failed.status in (401, 402, 403):
                provider = next((r.get("provider") for r in rows if r["id"] == model), "")
                tried.add("\x00provider:" + str(provider or ""))
            nxt = ""
            if try_next(failed.status, failed.code) and tries < MODELS:
                nxt, tier, named = pick(rows, c, bool(images), tried)
            if not nxt:
                raise first
            model, body = nxt, request_of(c, nxt)
    except BaseException:
        release()
        raise
    if named and _RANK.get(c.get("modelTier") or "", -1) > _RANK.get(tier, 1):
        tier = c["modelTier"]
    return _stream(call, release, tier, named, key if caches else "", c)


def _given(text: str, truncated: bool) -> dict[str, Any]:
    """The arguments of a call, which the page runs itself: what cannot be read is
    given as text, under a name no tool has, unless the reply was cut off."""
    from openprogram.models.providers.streams.tool_arguments import repaired_arguments

    read = repaired_arguments(text)
    if read is not None:
        return read
    return {} if truncated else {"_raw": text}


async def _stream(call, release, tier: str, named: str, key: str, c: dict[str, Any]) -> AsyncIterator[bytes]:
    """The round's text as it comes, then its end (magpie ``sampleRound``)."""
    blocks: dict[int, dict[str, Any]] = {}
    order: list[dict[str, Any]] = []
    said: list[str] = []
    stop, error = "", None
    deadline = time.monotonic() + ROUND
    events = _events(call).__aiter__()
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                stop = "max_tokens"
                break
            try:
                name, ev = await asyncio.wait_for(events.__anext__(), left)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                stop = "max_tokens"
                break
            index = ev.get("index") if isinstance(ev.get("index"), int) else -1
            if name == "content_block_start":
                b = {"start": ev.get("content_block") or {}, "text": [], "args": [], "sig": ""}
                blocks[index] = b
                order.append(b)
            elif name == "content_block_delta" and index in blocks:
                b, d = blocks[index], ev.get("delta") or {}
                kind = d.get("type")
                if kind == "text_delta" and d.get("text"):
                    b["text"].append(d["text"])
                    said.append(d["text"])
                    yield _line(text=d["text"])
                elif kind == "thinking_delta":
                    b["text"].append(d.get("thinking") or "")
                elif kind == "signature_delta":
                    b["sig"] += d.get("signature") or ""
                elif kind == "input_json_delta":
                    b["args"].append(d.get("partial_json") or "")
            elif name == "message_delta":
                stop = (ev.get("delta") or {}).get("stop_reason") or stop
            elif name == "error":
                e = ev.get("error") or {}
                message = str(e.get("message") or "the model failed")
                kind = str(e.get("type") or "")
                error = _failed(429 if kind == "rate_limit_error" else 502, kind, message)
                break
    finally:
        await events.aclose()
        release()
    if error is not None:
        yield _line(error=error.body())
        return
    truncated = stop == "max_tokens"
    content: list[dict[str, Any]] = []
    for b in order:
        kind = b["start"].get("type")
        if kind == "text" and b["text"]:
            content.append({"type": "text", "text": "".join(b["text"])})
        elif kind == "thinking":
            content.append({"type": "thinking", "thinking": "".join(b["text"]), "signature": b["sig"]})
        elif kind == "redacted_thinking":
            content.append(b["start"])
        elif kind == "tool_use":
            given = _given("".join(b["args"]), truncated)
            if not given and isinstance(b["start"].get("input"), dict):
                given = b["start"]["input"]
            content.append({"type": "tool_use", "id": b["start"].get("id"), "name": b["start"].get("name"),
                            "input": given})
    end: dict[str, Any] = {"stop": stop or "end_turn", "truncated": truncated, "tier": tier}
    if named:
        end["model"] = named
    if content:
        end["content"] = content
    yield _line(end=end)
    text = "".join(said)
    if key and stop != "refusal" and text.strip() and (not c.get("json") or not truncated and json_ok(text)):
        keep(key, {"text": text, "truncated": truncated, "tier": tier, "named": named, "at": time.time(),
                   "gc": gc_of(c)})


__all__ = ["BODY_MOST", "SampleError", "cached", "code_of", "images_ok", "json_ok", "keep", "key_of", "pick",
           "request_of", "start", "tier_of", "try_next"]
