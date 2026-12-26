"""``openprogram mesh <verb>`` headless multi-computer P2P & mesh management CLI."""
from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.capabilities._words import labelled, word

_STATUS = {
    "online": ("online", "在线"), "offline": ("offline", "离线"), "revoked": ("revoked", "已撤销"),
    "active": ("active", "使用中"), "closed": ("closed", "已关闭"), "expired": ("expired", "已过期"),
}


def _validate_path_id(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise ValueError(tr(f"invalid {label}: {value!r}", f"{label} 无效：{value!r}"))
    return cleaned


def _refused(action: str, status: int, payload: Any, *, as_json: bool) -> int:
    """The Worker did not do ``action``."""
    return emit_error(tr(f"{action} error ({status}): {payload}",
                         f"{action}（{status}）：{worker_client.problem(payload, str(payload))}"), as_json=as_json)


def _try_worker_request(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[bool, int, Any]:
    """Call running worker HTTP API when available; return ``(False, 0, None)`` offline."""
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    try:
        endpoint = resolve_backend_endpoint()
    except OwnerAuthError:
        return False, 0, None
    try:
        status, payload = worker_client.request(
            endpoint,
            method,
            path,
            body,
            exit_if_unreachable=False,
        )
        if status == 0:
            return False, 0, None
        return True, status, payload
    except SystemExit:
        return False, 0, None
    except Exception:
        return False, 0, None


def _run_offline_mesh(coro_factory):
    """Run an async mesh operation cleanly in an isolated event loop."""

    async def _runner():
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator

        coord = get_mesh_coordinator()
        return await coro_factory(coord)

    return asyncio.run(_runner())


def _cmd_status(*, as_json: bool = False) -> int:
    online, status, payload = _try_worker_request("GET", "/api/mesh/status")
    if online and status < 400 and isinstance(payload, dict):
        p2p_ok, p2p_st, p2p_doc = _try_worker_request("GET", "/api/mesh/p2p/status")
        out = {"worker_running": True, **payload}
        if p2p_ok and p2p_st < 400 and isinstance(p2p_doc, dict):
            out["p2p"] = p2p_doc.get("p2p") if "p2p" in p2p_doc else p2p_doc
    elif online and status >= 400:
        return _refused(tr("Worker", "Worker 出错"), status, payload, as_json=as_json)
    else:
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator

        coord = get_mesh_coordinator()
        st = coord.store()
        ident = st.get_identity()
        peers = st.list_peers()
        outbox = st.list_outbox(status="queued")
        rpc = coord.get_relay_rpc()
        p2p = rpc.get_p2p_transport() if rpc is not None and hasattr(rpc, "get_p2p_transport") else None
        out = {
            "worker_running": False,
            "identity": ident.to_dict(),
            "peers": [p.to_public_dict() for p in peers],
            "online_peers": sum(1 for p in peers if p.status == "online"),
            "total_peers": len(peers),
            "queued_outbox": len(outbox),
            "routes": coord.local_routes(),
            "p2p": p2p.stats() if p2p is not None and hasattr(p2p, "stats") else None,
        }

    if as_json:
        emit_json(out)
        return 0
    ident_doc = out.get("identity") or {}
    online_peers, total, queued = out.get("online_peers", 0), out.get("total_peers", 0), out.get("queued_outbox", 0)
    print(labelled("Node ID:", "节点 ID：", ident_doc.get("node_id", "-"), 13))
    print(labelled("Mesh ID:", "Mesh ID：", ident_doc.get("mesh_id", "-"), 13))
    print(labelled("Name:", "名称：", ident_doc.get("display_name", "-"), 13))
    print(labelled("Worker:", "Worker：", tr("running", "运行中") if out.get("worker_running") else tr("offline", "未运行"), 13))
    print(labelled("Peers:", "对端：", tr(f"{online_peers} online / {total} total", f"{online_peers} 个在线，共 {total} 个"), 13))
    print(labelled("Outbox:", "发件队列：", tr(f"{queued} queued", f"{queued} 条待发送"), 13))
    p2p_info = out.get("p2p")
    if isinstance(p2p_info, dict):
        direct = len(p2p_info.get("direct_peers") or {})
        print(labelled("P2P UDP:", "P2P UDP：", f"v4={p2p_info.get('local_port', '-')}  v6={p2p_info.get('local_ipv6_port', '-')}  "
                       + tr(f"direct={direct}", f"直连 {direct} 个"), 13))
    return 0


def _cmd_peers(*, as_json: bool = False) -> int:
    online, status, payload = _try_worker_request("GET", "/api/mesh/peers")
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Worker", "Worker 出错"), status, payload, as_json=as_json)
        peers = list(payload.get("peers") or [])
    else:
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator

        peers = [p.to_public_dict() for p in get_mesh_coordinator().store().list_peers()]

    if as_json:
        emit_json({"peers": peers})
        return 0
    if not peers:
        print(tr("No paired mesh peers.", "没有已配对的 Mesh 对端。"))
        return 0
    rows = [
        [
            str(p.get("node_id") or ""),
            str(p.get("display_name") or ""),
            word(_STATUS, str(p.get("status") or "")),
            str(p.get("active_route") or (p.get("routes") or ["-"])[0] if p.get("routes") else "-"),
            str(p.get("mesh_id") or ""),
        ]
        for p in peers
    ]
    print(format_table(["node_id", tr("name", "名称"), tr("status", "状态"), tr("route", "路由"), "mesh_id"], rows))
    return 0


def _cmd_invite(*, ttl_s: float = 600.0, probe: bool = False, as_json: bool = False) -> int:
    online, status, payload = _try_worker_request(
        "POST",
        "/api/mesh/p2p/invite",
        {"ttl_s": ttl_s, "probe": probe},
    )
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Invite", "无法创建邀请"), status, payload, as_json=as_json)
        res = payload
    else:
        async def _op(coord):
            from openprogram.operations.mesh.p2p_pairing import create_serverless_p2p_invite
            from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
            from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

            loop = asyncio.get_running_loop()
            prev_rpc = coord.get_relay_rpc()
            rpc = bootstrap_mesh_relay_rpc(coord, loop=loop, register_global_hook=False)
            p2p = P2PUDPTransport(rpc)
            rpc.attach_p2p_transport(p2p)
            try:
                await p2p.start()
                nat = await p2p.probe_nat_on_socket(timeout_s=1.2) if probe else None
                return create_serverless_p2p_invite(coord, p2p, nat_profile=nat, ttl_s=ttl_s)
            finally:
                await p2p.stop()
                await rpc.stop()
                coord.set_relay_rpc(prev_rpc)

        try:
            res = _run_offline_mesh(_op)
        except Exception as exc:
            return emit_error(str(exc), as_json=as_json)

    if as_json:
        emit_json(res)
        return 0
    print(labelled("Node ID:", "节点 ID：", res.get("node_id", "-"), 12))
    print(labelled("Mesh ID:", "Mesh ID：", res.get("mesh_id", "-"), 12))
    print(labelled("Candidates:", "候选地址：", len(res.get("candidates") or []), 12))
    print(labelled("Invite URI:", "邀请 URI：", res.get("invite_uri", ""), 12))
    return 0


def _cmd_join(target: str, *, code: str | None = None, as_json: bool = False) -> int:
    t = str(target or "").strip()
    if not t:
        return emit_error(tr("target invite URI or URL is required", "请提供邀请 URI 或网址"), as_json=as_json, code=2)

    if t.startswith("op2p://"):
        online, status, payload = _try_worker_request("POST", "/api/mesh/p2p/join", {"invite_uri": t})
        if online:
            if status >= 400 or not isinstance(payload, dict):
                return _refused(tr("P2P join", "P2P 加入失败"), status, payload, as_json=as_json)
            res = payload
        else:
            async def _op_p2p(coord):
                from openprogram.operations.mesh.p2p_pairing import accept_serverless_p2p_invite
                from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
                from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

                loop = asyncio.get_running_loop()
                prev_rpc = coord.get_relay_rpc()
                rpc = bootstrap_mesh_relay_rpc(coord, loop=loop, register_global_hook=False)
                p2p = P2PUDPTransport(rpc)
                rpc.attach_p2p_transport(p2p)
                try:
                    await p2p.start()
                    return await accept_serverless_p2p_invite(coord, p2p, t)
                finally:
                    await p2p.stop()
                    await rpc.stop()
                    coord.set_relay_rpc(prev_rpc)

            try:
                res = _run_offline_mesh(_op_p2p)
            except Exception as exc:
                return emit_error(str(exc), as_json=as_json)
    else:
        body: dict[str, Any] = {"link": t}
        if code:
            body["code"] = code
        online, status, payload = _try_worker_request("POST", "/api/mesh/join", body)
        if online:
            if status >= 400 or not isinstance(payload, dict):
                return _refused(tr("Join", "加入失败"), status, payload, as_json=as_json)
            res = payload
        else:
            async def _op_join(coord):
                return await coord.join_remote(t, code)

            try:
                res = _run_offline_mesh(_op_join)
            except Exception as exc:
                return emit_error(str(exc), as_json=as_json)

    if as_json:
        emit_json(res)
        return 0
    nid = res.get("node_id") or res.get("paired_node_id") or "-"
    print(tr(f"Paired with peer {nid} (mode={res.get('mode') or 'direct'}).", f"已与对端 {nid} 配对（方式：{res.get('mode') or 'direct'}）。"))
    return 0


def _cmd_sync(*, peer_id: str | None = None, as_json: bool = False) -> int:
    sync_body = {"node_id": peer_id} if peer_id else {}
    online, status, payload = _try_worker_request("POST", "/api/mesh/sync/trigger", sync_body)
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Sync", "同步失败"), status, payload, as_json=as_json)
        res = payload
    else:
        async def _op_sync(coord):
            if peer_id:
                return {"results": {peer_id: await coord.sync_with_peer(peer_id)}}
            return {"results": await coord.sync_all_peers()}

        try:
            res = _run_offline_mesh(_op_sync)
        except Exception as exc:
            return emit_error(str(exc), as_json=as_json)

    if as_json:
        emit_json(res)
        return 0
    results = res.get("results") or {}
    if not results:
        print(tr("No peers synced.", "没有同步任何对端。"))
        return 0
    rows = [
        [nid, tr("ok", "成功") if bool(r.get("ok")) else tr("error", "失败"), str(r.get("transport") or r.get("error") or "http")]
        for nid, r in results.items()
    ]
    print(format_table(["node_id", tr("result", "结果"), tr("detail", "说明")], rows))
    return 0


def _cmd_exec(
    *,
    node_id: str | None,
    project_id: str,
    command: list[str],
    timeout_s: float = 30.0,
    as_json: bool = False,
) -> int:
    cmd = [str(x) for x in command if x is not None]
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        return emit_error(tr("command is required", "请提供要运行的命令"), as_json=as_json, code=2)

    from openprogram.operations.mesh.coordinator import get_mesh_coordinator

    raw_nid = str(node_id or "").strip() or get_mesh_coordinator().store().get_identity().node_id
    try:
        target_nid = _validate_path_id(raw_nid, "node_id")
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json, code=2)
    online, status, payload = _try_worker_request(
        "POST",
        f"/api/mesh/nodes/{quote(target_nid, safe='')}/exec",
        {"project_id": project_id, "command": cmd, "timeout_s": timeout_s},
    )
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Exec", "命令没有运行"), status, payload, as_json=as_json)
        res = payload
    else:
        async def _op_exec(coord):
            from openprogram.operations.mesh.remote_ops import dispatch_node_exec

            return await dispatch_node_exec(
                coord,
                node_id=target_nid,
                project_id=project_id,
                command=cmd,
                timeout_s=timeout_s,
            )

        try:
            res = _run_offline_mesh(_op_exec)
        except Exception as exc:
            return emit_error(str(exc), as_json=as_json)

    if as_json:
        emit_json(res)
        return 0
    job = res.get("job") if isinstance(res.get("job"), dict) else res
    stdout = str(job.get("stdout") or "")
    stderr = str(job.get("stderr") or "")
    if stdout:
        print(stdout, end="" if stdout.endswith("\n") else "\n")
    if stderr:
        print(stderr, end="" if stderr.endswith("\n") else "\n")
    rc = job.get("exit_code")
    if rc in (None, 0):
        return 0
    try:
        return int(rc)
    except (TypeError, ValueError):
        return 1


def _cmd_handoff(
    session_id: str,
    target_node_id: str,
    *,
    include_git_diff: bool = True,
    apply_patch: bool = False,
    as_json: bool = False,
) -> int:
    try:
        clean_sid = _validate_path_id(session_id, "session_id")
        clean_target = _validate_path_id(target_node_id, "target_node_id")
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json, code=2)
    online, status, payload = _try_worker_request(
        "POST",
        f"/api/mesh/sessions/{quote(clean_sid, safe='')}/handoff",
        {
            "target_node_id": clean_target,
            "include_git_diff": include_git_diff,
            "apply_patch": apply_patch,
        },
    )
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Handoff", "移交失败"), status, payload, as_json=as_json)
        res = payload
    else:
        async def _op_handoff(coord):
            from openprogram.operations.mesh.remote_ops import handoff_session

            return await handoff_session(
                coord,
                session_id=session_id,
                target_node_id=target_node_id,
                include_git_diff=include_git_diff,
                apply_patch=apply_patch,
            )

        try:
            res = _run_offline_mesh(_op_handoff)
        except Exception as exc:
            return emit_error(str(exc), as_json=as_json)

    if as_json:
        emit_json(res)
        return 0
    print(tr(f"Handed off session {session_id!r} -> {target_node_id!r}.", f"已将对话 {session_id!r} 移交给 {target_node_id!r}。"))
    return 0


def _cmd_models(*, as_json: bool = False) -> int:
    online, status, payload = _try_worker_request("GET", "/api/mesh/inference/nodes")
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Models", "无法列出模型"), status, payload, as_json=as_json)
        nodes = list(payload.get("nodes") or [])
    else:
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator
        from openprogram.operations.mesh.llm_mesh_bridge import get_mesh_inference_bridge

        nodes = get_mesh_inference_bridge(get_mesh_coordinator().store()).list_inference_nodes()

    if as_json:
        emit_json({"nodes": nodes})
        return 0
    rows: list[list[str]] = []
    for n in nodes:
        nid = str(n.get("node_id") or "")
        for m in n.get("models") or ():
            rows.append([
                nid,
                str(m.get("backend") or ""),
                str(m.get("model") or ""),
                str(m.get("base_url") or ""),
            ])
    if not rows:
        print(tr("No shared mesh LLM/GPU models discovered.", "没有发现 Mesh 中共享的 LLM/GPU 模型。"))
        return 0
    print(format_table(["node_id", tr("backend", "后端"), tr("model", "模型"), tr("endpoint", "地址")], rows))
    return 0


def _cmd_tunnels(*, show_all: bool = False, as_json: bool = False) -> int:
    path = "/api/mesh/tunnels?active_only=false" if show_all else "/api/mesh/tunnels"
    online, status, payload = _try_worker_request("GET", path)
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Tunnels", "无法列出隧道"), status, payload, as_json=as_json)
        tunnels = list(payload.get("tunnels") or [])
    else:
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator

        tunnels = get_mesh_coordinator().store().list_port_tunnels(active_only=not show_all)

    if as_json:
        emit_json({"tunnels": tunnels})
        return 0
    if not tunnels:
        print(tr("No mesh port tunnels.", "没有 Mesh 端口隧道。"))
        return 0
    rows = [
        [
            str(t.get("tunnel_id") or ""),
            str(t.get("owner_node_id") or ""),
            str(t.get("target_node_id") or ""),
            f"{t.get('local_bind_port') if t.get('local_bind_port') is not None else t.get('local_port', '-')}->{t.get('target_port', '-')}",
            word(_STATUS, str(t.get("status") or "")),
        ]
        for t in tunnels
    ]
    print(format_table(["tunnel_id", tr("owner", "所属节点"), tr("target", "目标"), tr("ports", "端口"), tr("status", "状态")], rows))
    return 0


def _cmd_revoke(node_id: str, *, reason: str = "", as_json: bool = False) -> int:
    try:
        clean_nid = _validate_path_id(node_id, "node_id")
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json, code=2)
    q_reason = quote(reason or "revoked via CLI", safe="")
    online, status, payload = _try_worker_request(
        "DELETE",
        f"/api/mesh/peers/{quote(clean_nid, safe='')}?reason={q_reason}",
    )
    if online:
        if status >= 400 or not isinstance(payload, dict):
            return _refused(tr("Revoke", "撤销失败"), status, payload, as_json=as_json)
        res = payload
    else:
        async def _op_revoke(coord):
            return await coord.revoke_node(node_id, reason=reason or "revoked via CLI")

        try:
            res = _run_offline_mesh(_op_revoke)
        except Exception as exc:
            return emit_error(str(exc), as_json=as_json)

    if as_json:
        emit_json(res)
        return 0
    prop = res.get("propagated_to") or []
    print(tr(f"Revoked peer {node_id!r} (propagated to {len(prop)} peers).", f"已撤销对端 {node_id!r}（已通知 {len(prop)} 个对端）。"))
    return 0


def dispatch_mesh(args, parser) -> int:
    """Run ``openprogram mesh <verb>`` and return process exit code."""
    verb = getattr(args, "mesh_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "status":
        return _cmd_status(as_json=as_json)
    if verb == "peers":
        return _cmd_peers(as_json=as_json)
    if verb == "invite":
        return _cmd_invite(
            ttl_s=float(getattr(args, "ttl", 600.0)),
            probe=bool(getattr(args, "probe", False)),
            as_json=as_json,
        )
    if verb == "join":
        return _cmd_join(
            args.target,
            code=getattr(args, "code", None),
            as_json=as_json,
        )
    if verb == "sync":
        return _cmd_sync(peer_id=getattr(args, "peer", None), as_json=as_json)
    if verb == "exec":
        return _cmd_exec(
            node_id=getattr(args, "node", None),
            project_id=str(getattr(args, "project", "default") or "default"),
            command=list(args.mesh_command),
            timeout_s=float(getattr(args, "timeout", 30.0)),
            as_json=as_json,
        )
    if verb == "handoff":
        return _cmd_handoff(
            args.session_id,
            args.target_node_id,
            include_git_diff=not bool(getattr(args, "no_diff", False)),
            apply_patch=bool(getattr(args, "apply_patch", False)),
            as_json=as_json,
        )
    if verb == "models":
        return _cmd_models(as_json=as_json)
    if verb == "tunnels":
        return _cmd_tunnels(show_all=bool(getattr(args, "all", False)), as_json=as_json)
    if verb == "revoke":
        return _cmd_revoke(
            args.node_id,
            reason=str(getattr(args, "reason", "") or ""),
            as_json=as_json,
        )
    parser.print_commands()
    return 2
