"""Cross-device Unified Agent Bus client over paired OpenProgram computers.

Implements :class:`~openprogram.runtime.conversation.peer_agents.remote_port.RemoteBusPort`
on top of :class:`~openprogram.operations.own_computers.computer.PairedComputer`
so ``<machine_id>:<session_id>`` targets transparently list, read, and deliver
messages across paired computers without upward imports from ``runtime``.
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any
from urllib.parse import urlencode

from openprogram.runtime.conversation.peer_agents import remote_port

_log = logging.getLogger(__name__)


class PairedMachineBusProxy:
    """Forwards ``<machine_id>:<target>`` bus operations to paired OpenProgram Workers."""

    def list_sessions(
        self,
        *,
        machine_id: str = "",
        harness: str = "",
        status: str = "",
        query: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        from openprogram.host.machines import LOCAL_ID, canonical_id, list_machines, peer
        from openprogram.operations.own_computers.computer import Away, PairedComputer

        capped = max(1, min(int(limit or 20), 100))
        params: dict[str, Any] = {"limit": capped}
        if harness:
            params["harness"] = harness
        if status:
            params["status"] = status
        if query:
            params["query"] = query
        qs = urlencode(params)
        path = f"/api/bus/sessions?{qs}" if qs else "/api/bus/sessions"

        target_mid = (machine_id or "").strip()
        if target_mid:
            canon = canonical_id(target_mid)
            if canon == LOCAL_ID:
                return []
            try:
                resp = PairedComputer(canon).ask("GET", path, seconds=15.0)
            except Away as exc:
                _log.info("remote bus list_sessions on %s unavailable: %s", canon, exc)
                return []
            rows = resp.get("sessions") if isinstance(resp, dict) else None
            if not isinstance(rows, list):
                return []
            return [{**r, "machine_id": canon} for r in rows if isinstance(r, dict)][:capped]

        collected: list[dict[str, Any]] = []
        for machine in list_machines():
            if machine.id == LOCAL_ID or not machine.enabled or not peer.is_paired(machine):
                continue
            rem = capped - len(collected)
            if rem <= 0:
                break
            sub_qs = urlencode({**params, "limit": rem})
            with contextlib.suppress(Away, Exception):
                resp = PairedComputer(machine.id).ask("GET", f"/api/bus/sessions?{sub_qs}", seconds=8.0)
                rows = resp.get("sessions") if isinstance(resp, dict) else None
                if isinstance(rows, list):
                    for r in rows:
                        if isinstance(r, dict):
                            collected.append({**r, "machine_id": machine.id})
                            if len(collected) >= capped:
                                break
        return collected

    def read_session(
        self,
        machine_id: str,
        session_id: str,
        *,
        head_id: str = "",
        start_turn: int = 0,
        end_turn: int = 0,
        include_function_calls: bool = True,
        max_chars: int = 60000,
        find: str = "",
        around_message_id: str = "",
    ) -> str:
        from openprogram.host.machines import canonical_id
        from openprogram.operations.own_computers.computer import Away, PairedComputer

        canon = canonical_id((machine_id or "").strip())
        params: dict[str, Any] = {
            "target": (session_id or "").strip(),
            "start_turn": int(start_turn or 0),
            "end_turn": int(end_turn or 0),
            "include_function_calls": "true" if include_function_calls else "false",
            "max_chars": max(1000, int(max_chars or 60000)),
        }
        if head_id:
            params["head_id"] = head_id
        if find:
            params["find"] = find
        if around_message_id:
            params["around_message_id"] = around_message_id
        path = f"/api/bus/read?{urlencode(params)}"
        try:
            resp = PairedComputer(canon).ask("GET", path, seconds=30.0)
        except Away as exc:
            return f"[read_conversation error] remote machine {canon!r}: {exc.message}"
        except Exception as exc:  # noqa: BLE001
            return f"[read_conversation error] remote machine {canon!r}: {type(exc).__name__}: {exc}"
        if isinstance(resp, dict) and isinstance(resp.get("result"), str):
            return resp["result"]
        if isinstance(resp, dict) and resp.get("error"):
            return f"[read_conversation error] {resp['error']}"
        return f"[read_conversation error] unexpected response from machine {canon!r}."

    def deliver(
        self,
        machine_id: str,
        target: str,
        *,
        message: str = "",
        caller: Any = None,
        notify_when_idle: bool = False,
        steer: bool = False,
        wait_for_reply: bool = False,
        timeout_seconds: int = 300,
    ) -> str:
        from openprogram.host.machines import canonical_id
        from openprogram.operations.own_computers.computer import Away, PairedComputer

        canon = canonical_id((machine_id or "").strip())
        caller_sid = str(getattr(caller, "session_id", "") or "").strip()
        ancestors = [str(a) for a in (getattr(caller, "chain_ancestors", ()) or ()) if a]
        payload: dict[str, Any] = {
            "to": (target or "").strip(),
            "message": message or "",
            "from_session": caller_sid,
            "wait_for_reply": bool(wait_for_reply),
            "notify_when_idle": bool(notify_when_idle),
            "steer": bool(steer),
            "timeout_seconds": max(5, min(int(timeout_seconds or 300), 1800)),
            "permission_mode": getattr(caller, "permission_mode", None),
            "chain_messages": int(getattr(caller, "chain_messages", 0) or 0),
            "chain_generations": int(getattr(caller, "chain_generations", 0) or 0),
            "chain_ancestors": ancestors,
        }
        http_timeout = float(payload["timeout_seconds"]) + 15.0 if wait_for_reply else 30.0
        try:
            resp = PairedComputer(canon).ask("POST", "/api/bus/deliver", payload, seconds=http_timeout)
        except Away as exc:
            return f"[send_message error] remote machine {canon!r}: {exc.message}"
        except Exception as exc:  # noqa: BLE001
            return f"[send_message error] remote machine {canon!r}: {type(exc).__name__}: {exc}"
        if isinstance(resp, dict) and isinstance(resp.get("result"), str):
            return resp["result"]
        if isinstance(resp, dict) and resp.get("error"):
            return f"[send_message error] {resp['error']}"
        return f"[send_message error] unexpected response from machine {canon!r}."


_installed_proxy: PairedMachineBusProxy | None = None


def install() -> PairedMachineBusProxy:
    """Register :class:`PairedMachineBusProxy` onto ``peer_agents.remote_port``."""
    global _installed_proxy
    if _installed_proxy is None:
        _installed_proxy = PairedMachineBusProxy()
    remote_port.register(_installed_proxy)
    return _installed_proxy


def uninstall() -> None:
    """Unregister the active :class:`PairedMachineBusProxy` if currently installed."""
    global _installed_proxy
    if _installed_proxy is not None:
        remote_port.unregister(_installed_proxy)


__all__ = ["PairedMachineBusProxy", "install", "uninstall"]
