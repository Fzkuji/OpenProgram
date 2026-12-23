"""Authenticated local MCP stdio server."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import threading
from typing import Any

import anyio
import mcp.types as mcp_types
from mcp.server import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from openprogram.host._platform.environment import private_stdin
from openprogram.runtime.permissions.authority import mcp_client_authority
from openprogram.interfaces.mcp_server.auth import MCPTokenError, authenticate_from_environment
from openprogram.interfaces.mcp_server.contracts import (
    build_structured_content,
    get_mcp_tools,
    validate_tool_call,
)
from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
from openprogram.interfaces.mcp_server.tools import to_mcp_content
from openprogram.state.protocols.mcp_tasks import get_mcp_task_store

_log = logging.getLogger(__name__)


_PROGRESS_DRAIN_TIMEOUT_S = 0.1


def _wire_result(result, tool_name: str | None = None) -> mcp_types.ServerResult:
    try:
        content = to_mcp_content(result)
        structured = build_structured_content(tool_name, result) if tool_name else None
        converted = mcp_types.CallToolResult(
            content=content,
            structuredContent=structured,
            isError=result.is_error,
        )
    except Exception:
        converted = mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(type="text", text="MCP tool execution failed")
            ],
            isError=True,
        )
    return mcp_types.ServerResult(converted)


def _application_error() -> mcp_types.ServerResult:
    return mcp_types.ServerResult(
        mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(type="text", text="MCP tool execution failed")
            ],
            isError=True,
        )
    )


def build_server(context: MCPClientContext) -> Server:
    server = Server("openprogram", version="1")
    service = MCPService(context)
    running_tasks: dict[str, asyncio.Task[Any]] = {}
    subscribed_uris: set[str] = set()
    setattr(server, "_openprogram_service", service)
    setattr(server, "_openprogram_running_tasks", running_tasks)
    setattr(server, "_openprogram_subscribed_uris", subscribed_uris)

    async def _run_service_tool(
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str,
        cancel_event: asyncio.Event,
        on_progress: Any,
    ) -> Any:
        if name == "sessions_list":
            return service.sessions_list()
        if name == "session_get":
            return service.session_get(arguments["session_id"])
        if name == "prompt_send":
            return await service.prompt_send(
                arguments["prompt"],
                session_id=arguments.get("session_id"),
                request_id=call_id,
            )
        if name == "prompt_cancel":
            return await service.prompt_cancel(arguments["session_id"])
        if name == "tools_list":
            return service.tools_list()
        return await service.tool_call(
            arguments["name"],
            arguments.get("arguments", {}),
            call_id=call_id,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )

    @server.list_tools()
    async def list_tools() -> list[mcp_types.Tool]:
        return list(get_mcp_tools())

    async def call_tool(request: mcp_types.CallToolRequest) -> mcp_types.ServerResult:
        name = request.params.name
        arguments = validate_tool_call(name, request.params.arguments)
        request_context = server.request_context
        request_id = str(request_context.request_id)
        task_meta = getattr(request.params, "task", None)
        if task_meta is not None:
            task_store = get_mcp_task_store()
            ttl_raw = getattr(task_meta, "ttl", None)
            trec = await asyncio.to_thread(
                task_store.create_task,
                session_id="stdio",
                client_id=context.client_id,
                tool_name=name,
                ttl_ms=ttl_raw if isinstance(ttl_raw, int) else None,
            )
            cancel_event = asyncio.Event()
            session_ref = getattr(request_context, "session", None)

            async def _bg_tool_run() -> None:
                final_rec = None
                try:
                    result = await _run_service_tool(
                        name,
                        arguments,
                        call_id=trec.task_id,
                        cancel_event=cancel_event,
                        on_progress=None,
                    )
                    wired = _wire_result(result, tool_name=name)
                    payload = wired.root.model_dump(by_alias=True, mode="json", exclude_none=True)
                    is_err = bool(getattr(wired.root, "isError", False))
                    final_rec = await asyncio.to_thread(
                        task_store.update_task,
                        trec.task_id,
                        status="failed" if is_err else "completed",
                        status_message="Tool returned error" if is_err else "Completed",
                        result=payload,
                    )
                except asyncio.CancelledError:
                    cancel_event.set()
                    final_rec, _ = await asyncio.to_thread(
                        task_store.cancel_task, trec.task_id, client_id=context.client_id
                    )
                    if final_rec is not None and session_ref is not None:
                        with contextlib.suppress(Exception):
                            await session_ref.send_notification(
                                mcp_types.ServerNotification(
                                    mcp_types.TaskStatusNotification(
                                        params=mcp_types.TaskStatusNotificationParams(**final_rec.to_mcp_task_dict())
                                    )
                                )
                            )
                    raise
                except Exception as exc:
                    final_rec = await asyncio.to_thread(
                        task_store.update_task,
                        trec.task_id,
                        status="failed",
                        status_message=f"{type(exc).__name__}: {exc}",
                        error={"code": -32000, "message": f"{type(exc).__name__}: {exc}"},
                    )
                finally:
                    running_tasks.pop(trec.task_id, None)
                if final_rec is not None and session_ref is not None:
                    with contextlib.suppress(Exception):
                        await session_ref.send_notification(
                            mcp_types.ServerNotification(
                                mcp_types.TaskStatusNotification(
                                    params=mcp_types.TaskStatusNotificationParams(**final_rec.to_mcp_task_dict())
                                )
                            )
                        )

            bg = asyncio.create_task(_bg_tool_run(), name=f"mcp-stdio-task:{trec.task_id}")
            running_tasks[trec.task_id] = bg
            return mcp_types.ServerResult(
                mcp_types.CreateTaskResult(task=mcp_types.Task(**trec.to_mcp_task_dict()))
            )

        cancel_event = asyncio.Event()
        progress = None
        progress_task = None
        progress_queue = None
        meta = request_context.meta
        progress_token = getattr(meta, "progressToken", None) if meta else None
        if progress_token is not None:
            counter = 0
            counter_lock = threading.Lock()
            loop = asyncio.get_running_loop()
            progress_queue = asyncio.Queue()

            async def consume_progress() -> None:
                while True:
                    item = await progress_queue.get()
                    if item is None:
                        return
                    value, update = item
                    try:
                        await request_context.session.send_progress_notification(
                            progress_token,
                            value,
                            message=update,
                            related_request_id=request_id,
                        )
                    except Exception:
                        continue

            progress_task = asyncio.create_task(consume_progress())

            def progress(update: str) -> None:
                nonlocal counter
                with counter_lock:
                    counter += 1
                    value = float(counter)
                loop.call_soon_threadsafe(progress_queue.put_nowait, (value, update))

        failed = False
        cancelled = False
        try:
            result = await _run_service_tool(
                name,
                arguments,
                call_id=request_id,
                cancel_event=cancel_event,
                on_progress=progress,
            )
        except asyncio.CancelledError:
            cancelled = True
            cancel_event.set()
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            raise McpError(
                mcp_types.ErrorData(code=0, message="Request cancelled", data=None)
            ) from None
        except McpError:
            raise
        except Exception:
            failed = True
        finally:
            if progress_task is not None:
                if cancelled:
                    progress_task.cancel()
                try:
                    if cancelled:
                        await progress_task
                    else:
                        await asyncio.sleep(0)
                        progress_queue.put_nowait(None)
                        await asyncio.wait_for(
                            asyncio.shield(progress_task),
                            timeout=_PROGRESS_DRAIN_TIMEOUT_S,
                        )
                except TimeoutError:
                    progress_task.cancel()
                    try:
                        await progress_task
                    except asyncio.CancelledError:
                        task = asyncio.current_task()
                        if task is not None and task.cancelling():
                            raise
                except asyncio.CancelledError:
                    progress_task.cancel()
                    try:
                        await progress_task
                    except asyncio.CancelledError:
                        pass
                    raise
        if failed:
            return _application_error()
        return _wire_result(result, tool_name=name)

    server.request_handlers[mcp_types.CallToolRequest] = call_tool

    async def get_task(request: mcp_types.GetTaskRequest) -> mcp_types.ServerResult:
        tid = str(request.params.taskId).strip()
        trec, terr = await asyncio.to_thread(
            get_mcp_task_store().get_task, tid, client_id=context.client_id
        )
        if terr == 403:
            raise McpError(mcp_types.ErrorData(code=-32003, message="Forbidden: task owned by another client"))
        if trec is None:
            raise McpError(mcp_types.ErrorData(code=-32001, message="Unknown or expired taskId"))
        return mcp_types.ServerResult(mcp_types.GetTaskResult(**trec.to_mcp_task_dict()))

    async def get_task_payload(request: mcp_types.GetTaskPayloadRequest) -> mcp_types.ServerResult:
        tid = str(request.params.taskId).strip()
        store = get_mcp_task_store()
        trec, terr = await asyncio.to_thread(store.get_task, tid, client_id=context.client_id)
        if terr == 403:
            raise McpError(mcp_types.ErrorData(code=-32003, message="Forbidden: task owned by another client"))
        if trec is None:
            raise McpError(mcp_types.ErrorData(code=-32001, message="Unknown or expired taskId"))
        if trec.status in ("working", "input_required"):
            bg = running_tasks.get(tid)
            if bg is not None and not bg.done():
                with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(bg), timeout=10.0)
                trec, terr = await asyncio.to_thread(store.get_task, tid, client_id=context.client_id)
                if trec is None:
                    raise McpError(mcp_types.ErrorData(code=-32001, message="Unknown or expired taskId"))
        if trec.status == "cancelled":
            raise McpError(mcp_types.ErrorData(code=-32002, message="Task was cancelled"))
        if trec.error is not None and trec.result is None:
            raise McpError(
                mcp_types.ErrorData(
                    code=int(trec.error.get("code", -32000)),
                    message=str(trec.error.get("message", "Task failed")),
                )
            )
        if trec.result is not None:
            res_payload = dict(trec.result)
            meta = dict(res_payload.get("_meta") or {}) if isinstance(res_payload.get("_meta"), dict) else {}
            meta["io.modelcontextprotocol/related-task"] = {"taskId": trec.task_id}
            res_payload["_meta"] = meta
            return mcp_types.ServerResult(mcp_types.GetTaskPayloadResult.model_validate(res_payload))
        raise McpError(mcp_types.ErrorData(code=-32002, message=f"Task is not completed (status={trec.status})"))

    async def list_tasks(request: mcp_types.ListTasksRequest) -> mcp_types.ServerResult:
        cursor = getattr(getattr(request, "params", None), "cursor", None)
        recs, next_cur = await asyncio.to_thread(
            get_mcp_task_store().list_tasks,
            client_id=context.client_id,
            cursor=str(cursor) if cursor is not None else None,
            limit=50,
        )
        return mcp_types.ServerResult(
            mcp_types.ListTasksResult(
                tasks=[mcp_types.Task(**r.to_mcp_task_dict()) for r in recs],
                nextCursor=next_cur,
            )
        )

    async def cancel_task(request: mcp_types.CancelTaskRequest) -> mcp_types.ServerResult:
        tid = str(request.params.taskId).strip()
        trec, terr = await asyncio.to_thread(
            get_mcp_task_store().cancel_task, tid, client_id=context.client_id
        )
        if terr == 403:
            raise McpError(mcp_types.ErrorData(code=-32003, message="Forbidden: task owned by another client"))
        if terr == 404:
            raise McpError(mcp_types.ErrorData(code=-32001, message="Unknown or expired taskId"))
        if terr == 409 or trec is None:
            raise McpError(mcp_types.ErrorData(code=-32002, message="Task already in terminal state"))
        bg = running_tasks.get(tid)
        if bg is not None and not bg.done():
            bg.cancel()
        return mcp_types.ServerResult(mcp_types.CancelTaskResult(**trec.to_mcp_task_dict()))

    async def subscribe_resource(request: mcp_types.SubscribeRequest) -> mcp_types.ServerResult:
        raw_uri = str(request.params.uri).strip()
        if not raw_uri or len(raw_uri) > 2048:
            raise McpError(mcp_types.ErrorData(code=-32602, message="uri must be a valid non-empty string"))
        low_uri = raw_uri.lower()
        if not low_uri.startswith(("openprogram://session/", "openprogram://workspace/")):
            raise McpError(
                mcp_types.ErrorData(
                    code=-32003,
                    message="Forbidden: scoped callers may only subscribe to session or workspace URIs",
                )
            )
        if raw_uri not in subscribed_uris and len(subscribed_uris) >= 128:
            raise McpError(mcp_types.ErrorData(code=-32002, message="Too many resource subscriptions"))
        subscribed_uris.add(raw_uri)
        return mcp_types.ServerResult(mcp_types.EmptyResult())

    async def unsubscribe_resource(request: mcp_types.UnsubscribeRequest) -> mcp_types.ServerResult:
        raw_uri = str(request.params.uri).strip()
        if not raw_uri or len(raw_uri) > 2048:
            raise McpError(mcp_types.ErrorData(code=-32602, message="uri must be a valid non-empty string"))
        subscribed_uris.discard(raw_uri)
        return mcp_types.ServerResult(mcp_types.EmptyResult())

    server.request_handlers[mcp_types.GetTaskRequest] = get_task
    server.request_handlers[mcp_types.GetTaskPayloadRequest] = get_task_payload
    server.request_handlers[mcp_types.ListTasksRequest] = list_tasks
    server.request_handlers[mcp_types.CancelTaskRequest] = cancel_task
    server.request_handlers[mcp_types.SubscribeRequest] = subscribe_resource
    server.request_handlers[mcp_types.UnsubscribeRequest] = unsubscribe_resource

    @server.list_resources()
    async def list_resources(request: mcp_types.ListResourcesRequest) -> mcp_types.ListResourcesResult:
        cursor = getattr(getattr(request, "params", None), "cursor", None)
        res = await asyncio.to_thread(service.list_resources, cursor=cursor)
        return mcp_types.ListResourcesResult(
            resources=[mcp_types.Resource(**item) for item in res.get("resources", ())],
            nextCursor=res.get("nextCursor"),
        )

    @server.list_resource_templates()
    async def list_resource_templates() -> list[mcp_types.ResourceTemplate]:
        res = await asyncio.to_thread(service.list_resource_templates)
        return [mcp_types.ResourceTemplate(**item) for item in res.get("resourceTemplates", ())]

    @server.read_resource()
    async def read_resource(uri: Any) -> list[ReadResourceContents]:
        res = await asyncio.to_thread(service.read_resource, str(uri))
        out: list[ReadResourceContents] = []
        for item in res.get("contents", ()):
            mime = str(item.get("mimeType") or "text/plain")
            if "text" in item:
                out.append(ReadResourceContents(content=str(item["text"]), mime_type=mime))
            elif "blob" in item:
                import base64

                out.append(ReadResourceContents(content=base64.b64decode(item["blob"]), mime_type=mime))
        return out

    @server.list_prompts()
    async def list_prompts(request: mcp_types.ListPromptsRequest) -> mcp_types.ListPromptsResult:
        cursor = getattr(getattr(request, "params", None), "cursor", None)
        res = await asyncio.to_thread(service.list_prompts, cursor=cursor)
        prompts: list[mcp_types.Prompt] = []
        for item in res.get("prompts", ()):
            args = [mcp_types.PromptArgument(**a) for a in item.get("arguments", ())]
            prompts.append(
                mcp_types.Prompt(
                    name=item["name"],
                    description=item.get("description"),
                    arguments=args or None,
                )
            )
        return mcp_types.ListPromptsResult(prompts=prompts, nextCursor=res.get("nextCursor"))

    @server.get_prompt()
    async def get_prompt(name: str, arguments: dict[str, str] | None = None) -> mcp_types.GetPromptResult:
        res = await asyncio.to_thread(service.get_prompt, name, arguments)
        msgs = [
            mcp_types.PromptMessage(
                role=m["role"],
                content=mcp_types.TextContent(type="text", text=str(m["content"].get("text") or "")),
            )
            for m in res.get("messages", ())
        ]
        return mcp_types.GetPromptResult(description=res.get("description"), messages=msgs)

    @server.completion()
    async def complete(
        ref: mcp_types.PromptReference | mcp_types.ResourceTemplateReference,
        argument: mcp_types.CompletionArgument,
        context: mcp_types.CompletionContext | None = None,
    ) -> mcp_types.Completion:
        ref_dict = ref.model_dump(mode="json", exclude_none=True)
        arg_dict = argument.model_dump(mode="json", exclude_none=True)
        ctx_dict = context.model_dump(mode="json", exclude_none=True) if context is not None else None
        res = await asyncio.to_thread(service.complete, ref_dict, arg_dict, ctx_dict)
        comp = res.get("completion", {})
        return mcp_types.Completion(
            values=list(comp.get("values", ())),
            total=comp.get("total"),
            hasMore=comp.get("hasMore"),
        )

    @server.set_logging_level()
    async def set_logging_level(level: mcp_types.LoggingLevel) -> None:
        service.set_logging_level(str(level))

    return server


async def serve_stdio(context: MCPClientContext) -> None:
    server = build_server(context)
    service: MCPService = getattr(server, "_openprogram_service")
    running_tasks: dict[str, asyncio.Task[Any]] = getattr(server, "_openprogram_running_tasks", {})
    init_opts = server.create_initialization_options()
    # Stdio does not yet stream push resource notifications; advertise subscribe=False cleanly.
    if init_opts.capabilities.resources is not None:
        init_opts.capabilities.resources.subscribe = False
    else:
        init_opts.capabilities.resources = mcp_types.ResourcesCapability(subscribe=False)
    init_opts.capabilities.tasks = mcp_types.ServerTasksCapability.model_validate(
        {"list": {}, "cancel": {}, "requests": {"tools": {"call": {}}}}
    )
    try:
        # The programs a tool starts must not inherit the pipe the protocol arrives on.
        reader = io.TextIOWrapper(private_stdin(), encoding="utf-8", errors="replace")
        async with stdio_server(stdin=anyio.wrap_file(reader)) as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                init_opts,
            )
    finally:
        for task in list(running_tasks.values()):
            if not task.done():
                task.cancel()
        if running_tasks:
            await asyncio.gather(*list(running_tasks.values()), return_exceptions=True)
        await service.aclose()


def serve() -> int:
    try:
        client_id = authenticate_from_environment()
        context = MCPClientContext(client_id, mcp_client_authority(client_id))
        anyio.run(serve_stdio, context)
    except MCPTokenError:
        _log.error("MCP server authentication failed")
        return 1
    except Exception:
        # The detail stays out of stderr, as it did when this was a print.
        _log.error("MCP server setup failed")
        return 1
    return 0


__all__ = ["build_server", "serve_stdio", "serve"]
