"""``openprogram mcp`` CLI subcommands.

Thin HTTP client wrapping the ``/api/mcp/*`` endpoints in the worker.
All real logic — spawn / stop / config persistence — lives in
``openprogram.extensions.mcp`` and is shared with the webui and TUI. The CLI's
only job is to format requests, render responses for a terminal.

Worker must be running (``openprogram worker start``); we don't fall
back to writing the JSON file directly so all three frontends see
consistent runtime state.
"""
from __future__ import annotations

import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands.capabilities._words import flag, labelled, word
from openprogram.interfaces.cli.terminal import cells, fit


_require_backend_endpoint = worker_client.require_backend_endpoint


#: A connection can wait four minutes for the user to sign in in the browser.
_CONNECT_SECONDS = 360.0


def _request(method: str, path: str,
             body: Optional[dict] = None, *, timeout: float = 120.0) -> tuple[int, Any]:
    return worker_client.request(_require_backend_endpoint(), method, path, body, timeout=timeout)


def _path(name: str) -> str:
    return f"/api/mcp/servers/{urllib.parse.quote(name, safe='')}"


def _refused(code: int, payload: Any) -> int:
    """Print what the Worker refused a request with."""
    print(tr(f"Error (HTTP {code}): {payload}", f"错误（HTTP {code}）：{worker_client.problem(payload, str(payload))}"), file=sys.stderr)
    return 1


def _failed(code: int, payload: Any) -> int:
    return _refused(code, isinstance(payload, dict) and payload.get("detail") or payload)


def _connect(name: str, method: str, path: str, body: Optional[dict] = None) -> int:
    """A request that connects ``name``. While it waits for the user's sign-in
    the page is printed once; Ctrl-C stops waiting. 0 when it is connected."""
    answer: list = []
    # The endpoint is resolved here: without a Worker this ends the command.
    endpoint = _require_backend_endpoint()

    def ask() -> None:
        try:
            answer.append(worker_client.request(
                endpoint, method, path, body, timeout=_CONNECT_SECONDS, exit_if_unreachable=False))
        except Exception as exc:  # noqa: BLE001 - told below
            answer.append((0, str(exc)))

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    told = None
    try:
        while asking.is_alive():
            asking.join(1.0)
            if not asking.is_alive():
                break
            code, server = worker_client.request(endpoint, "GET", _path(name), timeout=10, exit_if_unreachable=False)
            page = server.get("sign_in_url") if code == 200 and isinstance(server, dict) else None
            if page and page != told:
                told = page
                print(tr(f"Sign in to {name} in your browser, on the computer OpenProgram runs on:\n{page}\n"
                         f"With a browser on another computer: openprogram mcp finish {name}\n"
                         "Ctrl-C stops waiting.",
                         f"请在运行 OpenProgram 的电脑上，用浏览器登录 {name}：\n{page}\n"
                         f"使用另一台电脑的浏览器时：openprogram mcp finish {name}\n"
                         "按 Ctrl-C 停止等待。"), flush=True)
    except KeyboardInterrupt:
        _cmd_mcp_cancel(name)
        return 130
    code, payload = answer[0]
    if code not in (200, 201):
        if code == 0:
            print(tr(f"Error: no answer from OpenProgram{f': {payload}' if payload else ''}",
                     f"错误：OpenProgram 没有响应{f'：{payload}' if payload else ''}"), file=sys.stderr)
            return 1
        return _failed(code, payload)
    print(_render_detail(payload))
    if payload.get("sign_in_error"):
        print(tr(f"Error: {payload['sign_in_error']}. The present sign-in stays in use.",
                 f"错误：{payload['sign_in_error']}。继续使用现有的登录。"), file=sys.stderr)
        return 1
    connected = payload.get("ready") or payload.get("standby") or payload.get("error") in (None, "disabled")
    return 0 if connected else 1


# ---------------------------------------------------------------------------
# Rendering helpers — plain-text aligned columns (no markdown tables)
# ---------------------------------------------------------------------------

_STATES = {
    "ready": ("ready", "就绪"), "sign-in": ("sign-in", "等待登录"), "standby": ("standby", "待命"),
    "disabled": ("disabled", "已禁用"), "error": ("error", "出错"), "starting": ("starting", "正在启动"),
}


def _fmt_state(server: dict) -> str:
    error: Optional[str] = server["error"]
    return word(_STATES, "ready" if server["ready"] else "sign-in" if server.get("sign_in_url")
                else "standby" if server.get("standby") else "disabled" if error == "disabled"
                else "error" if error else "starting")


def _error_words(server: dict) -> str:
    """The error's code, and what is known of its cause."""
    detail = server.get("error_detail")
    return f"{server['error']}: {detail}" if detail else str(server["error"])


def _render_list(servers: list[dict]) -> str:
    if not servers:
        return tr("No MCP servers configured.", "没有配置 MCP 服务器。")
    name_w = max(4, max(len(s["name"]) for s in servers))
    state_w = max(7, max(cells(_fmt_state(s)) for s in servers))
    lines = [
        f"{fit(tr('NAME', '名称'), name_w)}  {fit(tr('STATE', '状态'), state_w)}  {fit(tr('TOOLS', '工具'), 5, right=True)}  "
        + tr("COMMAND", "命令"),
    ]
    for s in servers:
        cmd = " ".join(s.get("command", [])) or s.get("url") or "—"
        state = _fmt_state(s)
        lines.append(
            f"{s['name']:<{name_w}}  {fit(state, state_w)}  "
            f"{s['tool_count']:>5}  {cmd}"
        )
        if s["error"] and s["error"] != "disabled":
            lines.append(f"{'':<{name_w}}  └─ {tr('error: ', '错误：')}{_error_words(s)}")
        if s.get("sign_in_url"):
            lines.append(f"{'':<{name_w}}  └─ {tr('sign in: ', '登录：')}{s['sign_in_url']}")
    return "\n".join(lines)


def _render_env(env: dict | None) -> str:
    """Render a server's env for the terminal without printing its values.

    An MCP server's env is where API keys and bot tokens live, so the
    values never reach stdout — only the key names, plus a masked hint so
    the reader can tell two configured credentials apart.

    The API already returns ``{"has_value", "masked"}`` per name rather
    than the value, so this renders what it was given. Older responses
    (a plain string) are masked here instead, which also covers anyone
    piping a hand-written config through this formatter.
    """
    if not env:
        return tr("(empty)", "（空）")
    from openprogram.models.auth.summary import mask_secret as _mask

    def shown(value) -> str:
        if isinstance(value, dict):
            return value.get("masked", "") if value.get("has_value") else tr("(empty)", "（空）")
        return _mask(str(value))

    return ", ".join(f"{key}={shown(env[key])}" for key in sorted(env))


def _limit(value: Any, unit: str) -> str:
    """A number whose English label names its unit; in Chinese ``unit`` follows it."""
    return tr(str(value), "-" if value is None else f"{value:g} {unit}")


def _render_detail(server: dict) -> str:
    lines = [
        labelled("name:", "名称：", server["name"], 16),
        labelled("state:", "状态：", _fmt_state(server), 16),
        labelled("type:", "类型：", server["type"], 16),
        *([labelled("url:", "网址：", server["url"], 16)] if server.get("url") else [
            labelled("command:", "命令：", " ".join(server.get("command", [])), 16),
            labelled("env:", "环境变量：", _render_env(server.get("env")), 16),
        ]),
        labelled("enabled:", "已启用：", flag(server.get("enabled")), 16),
        labelled("timeout_sec:", "启动超时：", _limit(server.get("timeout_seconds"), "秒"), 16),
        labelled("tool_timeout:", "调用超时：", _limit(server.get("call_limit_seconds"), "秒"), 16),
        *([labelled("projects:", "项目：", tr(", ", "、").join(p["name"] or p["id"] for p in server["projects"]), 16)]
          if server.get("projects") else []),
        *([labelled("cwd:", "工作目录：", server["cwd"], 16)] if server.get("cwd") else []),
        *([] if server.get("url") else [
            labelled("keep_running:", "保持运行：", flag(server.get("keep_running", False)), 16),
            labelled("idle_minutes:", "空闲时限：", _limit(server.get("idle_limit_minutes"), "分钟"), 16),
        ]),
        labelled("tool_count:", "工具数：", server["tool_count"], 16),
    ]
    client = server.get("auth") or {}
    if client.get("client_id"):
        lines.append(labelled("client_id:", "客户端 ID：", client["client_id"], 16))
        if client.get("redirect_address"):
            lines.append(labelled("redirect:", "重定向地址：", client["redirect_address"], 16))
    if server.get("sign_in_url"):
        lines.append(labelled("sign in:", "登录地址：", server["sign_in_url"], 16))
    if server.get("error") and server["error"] != "disabled":
        lines.append(labelled("error:", "错误：", _error_words(server), 16))
    schemas = server.get("tool_schemas") or []
    if schemas:
        lines.append("")
        lines.append(tr("Tools:", "工具："))
        for t in schemas:
            lines.append(f"  • {t['name']}")
            desc = (t.get("description") or "").strip().split("\n")[0]
            if desc:
                lines.append(f"      {desc}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def _cmd_mcp_token_create() -> int:
    from openprogram.interfaces.mcp_server.auth import MCPTokenError, create_token

    try:
        token = create_token()
    except MCPTokenError as exc:
        print(tr(f"Error: {exc}", f"错误：{exc}"), file=sys.stderr)
        return 1
    print(token)
    return 0


def _cmd_mcp_serve() -> int:
    from openprogram.interfaces.mcp_server.server import serve

    return serve()


def _cmd_mcp_list() -> int:
    code, payload = _request("GET", "/api/mcp/servers")
    if code != 200 or not isinstance(payload, dict):
        print(tr(f"Error: list failed (HTTP {code}): {payload}",
                 f"错误：无法列出服务器（HTTP {code}）：{worker_client.problem(payload, str(payload))}"), file=sys.stderr)
        return 1
    print(_render_list(payload.get("servers", [])))
    return 0


def _cmd_mcp_show(name: str) -> int:
    code, payload = _request("GET", f"/api/mcp/servers/{urllib.parse.quote(name)}")
    if code == 404:
        print(tr(f"Error: server '{name}' not loaded.", f"错误：服务器“{name}”没有加载。"), file=sys.stderr)
        return 1
    if code != 200:
        return _refused(code, payload)
    print(_render_detail(payload))
    return 0


def _cmd_mcp_add(name: str, command: list[str],
                  env: Optional[list[str]] = None,
                  timeout: float = 30.0,
                  enabled: bool = True, **remote) -> int:
    if len(command) == 1 and command[0].lower().startswith(("https://", "http://")):
        return _add_remote(name, command[0], timeout, enabled, **remote)
    if remote:
        options = [f"--{option.replace('_', '-')}" for option in remote]
        print(tr(f"Error: {', '.join(options)} belong to a remote server, which is added by its address.",
                 f"错误：{'、'.join(options)} 只用于远程服务器；远程服务器用网址添加。"), file=sys.stderr)
        return 1
    env_dict: dict[str, str] = {}
    for kv in env or []:
        if "=" not in kv:
            print(tr(f"Error: --env must be KEY=VALUE, got '{kv}'", f"错误：--env 必须写成 名称=值，当前为“{kv}”"),
                  file=sys.stderr)
            return 1
        k, v = kv.split("=", 1)
        env_dict[k] = v
    body = {
        "name": name,
        "type": "local",
        "command": command,
        "env": env_dict,
        "enabled": enabled,
        "timeout_seconds": timeout,
    }
    return _connect(name, "POST", "/api/mcp/servers", body)


def _read(prompt: str) -> str:
    """One secret from the terminal or a pipe; empty when nothing comes."""
    from openprogram.interfaces.cli.terminal import read_secret

    try:
        return read_secret(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def _add_remote(name: str, url: str, timeout: float, enabled: bool, *, sse: bool = False, no_auth: bool = False,
                token: bool = False, client_id: str = "", client_secret: bool = False, scope: str = "",
                redirect_port: int = 0) -> int:
    """Add the server at ``url``. It signs in in the browser unless a token or
    no authentication is asked for; secrets are read, never arguments."""
    if token:
        auth: dict[str, Any] = {"kind": "bearer", "token": _read(tr("Token: ", "令牌："))}
        if not auth["token"]:
            print(tr("Error: no token was given.", "错误：没有提供令牌。"), file=sys.stderr)
            return 1
    elif no_auth:
        auth = {"kind": "none"}
    else:
        auth = {"kind": "oauth", "client_name": "OpenProgram", "scope": scope, "client_id": client_id,
                "client_secret": _read(tr("Client secret: ", "客户端密钥：")) if client_secret else "", "redirect_port": redirect_port}
        if client_secret and not auth["client_secret"]:
            print(tr("Error: no client secret was given.", "错误：没有提供客户端密钥。"), file=sys.stderr)
            return 1
    return _connect(name, "POST", "/api/mcp/servers", {
        "name": name, "type": "sse" if sse else "http", "url": url, "auth": auth,
        "enabled": enabled, "timeout_seconds": timeout})


def _services() -> tuple[list[dict], list[dict]] | None:
    """The services OpenProgram knows and the configured servers."""
    code, known = _request("GET", "/api/mcp/catalog/suggested")
    if code == 200:
        code, configured = _request("GET", "/api/mcp/servers")
        if code == 200:
            return known.get("connectors", []), configured.get("servers", [])
        known = configured
    _failed(code, known)
    return None


def _server_of(service: dict, servers: list[dict]) -> Optional[dict]:
    return next((s for s in servers if (s.get("url") or "").rstrip("/") == service["url"].rstrip("/")), None)


def _free_name(name: str, servers: list[dict]) -> str:
    """``name``, or with a number when a server of another address has it."""
    taken = {s["name"] for s in servers}
    return next(free for free in (name, *(f"{name}-{n}" for n in range(2, len(taken) + 3))) if free not in taken)


def _cmd_mcp_services() -> int:
    from openprogram.interfaces.cli.terminal import table

    read = _services()
    if read is None:
        return 1
    services, servers = read
    rows = []
    for service in services:
        server = _server_of(service, servers)
        needs = (tr("your own OAuth client", "你自己的 OAuth 客户端") if service.get("client")
                 else tr("a token", "令牌") if service.get("token_page") else tr("a sign-in", "登录"))
        rows.append([service["name"], _fmt_state(server) if server else "", needs, tr(**service["description"])])
    print(table([tr("NAME", "名称"), tr("STATE", "状态"), tr("NEEDS", "需要"), tr("WHAT IT DOES", "用途")], rows))
    print(tr("\nopenprogram mcp connect NAME connects one.", "\n连接其中一个：openprogram mcp connect 名称"))
    return 0


def _cmd_mcp_connect(name: str, client_id: str = "", client_of: str = "") -> int:
    """Connect a service by its name: with a sign-in in the browser, a token,
    or an OAuth client the user registered with its maker."""
    read = _services()
    if read is None:
        return 1
    services, servers = read
    service = next((s for s in services if s["name"] == name.lower()), None)
    if service is None:
        print(tr(f"Error: there is no service '{name}'. openprogram mcp services lists them; "
                 "openprogram mcp add NAME ADDRESS takes any other server.",
                 f"错误：没有服务“{name}”。查看全部服务：openprogram mcp services；"
                 "添加其他服务器：openprogram mcp add 名称 网址"), file=sys.stderr)
        return 1
    server = _server_of(service, servers)
    if server is not None and server["ready"] and not (client_id or client_of):
        print(tr(f"{service['title']} is connected as '{server['name']}', {server['tool_count']} tools.",
                 f"{service['title']} 已连接，名称为“{server['name']}”，有 {server['tool_count']} 个工具。"))
        if (server.get("auth") or {}).get("kind") == "oauth":
            print(tr(f"openprogram mcp signin {server['name']} signs in with another account.",
                     f"用另一个账号登录：openprogram mcp signin {server['name']}"))
        return 0
    auth = _service_auth(service, server, client_id, client_of)
    if auth is None:
        return 1
    if server is None:
        new = _free_name(service["name"], servers)
        return _connect(new, "POST", "/api/mcp/servers", {
            "name": new, "type": service["type"], "url": service["url"], "auth": {**service["auth"], **auth}})
    path = _path(server["name"])
    if auth:
        return _connect(server["name"], "PATCH", path, {"enabled": True, "auth": {**service["auth"], **auth}})
    verb = "enable" if not server.get("enabled", True) else (
        "auth/reauth" if server.get("error_kind") == "needs_reauth" else "restart")
    return _connect(server["name"], "POST", f"{path}/{verb}")


def _service_auth(service: dict, server: Optional[dict], client_id: str, client_of: str) -> Optional[dict]:
    """What the user has to give for the service; empty for nothing, None when it did not come."""
    refused = str((server or {}).get("error_detail") or "")
    if service.get("token_page"):
        if server is not None and "HTTP 401" not in refused and "HTTP 403" not in refused:
            return {}
        print(f"{tr(**service['token_help'])}\n{service['token_page']}")
        token = _read(tr(f"{service['title']} token: ", f"{service['title']} 令牌："))
        if not token:
            print(tr("Error: no token was given.", "错误：没有提供令牌。"), file=sys.stderr)
            return None
        return {"kind": "bearer", "token": token}
    client = service.get("client")
    if client is None:
        return {}
    if client_of:
        return {"client_of": client_of}
    stored = ((server or {}).get("auth") or {}).get("client_id")
    if not client_id and stored and "client" not in refused:
        return {}
    if not client_id:
        print(tr(f"{service['title']} accepts only OAuth clients registered with its maker. Register one, once:",
                 f"{service['title']} 只接受在其开发者平台注册过的 OAuth 客户端。只需注册一次："))
        for number, step in enumerate(client["steps"], 1):
            print(f"  {number}. {tr(**step)}")
        print(tr(f"Page: {client['page']}\nRedirect address: {client['redirect_address']}\n",
                 f"页面：{client['page']}\n重定向地址：{client['redirect_address']}\n"), flush=True)
        try:
            client_id = input(tr("Client ID: ", "客户端 ID：")).strip()
        except (EOFError, KeyboardInterrupt):
            client_id = ""
        if not client_id:
            print(tr(f"No client ID was given. Later: openprogram mcp connect {service['name']} --client-id ID",
                     f"没有提供客户端 ID。稍后可运行：openprogram mcp connect {service['name']} --client-id ID"),
                  file=sys.stderr)
            return None
    secret = "" if client["secret"] == "none" else _read(
        tr("Client secret (only without PKCE, else empty): ", "客户端密钥（仅在不使用 PKCE 时填写，否则留空）：")
        if client["secret"] == "optional" else tr("Client secret: ", "客户端密钥："))
    if not secret and client["secret"] == "required":
        print(tr("Error: no client secret was given.", "错误：没有提供客户端密钥。"), file=sys.stderr)
        return None
    return {"client_id": client_id, "client_secret": secret}


def _cmd_mcp_signin(name: str) -> int:
    """Sign in to a server anew, also with another account."""
    code, server = _request("GET", _path(name))
    if code != 200:
        return _failed(code, server)
    if (server.get("auth") or {}).get("kind") != "oauth":
        print(tr(f"Error: '{name}' has no sign-in in the browser.", f"错误：“{name}”不使用浏览器登录。"), file=sys.stderr)
        return 1
    return _connect(name, "POST", f"{_path(name)}/auth/reauth")


def _cmd_mcp_finish(name: str) -> int:
    """Finish a sign-in from a browser on another computer or phone."""
    print(tr("After the sign-in that browser says that the page cannot be opened. Copy its whole address, which\n"
             "starts with http://127.0.0.1 or http://localhost, and paste it here. It is not shown.",
             "登录后，那个浏览器会提示无法打开页面。请复制完整地址（以 http://127.0.0.1 或 http://localhost 开头），\n"
             "粘贴到这里。输入内容不会显示。"), file=sys.stderr)
    address = _read(tr("Address: ", "地址："))
    if not address:
        print(tr("Error: no address was given.", "错误：没有提供地址。"), file=sys.stderr)
        return 1
    code, payload = _request("POST", f"{_path(name)}/auth/callback", body={"address": address})
    if code != 200:
        return _failed(code, payload)
    print(tr(f"The sign-in to '{name}' was handed over.", f"已提交“{name}”的登录结果。"))
    return 0


def _cmd_mcp_cancel(name: str) -> int:
    code, payload = _request("POST", f"{_path(name)}/auth/cancel")
    if code != 200:
        return _failed(code, payload)
    print(tr(f"Stopped waiting for '{name}'{', which is removed again.' if payload.get('removed') else '.'}",
             f"已停止等待“{name}”{'，并将它移除。' if payload.get('removed') else '。'}"))
    return 0


def _project_id(named: str) -> Optional[str]:
    """The project of an id, a folder or a name; None when there is none, or several of the name."""
    from openprogram.state.store.project import project_store

    projects = [p for p in project_store.list_projects() if not p.hidden]
    folder = os.path.realpath(os.path.expanduser(named))
    for found in ([p for p in projects if p.id == named],
                  [p for p in projects if p.path and os.path.realpath(os.path.expanduser(p.path)) == folder],
                  [p for p in projects if p.name == named]):
        if len(found) == 1:
            return found[0].id
    return None


def _cmd_mcp_set(name: str, keep_running: Optional[str] = None, idle_minutes: Optional[str] = None,
                 tool_timeout: Optional[str] = None, project: Optional[str] = None, cwd: Optional[str] = None) -> int:
    """Change when and where a server runs, for whom, and how long its calls may take."""
    body: dict[str, Any] = {} if keep_running is None else {"keep_running": keep_running == "on"}
    for field, value in (("idle_minutes", idle_minutes), ("tool_timeout_seconds", tool_timeout)):
        if value is None:
            continue
        try:
            body[field] = None if value == "default" else float(value)
        except ValueError:
            print(tr(f"Error: '{value}' is neither a number nor 'default'.", f"错误：“{value}”既不是数字，也不是 default。"), file=sys.stderr)
            return 1
    if project is not None:
        ident = "" if project == "all" else _project_id(project)
        if ident is None:
            print(tr(f"Error: '{project}' is no project here. openprogram projects list shows them.",
                     f"错误：这里没有项目“{project}”。查看全部项目：openprogram projects list"), file=sys.stderr)
            return 1
        body["projects"] = [ident] if ident else []
    if cwd is not None:
        body["cwd"] = "" if cwd == "default" else os.path.abspath(os.path.expanduser(cwd))
    if not body:
        print(tr("Error: nothing to change. See openprogram mcp set --help.",
                 "错误：没有要更改的内容。用法见 openprogram mcp set --help。"), file=sys.stderr)
        return 1
    return _connect(name, "PATCH", _path(name), body)


def _cmd_mcp_rm(name: str) -> int:
    code, payload = _request("DELETE",
                              f"/api/mcp/servers/{urllib.parse.quote(name)}")
    if code == 200:
        print(tr(f"Removed '{name}'.", f"已移除“{name}”。"))
        return 0
    if code == 404:
        print(tr(f"Error: server '{name}' not found.", f"错误：找不到服务器“{name}”。"), file=sys.stderr)
        return 1
    return _refused(code, payload)


def _cmd_mcp_restart(name: str) -> int:
    return _connect(name, "POST", f"{_path(name)}/restart")


def _cmd_mcp_enable(name: str) -> int:
    return _connect(name, "POST", f"{_path(name)}/enable")


def _cmd_mcp_disable(name: str) -> int:
    code, payload = _request("POST",
                              f"/api/mcp/servers/{urllib.parse.quote(name)}/disable")
    if code == 200:
        print(_render_detail(payload))
        return 0
    return _refused(code, payload)


def _cmd_mcp_edit_removed() -> int:
    """Report that raw editing of the secret config file is gone.

    Handing the file to ``$EDITOR`` put every stored env value, header,
    bearer token, and OAuth client secret on screen and in the editor's
    swap/undo files, and an unlocked external edit could silently lose a
    concurrent write. Editing now goes through the structured paths,
    which mask secrets and apply preserve/replace/delete per field.
    """
    print(
        tr("`openprogram mcp edit` has been removed: it opened stored secrets "
           "in a plain-text editor.\n"
           "Use the structured paths instead:\n"
           "  openprogram mcp add <name> ...   add a server\n"
           "  openprogram mcp set <name> ...   change when it runs and its limits\n"
           "  openprogram mcp rm <name>        remove one\n"
           "  the MCP settings page            edit fields with secrets masked",
           "`openprogram mcp edit` 已移除：它会在纯文本编辑器中显示已保存的密钥。\n"
           "请改用以下方式：\n"
           "  openprogram mcp add <名称> ...   添加服务器\n"
           "  openprogram mcp set <名称> ...   更改运行时间和限制\n"
           "  openprogram mcp rm <名称>        移除服务器\n"
           "  MCP 设置页                       编辑各字段，密钥不会显示"),
        file=sys.stderr,
    )
    return 1


def _cmd_mcp_test(name: str, command: list[str],
                   env: Optional[list[str]] = None,
                   timeout: float = 30.0) -> int:
    env_dict: dict[str, str] = {}
    for kv in env or []:
        if "=" not in kv:
            print(tr(f"Error: --env must be KEY=VALUE, got '{kv}'", f"错误：--env 必须写成 名称=值，当前为“{kv}”"),
                  file=sys.stderr)
            return 1
        k, v = kv.split("=", 1)
        env_dict[k] = v
    body = {
        "name": name,
        "type": "local",
        "command": command,
        "env": env_dict,
        "enabled": True,
        "timeout_seconds": timeout,
    }
    code, payload = _request("POST", "/api/mcp/test", body=body)
    if code != 200:
        return _refused(code, payload)
    if payload.get("ok"):
        print(tr(f"OK — {payload['tool_count']} tool(s): {', '.join(payload['tools'])}",
                 f"成功，{payload['tool_count']} 个工具：{'、'.join(payload['tools'])}"))
        return 0
    print(tr(f"FAILED — {_error_words(payload) if payload.get('error') else 'unknown error'}",
             f"失败：{_error_words(payload) if payload.get('error') else '未知错误'}"),
          file=sys.stderr)
    return 1
