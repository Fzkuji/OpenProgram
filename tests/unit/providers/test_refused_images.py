"""An image its provider would refuse, whichever way it came to a request
(``openprogram/models/providers/shared/refused_images.py``)."""
from __future__ import annotations

import asyncio
import base64
import gc
import io
import threading

import pytest
from PIL import Image

from openprogram.models.providers.shared import google, heic_images, image_scaling, refused_images
from openprogram.models.providers.shared.list_values import CHECK_ENV
from openprogram.models.providers.streaming import stream as streaming
from openprogram.models.providers.types import (
    AssistantMessage, Context, EventDone, ImageContent, Model, TextContent, Usage, UserMessage,
)
from openprogram.runtime.context import request_history


@pytest.fixture(autouse=True)
def _nothing_kept():
    request_history.forget()
    yield
    request_history.forget()


def _model(api="openai-completions", input=("text", "image")) -> Model:
    return Model(id="m", name="m", api=api, provider="openai", base_url="http://localhost", input=list(input))


def _image(size, format="PNG") -> ImageContent:
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 40)).save(out, format)
    return ImageContent(data=base64.b64encode(out.getvalue()).decode(), mime_type=f"image/{format.lower()}",
                        cache_control={"type": "ephemeral"})


def _context(*blocks) -> Context:
    return Context(messages=[UserMessage(content="before", timestamp=0),
                             UserMessage(content=[TextContent(text="look"), *blocks], timestamp=0)])


def _checked(context, model=None) -> Context:
    return asyncio.run(refused_images.without_refused_images(context, model or _model()))


def _shown(block) -> tuple[str, tuple[int, int]]:
    return block.mime_type, Image.open(io.BytesIO(base64.b64decode(block.data))).size


@pytest.mark.parametrize("simple", [True, False])
def test_every_request_to_a_provider_passes_here(monkeypatch, simple):
    """The gateway, an application and a conversation all end in ``stream`` or ``stream_simple``."""
    seen = []

    class Provider:
        async def stream(self, model, context, options=None):
            seen.append(context)
            yield EventDone(reason="stop", message=AssistantMessage(
                content=[TextContent(text="ok")], api=model.api, provider=model.provider, model=model.id,
                usage=Usage(), stop_reason="stop", timestamp=0))

        stream_simple = stream

    monkeypatch.setattr(streaming, "get_api_provider", lambda _api: Provider())
    call = streaming.complete_simple if simple else streaming.complete
    asyncio.run(call(_model(), _context(_image((9000, 90)))))
    block = seen[0].messages[1].content[1]
    assert _shown(block) == ("image/png", (2576, 26))
    assert block.cache_control == {"type": "ephemeral"}


def test_an_image_the_provider_takes_goes_as_it_came(monkeypatch):
    monkeypatch.setattr(image_scaling, "fit", lambda *_: pytest.fail("converted"))
    context = _context(_image((7000, 100)), _image((300, 200), "JPEG"), ImageContent(data="QUJD", mime_type="image/png"))
    assert _checked(context) is context
    gif = _context(_image((30, 20), "GIF"))
    assert _checked(gif, _model("anthropic-messages")) is gif
    # A model without image input is sent none, so there is nothing to convert.
    large = _context(_image((9000, 90)))
    assert _checked(large, _model(input=("text",))) is large


def test_a_format_the_provider_does_not_take_is_converted():
    for api, block in (("google-generative-ai", _image((30, 20), "GIF")), ("anthropic-messages", _image((30, 20), "TIFF"))):
        sent = _checked(_context(block), _model(api))
        assert _shown(sent.messages[1].content[1]) == ("image/png", (30, 20))


def test_five_mebibytes_are_the_limit_only_where_they_are():
    out = io.BytesIO()
    Image.effect_noise((2400, 1800), 90).convert("RGB").save(out, "PNG")
    context = _context(ImageContent(data=base64.b64encode(out.getvalue()).decode(), mime_type="image/png"))
    assert _checked(context) is context
    block = _checked(context, _model("bedrock-converse-stream")).messages[1].content[1]
    assert len(block.data) <= 5 * 1024 * 1024


def test_the_same_image_is_converted_once_and_off_the_event_loop(monkeypatch):
    threads = []
    fit = image_scaling.fit
    monkeypatch.setattr(image_scaling, "fit", lambda raw: threads.append(threading.current_thread()) or fit(raw))
    block = _image((9000, 90))
    first, second = _checked(_context(block)), _checked(_context(block.model_copy()))
    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    assert first.messages == second.messages
    # What was sent is not refused, and the conversation still has the original.
    assert _checked(first) is first and _shown(block)[1] == (9000, 90)


def _counted(monkeypatch) -> list:
    """The bytes of every image that is converted from here on."""
    converted, fit = [], image_scaling.fit
    monkeypatch.setattr(image_scaling, "fit", lambda raw: converted.append(raw) or fit(raw))
    return converted


def test_one_converted_image_leaves_the_rest_of_the_history_as_it_was_sent(monkeypatch):
    """What is kept of a history is found by its message objects (``wire_history``)."""
    monkeypatch.delenv(CHECK_ENV, raising=False)
    model = _model("google-generative-ai")
    messages = [UserMessage(content=[TextContent(text="look"), _image((9000, 90))], timestamp=0)]
    for turn in range(40):
        messages += [AssistantMessage(content=[TextContent(text=f"answer {turn}")], api=model.api, provider="google",
                                      model="m", usage=Usage(), stop_reason="stop", timestamp=0),
                     UserMessage(content=f"question {turn}", timestamp=0)]
    turns, contents = [], google._contents
    monkeypatch.setattr(google, "_contents", lambda model, own: turns.append(len(own)) or contents(model, own))
    first = _checked(Context(messages=messages), model)
    sent = google.convert_messages(model, first)
    assert "inlineData" in sent[0]["parts"][1] and len(turns) == 41
    turns.clear()
    second = _checked(Context(messages=list(messages)), model)
    assert all(one is other for one, other in zip(first.messages, second.messages, strict=True))
    assert google.convert_messages(model, second) == sent and len(turns) == 1
    # The conversation is forgotten by the messages it is kept in, and with it what was sent.
    request_history.forget(messages)
    turns.clear()
    google.convert_messages(model, second)
    assert len(turns) == 41


def test_a_converted_message_lasts_as_long_as_the_one_it_was_made_from():
    context = _context(_image((9000, 90)))
    _checked(context)
    assert len(refused_images._messages) == 1 and len(refused_images.sent_for(context.messages[1])) == 1
    del context
    gc.collect()
    assert not refused_images._messages


def test_every_image_of_a_request_is_converted_once_however_many_and_large(monkeypatch):
    """A gateway client sends the conversation anew, so each request has messages of its own."""
    converted = _counted(monkeypatch)
    monkeypatch.setattr(refused_images, "MAX_BYTES", 1000)
    blocks = [_image((8001 + at, 20)) for at in range(30)]
    for _ in range(3):
        sent = _checked(_context(*(block.model_copy() for block in blocks)))
        assert [_shown(block)[1][0] for block in sent.messages[1].content[1:]] == [2576] * 30
    assert len(converted) == 30
    # Those of another request go first once the bound is passed.
    _checked(_context(_image((9000, 90))))
    assert len(refused_images._images) < 30


def test_requests_at_once_wait_for_one_conversion(monkeypatch):
    converted, fit, waiting = [], image_scaling.fit, threading.Semaphore(0)

    class Waited(refused_images.Future):
        def result(self, timeout=None):
            waiting.release()
            return super().result(timeout)

    def slow(raw):
        # Done only when the three other requests wait for it.
        converted.append(raw)
        assert all(waiting.acquire(timeout=30) for _ in range(3))
        return fit(raw)

    monkeypatch.setattr(refused_images, "Future", Waited)
    monkeypatch.setattr(image_scaling, "fit", slow)
    context = _context(_image((9000, 90)))

    async def at_once():
        return await asyncio.gather(*(refused_images.without_refused_images(context, _model()) for _ in range(4)))

    first, *others = [sent.messages[1] for sent in asyncio.run(at_once())]
    assert len(converted) == 1 and all(other is first for other in others)


def test_a_conversion_that_breaks_off_is_made_again(monkeypatch):
    fit = image_scaling.fit
    monkeypatch.setattr(image_scaling, "fit", lambda raw: (_ for _ in ()).throw(MemoryError()))
    context = _context(_image((9000, 90)))
    with pytest.raises(MemoryError):
        _checked(context)
    monkeypatch.setattr(image_scaling, "fit", fit)
    assert _shown(_checked(context).messages[1].content[1])[1] == (2576, 26)


def test_an_image_whose_base64_is_written_in_lines_is_as_any_other():
    out = io.BytesIO()
    Image.effect_noise((9000, 90), 90).save(out, "JPEG", comment=b"c" * 3000)
    for raw in (base64.b64decode(_image((9000, 90)).data), out.getvalue(),
                base64.b64decode(_image((300, 200), "TIFF").data)):
        block = ImageContent(data=base64.encodebytes(raw).decode(), mime_type="image/png")
        whole = block.model_copy(update={"data": base64.b64encode(raw).decode()})
        sent = _checked(_context(block)).messages[1].content[1]
        assert sent.type == "image" and sent == _checked(_context(whole)).messages[1].content[1]


def test_gemini_is_sent_a_heic_as_it_came(monkeypatch):
    monkeypatch.setattr(heic_images, "readable", lambda: False)
    head = b"ftypheic" + bytes(4) + b"mif1heic"
    raw = (len(head) + 4).to_bytes(4, "big") + head + bytes(200)
    context = _context(ImageContent(data=base64.b64encode(raw).decode(), mime_type="image/heic"))
    for api in ("google-generative-ai", "gemini-subscription"):
        assert _checked(context, _model(api)) is context
    # Google's sign-in serves Claude through the API of Gemini.
    claude = _model("gemini-subscription").model_copy(update={"id": "claude-opus-4-6"})
    for model in (_model("anthropic-messages"), _model(), claude):
        assert "only macOS can read" in _checked(context, model).messages[1].content[1].text


def test_one_that_cannot_be_converted_leaves_a_line_that_says_why():
    block = _image((9000, 90))
    cut = block.model_copy(update={"data": block.data[:200]})
    note = _checked(_context(cut)).messages[1].content[1]
    assert note.type == "text" and "image/png is not shown: the image data is damaged" in note.text
