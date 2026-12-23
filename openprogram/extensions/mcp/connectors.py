"""Services the MCP page connects with one button.

Each is the remote MCP server its own maker runs. An entry is here only if a
user can connect it with an account of their own: the server registers a client
that asks (OAuth dynamic client registration, RFC 7591) and its maker's page
does not limit that to named clients, or it takes a token the user makes. A
service that needs an application registered by OpenProgram is not listed
(docs/reference/design/integrations/extensions/mcp-integration.html).

``homepage`` is the maker's page the address and the sign-in were taken from.
"""
from __future__ import annotations

from typing import Any

_OAUTH = {"kind": "oauth", "client_name": "OpenProgram"}
_TOKEN = {"kind": "bearer"}


def _connector(
    name: str, title: str, icon: str, url: str, homepage: str, en: str, zh: str,
    *, token_page: str | None = None, token_help: tuple[str, str] | None = None,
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
    return out


CONNECTORS: tuple[dict[str, Any], ...] = (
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
            "在 Zapier 中添加一个 MCP 服务器，智能体选 “Other”，然后在 Settings 标签页生成令牌。",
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
            "在 GitHub 上创建个人访问令牌，选择允许智能体使用的仓库和权限。",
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
