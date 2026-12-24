"""``image_generate`` with ``image_paths``: a picture changed by a description.

The vendor is a stub at the gateway's ``media.draw``; no service is called.
"""
from __future__ import annotations

import asyncio
import base64

import pytest

import openprogram.programs.tools  # noqa: F401 - registers the tools
from openprogram.programs._host.runtime import get
from openprogram.programs.tools.web.image_generate.providers import connected

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1UAAAAASUVORK5CYII="
)


def invoke(**args):
    result = asyncio.run(get("image_generate").execute("call", args, None, None))
    return result, "\n".join(c.text for c in result.content if c.type == "text")


@pytest.fixture
def studio(tmp_path, monkeypatch):
    """Two connected image models, one that edits, and the requests sent."""
    import openprogram.host.sandbox as sandbox
    from openprogram.models.gateway import image_models, media
    monkeypatch.setattr(sandbox, "_process_policy_override", sandbox.SandboxPolicy(
        writable_roots=(str(tmp_path),), deny_read=(), deny_write=(), network=False))
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_provider_key", lambda _: None)
    monkeypatch.setattr(image_models, "image_models", lambda: [
        {"id": "acme/imagen-9", "name": "Imagen 9", "images": False},
        {"id": "openai/gpt-image-1", "name": "GPT Image 1", "images": False},
        {"id": "signed-in/gpt-image-1", "name": "GPT Image 1", "images": True}])
    monkeypatch.setattr(connected, "_has_key", lambda provider: provider != "signed-in")
    connected.forget()
    sent = []

    async def draw(body, *, harness, pictures=None, mask=None):
        sent.append({"body": body, "pictures": pictures, "mask": mask})
        return {"model": body["model"], "data": [{"b64_json": base64.b64encode(PNG).decode()}]}

    monkeypatch.setattr(media, "draw", draw)
    source = tmp_path / "cat.png"
    source.write_bytes(PNG)
    yield tmp_path, source, sent
    connected.forget()


def test_an_edit_sends_the_picture_and_saves_a_new_file(studio):
    folder, source, sent = studio
    result, text = invoke(prompt="Make the sky blue", image_paths=[str(source)], output_dir=str(folder / "out"))
    assert not result.is_error, text
    assert sent[0]["body"] == {"model": "openai/gpt-image-1", "prompt": "Make the sky blue", "n": 1,
                               "response_format": "b64_json"}
    assert sent[0]["pictures"][0]["mime"] == "image/png" and sent[0]["pictures"][0]["data"] == PNG
    saved = list((folder / "out").glob("*.png"))
    assert len(saved) == 1 and str(saved[0]) in text
    assert "edited 1 image with openai/gpt-image-1" in text
    assert source.read_bytes() == PNG


def test_a_mask_and_a_size_go_with_the_edit(studio):
    folder, source, sent = studio
    result, text = invoke(prompt="Add a hat", image_paths=[str(source)], mask_path=str(source), size="1024x1536",
                          output_dir=str(folder / "out"))
    assert not result.is_error, text
    assert sent[0]["mask"]["data"] == PNG and sent[0]["body"]["size"] == "1024x1536"


def test_an_edit_names_a_connected_provider_that_is_no_backend(studio, monkeypatch):
    folder, source, sent = studio
    connected.forget()
    from openprogram.models.gateway import image_models
    monkeypatch.setattr(image_models, "image_models", lambda: [
        {"id": "openai/gpt-image-1", "name": "GPT Image 1", "images": True},
        {"id": "openrouter/gemini-image", "name": "Gemini Image", "images": True}])
    result, text = invoke(prompt="Add a hat", image_paths=[str(source)], provider="openrouter",
                          output_dir=str(folder / "out"))
    assert not result.is_error, text
    assert sent[0]["body"]["model"] == "openrouter/gemini-image"


def test_a_connected_provider_also_draws_new_images(studio):
    folder, _, sent = studio
    result, text = invoke(prompt="A lighthouse", output_dir=str(folder / "out"))
    assert not result.is_error, text
    assert sent[0]["body"]["model"] == "acme/imagen-9" and sent[0]["pictures"] == []


def test_a_provider_without_an_editing_model_says_so(studio, monkeypatch):
    folder, source, sent = studio
    connected.forget()
    from openprogram.models.gateway import image_models
    monkeypatch.setattr(image_models, "image_models",
                        lambda: [{"id": "acme/imagen-9", "name": "Imagen 9", "images": False}])
    result, text = invoke(prompt="Add a hat", image_paths=[str(source)], output_dir=str(folder / "out"))
    assert result.is_error and "no connected provider has a model that edits images" in text
    assert not sent and not (folder / "out").exists()


def test_an_unknown_provider_of_an_edit_is_named_with_those_there_are(studio):
    folder, source, sent = studio
    result, text = invoke(prompt="Add a hat", image_paths=[str(source)], provider="unknown-controlled",
                          output_dir=str(folder / "out"))
    assert result.is_error and "'unknown-controlled'" in text and "openai/gpt-image-1" in text
    assert not sent and not (folder / "out").exists()


def test_a_service_that_fails_an_edit_is_a_failure_and_a_cancelled_one_is_cancelled(studio, monkeypatch):
    from openprogram.models.gateway import media
    folder, source, _ = studio
    ended = [RuntimeError("controlled service unavailable"), asyncio.CancelledError()]

    async def draw(*_args, **_kwargs):
        raise ended.pop(0)

    monkeypatch.setattr(media, "draw", draw)
    asked = {"prompt": "Add a hat", "image_paths": [str(source)], "output_dir": str(folder / "out")}
    result, text = invoke(**asked)
    assert result.is_error and "RuntimeError: controlled service unavailable" in text
    with pytest.raises(asyncio.CancelledError):
        invoke(**asked)
    assert not (folder / "out").exists()


def test_a_file_that_is_no_image_is_refused(studio):
    folder, _, sent = studio
    notes = folder / "notes.txt"
    notes.write_text("hello", encoding="utf-8")
    result, text = invoke(prompt="Add a hat", image_paths=[str(notes)], output_dir=str(folder / "out"))
    assert result.is_error and "is not a PNG" in text and not sent


def test_two_calls_in_one_second_keep_both_results(studio, monkeypatch):
    folder, source, _ = studio
    monkeypatch.setattr("time.strftime", lambda *_: "20260101_000000")
    for _ in range(2):
        result, text = invoke(prompt="Add a hat", image_paths=[str(source)], output_dir=str(folder / "out"))
        assert not result.is_error, text
    assert len(list((folder / "out").glob("*.png"))) == 2


def test_calls_whose_files_are_both_written_later_give_them_names_of_their_own(studio, monkeypatch):
    """An image given by its address is downloaded first, so neither call sees the other's file in the folder."""
    import importlib

    folder, source, _ = studio
    module, names = importlib.import_module("openprogram.programs.tools.web.image_generate.image_generate"), []
    monkeypatch.setattr("time.strftime", lambda *_: "20260101_000000")
    monkeypatch.setattr(module, "_save", lambda _image, out, stem, number: names.append(stem) or out / f"{stem}_{number}.png")
    for _ in range(2):
        invoke(prompt="Add a hat", image_paths=[str(source)], output_dir=str(folder / "out"))
    assert len(set(names)) == 2 and all(name.startswith("20260101_000000") for name in names)
