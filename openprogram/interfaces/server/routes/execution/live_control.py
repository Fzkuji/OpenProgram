"""Live Control routes — real-time voice and continuous screen control.

Endpoints:
  GET  /api/live-control/supported                     whether this computer can run a session
  GET  /api/live-control/status                        availability, active session, models, voice
  POST /api/live-control/stop                          stop active session if running
  POST /api/live-control/sessions                      start a live-control session
  GET  /api/live-control/sessions/{id}                 session snapshot (no-store)
  POST /api/live-control/sessions/{id}/utterance       submit or steer with text utterance
  POST /api/live-control/sessions/{id}/audio           transcribe WAV phrase and dispatch
  POST /api/live-control/sessions/{id}/mode            switch mode (dry-run | background | drive)
  POST /api/live-control/sessions/{id}/confirm/{cid}   approve (once or always) or cancel pending confirmation
  POST /api/live-control/sessions/{id}/pause           pause execution
  POST /api/live-control/sessions/{id}/resume          resume execution
  POST /api/live-control/sessions/{id}/stop            stop session and clean up
  GET  /api/live-control/sessions/{id}/events          SSE stream (snapshot + incremental events)
  WS   /ws/live-control/{id}                           bidirectional JSON control + binary/base64 PCM16

The implementation lives in the built-in ``live_control`` application,
reached exclusively via ``openprogram.programs._host.services.lookup("live_control")``.
When that application is disabled, every endpoint returns 404.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import importlib
import json
import logging
import sys

from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.host._platform.language import said, tr

_log = logging.getLogger(__name__)
_STREAM_KEEPALIVE_SECONDS = 30.0
NOT_ENABLED = {"error": "Live Control is not enabled.", "reason_code": "live_control_not_enabled"}

OPENAI_REALTIME_MODEL = "openai/gpt-realtime-2.1"
GEMINI_REALTIME_MODEL = "google/gemini-live-1"
VOICE_MODEL_CHOICES = ("auto", OPENAI_REALTIME_MODEL, GEMINI_REALTIME_MODEL, "cascaded")
# Gemini Live stays opt-in under `auto` until verified with a live Google API key.
GEMINI_LIVE_VERIFIED = False


def _has_provider_api_key(provider: str) -> bool:
    try:
        from openprogram.models.gateway import media

        return bool(media._key(provider))
    except Exception:
        return False


def _voice_model_setting() -> str:
    try:
        from openprogram.state import settings as state_settings

        raw = state_settings.setting_value("live_control.voice_model")
    except Exception:
        raw = None
    val = str(raw or "auto").strip()
    return val or "auto"


def _voice_model_status() -> dict[str, object]:
    setting_val = _voice_model_setting()
    has_openai = _has_provider_api_key("openai")
    has_google = _has_provider_api_key("google")
    gemini_verified = bool(GEMINI_LIVE_VERIFIED)
    resolved: str | None
    if setting_val == "cascaded":
        resolved = None
    elif setting_val == "auto":
        if has_openai:
            resolved = OPENAI_REALTIME_MODEL
        elif has_google and gemini_verified:
            resolved = GEMINI_REALTIME_MODEL
        else:
            resolved = None
    else:
        resolved = setting_val
    return {
        "setting": setting_val,
        "resolved": resolved,
        "transport": "realtime" if resolved else "cascaded",
        "openai_key": has_openai,
        "google_key": has_google,
        "gemini_verified": gemini_verified,
        "choices": list(VOICE_MODEL_CHOICES),
    }


def _audio_rates(snap: dict, sess=None) -> dict[str, int]:
    existing = snap.get("audio")
    if isinstance(existing, dict):
        in_r = existing.get("input_rate")
        out_r = existing.get("output_rate")
        if isinstance(in_r, int) and in_r > 0 and isinstance(out_r, int) and out_r > 0:
            return {"input_rate": in_r, "output_rate": out_r}
    rt = getattr(sess, "_realtime", None) if sess is not None else None
    backend = getattr(rt, "backend", None) if rt is not None else None
    in_rate = getattr(backend, "input_sample_rate", None) or getattr(backend, "INPUT_SAMPLE_RATE", None)
    out_rate = getattr(backend, "output_sample_rate", None) or getattr(backend, "OUTPUT_SAMPLE_RATE", None)
    if isinstance(in_rate, int) and in_rate > 0 and isinstance(out_rate, int) and out_rate > 0:
        return {"input_rate": in_rate, "output_rate": out_rate}
    model = str(snap.get("realtime_model") or "").lower()
    if model.startswith("google/") or "gemini" in model:
        return {"input_rate": 16000, "output_rate": 24000}
    return {"input_rate": 24000, "output_rate": 24000}


def _enrich_snapshot(snap: dict | None, sess=None) -> dict | None:
    if not isinstance(snap, dict):
        return snap
    enriched = dict(snap)
    enriched["audio"] = _audio_rates(snap, sess)
    return enriched


async def _send_truncate(sess, item_id: str, ms: int, *, content_index: int = 0) -> None:
    """Forward client-reported playback duration to the realtime backend as a truncate event."""
    sess_fn = getattr(sess, "truncate_audio", None)
    if callable(sess_fn):
        await sess_fn(item_id, ms, content_index=content_index)
        return
    rt = getattr(sess, "_realtime", None)
    backend = getattr(rt, "backend", None) if rt is not None else None
    if backend is None:
        return
    for name in ("truncate_audio", "truncate"):
        fn = getattr(backend, name, None)
        if callable(fn):
            await fn(item_id, ms, content_index=content_index)
            return
    upstream = getattr(backend, "_upstream", None)
    send = getattr(upstream, "send", None) if upstream is not None else None
    if callable(send):
        try:
            await send(json.dumps({
                "type": "conversation.item.truncate",
                "item_id": item_id,
                "content_index": content_index,
                "audio_end_ms": ms,
            }))
        except Exception:
            _log.debug("conversation.item.truncate send failed", exc_info=True)


def _service():
    from openprogram.programs._host import services as _services
    return _services.lookup("live_control")


async def _async_service():
    """Look up ``live_control`` without blocking the asyncio loop on initial Programs import."""
    prog = sys.modules.get("openprogram.programs")
    if prog is None or getattr(prog, "apply_default_deferral", None) is None:
        return await asyncio.to_thread(_service)
    return _service()


def _local_owner(request) -> JSONResponse | None:
    from openprogram.interfaces.server.owner_auth import require_local_owner_request
    from openprogram.operations.self_update.control.projection import ProjectionAccessError
    try:
        require_local_owner_request(request, message="Live Control is only available to the local owner.")
    except ProjectionAccessError:
        return JSONResponse(
            {"error": tr("Live Control is only available to the local owner on this computer.", "只有这台电脑上的所有者可以使用实时控制。")},
            status_code=403,
        )
    return None


def _missing() -> JSONResponse:
    return JSONResponse({"error": tr("Unknown Live Control session.", "没有这次实时控制。")}, status_code=404)


def register(app):
    @app.get("/api/live-control/supported")
    async def api_live_control_supported(request: Request):
        """What a menu's row needs: no access check, no frameworks loaded."""
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        support = await asyncio.to_thread(svc.support)
        return JSONResponse({"supported": bool(support["available"])}, headers={"Cache-Control": "no-store"})

    @app.get("/api/live-control/status")
    async def api_live_control_status(request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        status = await asyncio.to_thread(svc.status)
        if "voice" not in status:
            from openprogram.interfaces.speech import speech_to_text
            status["voice"] = await asyncio.to_thread(speech_to_text.status)
        if status.get("active"):
            status["active"] = _enrich_snapshot(status["active"], svc.active())
        status["voice_model"] = await asyncio.to_thread(_voice_model_status)
        return JSONResponse(status, headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/stop")
    async def api_live_control_stop_active(request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        snap = await svc.stop_active(reason="stopped")
        return JSONResponse({"stopped": snap is not None, "snapshot": _enrich_snapshot(snap)})

    @app.post("/api/live-control/sessions")
    async def api_live_control_start(request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        raw_mode = body.get("mode")
        mode = None if raw_mode is None or raw_mode == "" else str(raw_mode)
        transport = str(body.get("transport") or "cascaded")
        target_app = body.get("target_app")
        display_id = body.get("display_id") if type(body.get("display_id")) is int else None
        planner_model = str(body.get("planner_model") or "")
        decider_model = str(body.get("decider_model") or "local")
        drive_consent = body.get("drive_consent") is True
        ambient_filter = body.get("ambient_filter") is True
        conversation = body.get("origin_session_id")
        conversation = conversation if isinstance(conversation, str) else ""
        continues = body.get("continues")
        continues = continues if isinstance(continues, str) else ""
        realtime_raw = body.get("realtime") or body.get("realtime_model")
        realtime_model = realtime_raw if isinstance(realtime_raw, str) and realtime_raw.strip() else None
        if transport == "realtime" and realtime_model is None:
            resolved = (await asyncio.to_thread(_voice_model_status)).get("resolved")
            if isinstance(resolved, str) and resolved:
                realtime_model = resolved
        try:
            sess = await svc.start(
                mode=mode,
                transport=transport,
                target_app=target_app,
                display_id=display_id,
                planner_model=planner_model,
                decider_model=decider_model,
                drive_consent=drive_consent,
                realtime_model=realtime_model,
                ambient_filter=ambient_filter,
                conversation=conversation,
                continues=continues,
            )
        except svc.LiveControlError as exc:
            payload = {"error": exc.message, "code": exc.code}
            if exc.capability:
                payload["capability"] = exc.capability
            return JSONResponse(payload, status_code=exc.status_code)
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess), headers={"Cache-Control": "no-store"})

    @app.get("/api/live-control/sessions/{session_id}")
    async def api_live_control_get(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess), headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/sessions/{session_id}/utterance")
    async def api_live_control_utterance(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Expected JSON object."}, status_code=400)
        text = str(body.get("text") or "")
        final = body.get("final", True) is not False
        try:
            res = await sess.submit_utterance(text, final=final)
        except svc.LiveControlError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        return JSONResponse(res)

    @app.post("/api/live-control/sessions/{session_id}/audio")
    async def api_live_control_audio(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        from openprogram.interfaces.speech import speech_to_text as voice
        audio = await request.body()
        if len(audio) > voice.MAX_AUDIO_BYTES:
            return JSONResponse({"error": tr("The recording is too long to transcribe in one piece.", "录音太长，无法一次转写。")}, status_code=413)
        try:
            transcribed = await asyncio.to_thread(voice.transcribe, audio)
        except voice.VoiceError as exc:
            return JSONResponse({"error": said(exc)}, status_code=422)
        text = str(transcribed.get("text") or "").strip()
        if not text:
            return JSONResponse({"text": "", "accepted": False})
        try:
            outcome = await sess.submit_utterance(text, final=True)
        except svc.LiveControlError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code, "text": text}, status_code=exc.status_code)
        return JSONResponse({"text": text, **outcome})

    @app.post("/api/live-control/sessions/{session_id}/mode")
    async def api_live_control_mode(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        if not isinstance(body, dict) or "mode" not in body:
            return JSONResponse({"error": "mode is required."}, status_code=400)
        mode = str(body["mode"])
        drive_consent = body.get("drive_consent") if "drive_consent" in body else None
        if drive_consent is not None and type(drive_consent) is not bool:
            return JSONResponse({"error": "drive_consent must be boolean."}, status_code=400)
        try:
            sess.set_mode(mode, drive_consent=drive_consent)
        except svc.LiveControlError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess))

    @app.post("/api/live-control/sessions/{session_id}/model")
    async def api_live_control_model(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        if not isinstance(body, dict) or not str(body.get("planner_model") or "").strip():
            return JSONResponse({"error": "planner_model is required."}, status_code=400)
        model_ref = str(body["planner_model"]).strip()
        try:
            sess.set_planner_model(model_ref)
        except svc.LiveControlError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        remember = getattr(svc, "remember_planner_model", None)
        if callable(remember):
            await asyncio.to_thread(remember, model_ref)
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess))

    @app.post("/api/live-control/sessions/{session_id}/overlay")
    async def api_live_control_overlay(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Expected JSON object."}, status_code=400)
        payload = dict(body)
        payload.setdefault("persistent", True)
        if payload.get("center"):
            newest = sess.ring.newest()
            if newest is not None:
                cx, cy = newest.to_screen_point(newest.width / 2.0, newest.height / 2.0)
            else:
                cx, cy = 640.0, 400.0
            payload["x"] = cx
            payload["y"] = cy
            payload["anchor"] = "center"
        sess.apply_overlay(payload)
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess), headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/sessions/{session_id}/needs-drive/dismiss")
    async def api_live_control_dismiss_needs_drive(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        sess.dismiss_needs_drive()
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess), headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/sessions/{session_id}/confirm/{confirm_id}")
    async def api_live_control_confirm(session_id: str, confirm_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            body = {}
        approved = isinstance(body, dict) and body.get("approved") is True
        always = approved and body.get("always") is True
        try:
            found = await sess.resolve_confirmation_async(confirm_id, approved, always=always)
        except svc.LiveControlError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        if not found:
            return JSONResponse({"error": tr("Unknown or expired confirmation.", "没有这次确认，或它已过期。")}, status_code=404)
        return JSONResponse({"ok": True, "approved": approved})

    @app.post("/api/live-control/sessions/{session_id}/pause")
    async def api_live_control_pause(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        sess.pause("user")
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess))

    @app.post("/api/live-control/sessions/{session_id}/resume")
    async def api_live_control_resume(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        sess.resume()
        return JSONResponse(_enrich_snapshot(sess.snapshot(), sess))

    @app.post("/api/live-control/sessions/{session_id}/stop")
    async def api_live_control_stop(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        snap = await svc.stop(session_id, reason="stopped")
        if snap is None:
            return _missing()
        return JSONResponse(_enrich_snapshot(snap))

    @app.get("/api/live-control/sessions/{session_id}/events")
    async def api_live_control_events(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()

        sub = sess.subscribe()

        async def stream():
            try:
                snap = _enrich_snapshot(sess.snapshot(), sess)
                yield f"data: {json.dumps({'type': 'snapshot', 'snapshot': snap}, ensure_ascii=False)}\n\n"
                if snap.get("state") == "stopped":
                    return
                if sess.control is not None:
                    # The border and the hints already on screen, for a window that opened after them.
                    shown = {"type": "overlay.control", "session_id": sess.id, "data": {"control": sess.control}}
                    yield f"data: {json.dumps({'type': 'overlay.control', 'event': shown}, ensure_ascii=False)}\n\n"
                _, queue = sub
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), _STREAM_KEEPALIVE_SECONDS)
                        if event["type"] == "audio":
                            continue
                        payload = {
                            "type": event["type"],
                            "event": event,
                            "snapshot": _enrich_snapshot(sess.snapshot(), sess),
                        }
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        if event["type"] == "session.stopped" or sess.state == "stopped":
                            return
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                sess.unsubscribe(sub)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.websocket("/ws/live-control/{session_id}")
    async def ws_live_control(websocket: WebSocket, session_id: str):
        if (svc := await _async_service()) is None:
            await websocket.close(code=4404, reason="Live Control is not enabled.")
            return
        from openprogram.interfaces.server.owner_auth import require_local_owner_request
        from openprogram.operations.self_update.control.projection import ProjectionAccessError
        try:
            require_local_owner_request(
                websocket,
                require_origin=False,
                message="Live Control WebSocket is only available to the local owner.",
            )
        except ProjectionAccessError:
            await websocket.close(code=4403, reason="Forbidden")
            return
        sess = svc.get(session_id)
        if sess is None:
            await websocket.close(code=4404, reason="Unknown session")
            return
        await websocket.accept()
        sub = sess.subscribe()
        truncated_items: set[str] = set()
        last_assistant_item_id = ""

        async def sender() -> None:
            nonlocal last_assistant_item_id
            _, queue = sub
            await websocket.send_json({"type": "snapshot", "snapshot": _enrich_snapshot(sess.snapshot(), sess)})
            while True:
                event = await queue.get()
                if event["type"] == "realtime.transcript":
                    ev_data = event.get("data") or {}
                    if ev_data.get("role") == "assistant" and ev_data.get("item_id"):
                        last_assistant_item_id = str(ev_data["item_id"])
                if event["type"] == "audio":
                    ev_data = event.get("data") or {}
                    item_id = str(ev_data.get("item_id") or "") or last_assistant_item_id
                    if item_id and item_id in truncated_items:
                        continue
                    await websocket.send_json({
                        "type": "audio",
                        "pcm16_b64": ev_data.get("pcm16_b64", ""),
                        "sample_rate": ev_data.get("sample_rate", 24000),
                        "item_id": item_id,
                        "content_index": int(ev_data.get("content_index") or 0),
                    })
                    continue
                await websocket.send_json({
                    "type": event["type"],
                    "event": event,
                    "snapshot": _enrich_snapshot(sess.snapshot(), sess),
                })
                if event["type"] == "session.stopped":
                    return

        from openprogram.host._platform.asyncio import run_in_background

        checks: set[asyncio.Task] = set()

        async def respond_to_confirmation(confirm_id: str, approved: bool, always: bool = False) -> None:
            try:
                found = await sess.resolve_confirmation_async(confirm_id, approved, always=always)
            except svc.LiveControlError as exc:
                await websocket.send_json({"type": "error", "error": exc.message, "code": exc.code})
                return
            if not found:
                await websocket.send_json({
                    "type": "error",
                    "error": tr("Unknown or expired confirmation.", "没有这次确认，或它已过期。"),
                    "code": "confirmation_not_found",
                })

        send_task = asyncio.create_task(sender())
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    sess.feed_realtime_audio(msg["bytes"])
                    continue
                raw = msg.get("text")
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                kind = data.get("type")
                try:
                    if kind == "audio":
                        b64_str = str(data.get("pcm16_b64") or data.get("audio") or "")
                        if b64_str:
                            try:
                                pcm = base64.b64decode(b64_str)
                            except (binascii.Error, ValueError) as exc:
                                raise svc.LiveControlError(
                                    "Invalid base64 PCM16 audio chunk.",
                                    code="invalid_audio",
                                    status_code=400,
                                ) from exc
                            sess.feed_realtime_audio(pcm)
                    elif kind == "played":
                        item_id = str(data.get("item_id") or "").strip()
                        raw_ms = data.get("ms")
                        raw_idx = data.get("content_index", 0)
                        if item_id and isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool):
                            ms = max(0, int(round(raw_ms)))
                            idx = int(raw_idx) if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else 0
                            truncated_items.add(item_id)
                            await _send_truncate(sess, item_id, ms, content_index=idx)
                    elif kind == "utterance":
                        await sess.submit_utterance(
                            str(data.get("text") or ""),
                            final=data.get("final", True) is not False,
                        )
                    elif kind == "mode":
                        drive_consent = data.get("drive_consent") if "drive_consent" in data else None
                        if drive_consent is not None and type(drive_consent) is not bool:
                            raise svc.LiveControlError(
                                "drive_consent must be boolean.",
                                code="invalid_drive_consent",
                                status_code=400,
                            )
                        sess.set_mode(str(data.get("mode") or ""), drive_consent=drive_consent)
                    elif kind == "confirm":
                        confirm_id = str(data.get("id") or "")
                        if data.get("approved") is True:
                            # Receive denials, pause and stop on this same socket
                            # while the system verifies the physical input.
                            check = run_in_background(
                                respond_to_confirmation(confirm_id, True, data.get("always") is True),
                                what="verifying Live Control confirmation",
                            )
                            checks.add(check)
                            check.add_done_callback(checks.discard)
                        else:
                            await respond_to_confirmation(confirm_id, False)
                    elif kind == "pause":
                        sess.pause("user")
                    elif kind == "resume":
                        sess.resume()
                    elif kind == "stop":
                        await svc.stop(session_id, reason="stopped")
                        break
                except svc.LiveControlError as exc:
                    await websocket.send_json({"type": "error", "error": exc.message, "code": exc.code})
        except WebSocketDisconnect:
            pass
        finally:
            send_task.cancel()
            for check in checks:
                check.cancel()
            await asyncio.gather(send_task, *checks, return_exceptions=True)
            sess.unsubscribe(sub)

    def _handoff_mod(svc):
        pkg = getattr(svc, "__module__", "").rpartition(".")[0]
        return importlib.import_module(f"{pkg}.handoff")

    @app.get("/api/live-control/sessions/{session_id}/handoffs")
    async def api_live_control_list_handoffs(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        mod = _handoff_mod(svc)
        items = [r.to_dict() for r in mod.get_handoff_manager().list_for_session(session_id)]
        return JSONResponse({"handoffs": items}, headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/sessions/{session_id}/handoffs")
    async def api_live_control_propose_handoff(session_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Expected JSON object."}, status_code=400)
        mod = _handoff_mod(svc)
        try:
            rec = await asyncio.to_thread(
                mod.get_handoff_manager().propose,
                task=str(body.get("task") or ""),
                target_session_id=body.get("target_session_id"),
                target_project_id=body.get("target_project_id"),
                with_screenshot=body.get("with_screenshot", True) is not False,
                live_session=sess,
                live_session_id=session_id,
                allow_empty=bool(body.get("allow_empty")),
            )
        except mod.HandoffError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        return JSONResponse(rec.to_dict(), headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/sessions/{session_id}/handoffs/{handoff_id}/submit")
    async def api_live_control_submit_handoff(session_id: str, handoff_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        mod = _handoff_mod(svc)
        existing = mod.get_handoff_manager().get(handoff_id)
        if existing is not None and existing.live_session_id and existing.live_session_id != session_id:
            return JSONResponse({"error": "Unknown handoff for this session.", "code": "handoff_not_found"}, status_code=404)
        kwargs: dict = {"live_session": sess}
        if "task" in body:
            kwargs["task"] = str(body.get("task") or "")
        if "target_session_id" in body:
            kwargs["target_session_id"] = body.get("target_session_id")
        if "target_project_id" in body:
            kwargs["target_project_id"] = body.get("target_project_id")
        if "with_screenshot" in body:
            kwargs["with_screenshot"] = body.get("with_screenshot") is True
        try:
            rec = await asyncio.to_thread(mod.get_handoff_manager().submit, handoff_id, **kwargs)
        except mod.HandoffError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        return JSONResponse(rec.to_dict(), headers={"Cache-Control": "no-store"})

    @app.post("/api/live-control/sessions/{session_id}/handoffs/{handoff_id}/cancel")
    async def api_live_control_cancel_handoff(session_id: str, handoff_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        sess = svc.get(session_id)
        if sess is None:
            return _missing()
        mod = _handoff_mod(svc)
        existing = mod.get_handoff_manager().get(handoff_id)
        if existing is not None and existing.live_session_id and existing.live_session_id != session_id:
            return JSONResponse({"error": "Unknown handoff for this session.", "code": "handoff_not_found"}, status_code=404)
        try:
            rec = await asyncio.to_thread(mod.get_handoff_manager().cancel, handoff_id, live_session=sess)
        except mod.HandoffError as exc:
            return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status_code)
        return JSONResponse(rec.to_dict(), headers={"Cache-Control": "no-store"})

    @app.get("/api/live-control/handoffs/{handoff_id}")
    async def api_live_control_get_handoff(handoff_id: str, request: Request):
        if (svc := await _async_service()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        mod = _handoff_mod(svc)
        rec = mod.get_handoff_manager().get(handoff_id)
        if rec is None:
            return JSONResponse({"error": "Unknown handoff."}, status_code=404)
        return JSONResponse(rec.to_dict(), headers={"Cache-Control": "no-store"})
