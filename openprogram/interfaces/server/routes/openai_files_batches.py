"""OpenAI-compatible ``/v1/files`` and ``/v1/batches`` REST routes."""
from __future__ import annotations

import asyncio
import base64
from email.parser import BytesParser
from email.policy import default as _email_default_policy
import inspect
import json
import re
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from openprogram.interfaces.server.routes.openai_compatible import (
    OpenAIError,
    _actor_workspace_id,
    _authorize_v1,
)
from openprogram.state.api_batches import get_batch_job_store
from openprogram.state.api_files import MAX_API_FILE_BYTES, get_api_file_store


def _actor_workspace_org(request: Request) -> tuple[str, str | None]:
    authority = (request.scope.get("state") or {}).get("authority")
    ws = _actor_workspace_id(authority) or "default"
    org = None
    if isinstance(authority, dict):
        raw_org = authority.get("org_id")
        if isinstance(raw_org, str) and raw_org.strip():
            org = raw_org.strip()
    return ws, org


def _parse_multipart_upload(content_type: str, body: bytes) -> tuple[str, bytes, str, str | None]:
    safe_ct = re.sub(r"[\r\n]+", " ", str(content_type or "")).strip()
    raw_msg = f"Content-Type: {safe_ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    msg = BytesParser(policy=_email_default_policy).parsebytes(raw_msg)
    if not msg.is_multipart():
        raise OpenAIError(400, "expected multipart/form-data payload")
    purpose = "user_data"
    filename = ""
    file_bytes: bytes | None = None
    part_mime: str | None = None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name == "purpose":
            val = part.get_payload(decode=True)
            if isinstance(val, bytes):
                purpose = val.decode("utf-8", errors="replace").strip() or "user_data"
        elif name == "file":
            fn = part.get_filename()
            if isinstance(fn, str) and fn.strip():
                filename = fn.strip()
            ctype = part.get_content_type()
            if isinstance(ctype, str) and ctype != "application/octet-stream":
                part_mime = ctype
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                file_bytes = payload
    if file_bytes is None or not filename:
        raise OpenAIError(400, "multipart upload requires a 'file' part with filename", param="file")
    return filename, file_bytes, purpose, part_mime


def _make_default_batch_executor(authority: dict[str, Any] | None):
    """Run batch items against registered local OpenProgram agents cleanly in-process."""
    from openprogram.interfaces.server.routes.anthropic_compatible import anthropic_turn_parts
    from openprogram.interfaces.server.routes.openai_compatible import (
        TurnRun,
        _enforce_v1_model_policy,
        _new_conversation,
        _start,
        apply_v1_dlp_async,
        resolve_target,
        responses_input_parts,
        result_error,
        sanitize_v1_embeddings_input_async,
        turn_input_parts,
        usage,
    )
    from openprogram.state.authority import build_worker_authority
    from openprogram.state.store.session.conversation_work import run_for_conversation

    eff_auth = build_worker_authority(
        authority if isinstance(authority, dict) else None,
        fallback_principal="system:batch_worker",
    )
    eff_auth["interaction"] = "non-interactive"
    ws = eff_auth.get("workspace_id") if isinstance(eff_auth.get("workspace_id"), str) else None

    async def _run_item(item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        url = str(item["url"])
        body = dict(item["body"])
        if url == "/v1/embeddings":
            try:
                _enforce_v1_model_policy(body.get("model"), eff_auth)
            except OpenAIError as err:
                return err.status, err.body()
            clean_inp, dlp_err = await sanitize_v1_embeddings_input_async(
                body.get("input"), authority=eff_auth
            )
            if dlp_err is not None:
                return dlp_err.status, dlp_err.body()
            body = {**body, "input": clean_inp}
            from openprogram.models.gateway import media
            from openprogram.models.gateway.conversion import GatewayError
            from openprogram.models.usage.context import usage_scope

            principal = eff_auth.get("principal_id") if isinstance(eff_auth.get("principal_id"), str) else None
            tenant = eff_auth.get("tenant_id") if isinstance(eff_auth.get("tenant_id"), str) else None
            try:
                with usage_scope(
                    call_kind="batch",
                    cost_multiplier=0.5,
                    workspace_id=ws,
                    principal_id=principal,
                    tenant_id=tenant,
                ):
                    status, answer = await media.retrieve(body, "embedding", harness="openai-batch")
                parsed = json.loads(answer)
                return status, parsed if isinstance(parsed, dict) else {"data": parsed}
            except GatewayError as exc:
                err_type = {
                    "invalid_request": "invalid_request_error",
                    "authentication": "authentication_error",
                    "permission": "permission_error",
                    "not_found": "invalid_request_error",
                    "rate_limit": "rate_limit_error",
                }.get(exc.kind, "api_error")
                return exc.status, OpenAIError(
                    exc.status,
                    exc.message,
                    type_=err_type,
                    code=exc.code,
                    param=exc.param,
                ).body()

        agent_id, conv_id = await run_for_conversation(
            None,
            lambda m, c: resolve_target(m, c, actor=eff_auth),
            body.get("model"),
            None,
        )
        if url == "/v1/chat/completions":
            text, atts = await asyncio.to_thread(
                lambda: turn_input_parts(body.get("messages"), continuing=False, workspace_id=ws)
            )
        elif url == "/v1/responses":
            text, atts = await asyncio.to_thread(
                lambda: responses_input_parts(
                    body.get("input"),
                    instructions=body.get("instructions"),
                    continuing=False,
                    workspace_id=ws,
                )
            )
        else:
            text, atts = await asyncio.to_thread(
                lambda: anthropic_turn_parts(
                    body.get("messages"),
                    system=body.get("system"),
                    continuing=False,
                    workspace_id=ws,
                )
            )
        text, dlp_err = await apply_v1_dlp_async(
            text, direction="prompt_ingress", authority=eff_auth
        )
        if dlp_err is not None:
            return dlp_err.status, dlp_err.body()
        session_id = conv_id or await asyncio.to_thread(
            lambda: _new_conversation(agent_id, authority=eff_auth)
        )
        run = TurnRun(session_id)
        try:
            run.execution_id = await run_for_conversation(
                session_id,
                lambda r, a, t, auth: _start(
                    r,
                    a,
                    t,
                    auth,
                    attachments=atts or None,
                    call_kind="batch",
                    cost_multiplier=0.5,
                ),
                run,
                agent_id,
                text,
                eff_auth,
            )
            result = None
            async for kind, val in run.events():
                if kind == "done":
                    result = val
            err = result_error(result)
            if err is not None:
                return err.status, err.body()
            out_text, dlp_out_err = await apply_v1_dlp_async(
                getattr(result, "final_text", "") or "",
                direction="response_egress",
                authority=eff_auth,
            )
            if dlp_out_err is not None:
                return dlp_out_err.status, dlp_out_err.body()
            return 200, {
                "model": agent_id,
                "output_text": out_text,
                "usage": usage(result),
                "conversation_id": session_id,
            }
        finally:
            run.leave()

    return _run_item


def register(app) -> None:
    @app.post("/v1/files")
    async def upload_file(request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        ws, org = _actor_workspace_org(request)
        content_type = (request.headers.get("content-type") or "").lower()
        max_wire_bytes = MAX_API_FILE_BYTES + (2 * 1024 * 1024)
        try:
            cl_hdr = request.headers.get("content-length")
            if cl_hdr is not None and int(cl_hdr) > max_wire_bytes:
                raise OpenAIError(413, "uploaded payload exceeds maximum size", param="file")
            chunks: list[bytes] = []
            seen_bytes = 0
            async for chunk in request.stream():
                seen_bytes += len(chunk)
                if seen_bytes > max_wire_bytes:
                    raise OpenAIError(413, "uploaded payload exceeds maximum size", param="file")
                chunks.append(chunk)
            raw_body = b"".join(chunks)

            if "multipart/form-data" in content_type:
                filename, content_bytes, purpose, mime_type = _parse_multipart_upload(
                    request.headers.get("content-type") or "", raw_body
                )
            else:
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except Exception as exc:
                    raise OpenAIError(400, "invalid JSON request body") from exc
                if not isinstance(body, dict):
                    raise OpenAIError(400, "request body must be a JSON object")
                filename = str(body.get("filename") or "").strip()
                purpose = str(body.get("purpose") or "user_data").strip()
                mime_type = str(body.get("mime_type") or "").strip() or None
                if isinstance(body.get("content_base64"), str):
                    max_b64_len = ((MAX_API_FILE_BYTES * 4) // 3) + 64
                    if len(body["content_base64"]) > max_b64_len:
                        raise OpenAIError(413, "uploaded content_base64 exceeds maximum size", param="content_base64")
                    try:
                        content_bytes = base64.b64decode(body["content_base64"], validate=True)
                    except Exception as exc:
                        raise OpenAIError(400, "invalid base64 content_base64", param="content_base64") from exc
                elif isinstance(body.get("content"), str):
                    content_bytes = body["content"].encode("utf-8")
                else:
                    raise OpenAIError(400, "provide multipart file or JSON content/content_base64")

            created = await asyncio.to_thread(
                get_api_file_store().create_file,
                filename,
                content_bytes,
                purpose=purpose,
                mime_type=mime_type,
                workspace_id=ws,
                org_id=org,
            )
            return JSONResponse(created)
        except OpenAIError as err:
            return err.response()
        except ValueError as exc:
            return OpenAIError(400, str(exc)).response()

    @app.get("/v1/files")
    async def list_files(
        request: Request,
        purpose: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ):
        denied = _authorize_v1(request, "chat:read")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        rows = await asyncio.to_thread(
            get_api_file_store().list_files,
            purpose=purpose,
            workspace_id=ws,
            limit=limit,
            after=after,
        )
        return JSONResponse({
            "object": "list",
            "data": rows,
            "has_more": len(rows) >= max(1, min(1000, int(limit))),
        })

    @app.get("/v1/files/{file_id}")
    async def retrieve_file(file_id: str, request: Request):
        denied = _authorize_v1(request, "chat:read")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        meta = await asyncio.to_thread(get_api_file_store().get_file, file_id, workspace_id=ws)
        if meta is None:
            return OpenAIError(404, f"no file {file_id!r}", code="file_not_found").response()
        return JSONResponse(meta)

    @app.get("/v1/files/{file_id}/content")
    async def download_file_content(file_id: str, request: Request):
        denied = _authorize_v1(request, "chat:read")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        loaded = await asyncio.to_thread(get_api_file_store().read_content, file_id, workspace_id=ws)
        if loaded is None:
            return OpenAIError(404, f"no file {file_id!r}", code="file_not_found").response()
        meta, raw = loaded
        return Response(
            content=raw,
            media_type=str(meta.get("mime_type") or "application/octet-stream"),
        )

    @app.delete("/v1/files/{file_id}")
    async def delete_file(file_id: str, request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        deleted = await asyncio.to_thread(get_api_file_store().delete_file, file_id, workspace_id=ws)
        if not deleted:
            return OpenAIError(404, f"no file {file_id!r}", code="file_not_found").response()
        return JSONResponse({"id": file_id, "object": "file", "deleted": True})

    @app.post("/v1/batches")
    async def create_batch(request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        ws, org = _actor_workspace_org(request)
        try:
            body = await request.json()
        except Exception:
            return OpenAIError(400, "invalid JSON request body").response()
        if not isinstance(body, dict):
            return OpenAIError(400, "request body must be a JSON object").response()

        input_file_id = str(body.get("input_file_id") or "").strip()
        endpoint = str(body.get("endpoint") or "").strip()
        completion_window = str(body.get("completion_window") or "24h").strip()
        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else None
        if not input_file_id or not endpoint:
            return OpenAIError(400, "input_file_id and endpoint are required").response()

        req_auth = (request.scope.get("state") or {}).get("authority")
        files = get_api_file_store()
        batches = get_batch_job_store()
        try:
            batch = await asyncio.to_thread(
                batches.create_batch,
                input_file_id=input_file_id,
                endpoint=endpoint,
                completion_window=completion_window,
                metadata=metadata,
                workspace_id=ws,
                org_id=org,
                authority=req_auth if isinstance(req_auth, dict) else None,
                file_store=files,
            )
        except FileNotFoundError as exc:
            return OpenAIError(404, str(exc), param="input_file_id", code="file_not_found").response()
        except ValueError as exc:
            return OpenAIError(400, str(exc)).response()

        custom_executor = getattr(request.app.state, "batch_item_executor", None)
        if custom_executor is not None and body.get("execute_immediately", True):
            if inspect.iscoroutinefunction(custom_executor):
                batch = await batches.execute_batch_async(
                    batch["id"], custom_executor, file_store=files
                )
            else:
                batch = await asyncio.to_thread(
                    batches.execute_batch, batch["id"], custom_executor, file_store=files
                )
        elif body.get("execute_immediately") is True:
            req_auth = (request.scope.get("state") or {}).get("authority")
            executor = _make_default_batch_executor(req_auth if isinstance(req_auth, dict) else None)
            batch = await batches.execute_batch_async(batch["id"], executor, file_store=files)
        return JSONResponse(batch)

    @app.get("/v1/batches")
    async def list_batches(
        request: Request,
        limit: int = 20,
        after: str | None = None,
    ):
        denied = _authorize_v1(request, "chat:read")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        rows = await asyncio.to_thread(
            get_batch_job_store().list_batches,
            workspace_id=ws,
            limit=limit,
            after=after,
        )
        return JSONResponse({
            "object": "list",
            "data": rows,
            "has_more": len(rows) >= max(1, min(100, int(limit))),
        })

    @app.get("/v1/batches/{batch_id}")
    async def retrieve_batch(batch_id: str, request: Request):
        denied = _authorize_v1(request, "chat:read")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        batch = await asyncio.to_thread(get_batch_job_store().get_batch, batch_id, workspace_id=ws)
        if batch is None:
            return OpenAIError(404, f"no batch {batch_id!r}", code="batch_not_found").response()
        return JSONResponse(batch)

    @app.post("/v1/batches/{batch_id}/cancel")
    async def cancel_batch(batch_id: str, request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        ws, _ = _actor_workspace_org(request)
        batch = await asyncio.to_thread(
            get_batch_job_store().request_cancel, batch_id, workspace_id=ws
        )
        if batch is None:
            return OpenAIError(404, f"no batch {batch_id!r}", code="batch_not_found").response()
        return JSONResponse(batch)


__all__ = ["register"]
