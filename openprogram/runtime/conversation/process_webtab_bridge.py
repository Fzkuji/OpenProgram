"""The parent side of a child process's browser pages."""
from __future__ import annotations

import threading
import uuid
from typing import Callable
from openprogram.runtime.conversation.surface_context import (
    page_cleanup_failure as _page_cleanup_failure,
)


def _new_child_webtab_bridge(event_queue):
    pending: dict[str, tuple[threading.Event, dict]] = {}
    lock = threading.Lock()

    def request(command: dict, timeout: float) -> dict:
        req_id = uuid.uuid4().hex
        event = threading.Event()
        holder: dict = {}
        with lock:
            pending[req_id] = (event, holder)
        try:
            event_queue.put({
                "__op_webtab__": True,
                "data": {
                    "req_id": req_id,
                    "command": command,
                    "timeout": timeout,
                },
            })
            if not event.wait(max(0.1, float(timeout)) + 1):
                return {
                    "ok": False,
                    "error": "timeout: parent worker did not answer webtab bridge",
                }
            return holder.get("result") or {
                "ok": False,
                "error": "empty parent webtab bridge reply",
            }
        finally:
            with lock:
                pending.pop(req_id, None)

    def handle_answer(message: dict) -> bool:
        if not isinstance(message, dict) or not message.get("__op_webtab_result__"):
            return False
        with lock:
            entry = pending.get(message.get("req_id") or "")
            if entry is not None:
                entry[1]["result"] = message.get("result")
                entry[0].set()
        return True

    return request, handle_answer


def _desktop_window_registration(desktop_link, window_id: str, *, sole: bool = False):
    registered = desktop_link.registered_desktop_windows()
    if window_id:
        return next((item for item in registered if item[1] == window_id), None)
    return registered[0] if sole and len(registered) == 1 else None


_WEBTAB_BRIDGE_MAX_TIMEOUT_SECONDS = 15.0
# One open plus two ownership-rollbacks can each use the bridge timeout;
# request_on_ws also has at most two seconds of bounded send overhead.
_WEBTAB_FINALIZE_TIMEOUT_SECONDS = 3 * (
    _WEBTAB_BRIDGE_MAX_TIMEOUT_SECONDS + 2.0
) + 1.0
_WEBTAB_DRAIN_STOP = "__op_webtab_drain_stop__"


def _bounded_page_close(request: Callable[[], dict]) -> dict:
    result: dict = {}
    for _ in range(2):
        try:
            candidate = request()
            result = candidate if isinstance(candidate, dict) else {
                "ok": False,
                "error": "desktop app returned an invalid Page close result",
            }
        except Exception as exc:
            result = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        if result.get("ok"):
            break
    return result


def _open_bridged_webtab(
    desktop_link,
    command: dict,
    timeout: float,
    *,
    allowed_window_id: str = "",
    tracked_pages: dict[str, dict] | None = None,
) -> dict:
    window_id = str(command.get("window_id") or "")
    background = command.get("background") is True
    if background and (
        not allowed_window_id or window_id != allowed_window_id
    ):
        return {
            "ok": False,
            "reason_code": "page_context_stale",
            "error": "background Page open is outside the originating window",
        }
    if not window_id and not background:
        return desktop_link.request_open_tab(
            command.get("url") or "", timeout=timeout,
            **({"session_id": command["session_id"]} if command.get("session_id") else {}),
        )

    selected = _desktop_window_registration(desktop_link, window_id, sole=True)
    if selected is None:
        return {
            "ok": False,
            "reason_code": "desktop_unavailable",
            "error": "originating desktop window is unavailable",
        }
    owner_ws, selected_window_id, connection_revision = selected
    result = desktop_link.request_on_ws(owner_ws, command, timeout)
    if (
        background
        and isinstance(result, dict)
        and result.get("reason_code") == desktop_link.RESPONSE_TIMEOUT_REASON_CODE
    ):
        return _page_cleanup_failure(str(
            result.get("error")
            or "desktop Page creation timed out before cleanup was confirmed"
        ))
    if not isinstance(result, dict) or not result.get("ok"):
        return result if isinstance(result, dict) else {
            "ok": False, "error": "desktop app returned an invalid open result",
        }
    result = dict(result)
    result_window_id = str(result.get("window_id") or "")
    tab_id = str(result.get("tab_id") or "")
    target_id = str(result.get("target_id") or "")
    agent_owned = (
        desktop_link.validated_open_ownership(result).get("created") is True
    )

    def rollback_opened_page() -> dict | None:
        if not agent_owned:
            return None
        if not tab_id:
            return _page_cleanup_failure(
                "the opened Page identity could not be safely closed"
            )
        close_result = _bounded_page_close(lambda: desktop_link.request_on_ws(
            owner_ws,
            {
                "op": "close",
                "window_id": selected_window_id,
                "tab_id": tab_id,
            },
            timeout,
        ))
        if isinstance(close_result, dict) and close_result.get("ok"):
            return None
        if tracked_pages is not None:
            tracked_pages["unbound:" + uuid.uuid4().hex] = {
                "window_id": selected_window_id,
                "tab_id": tab_id,
                "agent_owned": True,
                "close_on_exit": True,
                "owner_ws": owner_ws,
                "cleanup_exhausted": True,
                "cleanup_error": str(
                    close_result.get("error") or "Page close was rejected"
                ),
            }
        return _page_cleanup_failure(
            str((close_result or {}).get("error") or "Page close was rejected")
            if isinstance(close_result, dict) else
            "desktop app returned an invalid Page close result"
        )

    if result_window_id != selected_window_id or not tab_id or not target_id:
        rollback_failure = rollback_opened_page()
        if rollback_failure is not None:
            return rollback_failure
        return {
            "ok": False,
            "reason_code": "page_context_stale",
            "error": "desktop app returned another window or an incomplete Page",
        }
    binding_id = ""
    try:
        binding_id = desktop_link.register_binding(
            owner_ws,
            result_window_id,
            tab_id,
            target_id,
            geometry_revision=int(result.get("geometry_revision") or 0),
            allow_background=background,
            expected_connection_revision=connection_revision,
        )
        result["binding_id"] = binding_id
        page_key = desktop_link.binding_page_key(binding_id)
        if page_key:
            result["page_key"] = page_key
        result.update(desktop_link.binding_revisions(binding_id))
    except Exception:
        if binding_id:
            desktop_link.release_binding(binding_id)
        rollback_failure = rollback_opened_page()
        if rollback_failure is not None:
            return rollback_failure
        raise
    return result


def _close_bridged_webtab(
    desktop_link, command: dict, timeout: float, tracked_pages: dict[str, dict] | None,
) -> dict:
    binding_id = str(command.get("binding_id") or "")
    if binding_id:
        page = (tracked_pages or {}).get(binding_id)
        if tracked_pages is not None and (
            page is None or page.get("agent_owned") is not True
        ):
            return {
                "ok": False,
                "reason_code": "page_context_stale",
                "error": "borrowed Page binding cannot be closed",
            }
        result = _bounded_page_close(
            lambda: desktop_link.request_close_tab(binding_id, timeout=timeout)
        )
        if not result.get("ok") and page is not None:
            page["cleanup_exhausted"] = True
            page["cleanup_error"] = str(
                result.get("error") or "Page close was rejected"
            )
        return result
    window_id = str(command.get("window_id") or "")
    tab_id = str(command.get("tab_id") or "")
    if not window_id or not tab_id:
        return {"ok": False, "error": "exact Page close requires window and tab"}
    owned_binding = next((
        key for key, page in (tracked_pages or {}).items()
        if page.get("agent_owned") is True
        and page.get("window_id") == window_id
        and page.get("tab_id") == tab_id
    ), "")
    if not owned_binding:
        return {
            "ok": False,
            "reason_code": "page_context_stale",
            "error": "exact Page close is not owned by this agent run",
        }
    page = tracked_pages[owned_binding]
    owner_ws = (
        desktop_link.binding_connection(owned_binding) or page.get("owner_ws")
    )
    if owner_ws is None:
        result = {
            "ok": False,
            "reason_code": "desktop_unavailable",
            "error": "originating desktop window is unavailable",
        }
    else:
        result = _bounded_page_close(
            lambda: desktop_link.request_on_ws(owner_ws, command, timeout)
        )
    if not result.get("ok"):
        page["cleanup_exhausted"] = True
        page["cleanup_error"] = str(
            result.get("error") or "Page close was rejected"
        )
    return result


def _update_tracked_webtabs(
    desktop_link,
    command: dict,
    result: dict,
    tracked_pages: dict[str, dict] | None,
    allowed_bindings: set[str] | None = None,
) -> None:
    if tracked_pages is None or not result.get("ok"):
        return
    if command.get("op") == "open":
        binding_id = str(result.get("binding_id") or "")
        if binding_id:
            owner_ws = desktop_link.binding_connection(binding_id)
            agent_owned = (
                desktop_link.validated_open_ownership(result).get("created") is True
            )
            tracked_pages[binding_id] = {
                **({"session_id": command["session_id"]} if command.get("session_id") else {}),
                "window_id": str(result.get("window_id") or ""),
                "tab_id": str(result.get("tab_id") or ""),
                "agent_owned": agent_owned,
                "close_on_exit": (
                    agent_owned and command.get("background") is True
                ),
                **({"owner_ws": owner_ws} if owner_ws is not None else {}),
            }
            if allowed_bindings is not None:
                allowed_bindings.add(binding_id)
        return
    if command.get("op") != "close":
        return
    binding_id = str(command.get("binding_id") or "")
    if binding_id:
        tracked_pages.pop(binding_id, None)
        if allowed_bindings is not None:
            allowed_bindings.discard(binding_id)
        return
    window_id = str(command.get("window_id") or "")
    tab_id = str(command.get("tab_id") or "")
    for key in [
        key for key, value in tracked_pages.items()
        if value.get("agent_owned") is True
        and value.get("window_id") == window_id
        and value.get("tab_id") == tab_id
    ]:
        desktop_link.release_binding(key)
        tracked_pages.pop(key, None)
        if allowed_bindings is not None:
            allowed_bindings.discard(key)


def _capture_bridged_pages(
    command: dict,
    tracked_pages: dict[str, dict] | None,
    *,
    allowed_window_id: str,
    allowed_bindings: set[str] | None,
) -> dict:
    """Capture Pages in the parent, where renderer bindings are authoritative."""
    from openprogram.runtime.conversation import surface_context
    from openprogram.host.resources import desktop_link

    binding_id = str(command.get("binding_id") or "")
    requested_window_id = str(command.get("window_id") or "")
    requested_tab_id = str(command.get("tab_id") or "")
    wake_tab_id = str(command.get("wake_tab_id") or "").strip()
    if wake_tab_id and not allowed_window_id:
        return {
            "ok": False,
            "reason_code": "page_context_stale",
            "error": "sleeping Page wake is outside the originating window",
        }
    if binding_id:
        if allowed_bindings is not None and binding_id not in allowed_bindings:
            return {
                "ok": False,
                "reason_code": "page_context_stale",
                "error": "Page inventory binding is outside this agent run",
            }
        source = {
            "origin_window_id": allowed_window_id,
            "origin_tab_id": requested_tab_id,
            "surfaces": [{
                "binding_id": binding_id,
                **({"tab_id": requested_tab_id} if requested_tab_id else {}),
            }],
        }
    else:
        if (
            not allowed_window_id
            or requested_window_id != allowed_window_id
        ):
            return {
                "ok": False,
                "reason_code": "page_context_stale",
                "error": "Page inventory is outside the originating window",
            }
        source = surface_context.window_context(
            allowed_window_id,
            preferred_tab_id=requested_tab_id,
        )

    wake_kwargs = {"wake_tab_id": wake_tab_id} if wake_tab_id else {}
    try:
        captured = surface_context.capture_pages(source, **wake_kwargs)
    except surface_context.DesktopUnavailableError:
        # A binding revoked by a Desktop reconnect is not the end of the run:
        # list the same originating window again, never another window.
        if not binding_id or not allowed_window_id:
            raise
        captured = surface_context.capture_pages(
            surface_context.window_context(
                allowed_window_id,
                preferred_tab_id=requested_tab_id,
            ),
            **wake_kwargs,
        )
    surfaces = [
        item for item in captured.get("surfaces") or []
        if isinstance(item, dict)
    ]
    sleeping_pages = [
        item for item in captured.get("sleeping_pages") or []
        if isinstance(item, dict)
    ]
    captured_bindings = {
        str(item.get("binding_id") or "")
        for item in surfaces
        if item.get("binding_id")
    }
    captured_window_id = str(captured.get("window_id") or "")
    captured_windows = [
        str(item.get("window_id") or "")
        for item in captured.get("windows") or []
        if isinstance(item, dict)
    ]
    if (
        captured_window_id != allowed_window_id
        or any(window != allowed_window_id for window in captured_windows)
        or any(
            str(item.get("window_id") or captured.get("window_id") or "")
            != allowed_window_id
            for item in surfaces
        )
        or any(
            str(item.get("window_id") or captured.get("window_id") or "")
            != allowed_window_id
            for item in sleeping_pages
        )
    ):
        for current in captured_bindings:
            desktop_link.release_binding(current)
        return {
            "ok": False,
            "reason_code": "page_context_stale",
            "error": "Page inventory returned another desktop window",
        }

    if tracked_pages is None:
        for current in captured_bindings:
            desktop_link.release_binding(current)
        return {
            "ok": False,
            "reason_code": "page_context_stale",
            "error": "parent Page binding tracker is unavailable",
        }
    for item in surfaces:
        current = str(item.get("binding_id") or "")
        if not current:
            continue
        owner_ws = desktop_link.binding_connection(current)
        tracked_pages[current] = {
            "window_id": str(
                item.get("window_id") or captured.get("window_id") or ""
            ),
            "tab_id": str(item.get("tab_id") or ""),
            "agent_owned": False,
            "close_on_exit": False,
            **({"owner_ws": owner_ws} if owner_ws is not None else {}),
        }
        if allowed_bindings is not None:
            allowed_bindings.add(current)
    return {"ok": True, "context": captured}


def _bridge_webtab_to_parent(
    data: dict,
    answer_queue,
    tracked_pages: dict[str, dict] | None = None,
    *,
    allowed_window_id: str = "",
    allowed_bindings: set[str] | None = None,
    session_id: str = "",
) -> dict:
    from openprogram.runtime.execution.run_control import (
        set_current_session_id,
        reset_current_session_id,
    )

    token = set_current_session_id(session_id)
    try:
        command = data.get("command") if isinstance(data, dict) else None
        # Attribution comes from the parent execution, never from child-supplied data.
        if isinstance(command, dict):
            command = {key: value for key, value in command.items() if key != "session_id"}
            if session_id:
                command["session_id"] = session_id
        op = command.get("op") if isinstance(command, dict) else ""
        valid = op in {"open", "active", "capture_pages"} or (
            op in {"activate", "screenshot"}
            and isinstance(command.get("binding_id"), str)
        ) or (
            op == "close" and any(
                isinstance(command.get(key), str)
                for key in ("binding_id", "tab_id")
            )
        )
        if not valid:
            result = {"ok": False, "error": "unsupported webtab bridge operation"}
        else:
            try:
                timeout = max(0.1, min(
                    float(data.get("timeout", 15)),
                    _WEBTAB_BRIDGE_MAX_TIMEOUT_SECONDS,
                ))
                from openprogram.host.resources import desktop_link

                binding_id = str(command.get("binding_id") or "")
                binding_authorized = (
                    allowed_bindings is None or binding_id in allowed_bindings
                )
                if (
                    op in {"activate", "screenshot", "close"}
                    and binding_id
                    and not binding_authorized
                ):
                    result = {
                        "ok": False,
                        "reason_code": "page_context_stale",
                        "error": "Page binding is outside this agent run",
                    }
                elif op == "activate":
                    result = desktop_link.request_bound_tab(
                        command["binding_id"],
                        url=command.get("url") or "",
                        timeout=timeout,
                        expected_page_revision=int(
                            command.get("expected_page_revision") or 0
                        ),
                        expected_access_revision=int(
                            command.get("expected_access_revision") or 0
                        ),
                        expected_geometry_revision=int(
                            command.get("expected_geometry_revision") or 0
                        ),
                    )
                elif op == "screenshot":
                    result = desktop_link.request_bound_screenshot(
                        command["binding_id"],
                        timeout=timeout,
                        expected_page_revision=int(
                            command.get("expected_page_revision") or 0
                        ),
                        expected_access_revision=int(
                            command.get("expected_access_revision") or 0
                        ),
                        expected_geometry_revision=int(
                            command.get("expected_geometry_revision") or 0
                        ),
                    )
                elif op == "close":
                    result = _close_bridged_webtab(
                        desktop_link, command, timeout, tracked_pages,
                    )
                elif op == "open":
                    result = _open_bridged_webtab(
                        desktop_link,
                        command,
                        timeout,
                        allowed_window_id=allowed_window_id,
                        tracked_pages=tracked_pages,
                    )
                elif op == "capture_pages":
                    result = _capture_bridged_pages(
                        command,
                        tracked_pages,
                        allowed_window_id=allowed_window_id,
                        allowed_bindings=allowed_bindings,
                    )
                else:
                    result = desktop_link.request(command, timeout)
                _update_tracked_webtabs(
                    desktop_link,
                    command,
                    result,
                    tracked_pages,
                    allowed_bindings,
                )
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                from openprogram.runtime.conversation.surface_context import DesktopUnavailableError
                if isinstance(exc, DesktopUnavailableError):
                    # The child waits for its window instead of failing.
                    result["reason_code"] = "desktop_unavailable"
        answer_queue.put({
            "__op_webtab_result__": True,
            "req_id": data.get("req_id") if isinstance(data, dict) else None,
            "result": result,
        })
        return result
    finally:
        reset_current_session_id(token)


def _cleanup_bridged_webtabs(tracked_pages: dict[str, dict]) -> list[dict]:
    """Close child-created Pages and release every parent-owned binding."""
    from openprogram.host.resources import desktop_link

    def failure(binding_id: str, page: dict, error: str) -> dict:
        return {
            "binding_id": binding_id,
            "window_id": str(page.get("window_id") or ""),
            "tab_id": str(page.get("tab_id") or ""),
            "error": error,
        }

    failures = []
    for binding_id, page in list(tracked_pages.items()):
        if page.get("close_on_exit") is True:
            if page.get("cleanup_exhausted") is True:
                failures.append(failure(
                    binding_id,
                    page,
                    str(
                        page.get("cleanup_error")
                        or "Page close remained rejected after bounded retry"
                    ),
                ))
                continue
            try:
                owner_ws = (
                    desktop_link.binding_connection(binding_id) or page.get("owner_ws")
                )
            except Exception as exc:
                failures.append(failure(
                    binding_id, page, f"{type(exc).__name__}: {exc}",
                ))
                continue
            if owner_ws is None:
                failures.append(failure(
                    binding_id, page, "Page owner is unavailable",
                ))
                continue
            close_result = _bounded_page_close(lambda: desktop_link.request_on_ws(
                owner_ws,  # noqa: B023 - _bounded_page_close calls it at once
                {
                    "op": "close",
                    **({"session_id": page["session_id"]} if page.get("session_id") else {}),  # noqa: B023 - _bounded_page_close calls it at once
                    "window_id": page.get("window_id"),  # noqa: B023 - _bounded_page_close calls it at once
                    "tab_id": page.get("tab_id"),  # noqa: B023 - _bounded_page_close calls it at once
                },
                timeout=5.0,
            ))
            if not close_result.get("ok"):
                error = str(
                    close_result.get("error") or "Page close was rejected"
                )
                page["cleanup_exhausted"] = True
                page["cleanup_error"] = error
                failures.append(failure(binding_id, page, error))
                continue
        desktop_link.release_binding(binding_id)
        tracked_pages.pop(binding_id, None)
    return failures
