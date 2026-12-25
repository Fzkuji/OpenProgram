"""``openprogram voice <verb>`` CLI commands."""
from __future__ import annotations

from pathlib import Path

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.capabilities._words import flag, labelled


def _cmd_status(*, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    from openprogram.interfaces.speech import text_to_speech as tts

    data = {**stt.status(), "speech": tts.status()}
    if as_json:
        emit_json(data)
        return 0
    engine, resolved = data.get("engine", "auto"), data.get("resolved_engine") or "-"
    print(labelled("Engine:", "引擎：", tr(f"{engine} (resolved: {resolved})", f"{engine}（实际使用：{resolved}）"), 11))
    print(labelled("Language:", "语言：", data.get("language", "auto"), 11))
    print(labelled("Model:", "模型：", data.get("model") or "-", 11))
    engines = data.get("engines") or []
    if engines:
        print()
        print(format_table(
            [tr("engine", "引擎"), tr("usable", "可用"), tr("model", "模型"), tr("detail", "说明")],
            [
                [
                    str(e.get("id") or e.get("engine") or "?"),
                    flag(bool(e.get("usable") or e.get("available"))),
                    str(e.get("model") or "-"),
                    str(e.get("reason") or e.get("detail") or "-"),
                ]
                for e in engines
            ],
        ))
    speech = data["speech"]
    usable = {row["id"]: row["available"] for row in speech["engines"]}
    reader = speech["provider"]
    note = (tr("the system voice, in the App and the browser", "App 和浏览器使用系统语音") if reader == "none"
            else tr("not offered", "不提供") if reader not in usable
            else tr("ready", "可用") if usable[reader] else tr("no API key", "没有 API 密钥"))
    print()
    print(tr(f"Read aloud: {reader} ({note}); voice: {speech['voice'] or 'default'}",
             f"朗读：{reader}（{note}）；声音：{speech['voice'] or '默认'}"))
    return 0


def _cmd_set(
    *,
    engine: str | None = None,
    language: str | None = None,
    model: str | None = None,
    reader: str | None = None,
    reader_voice: str | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.state.user.config import update_config

    if engine is None and language is None and model is None and reader is None and reader_voice is None:
        return emit_error(tr("Pass at least one of --engine, --language, --model, --reader, or --reader-voice",
                             "请至少提供 --engine、--language、--model、--reader、--reader-voice 中的一个"),
                          as_json=as_json, code=2)

    def _mutate(cfg: dict) -> None:
        voice_cfg = dict(cfg.get("voice") or {})
        if engine is not None:
            voice_cfg["engine"] = engine
        if language is not None:
            voice_cfg["language"] = language
        if model is not None:
            voice_cfg["model"] = model
        cfg["voice"] = voice_cfg
        if reader is None and reader_voice is None:
            return
        tts_cfg = dict(cfg.get("tts") or {})
        if reader is not None and reader != (tts_cfg.get("provider") or "none"):
            tts_cfg["provider"] = reader
            tts_cfg.pop("voice", None)  # a voice belongs to its service
        if reader_voice is not None:
            tts_cfg["voice"] = reader_voice
        cfg["tts"] = tts_cfg

    update_config(_mutate)
    return _cmd_status(as_json=as_json)


def _cmd_transcribe(
    wav_path: str,
    *,
    language: str | None = None,
    segments: bool = False,
    as_json: bool = False,
) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    path = Path(wav_path).expanduser()
    if not path.is_file():
        return emit_error(tr(f"Audio file not found: {wav_path!r}", f"找不到音频文件：{wav_path!r}"), as_json=as_json)
    data = path.read_bytes()
    if len(data) > stt.MAX_AUDIO_BYTES:
        return emit_error(
            tr(f"Audio file exceeds {stt.MAX_AUDIO_BYTES // (1024 * 1024)} MB limit",
               f"音频文件超过 {stt.MAX_AUDIO_BYTES // (1024 * 1024)} MB 的上限"),
            as_json=as_json,
        )
    try:
        if segments:
            result = stt.transcribe_segments(data, language=language or stt.read_settings().language)
        else:
            result = stt.transcribe(data)
    except stt.VoiceError as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(result)
        return 0
    if segments and isinstance(result.get("segments"), list):
        for seg in result["segments"]:
            print(f"[{seg.get('start', 0):.2f}-{seg.get('end', 0):.2f}] {seg.get('text', '')}")
    else:
        print(result.get("text", ""))
    return 0


def _cmd_speak(text: str, *, output: str | None = None, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import text_to_speech as tts

    if text == "-":
        import sys
        text = sys.stdin.read()
    if not text.strip():
        return emit_error(tr("There is no text to read aloud.", "没有可以朗读的文字。"), as_json=as_json, code=2)
    try:
        if output:
            target = Path(output).expanduser()
            target.write_bytes(tts.audio(text))
        else:
            target = None
            tts.play(text)
    except tts.SpeechError as exc:
        hint = tr(" Or run: openprogram voice set --reader openai", " 也可以运行：openprogram voice set --reader openai") if exc.code == "no_engine" else ""
        return emit_error(f"{said(exc)}{hint}", as_json=as_json)
    except OSError as exc:
        return emit_error(tr(f"The audio could not be written: {exc}", f"无法写入音频：{exc}"), as_json=as_json)
    if as_json:
        emit_json({"spoken": target is None, "path": str(target) if target else None})
    elif target:
        print(tr(f"Wrote {target}", f"已写入 {target}"))
    return 0


def _cmd_download_model(model: str | None = None, *, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    target = model or stt.DEFAULT_MODELS["local"]
    try:
        path = stt.download_local_model(target)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json({"model": target, "path": str(path)})
    else:
        print(tr(f"Downloaded local voice model {target!r} -> {path}", f"已下载本地语音模型 {target!r} -> {path}"))
    return 0


def _cmd_remove_models(*, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    stt.remove_local_models()
    if as_json:
        emit_json({"removed": True})
    else:
        print(tr("Removed downloaded local voice models.", "已删除下载的本地语音模型。"))
    return 0


def dispatch_voice(args, parser) -> int:
    verb = getattr(args, "voice_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "status":
        return _cmd_status(as_json=as_json)
    if verb == "set":
        return _cmd_set(
            engine=getattr(args, "engine", None),
            language=getattr(args, "language", None),
            model=getattr(args, "model", None),
            reader=getattr(args, "reader", None),
            reader_voice=getattr(args, "reader_voice", None),
            as_json=as_json,
        )
    if verb == "speak":
        return _cmd_speak(args.text, output=getattr(args, "output", None), as_json=as_json)
    if verb == "transcribe":
        return _cmd_transcribe(
            args.wav_path,
            language=getattr(args, "language", None),
            segments=getattr(args, "segments", False),
            as_json=as_json,
        )
    if verb == "download-model":
        return _cmd_download_model(getattr(args, "model", None), as_json=as_json)
    if verb == "remove-models":
        return _cmd_remove_models(as_json=as_json)
    parser.print_commands()
    return 2
