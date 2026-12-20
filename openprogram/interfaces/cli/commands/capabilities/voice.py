"""``openprogram voice <verb>`` CLI commands."""
from __future__ import annotations

from pathlib import Path

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _cmd_status(*, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    data = stt.status()
    if as_json:
        emit_json(data)
        return 0
    print(f"Engine:    {data.get('engine', 'auto')} (resolved: {data.get('resolved_engine') or '-'})")
    print(f"Language:  {data.get('language', 'auto')}")
    print(f"Model:     {data.get('model') or '-'}")
    engines = data.get("engines") or []
    if engines:
        print()
        print(format_table(
            ["engine", "usable", "model", "detail"],
            [
                [
                    str(e.get("id") or e.get("engine") or "?"),
                    str(bool(e.get("usable") or e.get("available"))),
                    str(e.get("model") or "-"),
                    str(e.get("reason") or e.get("detail") or "-"),
                ]
                for e in engines
            ],
        ))
    return 0


def _cmd_set(
    *,
    engine: str | None = None,
    language: str | None = None,
    model: str | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt
    from openprogram.state.user.config import update_config

    if engine is None and language is None and model is None:
        return emit_error("Pass at least one of --engine, --language, or --model", as_json=as_json, code=2)

    def _mutate(cfg: dict) -> None:
        voice_cfg = dict(cfg.get("voice") or {})
        if engine is not None:
            voice_cfg["engine"] = engine
        if language is not None:
            voice_cfg["language"] = language
        if model is not None:
            voice_cfg["model"] = model
        cfg["voice"] = voice_cfg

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
        return emit_error(f"Audio file not found: {wav_path!r}", as_json=as_json)
    data = path.read_bytes()
    if len(data) > stt.MAX_AUDIO_BYTES:
        return emit_error(
            f"Audio file exceeds {stt.MAX_AUDIO_BYTES // (1024 * 1024)} MB limit",
            as_json=as_json,
        )
    try:
        if segments:
            result = stt.transcribe_segments(data, language=language or stt.read_settings().language)
        else:
            result = stt.transcribe(data)
    except stt.VoiceError as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(result)
        return 0
    if segments and isinstance(result.get("segments"), list):
        for seg in result["segments"]:
            print(f"[{seg.get('start', 0):.2f}-{seg.get('end', 0):.2f}] {seg.get('text', '')}")
    else:
        print(result.get("text", ""))
    return 0


def _cmd_download_model(model: str | None = None, *, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    target = model or stt.DEFAULT_MODELS["local"]
    try:
        path = stt.download_local_model(target)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json({"model": target, "path": str(path)})
    else:
        print(f"Downloaded local voice model {target!r} -> {path}")
    return 0


def _cmd_remove_models(*, as_json: bool = False) -> int:
    from openprogram.interfaces.speech import speech_to_text as stt

    stt.remove_local_models()
    if as_json:
        emit_json({"removed": True})
    else:
        print("Removed downloaded local voice models.")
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
            as_json=as_json,
        )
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
