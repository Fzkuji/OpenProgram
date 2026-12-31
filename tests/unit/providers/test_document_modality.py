"""Unit tests for native ``document`` input modality and delivery policy."""
from __future__ import annotations

import base64
from pathlib import Path

import pytest

from openprogram.models.providers import Context, DocumentContent, Model, TextContent, UserMessage
from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import (
    _converse_messages,
    _convert_messages_bedrock,
)
from openprogram.models.providers.adapters.anthropic.anthropic import (
    _build_messages as anthropic_build_messages,
    _request_messages as anthropic_request_messages,
)
from openprogram.models.providers.adapters.google.google import _as_the_sdk_writes
from openprogram.models.providers.adapters.openai_completions.openai_completions import (
    _request_messages as completions_request_messages,
)
from openprogram.models.providers.shared import document_delivery as dd
from openprogram.models.providers.shared.google import convert_messages as google_convert_messages
from openprogram.models.providers.shared.openai_responses import (
    convert_responses_messages,
)
from openprogram.models.providers.shared.transform_messages import transform_segment
from openprogram.models.providers.shared.validate_modalities import validate_input_modalities

_SAMPLE_PDF = b"%PDF-1.7\n1 0 obj<<>>endobj\n%%EOF\n"
_SAMPLE_PDF_B64 = base64.b64encode(_SAMPLE_PDF).decode("ascii")


def _model(
    provider: str = "anthropic",
    model_id: str = "claude-sonnet-4-6",
    api: str = "anthropic-messages",
    input_mods: list[str] | None = None,
) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api=api,
        provider=provider,
        base_url="https://example.invalid",
        input=input_mods if input_mods is not None else ["text", "image", "document"],
    )


def _pdf_block(
    *,
    filename: str = "report.pdf",
    title: str | None = None,
    data: str = _SAMPLE_PDF_B64,
    mime_type: str = "application/pdf",
    cache_control: dict | None = None,
) -> DocumentContent:
    return DocumentContent(
        data=data,
        mime_type=mime_type,
        filename=filename,
        title=title,
        cache_control=cache_control,
    )


# ---------------------------------------------------------------------------
# Modality normalization & provider.json catalog declarations
# ---------------------------------------------------------------------------

def test_normalize_input_modalities_maps_pdf_to_document():
    assert dd.normalize_input_modalities(["text", "image", "pdf", "PDF", "document", "unknown"]) == [
        "text", "image", "document",
    ]
    assert dd.normalize_input_modalities([]) == ["text"]
    assert dd.normalize_input_modalities(None) == ["text"]


def test_model_schema_accepts_document_modality():
    m = _model(input_mods=["text", "image", "document"])
    assert "document" in m.input
    msg = UserMessage(content=[TextContent(text="Read this"), _pdf_block()], timestamp=1)
    assert isinstance(msg.content[1], DocumentContent)


@pytest.mark.parametrize("provider,api,expected_max", [
    ("anthropic", "anthropic-messages", 32 * 1024 * 1024),
    ("amazon-bedrock", "bedrock-converse-stream", 4_718_592),
    ("google", "google-generative-ai", 20 * 1024 * 1024),
    ("google-vertex", "google-generative-ai", 20 * 1024 * 1024),
    ("google-gemini-cli", "google-generative-ai", 20 * 1024 * 1024),
    ("gemini-subscription", "gemini-subscription", 20 * 1024 * 1024),
    ("openai", "openai-responses", 32 * 1024 * 1024),
    ("azure-openai-responses", "azure-openai-responses", 32 * 1024 * 1024),
])
def test_provider_json_declares_document_specs(provider: str, api: str, expected_max: int):
    spec = dd.document_delivery_spec(provider, api)
    assert spec is not None
    assert "application/pdf" in spec["mime_types"]
    assert spec["max_bytes"] == expected_max


def test_openai_completions_api_does_not_support_native_documents():
    m = _model(provider="deepseek", model_id="deepseek-chat", api="openai-completions", input_mods=["text", "document"])
    assert dd.document_delivery_spec("deepseek", "openai-completions") is None
    assert dd.model_supports_document(m) is False
    assert dd.document_block_reason(m, mime_type="application/pdf", size_bytes=100, mode="auto") == "unsupported_api"


# ---------------------------------------------------------------------------
# Policy, MIME/size checks, config toggle, and sandbox validation
# ---------------------------------------------------------------------------

def test_document_block_reason_checks_toggle_model_mime_and_size():
    anthropic_model = _model()
    text_only = _model(input_mods=["text", "image"])

    assert dd.document_block_reason(anthropic_model, mime_type="application/pdf", size_bytes=1024, mode="auto") is None
    assert dd.document_block_reason(anthropic_model, mime_type="application/pdf", size_bytes=1024, mode="path_only") == "disabled"
    assert dd.document_block_reason(text_only, mime_type="application/pdf", size_bytes=1024, mode="auto") == "unsupported_model"
    assert dd.document_block_reason(anthropic_model, mime_type="application/vnd.ms-excel", size_bytes=1024, mode="auto") == "unsupported_mime"
    assert dd.document_block_reason(anthropic_model, mime_type="application/pdf", size_bytes=0, mode="auto") == "invalid_size"
    assert dd.document_block_reason(anthropic_model, mime_type="application/pdf", size_bytes=33 * 1024 * 1024, mode="auto") == "too_large"


def test_build_document_block_from_data_and_fallbacks():
    m = _model()
    block, reason = dd.build_document_block(
        data=_SAMPLE_PDF_B64, mime_type="application/pdf", filename="spec.pdf", model=m, mode="auto",
    )
    assert reason is None
    assert block is not None
    assert block.mime_type == "application/pdf"
    assert block.filename == "spec.pdf"
    assert block.title == "spec.pdf"

    # Toggle off -> disabled
    assert dd.build_document_block(data=_SAMPLE_PDF_B64, mime_type="application/pdf", model=m, mode="path_only") == (None, "disabled")

    # Wrong magic bytes for PDF
    not_pdf = base64.b64encode(b"plain text disguised").decode("ascii")
    assert dd.build_document_block(data=not_pdf, mime_type="application/pdf", model=m, mode="auto") == (None, "invalid_pdf")

    # Disallowed MIME
    assert dd.build_document_block(data=_SAMPLE_PDF_B64, mime_type="text/plain", model=m, mode="auto") == (None, "unsupported_mime")

    # Invalid base64
    assert dd.build_document_block(data="!!!not-base64!!!", mime_type="application/pdf", model=m, mode="auto") == (None, "invalid_base64")


def test_build_document_block_from_path_enforces_sandbox_and_roots(tmp_path: Path, monkeypatch):
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(_SAMPLE_PDF)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_pdf = outside_dir / "other.pdf"
    outside_pdf.write_bytes(_SAMPLE_PDF)
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    allowed_pdf = allowed_dir / "ok.pdf"
    allowed_pdf.write_bytes(_SAMPLE_PDF)

    m = _model(provider="amazon-bedrock", model_id="anthropic.claude-sonnet-4-6", api="bedrock-converse-stream")

    # Sandbox denial falls back cleanly instead of raising
    import openprogram.host.sandbox as sandbox
    monkeypatch.setattr(sandbox, "validate_read_path", lambda _p: "denied by policy")
    assert dd.build_document_block(path=pdf_path, model=m, mode="auto") == (None, "sandbox_denied")

    # Allow sandbox, test readable_roots containment
    monkeypatch.setattr(sandbox, "validate_read_path", lambda _p: None)
    assert dd.build_document_block(path=outside_pdf, model=m, readable_roots=[allowed_dir], mode="auto") == (None, "outside_roots")

    block, reason = dd.build_document_block(path=allowed_pdf, model=m, readable_roots=[allowed_dir], mode="auto")
    assert reason is None and block is not None and block.filename == "ok.pdf"

    # Oversized file checked against Bedrock's 4.5 MiB cap before reading
    big_pdf = allowed_dir / "big.pdf"
    big_pdf.write_bytes(b"%PDF-1.7\n" + b"x" * 5_000_000)
    assert dd.build_document_block(path=big_pdf, model=m, readable_roots=[allowed_dir], mode="auto") == (None, "too_large")


def test_bedrock_document_name_sanitization():
    assert dd.bedrock_document_name("Q4_Report: Final! (v2).pdf") == "Q4 Report Final (v2)"
    assert dd.bedrock_document_name("...pdf") == "document"
    assert len(dd.bedrock_document_name("a" * 300 + ".pdf")) == 200


# ---------------------------------------------------------------------------
# Provider wire format translation & graceful fallback
# ---------------------------------------------------------------------------

def test_anthropic_wire_format_document_block(monkeypatch):
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    m = _model(provider="anthropic", model_id="claude-sonnet-4-6", api="anthropic-messages")
    ctx = Context(messages=[UserMessage(
        content=[
            TextContent(text="Summarize"),
            _pdf_block(title="Annual Report", cache_control={"type": "ephemeral"}),
        ],
        timestamp=1,
    )])
    messages, _ = anthropic_request_messages(
        m, ctx, is_oauth=False, cache_control=None, references=False, compact=False,
    )
    assert len(messages) == 1
    doc = messages[0]["content"][1]
    assert doc == {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": _SAMPLE_PDF_B64,
        },
        "title": "Annual Report",
        "cache_control": {"type": "ephemeral"},
    }

    # Toggling path_only immediately busts wire cache and falls back to note
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "path_only")
    messages_off, _ = anthropic_request_messages(
        m, ctx, is_oauth=False, cache_control=None, references=False, compact=False,
    )
    assert all(b.get("type") != "document" for b in messages_off[0]["content"])
    assert "path only" in messages_off[0]["content"][1]["text"]


def test_anthropic_direct_build_messages_omits_when_disabled():
    ctx = Context(messages=[UserMessage(content=[TextContent(text="Hi"), _pdf_block()], timestamp=1)])
    built = anthropic_build_messages(ctx, accepts_document=False)
    assert built[0]["content"][1] == {"type": "text", "text": dd.DOCUMENT_OMITTED}


def test_bedrock_wire_format_document_block(monkeypatch):
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    m = _model(provider="amazon-bedrock", model_id="anthropic.claude-sonnet-4-6", api="bedrock-converse-stream")
    ctx = Context(messages=[UserMessage(
        content=[TextContent(text="Inspect"), _pdf_block(filename="Q1_Deck!.pdf")],
        timestamp=1,
    )])
    messages = _convert_messages_bedrock(ctx, m, "none")
    doc_part = messages[0]["content"][1]
    assert "document" in doc_part
    assert doc_part["document"]["format"] == "pdf"
    assert doc_part["document"]["name"] == "Q1 Deck"
    assert doc_part["document"]["source"]["bytes"] == _SAMPLE_PDF

    # Unsupported model omits document cleanly
    text_only = _model(provider="amazon-bedrock", model_id="anthropic.claude-sonnet-4-6", api="bedrock-converse-stream", input_mods=["text"])
    converse_off = _converse_messages(ctx.messages, text_only, None)
    assert converse_off[0]["content"][1] == {"text": dd.DOCUMENT_OMITTED}


def test_google_wire_format_document_block(monkeypatch):
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    m = _model(provider="google", model_id="gemini-2.5-pro", api="google-generative-ai")
    ctx = Context(messages=[UserMessage(
        content=[TextContent(text="Explain"), _pdf_block()],
        timestamp=1,
    )])
    contents = google_convert_messages(m, ctx, _as_the_sdk_writes)
    part = contents[0]["parts"][1]
    assert part["inlineData"]["mimeType"] == "application/pdf"
    assert part["inlineData"]["data"]  # URL-safe base64 encoded by _as_the_sdk_writes

    decoded = base64.urlsafe_b64decode(part["inlineData"]["data"])
    assert decoded == _SAMPLE_PDF


def test_openai_responses_wire_format_document_block(monkeypatch):
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    m = _model(provider="openai", model_id="gpt-5.4", api="openai-responses")
    ctx = Context(messages=[UserMessage(
        content=[TextContent(text="Review"), _pdf_block(filename="paper.pdf")],
        timestamp=1,
    )])
    items = convert_responses_messages(m, ctx, include_system_prompt=False)
    part = items[0]["content"][1]
    assert part == {
        "type": "input_file",
        "filename": "paper.pdf",
        "file_data": f"data:application/pdf;base64,{_SAMPLE_PDF_B64}",
    }

    # Toggle off -> replaced with note, no input_file sent
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "path_only")
    items_off = convert_responses_messages(m, ctx, include_system_prompt=False)
    assert all(p.get("type") != "input_file" for p in items_off[0]["content"])


def test_openai_completions_transforms_document_to_note(monkeypatch):
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    m = _model(provider="openai", model_id="gpt-4o", api="openai-completions", input_mods=["text", "image"])
    ctx = Context(messages=[UserMessage(
        content=[TextContent(text="Check"), _pdf_block(filename="slides.pdf")],
        timestamp=1,
    )])
    msgs = completions_request_messages(m, ctx)
    assert msgs[0]["role"] == "user"
    assert any("slides.pdf" in p["text"] for p in msgs[0]["content"] if p["type"] == "text")

    transformed = transform_segment(ctx.messages, m)
    assert all(getattr(b, "type", None) != "document" for b in transformed[0].content)


def test_validate_input_modalities_does_not_reject_document():
    text_only = _model(input_mods=["text"])
    ctx = Context(messages=[UserMessage(content=[TextContent(text="Hi"), _pdf_block()], timestamp=1)])
    # Must NOT raise ValueError: documents degrade cleanly to path-only.
    validate_input_modalities(text_only, ctx)


# ---------------------------------------------------------------------------
# Attachment dispatch, history media persistence, settings, and _build_pi_context
# ---------------------------------------------------------------------------

def test_attachments_for_dispatch_opt_in_pdf(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat.attachments import _attachments_for_dispatch

    incoming = [
        {"type": "document", "data": _SAMPLE_PDF_B64, "media_type": "application/pdf", "filename": "a.pdf"},
        {"type": "document", "data": base64.b64encode(b"not pdf").decode(), "media_type": "application/pdf", "filename": "bad.pdf"},
        {"type": "document", "data": _SAMPLE_PDF_B64, "media_type": "text/plain", "filename": "notes.txt"},
    ]

    # Legacy default omits documents
    assert _attachments_for_dispatch(incoming) is None

    # Opt-in keeps only valid PDFs when toggle is auto
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    dispatched = _attachments_for_dispatch(incoming, include_documents=True)
    assert dispatched == [
        {"type": "document", "data": _SAMPLE_PDF_B64, "media_type": "application/pdf", "filename": "a.pdf"},
    ]

    # Toggle path_only omits PDFs too
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "path_only")
    assert _attachments_for_dispatch(incoming, include_documents=True) is None


def test_media_persistence_and_rendering_round_trip(tmp_path: Path):
    from openprogram.runtime.context.session_dag.media_content import as_references, with_media
    from openprogram.state.store.session.files.media import records_for_attachments

    recs = records_for_attachments(
        tmp_path,
        [{"type": "document", "data": _SAMPLE_PDF_B64, "media_type": "application/pdf", "filename": "spec.pdf"}],
        first_index=1,
    )
    assert len(recs) == 1
    assert recs[0]["mime"] == "application/pdf"
    assert recs[0]["filename"] == "spec.pdf"
    assert recs[0]["index"] == 1

    rendered = with_media([TextContent(text="Read this")], recs, tmp_path)
    assert isinstance(rendered[1], DocumentContent)
    assert rendered[1].data == _SAMPLE_PDF_B64
    assert rendered[1].filename == "spec.pdf"

    refs = as_references([TextContent(text="Earlier")], recs, tmp_path)
    assert "read or image_analyze" in refs[1].text


def test_build_pi_context_supports_document_with_sandbox(tmp_path: Path, monkeypatch):
    from openprogram.runtime.agent.runtime.shared import _build_pi_context
    import openprogram.host.sandbox as sandbox

    pdf_file = tmp_path / "memo.pdf"
    pdf_file.write_bytes(_SAMPLE_PDF)
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    monkeypatch.setattr(sandbox, "validate_read_path", lambda _p: None)

    ctx, _ = _build_pi_context([
        {"type": "text", "text": "Analyze"},
        {"type": "document", "path": str(pdf_file)},
    ])
    assert isinstance(ctx.messages[0].content[1], DocumentContent)
    assert ctx.messages[0].content[1].filename == "memo.pdf"

    monkeypatch.setattr(sandbox, "validate_read_path", lambda _p: "blocked")
    ctx_denied, _ = _build_pi_context([
        {"type": "text", "text": "Analyze"},
        {"type": "document", "path": str(pdf_file)},
    ])
    assert len(ctx_denied.messages[0].content) == 1


def test_settings_registers_document_delivery_switch():
    from openprogram.state.settings import SETTINGS

    spec = next(s for s in SETTINGS if s.key == "models.document_delivery")
    assert spec.path == ("models", "document_delivery")
    assert spec.default == "auto"
    assert spec.choices() == ["auto", "path_only"]


def test_base64_decoded_size_is_exact_without_decoding(monkeypatch):
    import base64 as _b64

    monkeypatch.setattr(dd.base64, "b64decode", lambda *_a, **_kw: pytest.fail("must not decode"))
    assert dd.base64_decoded_size(_b64.b64encode(b"a").decode()) == 1
    assert dd.base64_decoded_size(_b64.b64encode(b"ab").decode()) == 2
    assert dd.base64_decoded_size(_b64.b64encode(b"abc").decode()) == 3
    assert dd.base64_decoded_size(_b64.b64encode(b"abcd").decode()) == 4
    assert dd.base64_decoded_size("YWJj\nZA==") == 4
    assert dd.base64_decoded_size("") is None
    assert dd.base64_decoded_size("abc") is None
    assert dd.base64_decoded_size("====") is None
    assert dd.base64_decoded_size("A===") is None
    assert dd.base64_decoded_size("AB=C") is None
    assert dd.base64_decoded_size("!!!not-b64!!") is None


def test_document_allowed_for_model_short_circuits_before_sizing(monkeypatch):
    monkeypatch.setattr(dd, "base64_decoded_size", lambda *_a: pytest.fail("must short-circuit"))
    m = _model()
    text_only = _model(input_mods=["text"])
    assert dd.document_allowed_for_model(_pdf_block(), m, mode="path_only") is False
    assert dd.document_allowed_for_model(_pdf_block(), text_only, mode="auto") is False


def test_without_unsupported_documents_enforces_aggregate_cap(monkeypatch):
    monkeypatch.setattr(dd, "document_delivery_mode", lambda: "auto")
    gemini = _model(provider="google", model_id="gemini-2.5-pro", api="google-generative-ai")
    # Each PDF is 12 MiB (passes Google's 20 MiB single-file cap individually),
    # but two together are 24 MiB and exceed the per-message aggregate cap.
    raw = b"%PDF-1.7\n" + b"0" * (12 * 1024 * 1024 - 9)
    b64 = base64.b64encode(raw).decode("ascii")
    msg = UserMessage(
        content=[
            TextContent(text="Compare"),
            _pdf_block(filename="first.pdf", data=b64),
            _pdf_block(filename="second.pdf", data=b64),
        ],
        timestamp=1,
    )
    out = dd.without_unsupported_documents([msg], gemini)
    assert isinstance(out[0].content[1], DocumentContent)
    assert isinstance(out[0].content[2], TextContent)
    assert "second.pdf" in out[0].content[2].text
    assert "combined document size" in out[0].content[2].text


def test_token_estimation_accounts_for_document_blocks_and_attachments():
    from openprogram.runtime.context.token_accounting import tokens

    small_doc = _pdf_block(data=_SAMPLE_PDF_B64)
    assert tokens._block_tokens(small_doc) == tokens._PDF_MIN_TOKENS

    mid_raw = b"%PDF-1.7\n" + b"x" * (160_000 - 9)
    mid_b64 = base64.b64encode(mid_raw).decode("ascii")
    mid_doc = _pdf_block(data=mid_b64)
    assert tokens._block_tokens(mid_doc) == 10_000

    huge_b64 = base64.b64encode(b"%PDF-1.7\n" + b"x" * (10 * 1024 * 1024)).decode("ascii")
    assert tokens._block_tokens(_pdf_block(data=huge_b64)) == tokens._PDF_MAX_TOKENS

    msg = {
        "role": "user",
        "content": "Read",
        "attachments": [{"type": "document", "media_type": "application/pdf", "data": mid_b64}],
    }
    assert tokens.estimate_message_tokens(msg) >= 10_000

