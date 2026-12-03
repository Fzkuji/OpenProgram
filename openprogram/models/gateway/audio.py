"""Speech and transcription: ``/v1/audio/speech``, ``/transcriptions``, ``/translations``.

After yetone/magpie ``internal/gateway/speech.go`` (``speak``,
``speechRequest``, ``speechUsage``), ``transcribe.go`` (``transcribe``,
``readAudioForm``) and ``speech_gemini.go`` (``geminiSpeechBase``,
``geminiVoices``, ``openAIVoices``, ``geminiVoice``, ``nativeAt``,
``geminiAudio``, ``pcmRate``, ``pcmWAV``) (MIT License, Copyright (c)
yetone). Each takes OpenAI's request and goes to the model's provider at
its OpenAI-style API, with OpenProgram's own API key for it, the model id
the provider's own:

* ``POST /v1/audio/speech`` takes ``{"model", "input", "voice"…}`` and
  answers the audio as the provider sends it (``audio/mpeg`` when it names
  no type), or its stream of events (``stream_format: "sse"``);
* ``POST /v1/audio/transcriptions`` and ``/translations`` take the
  multipart form, a ``file`` and a ``model``, and answer the provider's text
  or JSON as it gave it.

A model is named ``provider/model`` (``openai/gpt-4o-mini-tts``,
``groq/whisper-large-v3``), or by its bare id when one provider's list has
it as a speech or transcription model (``tts-1``, ``whisper-1``). Each call
is counted in the usage ledger as the agent's, with the tokens the answer
says it counted.

Two vendors are asked in their own API's shape, as neither has OpenAI's:

* a DashScope provider's qwen-audio models (``dashscope.py``): speech at
  its SpeechSynthesizer, transcription at multimodal-generation;
* a Gemini TTS model (``gemini-2.5-flash-preview-tts``…) at Google AI
  Studio, or at a provider whose only API is Gemini's: ``generateContent``
  asked for audio alone, in one prebuilt voice (an OpenAI voice is given
  Gemini's nearest, anything else Kore), OpenAI's instructions put before
  the input ("Say cheerfully: …"), speed left out. Gemini speaks 24 kHz
  PCM, given back as a WAV, or raw for ``response_format: "pcm"``; mp3,
  opus, aac and flac are answered as a WAV too, with its own type, since
  OpenAI's clients ask mp3 by default and players read a WAV by its header.
  A streamed answer is refused: ``generateContent``'s is whole.
"""
from __future__ import annotations

import base64
import json
import struct
from typing import Any

from . import dashscope, media
from .conversion import GatewayError

#: How long a provider is given to speak or transcribe.
AUDIO_SECONDS = 300.0
#: The routes of each transcription operation.
OPERATIONS = {"transcription": "/audio/transcriptions", "translation": "/audio/translations"}
#: Gemini's prebuilt voices, by their names in lower case (magpie ``geminiVoices``).
GEMINI_VOICES = {v.lower(): v for v in (
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus",
    "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
    "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia",
    "Sadaltager", "Sulafat")}
#: OpenAI's voices, each given the Gemini voice nearest it as Google
#: describes them (magpie ``openAIVoices``).
OPENAI_VOICES = {"alloy": "Kore", "ash": "Charon", "ballad": "Algieba", "coral": "Sulafat", "echo": "Iapetus",
                 "fable": "Puck", "onyx": "Algenib", "nova": "Zephyr", "sage": "Vindemiatrix",
                 "shimmer": "Achernar", "verse": "Rasalgethi", "marin": "Aoede", "cedar": "Schedar"}
#: The voice spoken in when the one asked is neither Gemini's nor OpenAI's
#: (magpie ``defaultGeminiVoice``).
DEFAULT_GEMINI_VOICE = "Kore"


def _resolve(ref: Any, kind: str, example: str) -> tuple[str, str, str]:
    if not isinstance(ref, str) or not ref.strip():
        raise GatewayError(400, "invalid_request",
                           f'name the model: "model" is an OpenProgram model id, provider/model ({example})')
    provider, model_id = media.resolve(ref, kind, "speak with" if kind == "speech" else "transcribe with")
    return provider, model_id, media.openai_base(provider)


def _openai_style(provider: str, base: str) -> str:
    if not base:
        raise GatewayError(400, "invalid_request", f"{provider} has no OpenAI-style audio API")
    return base


# Gemini's speech

def gemini_speech_base(provider: str, model_id: str) -> str:
    """The Gemini API base a Gemini TTS model is asked at on
    ``generateContent``; ``""`` when it is asked on OpenAI's
    ``/audio/speech`` (magpie ``geminiSpeechBase``): Google AI Studio, whose
    OpenAI-compatible API has none, or a provider whose only API is Gemini's."""
    if media.serves_of(model_id) != "speech" or "gemini" not in model_id.lower():
        return ""
    base = media.native_base(provider)
    if media._host(base) == media._GOOGLE_HOST:
        return base.rstrip("/").removesuffix("/openai")
    if media._api(provider) == "google-generative-ai":
        return base.rstrip("/")
    return ""


def gemini_voice(asked: Any) -> str:
    """The Gemini voice for one an OpenAI client named (magpie ``geminiVoice``)."""
    name = str(asked or "").strip().lower()
    return GEMINI_VOICES.get(name) or OPENAI_VOICES.get(name) or DEFAULT_GEMINI_VOICE


def gemini_speech_body(body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """``(generateContent request, raw PCM wanted)`` of a speech request
    (magpie ``speechRequest.nativeAt``)."""
    fmt = str(body.get("response_format") or "").lower()
    if fmt not in ("", "wav", "pcm", "mp3", "opus", "aac", "flac"):
        raise GatewayError(400, "invalid_request",
                           f"response_format {fmt!r} isn't one Gemini's speech can be given back in: wav (the default) "
                           "or pcm")
    if body.get("stream_format") == "sse":
        raise GatewayError(400, "invalid_request",
                           "Gemini's speech comes whole from generateContent: ask without stream_format sse")
    spoken = body.get("input") if isinstance(body.get("input"), str) else ""
    if not spoken.strip():
        raise GatewayError(400, "invalid_request", '"input" is empty: there is nothing to read aloud')
    text = spoken
    how = str(body.get("instructions") or "").strip().rstrip(" :")
    if how:
        text = f"{how}: {spoken}"
    request = {"contents": [{"role": "user", "parts": [{"text": text}]}],
               "generationConfig": {"responseModalities": ["AUDIO"],
                                    "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {
                                        "voiceName": gemini_voice(body.get("voice"))}}}}}
    return request, fmt == "pcm"


def pcm_rate(mime: str) -> int:
    """The rate a PCM type names (``audio/L16;codec=pcm;rate=24000``); 0 for
    none (magpie ``pcmRate``)."""
    for field in mime.split(";"):
        value = field.strip().lower()
        if value.startswith("rate="):
            try:
                rate = int(value[5:])
            except ValueError:
                continue
            if rate > 0:
                return rate
    return 0


def pcm_wav(pcm: bytes, rate: int) -> bytes:
    """16-bit little-endian mono PCM at ``rate`` in a WAV file (magpie ``pcmWAV``)."""
    return b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " \
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm)) + pcm


def gemini_audio(body: bytes, pcm: bool) -> tuple[bytes, str, int, int]:
    """``(audio, its type, input tokens, output tokens)`` of a
    generateContent answer, its audio parts one after another: a WAV, or
    raw for ``pcm``. One with no audio is an error naming why Gemini
    stopped and what it said instead (magpie ``geminiAudio``)."""
    try:
        data = json.loads(body or b"null")
    except ValueError as exc:
        raise GatewayError(502, "api_error", f"the answer isn't Gemini's generateContent: {exc}") from exc
    if not isinstance(data, dict):
        raise GatewayError(502, "api_error", "the answer isn't Gemini's generateContent")
    audio, rate, said, why = b"", 24000, [], []
    for candidate in data.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        end = str(candidate.get("finishReason") or "")
        if end and end != "STOP":
            why.append(end)
        for part in (candidate.get("content") or {}).get("parts") or []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData")
            if not isinstance(inline, dict) or not str(inline.get("mimeType") or "").lower().startswith("audio/"):
                if str(part.get("text") or "").strip():
                    said.append(str(part["text"]).strip())
                continue
            try:
                audio += base64.b64decode(str(inline.get("data") or ""), validate=True)
            except ValueError as exc:
                raise GatewayError(502, "api_error", f"Gemini's audio isn't base64: {exc}") from exc
            rate = pcm_rate(str(inline.get("mimeType"))) or rate
    if not audio:
        feedback = data.get("promptFeedback") if isinstance(data.get("promptFeedback"), dict) else {}
        if feedback.get("blockReason"):
            why.append(str(feedback["blockReason"]))
        message = "Gemini gave no audio" + (f" ({', '.join(why)})" if why else "") + (
            f": {' '.join(said)}" if said else "")
        raise GatewayError(502, "api_error", message)
    usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    tokens = int(usage.get("promptTokenCount") or 0), int(usage.get("candidatesTokenCount") or 0)
    if pcm:
        return audio, "audio/pcm", *tokens
    return pcm_wav(audio, rate), "audio/wav", *tokens


async def _gemini_speak(provider: str, model_id: str, base: str, body: dict[str, Any],
                        harness: str) -> tuple[bytes, str]:
    request, pcm = gemini_speech_body(body)
    key = media._key(provider)
    url = f"{base}/models/{model_id.removeprefix('models/')}:generateContent"
    status, answer, _ = await media._send("POST", url, headers={"x-goog-api-key": key} if key else {},
                                          json_body=request, timeout=AUDIO_SECONDS)
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    try:
        audio, kind, used_in, used_out = gemini_audio(answer, pcm)
    except GatewayError as error:
        raise GatewayError(error.status, error.kind, f"{media._host(url)}: {error.message}") from None
    media._record(provider, model_id, base, harness, used_in, used_out)
    return audio, kind


def usage_of(body: bytes) -> tuple[int, int]:
    """The tokens an answer says it counted, a whole JSON's or its last
    event's (magpie ``speechUsage``)."""
    for line in reversed((body or b"")[-16384:].split(b"\n")):
        line = line.strip().removeprefix(b"data:").strip()
        if b'"usage"' not in line:
            continue
        try:
            usage = (json.loads(line) or {}).get("usage") or {}
        except (ValueError, AttributeError):
            continue
        if isinstance(usage, dict):
            return int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0), \
                int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    return 0, 0


async def speak(body: Any, *, harness: str) -> tuple[bytes, str]:
    """``POST /v1/audio/speech``: ``(audio, its type)`` (magpie ``speak``)."""
    if not isinstance(body, dict):
        raise GatewayError(400, "invalid_request",
                           'the body isn\'t a JSON object: /v1/audio/speech takes {"model", "input", "voice"…} '
                           "as OpenAI's does")
    provider, model_id, base = _resolve(body.get("model"), "speech", "openai/gpt-4o-mini-tts, groq/playai-tts")
    # asked in the vendor's own shape where it has no OpenAI-style one
    if dashscope.audio(provider, model_id, "speech"):
        dashscope.speech_body(model_id, body)  # refused before the key is read
        audio, kind, characters = await dashscope.speak(provider, model_id, body, media._key(provider))
        media._record(provider, model_id, dashscope.root(provider), harness, characters, 0)
        return audio, kind
    gemini = gemini_speech_base(provider, model_id)
    if gemini:
        return await _gemini_speak(provider, model_id, gemini, body, harness)
    base = _openai_style(provider, base)
    key = media._key(provider)
    url = base + "/audio/speech"
    status, answer, kind = await media._send("POST", url, headers=media._bearer(key),
                                             json_body={**body, "model": model_id}, timeout=AUDIO_SECONDS)
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    media._record(provider, model_id, base, harness, *usage_of(answer))
    return answer, kind or "audio/mpeg"


async def transcribe(fields: dict[str, str], file: tuple[str, bytes, str], operation: str, *,
                     harness: str) -> tuple[bytes, str]:
    """``POST /v1/audio/transcriptions`` or ``/translations`` (``operation``):
    the form on to the provider, the model its own; ``(answer, its type)``
    (magpie ``transcribe``)."""
    if not file or not file[1]:
        raise GatewayError(400, "invalid_request",
                           "send the audio as multipart/form-data, as OpenAI's /v1/audio/transcriptions takes it: "
                           "a file and a model")
    provider, model_id, base = _resolve(fields.get("model"), "transcription", "openai/whisper-1, groq/whisper-large-v3")
    if dashscope.audio(provider, model_id, "transcription"):
        dashscope.transcription_body(model_id, fields, file, operation)  # refused before the key is read
        answer, kind = await dashscope.transcribe(provider, model_id, fields, file, operation, media._key(provider))
        media._record(provider, model_id, dashscope.root(provider), harness, 0, 0)
        return answer, kind
    base = _openai_style(provider, base)
    key = media._key(provider)
    url = base + OPERATIONS[operation]
    status, answer, kind = await media._send("POST", url, headers=media._bearer(key),
                                             data={**fields, "model": model_id}, files=[("file", file)],
                                             timeout=AUDIO_SECONDS)
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    media._record(provider, model_id, base, harness, *usage_of(answer))
    return answer, kind or "application/json"
