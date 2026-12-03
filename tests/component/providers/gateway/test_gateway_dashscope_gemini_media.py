"""DashScope's own media APIs and Gemini's speech, through the gateway's OpenAI routes.

After yetone/magpie ``internal/gateway/draw_dashscope_test.go``,
``dashscope_media_test.go``, ``speech_gemini_test.go`` (MIT License,
Copyright (c) yetone): each request goes to the vendor in its own shape, with
OpenProgram's key for the provider, and comes back in OpenAI's.
"""
from __future__ import annotations

import base64
import struct

import pytest

from .conftest import MODELS
from .test_gateway_magpie_gaps import Vendor, _app

PLAN = "alibaba-token-plan-cn"
PAYG = "alibaba-cn"
ROWS = {PLAN: [{"id": "qwen3.6-plus"}], PAYG: [{"id": "qwen-max"}],
        "google": [{"id": "gemini-2.5-flash"}, {"id": "gemini-2.5-flash-preview-tts"}]}
BASES = {PLAN: "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
         PAYG: "https://dashscope.aliyuncs.com/compatible-mode/v1",
         "google": "https://generativelanguage.googleapis.com/v1beta"}
APIS = {PLAN: "openai-completions", PAYG: "openai-completions", "google": "google-generative-ai"}
ROOT = "https://token-plan.cn-beijing.maas.aliyuncs.com"


@pytest.fixture
def vendor(monkeypatch, models) -> Vendor:
    from openprogram.models.gateway import media
    fake = Vendor()
    monkeypatch.setattr(media, "_providers", lambda: list(ROWS))
    monkeypatch.setattr(media, "_provider_rows", lambda p: [dict(r) for r in ROWS.get(p, [])])
    monkeypatch.setattr(media, "_provider_label", lambda p: p.title())
    monkeypatch.setattr(media, "_api", lambda p: APIS[p])
    monkeypatch.setattr(media, "native_base", lambda p: BASES[p])
    monkeypatch.setattr(media, "_key", lambda p: "key-" + p)
    monkeypatch.setattr(media, "_send", fake.send)
    monkeypatch.setattr(media, "_record", lambda *a: fake.recorded.append(a))
    models(MODELS)
    return fake


# Which models are listed

def test_a_token_plan_lists_its_media_models_and_pay_as_you_go_none_of_its_videos(vendor) -> None:
    from openprogram.models.gateway import dashscope, media
    ids = {kind: [m["id"] for m in media.media_models(kind)] for kind in ("image", "video", "speech", "transcription")}
    assert f"{PLAN}/qwen-image-3.0-pro" in ids["image"] and f"{PLAN}/wan2.7-image-pro" in ids["image"]
    assert f"{PLAN}/wan3.0-video" in ids["video"] and f"{PLAN}/happyhorse-1.1-r2v" in ids["video"]
    assert ids["speech"] == [f"{PLAN}/qwen-audio-3.0-tts-plus", "google/gemini-2.5-flash-preview-tts"]
    assert ids["transcription"] == [f"{PLAN}/qwen-audio-3.0-asr-flash"]
    assert not [i for i in ids["video"] if i.startswith(PAYG + "/")]
    assert media.vendor(PLAN) == media.vendor(PAYG) == "dashscope" and media.vendor("google") == ""
    assert dashscope.root(PLAN) == ROOT and dashscope.root(PAYG) == "https://dashscope.aliyuncs.com"
    assert dashscope.draws(PAYG, "z-image-turbo") and not dashscope.draws(PAYG, "wanx2.1-t2i-turbo")
    assert dashscope.audio(PAYG, "qwen-audio-3.0-asr-flash", "transcription")
    assert not dashscope.audio("google", "qwen-audio-3.0-tts-plus", "speech")


# Speech and transcription at DashScope

def test_dashscope_reads_aloud_and_the_file_is_fetched_from_its_url(vendor) -> None:
    vendor.replies += [(200, {"output": {"audio": {"url": "https://dashscope-result.oss.aliyuncs.com/a.mp3",
                                                   "data": ""}}, "usage": {"characters": 5}}),
                       (200, b"MP3")]
    with _app() as test:
        spoken = test.post("/gateway/openai/v1/audio/speech", json={
            "model": f"{PLAN}/qwen-audio-3.0-tts-plus", "input": "hello", "voice": "alloy", "speed": 3,
            "instructions": "slowly"})
        aac = test.post("/gateway/openai/v1/audio/speech", json={
            "model": f"{PLAN}/qwen-audio-3.0-tts-plus", "input": "hello", "response_format": "aac"})
        sse = test.post("/gateway/openai/v1/audio/speech", json={
            "model": f"{PLAN}/qwen-audio-3.0-tts-plus", "input": "hello", "stream_format": "sse"})
    assert spoken.status_code == 200 and spoken.content == b"MP3"
    assert spoken.headers["content-type"].startswith("audio/mpeg")
    sent = vendor.calls[0]
    assert sent["url"] == ROOT + "/api/v1/services/audio/tts/SpeechSynthesizer"
    assert sent["headers"] == {"Authorization": f"Bearer key-{PLAN}"}
    assert sent["json"] == {"model": "qwen-audio-3.0-tts-plus",
                            "input": {"text": "hello", "voice": "longanlingxin", "format": "mp3",
                                      "instruction": "slowly", "rate": 2.0}}
    assert vendor.calls[1]["url"] == "https://dashscope-result.oss.aliyuncs.com/a.mp3"
    assert vendor.recorded[-1][1] == "qwen-audio-3.0-tts-plus" and vendor.recorded[-1][4:] == (5, 0)
    assert aac.status_code == 400 and "mp3 (the default), wav, pcm or opus" in aac.json()["error"]["message"]
    assert sse.status_code == 400 and len(vendor.calls) == 2


def test_dashscope_speech_in_the_answer_and_its_refusal(vendor) -> None:
    from openprogram.models.gateway import dashscope
    assert dashscope.voice("qwen-audio-3.0-tts-flash", "") == "longanhuan_v3.6"
    assert dashscope.voice("qwen-audio-3.0-tts-plus", "longanlufeng") == "longanlufeng"
    vendor.replies += [(200, {"output": {"audio": {"data": base64.b64encode(b"WAV").decode()}}}),
                       (400, {"code": "InvalidParameter", "message": "voice not found"})]
    with _app() as test:
        inline = test.post("/gateway/openai/v1/audio/speech", json={
            "model": f"{PLAN}/qwen-audio-3.0-tts-plus", "input": "hi", "response_format": "wav"})
        refused = test.post("/gateway/openai/v1/audio/speech", json={
            "model": f"{PLAN}/qwen-audio-3.0-tts-plus", "input": "hi", "voice": "nobody"})
    assert inline.content == b"WAV" and inline.headers["content-type"].startswith("audio/wav")
    assert refused.status_code == 400
    assert refused.json()["error"]["message"].endswith("voice not found (InvalidParameter)")


def test_dashscope_transcribes_a_data_uri_and_answers_in_openais_shapes(vendor) -> None:
    vendor.replies += [(200, {"output": {"choices": [{"message": {"content": [{"text": "你好"}]}}]},
                              "usage": {"duration": 2}}),
                       (200, {"output": {"text": "hi"}, "usage": {"duration": 3.5}})]
    model = f"{PLAN}/qwen-audio-3.0-asr-flash"
    with _app() as test:
        text = test.post("/gateway/openai/v1/audio/transcriptions",
                         data={"model": model, "language": "zh", "response_format": "text", "prompt": "names"},
                         files={"file": ("a.mp3", b"ID3", "audio/mpeg")})
        verbose = test.post("/gateway/openai/v1/audio/transcriptions",
                            data={"model": model, "response_format": "verbose_json"},
                            files={"file": ("clip", b"RIFF", "audio/x-wav")})
        srt = test.post("/gateway/openai/v1/audio/transcriptions", data={"model": model, "response_format": "srt"},
                        files={"file": ("a.wav", b"RIFF", "audio/wav")})
        translated = test.post("/gateway/openai/v1/audio/translations", data={"model": model},
                               files={"file": ("a.wav", b"RIFF", "audio/wav")})
    assert text.text == "你好" and text.headers["content-type"].startswith("text/plain")
    sent = vendor.calls[0]
    assert sent["url"] == ROOT + "/api/v1/services/aigc/multimodal-generation/generation"
    assert sent["json"] == {"model": "qwen-audio-3.0-asr-flash",
                            "input": {"messages": [{"role": "user", "content": [
                                {"type": "input_audio",
                                 "input_audio": {"data": "data:audio/mpeg;base64," + base64.b64encode(b"ID3").decode()}}]}]},
                            "parameters": {"format": "mp3", "language_hints": ["zh"]}}
    assert vendor.calls[1]["json"]["parameters"] == {"format": "wav"}
    assert vendor.calls[1]["json"]["input"]["messages"][0]["content"][0]["input_audio"]["data"].startswith(
        "data:audio/x-wav;base64,")
    assert verbose.json() == {"task": "transcribe", "language": "", "duration": 3.5, "text": "hi", "segments": []}
    assert srt.status_code == 400 and translated.status_code == 400 and len(vendor.calls) == 2
    assert "makes no translation" in translated.json()["error"]["message"]


# Images at DashScope

def test_dashscope_draws_on_multimodal_generation(vendor) -> None:
    vendor.replies += [(200, {"output": {"choices": [
        {"finish_reason": "stop", "message": {"content": [{"image": "https://dashscope-result/a.png"}]}},
        {"finish_reason": "stop", "message": {"content": [{"image": "https://dashscope-result/b.png"}]}}]}}),
        (200, {"output": {"choices": [{"finish_reason": "content_filter", "message": {"content": []}}]}}),
        (400, {"code": "InvalidParameter", "message": "size out of range"})]
    with _app() as test:
        drawn = test.post("/gateway/openai/v1/images/generations", json={
            "model": f"{PAYG}/qwen-image-3.0-pro", "prompt": "a fox", "size": "1328x1328", "n": 2,
            "image": "https://example.com/fox.png"})
        nothing = test.post("/gateway/openai/v1/images/generations", json={
            "model": f"{PLAN}/qwen-image-3.0-pro", "prompt": "a fox", "watermark": True})
        refused = test.post("/gateway/openai/v1/images/generations", json={
            "model": f"{PLAN}/wan2.7-image", "prompt": "a fox", "size": "9000x9000"})
        ratio = test.post("/gateway/openai/v1/images/generations", json={
            "model": f"{PLAN}/wan2.7-image", "prompt": "a fox", "size": "16:9"})
        masked = test.post("/gateway/openai/v1/images/edits", data={"model": f"{PLAN}/wan2.7-image", "prompt": "x"},
                           files=[("image", ("a.png", b"PNG", "image/png")), ("mask", ("m.png", b"M", "image/png"))])
    assert [d["url"] for d in drawn.json()["data"]] == ["https://dashscope-result/a.png", "https://dashscope-result/b.png"]
    sent = vendor.calls[0]
    assert sent["url"] == "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    assert sent["json"] == {"model": "qwen-image-3.0-pro",
                            "input": {"messages": [{"role": "user", "content": [
                                {"image": "https://example.com/fox.png"}, {"text": "a fox"}]}]},
                            "parameters": {"watermark": False, "n": 2, "size": "1328*1328"}}
    assert vendor.calls[1]["json"]["parameters"] == {"watermark": True}
    assert nothing.status_code == 502 and "ended with content_filter" in nothing.json()["error"]["message"]
    assert refused.status_code == 400 and "size out of range (InvalidParameter)" in refused.json()["error"]["message"]
    assert ratio.status_code == 400 and "no aspect ratio" in ratio.json()["error"]["message"]
    assert masked.status_code == 400 and "no mask" in masked.json()["error"]["message"]
    assert len(vendor.calls) == 3


# Videos at DashScope

def test_a_token_plan_makes_a_video_as_an_async_task(vendor) -> None:
    vendor.replies += [(200, {"output": {"task_id": "t-1", "task_status": "PENDING"}, "request_id": "r"}),
                       (200, {"output": {"task_status": "RUNNING"}}),
                       (200, {"output": {"task_status": "SUCCEEDED", "video_url": "https://dashscope-result/v.mp4"},
                              "usage": {"duration": 5}}),
                       (200, {"output": {"task_status": "SUCCEEDED", "video_url": "https://dashscope-result/v.mp4"}}),
                       (200, b"MP4")]
    with _app() as test:
        made = test.post("/gateway/openai/v1/videos", json={
            "model": f"{PLAN}/wan3.0-video", "prompt": "waves", "seconds": "5", "size": "1920x1080",
            "input_reference": "data:image/png;base64,UE5H", "prompt_extend": True,
            "negative_prompt": "blur"}).json()
        running = test.get(f"/gateway/openai/v1/videos/{made['id']}").json()
        done = test.get(f"/gateway/openai/v1/videos/{made['id']}").json()
        content = test.get(f"/gateway/openai/v1/videos/{made['id']}/content")
    sent = vendor.calls[0]
    assert sent["url"] == ROOT + "/api/v1/services/aigc/video-generation/video-synthesis"
    assert sent["headers"] == {"Authorization": f"Bearer key-{PLAN}", "X-DashScope-Async": "enable"}
    assert sent["json"] == {"model": "wan3.0-video",
                            "input": {"prompt": "waves", "negative_prompt": "blur",
                                      "media": [{"type": "first_frame", "url": "data:image/png;base64,UE5H"}]},
                            "parameters": {"prompt_extend": True, "resolution": "1080P", "ratio": "16:9",
                                           "duration": 5, "watermark": False}}
    assert made["status"] == "queued" and made["model"] == f"{PLAN}/wan3.0-video"
    assert vendor.calls[1]["url"] == ROOT + "/api/v1/tasks/t-1" and vendor.calls[1]["method"] == "GET"
    assert running["status"] == "in_progress"
    assert done["status"] == "completed" and done["seconds"] == "5" and done["model"] == f"{PLAN}/wan3.0-video"
    assert vendor.calls[4]["url"] == "https://dashscope-result/v.mp4" and content.content == b"MP4"


def test_a_dashscope_video_that_expired_or_was_refused(vendor) -> None:
    vendor.replies += [(200, {"output": {"task_id": "t-2"}}),
                       (200, {"output": {"task_status": "UNKNOWN"}}),
                       (200, {"code": "Arrearage", "message": "the account is in arrears"}),
                       (400, {"code": "InvalidParameter", "message": "duration must be 5 or 10"})]
    with _app() as test:
        made = test.post("/gateway/openai/v1/videos", json={"model": f"{PLAN}/happyhorse-1.1-t2v",
                                                             "prompt": "rain", "size": "720x1280"}).json()
        gone = test.get(f"/gateway/openai/v1/videos/{made['id']}").json()
        broke = test.post("/gateway/openai/v1/videos", json={"model": f"{PLAN}/happyhorse-1.1-t2v", "prompt": "x"})
        refused = test.post("/gateway/openai/v1/videos", json={"model": f"{PLAN}/happyhorse-1.1-t2v",
                                                                "prompt": "x", "seconds": "7"})
        halves = test.post("/gateway/openai/v1/videos", json={"model": f"{PLAN}/happyhorse-1.1-t2v",
                                                               "prompt": "x", "seconds": "4.5"})
    assert vendor.calls[0]["json"]["parameters"] == {"resolution": "720P", "ratio": "9:16", "watermark": False}
    assert gone["status"] == "failed" and gone["error"]["code"] == "expired"
    assert broke.status_code == 502 and "in arrears (Arrearage)" in broke.json()["error"]["message"]
    assert refused.status_code == 400 and "duration must be 5 or 10 (InvalidParameter)" in refused.json()["error"]["message"]
    assert halves.status_code == 400 and len(vendor.calls) == 4


# Gemini's speech

def _pcm_answer(pcm: bytes, rate: int = 24000) -> dict:
    return {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"inlineData": {"mimeType": f"audio/L16;codec=pcm;rate={rate}", "data": base64.b64encode(pcm).decode()}}]}}],
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 30}}


def test_gemini_speaks_on_generate_content_and_answers_a_wav(vendor) -> None:
    vendor.replies += [(200, _pcm_answer(b"\x01\x00\x02\x00")), (200, _pcm_answer(b"\x03\x00", 16000))]
    with _app() as test:
        wav = test.post("/gateway/openai/v1/audio/speech", json={
            "model": "google/gemini-2.5-flash-preview-tts", "input": "hi", "voice": "nova",
            "instructions": "Say cheerfully:", "speed": 1.5})
        pcm = test.post("/gateway/openai/v1/audio/speech", json={
            "model": "gemini-2.5-flash-preview-tts", "input": "hi", "voice": "PUCK", "response_format": "pcm"})
    sent = vendor.calls[0]
    assert sent["url"] == ("https://generativelanguage.googleapis.com/v1beta/models/"
                           "gemini-2.5-flash-preview-tts:generateContent")
    assert sent["headers"] == {"x-goog-api-key": "key-google"}
    assert sent["json"] == {"contents": [{"role": "user", "parts": [{"text": "Say cheerfully: hi"}]}],
                            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {
                                "prebuiltVoiceConfig": {"voiceName": "Zephyr"}}}}}
    body = wav.content
    assert wav.headers["content-type"].startswith("audio/wav")
    assert body[:4] == b"RIFF" and body[8:16] == b"WAVEfmt " and body[-4:] == b"\x01\x00\x02\x00"
    assert struct.unpack("<I", body[24:28])[0] == 24000 and struct.unpack("<I", body[40:44])[0] == 4
    assert vendor.recorded[0][1] == "gemini-2.5-flash-preview-tts" and vendor.recorded[0][4:] == (7, 30)
    assert pcm.content == b"\x03\x00" and pcm.headers["content-type"].startswith("audio/pcm")
    assert vendor.calls[1]["json"]["generationConfig"]["speechConfig"]["voiceConfig"][
        "prebuiltVoiceConfig"]["voiceName"] == "Puck"


def test_gemini_speech_that_gives_no_audio_says_why(vendor) -> None:
    from openprogram.models.gateway import audio
    assert audio.gemini_voice("someone") == "Kore" and audio.gemini_voice("onyx") == "Algenib"
    assert audio.gemini_speech_base("google", "gemini-2.5-flash") == ""
    vendor.replies += [(200, {"candidates": [{"finishReason": "OTHER", "content": {"parts": [{"text": "I can't"}]}}]}),
                       (200, {"promptFeedback": {"blockReason": "SAFETY"}})]
    with _app() as test:
        other = test.post("/gateway/openai/v1/audio/speech", json={
            "model": "google/gemini-2.5-flash-preview-tts", "input": "hi"})
        blocked = test.post("/gateway/openai/v1/audio/speech", json={
            "model": "google/gemini-2.5-flash-preview-tts", "input": "hi"})
        streamed = test.post("/gateway/openai/v1/audio/speech", json={
            "model": "google/gemini-2.5-flash-preview-tts", "input": "hi", "stream_format": "sse"})
        odd = test.post("/gateway/openai/v1/audio/speech", json={
            "model": "google/gemini-2.5-flash-preview-tts", "input": "hi", "response_format": "midi"})
    assert other.status_code == 502 and "Gemini gave no audio (OTHER): I can't" in other.json()["error"]["message"]
    assert blocked.status_code == 502 and "(SAFETY)" in blocked.json()["error"]["message"]
    assert streamed.status_code == 400 and odd.status_code == 400 and len(vendor.calls) == 2
    assert vendor.recorded == []
