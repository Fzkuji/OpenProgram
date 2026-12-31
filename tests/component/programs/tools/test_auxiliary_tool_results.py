"""Typed outcomes at registered image tool entries, without paid calls."""
from __future__ import annotations

import asyncio
import base64
import pytest

from openprogram.programs._host.runtime import get
from openprogram.programs.tools.web.image_analyze import image_analyze as analyze
from openprogram.programs.tools.web.image_analyze.providers import openai as vision
from openprogram.programs.tools.web.image_generate import image_generate as generate
from openprogram.programs.tools.web.image_generate.providers import openai as image_provider

# Owned 1x1 PNG. Provider stubs return these bytes; no image service is called.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1UAAAAASUVORK5CYII="
)


def invoke(name, **args):
    return asyncio.run(get(name).execute("controlled-call", args, None, None))


def text(result):
    return "\n".join(c.text for c in result.content if c.type == "text")


@pytest.fixture
def image_case(tmp_path, monkeypatch):
    import openprogram.host.sandbox as sandbox
    monkeypatch.setattr(sandbox, "_process_policy_override", sandbox.SandboxPolicy(
        writable_roots=(str(tmp_path),), deny_read=(), deny_write=(), network=False,
    ))
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_provider_key", lambda _: None)
    path = tmp_path / "owned.png"
    path.write_bytes(PNG)
    return path


def _pictures(name, path):
    """What the tool reads; with a picture ``image_generate`` would edit it, which another backend does."""
    return {"image_paths": [str(path)]} if name == "image_analyze" else {}


@pytest.mark.parametrize("name", ["image_analyze", "image_generate"])
def test_missing_prompt_is_typed_failure(name, image_case):
    result = invoke(name)
    assert result.is_error
    assert "is required" in text(result)


@pytest.mark.parametrize("name", ["image_analyze", "image_generate"])
def test_unavailable_image_provider_is_typed_failure(name, image_case, tmp_path):
    result = invoke(name, prompt="owned input", **_pictures(name, image_case), output_dir=str(tmp_path / "unused"))
    assert result.is_error
    assert "No " + name + " provider is available" in text(result)
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("name", ["image_analyze", "image_generate"])
def test_unknown_image_provider_is_typed_failure(name, image_case):
    result = invoke(name, prompt="owned input", **_pictures(name, image_case), provider="unknown-controlled")
    assert result.is_error
    assert "not registered" in text(result)


def enable_openai(monkeypatch):
    monkeypatch.setattr("openprogram.models.auth.env_api_keys.resolve_provider_key", lambda p: "controlled-test-key" if p == "openai" else None)


def test_vision_success_reads_owned_image_and_preserves_error_like_answer(image_case, monkeypatch):
    enable_openai(monkeypatch)
    calls = []

    def post(url, *, body, headers, **kwargs):
        assert url == vision.API_URL
        assert headers["Authorization"] == "Bearer controlled-test-key"
        parts = body["messages"][0]["content"]
        assert parts[0] == {"type": "text", "text": "Describe owned PNG"}
        assert base64.b64decode(parts[1]["image_url"]["url"].split(",", 1)[1]) == PNG
        calls.append(body["model"])
        return {"choices": [{"message": {"content": "Error: is the text displayed in this image."}}]}

    monkeypatch.setattr(vision, "post_json", post)
    args = dict(prompt="Describe owned PNG", image_paths=[str(image_case)], provider="openai", model="gpt-4o-mini")
    result = invoke("image_analyze", **args)
    assert not result.is_error
    assert "Error: is the text displayed" in text(result)
    direct = analyze.execute(**args)
    assert isinstance(direct, str) and direct == text(result)
    assert calls == ["gpt-4o-mini", "gpt-4o-mini"]


def test_generation_success_writes_provider_pngs_and_returns_real_paths(image_case, tmp_path, monkeypatch):
    enable_openai(monkeypatch)

    def post(url, *, body, headers, **kwargs):
        assert url == image_provider.API_URL
        assert headers["Authorization"] == "Bearer controlled-test-key"
        assert body == {"model": "dall-e-2", "prompt": "Owned red image", "n": 2,
                        "size": "512x512", "response_format": "b64_json"}
        return {"data": [{"b64_json": base64.b64encode(PNG).decode(), "revised_prompt": "Owned red image"} for _ in range(2)]}

    monkeypatch.setattr(image_provider, "post_json", post)
    out = tmp_path / "output"
    result = invoke("image_generate", prompt="Owned red image", provider="openai", model="dall-e-2", n=2, size="512x512", output_dir=str(out))
    files = sorted(out.glob("*.png"))
    assert not result.is_error
    assert len(files) == 2
    assert all(path.read_bytes() == PNG and str(path) in text(result) for path in files)
    assert "# image_generate (via openai, 2 images)" in text(result)


@pytest.mark.parametrize("data,expected", [([], "returned no images"),
    ([{"b64_json": base64.b64encode(b"not raster bytes").decode()}], "save failed")])
def test_generation_empty_or_invalid_result_is_typed_failure(image_case, tmp_path, monkeypatch, data, expected):
    enable_openai(monkeypatch)
    monkeypatch.setattr(image_provider, "post_json", lambda *a, **kw: {"data": data})
    output = tmp_path / "failed-output"
    args = dict(prompt="owned input", provider="openai", output_dir=str(output))
    result = invoke("image_generate", **args)
    assert result.is_error and expected in text(result)
    assert not list(output.glob("*.png"))
    direct = generate.execute(**args)
    assert isinstance(direct, str) and direct == text(result)


def test_vision_missing_image_is_typed_failure(image_case):
    result = invoke("image_analyze", prompt="no image")
    assert result.is_error and "at least one" in text(result)


@pytest.mark.parametrize("name,module", [("image_analyze", vision), ("image_generate", image_provider)])
def test_image_provider_exception_is_typed_failure(name, module, image_case, monkeypatch):
    enable_openai(monkeypatch)
    def fail(*args, **kwargs):
        raise RuntimeError("controlled service unavailable")
    monkeypatch.setattr(module, "post_json", fail)
    result = invoke(name, prompt="owned input", **_pictures(name, image_case), provider="openai")
    assert result.is_error
    assert "RuntimeError: controlled service unavailable" in text(result)


@pytest.mark.parametrize("name,module", [("image_analyze", vision), ("image_generate", image_provider)])
def test_cancelled_image_provider_call_remains_cancellation(name, module, image_case, monkeypatch):
    enable_openai(monkeypatch)
    def cancel(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(module, "post_json", cancel)
    with pytest.raises(asyncio.CancelledError):
        invoke(name, prompt="cancelled owned input", **_pictures(name, image_case), provider="openai")


@pytest.mark.parametrize("name", ["image_analyze", "image_generate"])
def test_sandbox_denial_is_typed_before_backend_call(name, image_case, tmp_path, monkeypatch):
    import openprogram.host.sandbox as sandbox
    enable_openai(monkeypatch)
    calls = []
    monkeypatch.setattr(vision, "post_json", lambda *a, **kw: calls.append(a))
    monkeypatch.setattr(image_provider, "post_json", lambda *a, **kw: calls.append(a))
    monkeypatch.setattr(sandbox, "_process_policy_override", sandbox.SandboxPolicy(
        writable_roots=(str(tmp_path),), deny_read=(str(image_case),), deny_write=(), network=False,
    ))
    outside = tmp_path.parent / "forbidden-image-output"
    args = {"image_paths": [str(image_case)]} if name == "image_analyze" else {"output_dir": str(outside)}
    result = invoke(name, prompt="denied", provider="openai", **args)
    assert result.is_error and "sandbox" in text(result)
    assert not calls and not outside.exists()
