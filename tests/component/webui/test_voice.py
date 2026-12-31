"""Speech to text for composer voice input (openprogram.interfaces.speech.speech_to_text)."""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.speech import speech_to_text as voice


def _cfg(**values):
    return {"voice": values}


@pytest.fixture
def no_local(monkeypatch):
    """No whisper.cpp here and none to download, as on an Intel Mac without Homebrew's."""
    monkeypatch.setattr(voice, "local_cli", lambda: None)
    monkeypatch.setattr(voice, "local_package_installed", lambda: False)
    monkeypatch.setattr(voice, "local_package_offered", lambda: False)


def test_settings_fall_back_to_auto_for_unknown_values():
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(engine="nope", language="xx", model=3)):
        settings = voice.read_settings()
    assert settings == voice.VoiceSettings("auto", "auto", "")


def test_auto_prefers_openai_then_groq(monkeypatch, no_local):
    keys = {"openai": "sk-a", "groq": "gk"}
    monkeypatch.setattr(voice, "_provider_key", keys.get)
    with patch("openprogram.state.user.config.read_config", return_value={}):
        assert voice.resolve_engine() == "openai"
        keys.pop("openai")
        assert voice.resolve_engine() == "groq"
        keys.pop("groq")
        assert voice.resolve_engine() is None


def test_auto_prefers_a_local_model_that_is_already_downloaded(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "_provider_key", lambda _: "sk")
    monkeypatch.setattr(voice, "local_cli", lambda: "/usr/bin/whisper-cli")
    model = tmp_path / "ggml-large-v3-turbo-q5_0.bin"
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    with patch("openprogram.state.user.config.read_config", return_value={}):
        assert voice.resolve_engine() == "openai"
        model.write_bytes(b"x")
        assert voice.resolve_engine() == "local"


def test_model_override_applies_only_to_its_engine():
    chosen = voice.VoiceSettings(engine="groq", model="distil-whisper")
    assert voice.model_for("groq", chosen) == "distil-whisper"
    assert voice.model_for("openai", chosen) == voice.DEFAULT_MODELS["openai"]
    assert voice.model_for("openai", voice.VoiceSettings(model="x")) == voice.DEFAULT_MODELS["openai"]


def test_transcribe_posts_wav_to_the_openai_endpoint(monkeypatch, no_local):
    monkeypatch.setattr(voice, "_provider_key", lambda pid: "sk-test" if pid == "openai" else None)
    sent = {}

    class Response:
        status_code = 200

        def json(self):
            return {"text": " 你好 "}

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, *, headers, data, files):
            sent.update(url=url, headers=headers, data=data, files=files)
            return Response()

    def fake_safe_client(consumer, *, timeout):
        sent.update(consumer=consumer, timeout=timeout)
        return FakeClient()

    # The request goes through the managed transport, never a bare httpx call.
    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", fake_safe_client)
    monkeypatch.setattr("httpx.post", None)
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(language="zh", cloud_policy="cloud_allowed")):
        result = voice.transcribe(b"RIFF....")
    assert result == {"text": "你好", "engine": "openai", "model": "gpt-4o-mini-transcribe"}
    assert sent["consumer"] == "tool.voice_api.fixed" and sent["timeout"] == 120
    assert sent["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert sent["headers"]["Authorization"] == "Bearer sk-test"
    assert sent["data"] == {"model": "gpt-4o-mini-transcribe", "response_format": "json", "language": "zh",
                            "prompt": voice._LANGUAGE_PROMPTS["zh"]}
    assert sent["files"]["file"][2] == "audio/wav"


def test_transcribe_without_any_engine_explains_the_fix(monkeypatch, no_local):
    monkeypatch.setattr(voice, "_provider_key", lambda _: None)
    with patch("openprogram.state.user.config.read_config", return_value={}):
        with pytest.raises(voice.VoiceError, match="Settings"):
            voice.transcribe(b"RIFF")


@pytest.mark.parametrize("status, code", [(401, "key_refused"), (429, "limit"), (500, "")])
def test_a_refused_phrase_carries_its_reason(monkeypatch, no_local, status, code):
    import contextlib
    import types

    answer = types.SimpleNamespace(status_code=status, text="no", json=lambda: {"error": {"message": "no"}})
    monkeypatch.setattr(voice, "_provider_key", lambda pid: "sk" if pid == "groq" else None)
    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client",
                        lambda *_, **__: contextlib.nullcontext(types.SimpleNamespace(post=lambda *a, **k: answer)))
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(engine="groq", cloud_policy="cloud_allowed")):
        with pytest.raises(voice.VoiceError) as failed:
            voice.transcribe(b"RIFF")
    assert (failed.value.code, failed.value.service) == (code, "Groq")


def test_the_status_tells_how_far_the_local_model_is(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "local_model_path", lambda name: tmp_path / name)
    settings = voice.VoiceSettings()
    row = voice.engine_status(settings)[-1]
    assert (row["model_ready"], row["download_mb"], row["progress"]) == (False, 547, None)
    monkeypatch.setitem(voice._FRACTIONS, voice.DEFAULT_MODELS["local"], 0.5)
    assert voice.engine_status(settings)[-1]["progress"] == 0.5


def test_empty_audio_is_empty_text():
    assert voice.transcribe(b"")["text"] == ""


def test_routes_report_status_and_errors(monkeypatch, no_local):
    from openprogram.interfaces.server.routes.settings import voice as routes

    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    monkeypatch.setattr(voice, "_provider_key", lambda _: None)
    with patch("openprogram.state.user.config.read_config", return_value={}):
        status = client.get("/api/voice/status").json()
        assert status["resolved_engine"] is None
        assert [row["id"] for row in status["engines"]] == ["openai", "groq", "local"]
        failed = client.post("/api/voice/transcribe", content=b"RIFF", headers={"Content-Type": "audio/wav"})
    assert failed.status_code == 422
    assert "Settings" in failed.json()["error"]
    assert (failed.json()["code"], failed.json()["service"]) == ("no_engine", "")

    monkeypatch.setattr(voice, "transcribe", lambda audio: {"text": "hi", "engine": "openai", "model": "m"})
    ok = client.post("/api/voice/transcribe", content=b"RIFF", headers={"Content-Type": "audio/wav"})
    assert ok.json()["text"] == "hi"


def test_local_engine_asks_for_simplified_chinese(monkeypatch, tmp_path):
    model = tmp_path / "ggml-m.bin"
    model.write_bytes(b"x")
    monkeypatch.setattr(voice, "local_cli", lambda: "/usr/bin/whisper-cli")
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    seen = {}

    def fake_run(argv, **_):
        seen["argv"] = argv

        class Done:
            returncode = 0
            stdout = "帮我整理一下\n"
            stderr = ""
        return Done()

    monkeypatch.setattr(voice.subprocess, "run", fake_run)
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(engine="local", language="zh")):
        assert voice.transcribe(b"RIFF")["text"] == "帮我整理一下"
    argv = seen["argv"]
    assert argv[argv.index("-l") + 1] == "zh"
    assert argv[argv.index("--prompt") + 1] == voice._LANGUAGE_PROMPTS["zh"]


class _FakeStream:
    def __init__(self, chunks, *, status=200, length=None, pause=0.0):
        self.chunks, self.status_code, self.pause = chunks, status, pause
        self.headers = {} if length is None else {"content-length": str(length)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, _size):
        import time

        for chunk in self.chunks:
            time.sleep(self.pause)
            yield chunk


def test_concurrent_phrases_download_the_local_model_once(monkeypatch, tmp_path):
    import threading

    import httpx

    model = tmp_path / "models" / "ggml-tiny.bin"
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    calls = []
    body = [b"a" * 10, b"b" * 10, b"c" * 10]
    import hashlib
    monkeypatch.setitem(voice.LOCAL_MODEL_SHA256, "tiny", hashlib.sha256(b"".join(body)).hexdigest())

    def fake_stream(*args, **kwargs):
        calls.append(args)
        return _FakeStream(body, length=30, pause=0.02)

    monkeypatch.setattr(httpx, "stream", fake_stream)
    results, errors = [], []

    def worker():
        try:
            results.append(voice.download_local_model("tiny"))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(calls) == 1
    assert results == [model] * 5
    assert model.read_bytes() == b"".join(body)
    assert list(model.parent.glob("*.part")) == []


def test_a_model_that_is_not_the_checked_one_is_rejected_and_leaves_nothing(monkeypatch, tmp_path):
    import httpx

    model = tmp_path / "ggml-tiny.bin"
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: _FakeStream([b"abc"], length=3))
    with pytest.raises(voice.VoiceError, match="not the one this version was checked with"):
        voice.download_local_model("tiny")
    assert not model.exists() and list(tmp_path.glob("*.part")) == []


def test_every_offered_model_has_a_checksum_and_is_fetched_at_the_pinned_revision():
    assert set(voice.LOCAL_MODEL_SHA256) == set(voice.LOCAL_MODEL_SIZES)
    assert voice._MODEL_REVISION in voice._MODEL_URL and "/main/" not in voice._MODEL_URL


def test_a_short_model_download_is_rejected_and_leaves_nothing(monkeypatch, tmp_path):
    import httpx

    model = tmp_path / "ggml-tiny.bin"
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: _FakeStream([b"abc"], length=100))
    with pytest.raises(voice.VoiceError, match="incomplete"):
        voice.download_local_model("tiny")
    assert not model.exists()
    assert list(tmp_path.glob("*.part")) == []


def test_an_unexpected_download_failure_is_a_voice_error(monkeypatch, tmp_path):
    import httpx

    model = tmp_path / "ggml-tiny.bin"
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(httpx, "stream", broken)
    with pytest.raises(voice.VoiceError, match="disk full"):
        voice.download_local_model("tiny")
    assert list(tmp_path.glob("*.part")) == []


def test_without_whisper_cli_the_local_engine_downloads_whisper_cpp_and_runs_it_apart(monkeypatch, tmp_path):
    model = tmp_path / "ggml-m.bin"
    model.write_bytes(b"x")
    installed = []
    monkeypatch.setattr(voice, "local_cli", lambda: None)
    monkeypatch.setattr(voice, "local_package_offered", lambda: True)
    from types import SimpleNamespace
    monkeypatch.setattr(voice, "LOCAL_PACKAGES", SimpleNamespace(
        install=lambda: installed.append(True), available=lambda: bool(installed), folder=lambda: tmp_path / "pk",
        paths=lambda: (tmp_path / "numpy", tmp_path / "pk")))
    monkeypatch.setattr(voice, "_announce_download", lambda: None)
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    # Offered before anything is downloaded, and said to download both on first use.
    local = voice.engine_status(voice.VoiceSettings())[-1]
    assert (local["available"], local["model_ready"]) == (True, False)
    assert local["detail"].startswith("downloads whisper.cpp")
    seen = {}

    def fake_run(argv, **_):
        seen["argv"] = argv

        class Done:
            returncode = 0
            stdout = "[00:00:00.000 --> 00:00:01.500]  你好\n"
            stderr = ""
        return Done()

    monkeypatch.setattr(voice.subprocess, "run", fake_run)
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(engine="local", language="zh")):
        result = voice.transcribe_segments(b"RIFF", language="zh")
    assert installed == [True]
    argv = seen["argv"]
    # A process of its own, so a crash or a stuck model cannot take the Worker down.
    assert argv[1:4] == ["-I", "-m", "openprogram.interfaces.speech.whisper_runner"]
    # pywhispercpp's folder and the shared numpy's.
    assert argv[4] == os.pathsep.join([str(tmp_path / "numpy"), str(tmp_path / "pk")])
    assert argv[-1] == voice._LANGUAGE_PROMPTS["zh"] and argv[-2] == "1"
    assert result["segments"][0]["text"] == "你好"


def test_the_runner_prints_what_whisper_cli_prints():
    from openprogram.interfaces.speech import whisper_runner

    assert whisper_runner._stamp(0) == "00:00:00.000"
    assert whisper_runner._stamp(366_150) == "01:01:01.500"
    assert voice.parse_timed_lines(f"[{whisper_runner._stamp(10)} --> {whisper_runner._stamp(150)}]  hi") == [
        {"start_ms": 100, "end_ms": 1500, "text": "hi"}]


def test_the_runner_reads_any_wav_as_16_khz_mono(tmp_path):
    pytest.importorskip("numpy")  # comes with the speech recognition, which is installed apart
    import struct
    import wave

    from openprogram.interfaces.speech import whisper_runner

    path = tmp_path / "stereo.wav"
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(2)
        writer.setsampwidth(2)
        writer.setframerate(48_000)
        writer.writeframes(struct.pack("<" + "h" * 9600, *([16384, 16384] * 4800)))
    samples = whisper_runner.read_wav(str(path))
    # A tenth of a second, half the full scale, in one channel.
    assert len(samples) == 1600 and samples.dtype.name == "float32"
    assert abs(float(samples.mean()) - 0.5) < 1e-3


def test_transcribe_normalizes_language_and_auto_omits_http_language_and_prompt(monkeypatch, no_local):
    monkeypatch.setattr(voice, "_provider_key", lambda pid: f"{pid}-key")
    sent = []

    class Response:
        status_code = 200

        def json(self):
            return {"text": "hello"}

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, *, headers, data, files):
            sent.append((url, dict(data)))
            return Response()

    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", lambda *_a, **_k: FakeClient())
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(engine="groq", language="zh", cloud_policy="cloud_allowed")):
        assert voice.transcribe(b"RIFF", language="auto")["text"] == "hello"
        assert voice.transcribe(b"RIFF", language="EN")["text"] == "hello"
        assert voice.transcribe(b"RIFF", language="zh-CN")["text"] == "hello"
    assert sent[0] == (
        "https://api.groq.com/openai/v1/audio/transcriptions",
        {"model": "whisper-large-v3-turbo", "response_format": "json"},
    )
    assert sent[1][1] == {"model": "whisper-large-v3-turbo", "response_format": "json", "language": "en"}
    assert sent[2][1] == {
        "model": "whisper-large-v3-turbo",
        "response_format": "json",
        "language": "zh",
        "prompt": voice._LANGUAGE_PROMPTS["zh"],
    }


def test_local_engine_auto_passes_auto_without_prompt(monkeypatch, tmp_path):
    model = tmp_path / "ggml-m.bin"
    model.write_bytes(b"x")
    monkeypatch.setattr(voice, "local_cli", lambda: "/usr/bin/whisper-cli")
    monkeypatch.setattr(voice, "local_model_path", lambda name: model)
    seen = {}

    def fake_run(argv, **_):
        seen["argv"] = argv

        class Done:
            returncode = 0
            stdout = "hello\n"
            stderr = ""
        return Done()

    monkeypatch.setattr(voice.subprocess, "run", fake_run)
    with patch("openprogram.state.user.config.read_config", return_value=_cfg(engine="local", language="zh")):
        assert voice.transcribe(b"RIFF", language="auto")["text"] == "hello"
    assert seen["argv"][seen["argv"].index("-l") + 1] == "auto"
    assert "--prompt" not in seen["argv"]


def test_reading_aloud_names_its_engine_and_returns_audio(monkeypatch, no_local):
    from openprogram.interfaces.server.routes.settings import voice as routes
    from openprogram.interfaces.speech import text_to_speech

    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    monkeypatch.setattr(voice, "_provider_key", lambda _: None)
    monkeypatch.setattr(voice, "read_cloud_policy", lambda **_: ("cloud_allowed", frozenset()))
    monkeypatch.setattr(text_to_speech, "_read_tts_cfg", lambda: {"provider": "elevenlabs", "api_key_env": "OPENAI_API_KEY"})
    asked = []
    monkeypatch.setattr(text_to_speech, "_api_key", lambda name: asked.append(name) or None)
    with patch("openprogram.state.user.config.read_config", return_value={}):
        speech = client.get("/api/voice/status").json()["speech"]
    assert speech["provider"] == "elevenlabs"
    assert [row["id"] for row in speech["engines"]] == ["openai", "elevenlabs"]

    with monkeypatch.context() as patched:
        patched.setattr(text_to_speech, "audio", lambda text: b"ID3")
        said = client.post("/api/voice/speak", json={"text": "hi"})
    assert said.content == b"ID3" and said.headers["content-type"] == "audio/mpeg"
    refused = client.post("/api/voice/speak", json={"text": "no"})
    assert refused.status_code == 422
    assert refused.json() == {"error": "There is no API key for ElevenLabs. Add one in Settings → Voice.",
                              "code": "no_key", "service": "ElevenLabs"}
    assert client.post("/api/voice/speak", json={"text": "x" * 4001}).status_code == 422

    # The key saved for one service is never sent to another.
    asked.clear()
    with pytest.raises(text_to_speech.SpeechError):
        text_to_speech._elevenlabs_tts("hi", {"api_key_env": "OPENAI_API_KEY"})
    assert asked == ["ELEVENLABS_API_KEY"]
    assert text_to_speech._key_name("openai", {"api_key_env": "MY_KEY"}) == "MY_KEY"


@pytest.mark.parametrize("status, code", [(401, "key_refused"), (429, "limit"), (402, "limit"), (500, "http")])
def test_a_refusal_of_the_voice_service_is_told_by_its_reason(monkeypatch, status, code):
    import types
    from openprogram.host.security import safe_http
    from openprogram.interfaces.speech import text_to_speech

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, _url, **_options):
            return types.SimpleNamespace(status_code=status)

    monkeypatch.setattr(safe_http, "safe_client", lambda _consumer: Client())
    monkeypatch.setattr(voice, "read_cloud_policy", lambda **_: ("cloud_allowed", frozenset()))
    monkeypatch.setattr(text_to_speech, "_api_key", lambda _name: "key")
    monkeypatch.setattr(text_to_speech, "_read_tts_cfg", lambda: {"provider": "elevenlabs"})
    with pytest.raises(text_to_speech.SpeechError) as raised:
        text_to_speech.audio("hi")
    assert (raised.value.code, raised.value.service) == (code, "ElevenLabs")


def test_a_voice_service_that_is_not_offered_gives_a_reason(monkeypatch):
    from openprogram.interfaces.speech import text_to_speech
    monkeypatch.setattr(text_to_speech, "_read_tts_cfg", lambda: {"provider": "edge-tts"})
    with pytest.raises(text_to_speech.SpeechError, match="edge-tts"):
        text_to_speech.audio("hi")


def test_the_elevenlabs_key_of_the_settings_page_reaches_the_reader(monkeypatch, tmp_path):
    """Saved and removed through the routes Settings → Voice uses, into the credential store."""
    from openprogram.interfaces.server.routes.identity import providers
    from openprogram.interfaces.server.routes.settings import config, voice

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.setattr(providers, "_require_owner", lambda request: None)
    monkeypatch.setattr(config, "require_owner_route", lambda request, permission="", **_: ("owner", None))
    app = FastAPI()
    for module in (config, voice, providers):
        module.register(app)
    client = TestClient(app)

    def available():
        rows = client.get("/api/voice/status").json()["speech"]["engines"]
        return {row["id"]: row["available"] for row in rows}["elevenlabs"]

    assert available() is False
    assert client.post("/api/config", json={"api_keys": {"ELEVENLABS_API_KEY": "voice-key-000001"}}).status_code == 200
    assert available() is True
    shown = client.get("/api/config/key/ELEVENLABS_API_KEY").json()
    assert shown["has_value"] and "voice-key" not in shown["masked"]
    assert client.delete("/api/config/key/ELEVENLABS_API_KEY").status_code < 300
    assert available() is False
