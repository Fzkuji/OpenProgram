"""Services the MCP page connects with one button.

Each is the remote MCP server its own maker runs. An entry is here only if a
user can connect it with an account of their own: the server registers a client
that asks (OAuth dynamic client registration, RFC 7591) and its maker's page
does not limit that to named clients, it takes a token the user makes, or it
takes an OAuth client the user registers with its maker (``client``). A service
that takes none of these is not listed
(docs/reference/design/integrations/extensions/mcp-integration.html).

``homepage`` is the maker's page the address and the sign-in were taken from.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from .config import LOOPBACK

#: Where a sign-in with a client of the user's own returns to. The port is
#: fixed because the maker knows the address before the first sign-in.
OWN_CLIENT_PORT = 18190

_OAUTH = {"kind": "oauth", "client_name": "OpenProgram"}
_TOKEN = {"kind": "bearer"}


def _connector(
    name: str, title: str, icon: str, url: str, homepage: str, en: str, zh: str,
    *, token_page: str | None = None, token_help: tuple[str, str] | None = None,
    scope: str | None = None, client: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": name,
        "title": title,
        "icon": icon,
        "description": {"en": en, "zh": zh},
        "homepage": homepage,
        "type": "http",
        "url": url,
        "auth": dict(_TOKEN if token_page else _OAUTH),
    }
    if token_page and token_help:
        out["token_page"] = token_page
        out["token_help"] = {"en": token_help[0], "zh": token_help[1]}
    if client:
        host = client["host"]
        out["auth"].update(scope=scope, redirect_port=OWN_CLIENT_PORT, redirect_host=host)
        out["client"] = {
            "maker": client["maker"],
            "page": client["page"],
            "secret": client["secret"],
            "redirect_address": _redirect_address(host),
            "steps": [{"en": en, "zh": zh} for en, zh in client["steps"]],
        }
    return out


def _redirect_address(host: str) -> str:
    return f"http://{host}:{OWN_CLIENT_PORT}/callback"


# -- services that take an OAuth client the user registers -----------
#
# ``maker`` names the client: services of one maker are signed in to with the
# same one. ``secret`` is "required", "optional" or "none".

_GOOGLE = "https://www.googleapis.com/auth/"

# https://developers.google.com/workspace/guides/configure-mcp-servers, "Quick
# setup for personal use". A Desktop app client takes any port of 127.0.0.1.
_GOOGLE_CLIENT: dict[str, Any] = {
    "maker": "google",
    "host": LOOPBACK,
    "secret": "required",
    "page": "https://console.cloud.google.com/auth/overview/personal"
            "?apis=ws,wsmcp,tasksmcp&clientType=desktop&isAgent=true",
    "steps": (
        ("Open the Google Cloud page and sign in with the Google account you want to use. "
         "The page prepares a client for that account and turns on the Google Workspace services.",
         "打开 Google Cloud 页面，用你要使用的 Google 账号登录。该页面会为这个账号准备客户端，并启用 Google Workspace 服务。"),
        ("Select or create a project. Keep the application type “Desktop app” and the option "
         "“Use this client for an AI-powered agent”, then create the client.",
         "选择或新建一个项目。应用类型保持 “Desktop app”，保留选项 “Use this client for an AI-powered agent”，然后创建客户端。"),
        ("Copy the client ID and the client secret into the fields below. "
         "The same client works for Gmail, Google Calendar and Google Drive.",
         "把客户端 ID 和客户端密钥复制到下面的输入框。同一个客户端可用于 Gmail、Google 日历和 Google 云端硬盘。"),
    ),
}

# https://docs.slack.dev/ai/slack-mcp-server/ (the scopes of its tools),
# https://docs.slack.dev/authentication/using-pkce/ (http is accepted for
# ``localhost``; an app with PKCE needs no secret).
_SLACK_SCOPES = (
    "search:read.public", "search:read.private", "search:read.mpim", "search:read.im", "search:read.files",
    "search:read.users", "channels:history", "groups:history", "mpim:history", "im:history", "channels:read",
    "groups:read", "mpim:read", "im:read", "chat:write", "reactions:read", "reactions:write", "files:read",
    "canvases:read", "canvases:write", "users:read", "users:read.email",
)

_SLACK_MANIFEST = {
    "display_information": {"name": "OpenProgram"},
    "oauth_config": {
        "redirect_urls": [_redirect_address("localhost")],
        "scopes": {"user": list(_SLACK_SCOPES)},
        "pkce_enabled": True,
    },
    "settings": {
        "is_mcp_enabled": True,
        "org_deploy_enabled": False,
        "socket_mode_enabled": False,
        "token_rotation_enabled": False,
    },
}

_SLACK_CLIENT: dict[str, Any] = {
    "maker": "slack",
    "host": "localhost",
    "secret": "optional",
    # https://docs.slack.dev/app-manifests/configuring-apps-with-app-manifests
    "page": "https://api.slack.com/apps?new_app=1&manifest_json="
            + quote(json.dumps(_SLACK_MANIFEST, separators=(",", ":")), safe=""),
    "steps": (
        ("Open the Slack page. It creates an app of your workspace with the settings, permissions and redirect "
         "address filled in: select the workspace, then “Next” and “Create”.",
         "打开 Slack 页面。它会在你的工作区中创建一个应用，设置、权限和重定向地址已经填好：选择工作区，然后依次点击 “Next” 和 “Create”。"),
        ("In the app's settings, open “Agents” and check that “Slack Model Context Protocol (MCP) Server” is on. "
         "If your workspace requires approval for apps, an administrator approves this one.",
         "在应用设置中打开 “Agents”，确认 “Slack Model Context Protocol (MCP) Server” 已开启。如果工作区要求审批应用，需要管理员批准这个应用。"),
        ("Copy the “Client ID” from “Basic Information”. The app uses PKCE, so no client secret is needed.",
         "从 “Basic Information” 复制 “Client ID”。这个应用使用 PKCE，因此不需要客户端密钥。"),
    ),
}

# https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/ (mcp/overview, permissions,
# enable-work-iq) and https://learn.microsoft.com/en-us/entra/identity-platform/reply-url (``localhost``).
_MICROSOFT_CLIENT: dict[str, Any] = {
    "maker": "microsoft",
    "host": "localhost",
    "secret": "none",
    "page": "https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade",
    "steps": (
        ("This needs a work or school account, and an administrator who has turned on Microsoft Work IQ for the "
         "organization, which Microsoft bills by use.",
         "需要工作或学校账号，并且管理员已为组织启用 Microsoft Work IQ（由 Microsoft 按用量计费）。"),
        ("Open the Microsoft Entra page and select “New registration”, for accounts in any organizational directory. "
         "As redirect URI select “Public client/native (mobile & desktop)” and enter the redirect address below.",
         "打开 Microsoft Entra 页面并选择 “新注册”，账户类型选择任何组织目录中的账户。重定向 URI 选择 “公共客户端/本机（移动和桌面）”，并填入下面的重定向地址。"),
        ("Under “API permissions”, add the delegated permission “WorkIQAgent.Ask” of “Work IQ”. "
         "An administrator grants the consent for it.",
         "在 “API 权限” 中添加 “Work IQ” 的委托权限 “WorkIQAgent.Ask”，并由管理员授予同意。"),
        ("Copy the “Application (client) ID” from “Overview” into the field below.",
         "从 “概述” 复制 “应用程序(客户端) ID” 到下面的输入框。"),
    ),
}


CONNECTORS: tuple[dict[str, Any], ...] = (
    _connector(
        "gmail", "Gmail", "mail",
        "https://gmailmcp.googleapis.com/mcp/v1",
        "https://developers.google.com/workspace/guides/configure-mcp-servers",
        "Search, read, write and send your mail.",
        "搜索、阅读、撰写和发送你的邮件。",
        scope=f"{_GOOGLE}gmail.readonly {_GOOGLE}gmail.compose {_GOOGLE}gmail.modify",
        client=_GOOGLE_CLIENT,
    ),
    _connector(
        "google-calendar", "Google Calendar", "calendar",
        "https://calendarmcp.googleapis.com/mcp/v1",
        "https://developers.google.com/workspace/guides/configure-mcp-servers",
        "Read and edit the events of your calendars, and find free times.",
        "查看和编辑日历中的活动，查找空闲时间。",
        scope=f"{_GOOGLE}calendar.calendarlist.readonly {_GOOGLE}calendar.events.freebusy "
              f"{_GOOGLE}calendar.events.readonly {_GOOGLE}calendar.events",
        client=_GOOGLE_CLIENT,
    ),
    _connector(
        "google-drive", "Google Drive", "files",
        "https://drivemcp.googleapis.com/mcp/v1",
        "https://developers.google.com/workspace/guides/configure-mcp-servers",
        "Search and read your files, create new ones and share them.",
        "搜索和阅读你的文件，创建并共享新文件。",
        scope=f"{_GOOGLE}drive.readonly {_GOOGLE}drive.file",
        client=_GOOGLE_CLIENT,
    ),
    _connector(
        "slack", "Slack", "chat",
        "https://mcp.slack.com/mcp",
        "https://docs.slack.dev/ai/slack-mcp-server/",
        "Search and read messages, channels and canvases, and send messages as you.",
        "搜索和阅读消息、频道与画布，以你的身份发送消息。",
        scope=" ".join(_SLACK_SCOPES),
        client=_SLACK_CLIENT,
    ),
    _connector(
        "microsoft-365", "Microsoft 365", "office",
        "https://workiq.svc.cloud.microsoft/mcp",
        "https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/mcp/overview",
        "Outlook mail and calendar, Teams and files of a work or school account.",
        "工作或学校账号中的 Outlook 邮件和日历、Teams 与文件。",
        scope="api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask offline_access",
        client=_MICROSOFT_CLIENT,
    ),
    _connector(
        "zapier", "Zapier", "apps",
        "https://mcp.zapier.com/api/v1/connect",
        "https://docs.zapier.com/mcp/get-started/connect/other",
        "Gmail, Google Calendar, Google Drive, Outlook, Slack and other apps, through your Zapier account.",
        "通过你的 Zapier 账号使用 Gmail、Google 日历、Google 云端硬盘、Outlook、Slack 等应用。",
        # Zapier's OAuth sign-in is for the clients on its list; others use a token.
        token_page="https://mcp.zapier.com",
        token_help=(
            "In Zapier, add an MCP server for the agent \"Other\", then generate a token on its Settings tab.",
            "在 Zapier 中添加一个 MCP 服务器，Agent 选 “Other”，然后在 Settings 标签页生成令牌。",
        ),
    ),
    _connector(
        "github", "GitHub", "code",
        "https://api.githubcopilot.com/mcp/",
        "https://github.com/github/github-mcp-server",
        "Repositories, issues, pull requests and workflow runs.",
        "代码仓库、议题、拉取请求和工作流运行。",
        # GitHub registers no client that asks; it accepts a personal access token.
        token_page="https://github.com/settings/personal-access-tokens/new",
        token_help=(
            "On GitHub, create a personal access token with the repositories and permissions the agent may use.",
            "在 GitHub 上创建个人访问令牌，选择允许 Agent 使用的仓库和权限。",
        ),
    ),
    _connector(
        "fastmail", "Fastmail", "mail",
        "https://api.fastmail.com/mcp",
        "https://www.fastmail.com/help/articles/15869557281295",
        "Read, write and send mail; calendars and contacts.",
        "阅读、撰写和发送邮件，以及日历和通讯录。",
    ),
    _connector(
        "calcom", "Cal.com", "calendar",
        "https://mcp.cal.com/mcp",
        "https://cal.com/docs/mcp-guide",
        "Your bookings, event types and free times.",
        "你的预约、活动类型和空闲时间。",
    ),
    _connector(
        "notion", "Notion", "notes",
        "https://mcp.notion.com/mcp",
        "https://developers.notion.com/docs/get-started-with-mcp",
        "Search, read and write the pages and databases of your workspace.",
        "搜索、阅读和编辑工作区中的页面与数据库。",
    ),
    _connector(
        "todoist", "Todoist", "tasks",
        "https://ai.todoist.net/mcp",
        "https://www.todoist.com/help/todoist/todoist-and-ai/connect-todoist-to-an-ai-assistant-xMSzFfHng",
        "Your tasks, projects and due dates.",
        "你的任务、项目和截止日期。",
    ),
    _connector(
        "ticktick", "TickTick", "tasks",
        "https://mcp.ticktick.com",
        "https://help.ticktick.com/articles/7438129581631995904",
        "Your tasks, lists and habits.",
        "你的任务、清单和习惯。",
    ),
    _connector(
        "linear", "Linear", "board",
        "https://mcp.linear.app/mcp",
        "https://linear.app/docs/mcp",
        "Find, create and update issues, projects and comments.",
        "查找、创建和更新议题、项目与评论。",
    ),
    _connector(
        "atlassian", "Atlassian", "board",
        "https://mcp.atlassian.com/v2/mcp",
        "https://support.atlassian.com/atlassian-rovo-mcp-server/docs/getting-started-with-the-atlassian-remote-mcp-server/",
        "Jira issues and Confluence pages of your Atlassian sites.",
        "你的 Atlassian 站点中的 Jira 议题和 Confluence 页面。",
    ),
    _connector(
        "airtable", "Airtable", "table",
        "https://mcp.airtable.com/mcp",
        "https://airtable.com/developers/agents/mcp/other",
        "Read and edit the records of the bases you choose.",
        "读取和编辑你所选数据库中的记录。",
    ),
    _connector(
        "granola", "Granola", "meeting",
        "https://mcp.granola.ai/mcp",
        "https://docs.granola.ai/help-center/sharing/integrations/mcp",
        "Search and read your meeting notes.",
        "搜索和阅读你的会议笔记。",
    ),
    _connector(
        "sentry", "Sentry", "bug",
        "https://mcp.sentry.dev/mcp",
        "https://mcp.sentry.dev/",
        "Errors, issues and events of your Sentry projects.",
        "Sentry 项目中的错误、问题和事件。",
    ),
)


def own_client_maker(url: str) -> str | None:
    """The maker whose registered client signs in to the server at ``url``."""
    address = str(url or "").rstrip("/")
    return next((entry["client"]["maker"] for entry in CONNECTORS
                 if "client" in entry and entry["url"].rstrip("/") == address), None)
