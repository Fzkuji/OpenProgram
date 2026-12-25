"""The kinds of data in a state directory, in the order they are listed.

A path belongs to the category with the longest entry it is below; what no
entry names belongs to ``other``. Two pairs of texts, English and Chinese, go
with each: what it holds, and what is lost when it is cleared. A category
without the second is not cleared here, and the first then says why or where.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Category:
    id: str
    label: str
    label_zh: str
    about: str
    about_zh: str
    #: Below the state directory, with ``/``.
    paths: tuple[str, ...] = ()
    #: What the question before clearing says; empty where nothing is cleared.
    loses: str = ""
    loses_zh: str = ""
    #: Whether everything cleared is made or downloaded again when it is needed.
    lossless: bool = False
    #: The page of the web interface that manages it.
    page: str = ""


CONVERSATIONS, ATTACHMENTS, OTHER, APP_DATA = "conversations", "attachments", "other", "browser"

CATEGORIES: tuple[Category, ...] = (
    Category(
        CONVERSATIONS, "Conversations", "对话",
        "The messages, tool calls and settings of every conversation. The list of conversations by size deletes single ones.",
        "每个对话的消息、工具调用和设置。可以在按大小排列的对话列表里逐个删除。",
        paths=("conversations",)),
    Category(
        ATTACHMENTS, "Files in conversations", "对话中的文件",
        "Attached files, pictures and long tool results. They are deleted with their conversation.",
        "附件、图片和较长的工具结果，会随所属的对话一起删除。"),
    Category(
        "former", "Conversations before the conversion", "转换之前的对话文件",
        "The files of your conversations as an earlier version wrote them, kept after they were converted.",
        "较早版本写下的对话文件，转换之后仍然保留。",
        paths=("conversations-before",),
        loses="Your conversations stay. Only an earlier version of OpenProgram could still open these files.",
        loses_zh="你的对话不受影响。只有较早版本的 OpenProgram 才需要这些文件。"),
    Category(
        "snapshots", "Project snapshots", "项目快照",
        "Copies of project folders around commands, for 30 days and up to 5 GB. Rewind restores files from them.",
        "命令前后的项目文件夹副本，保留 30 天，最多 5 GB。回退从这里恢复文件。",
        paths=("project-snapshots",), page="/settings/backup",
        loses="The files of your projects stay. Rewind can no longer restore what commands and agents changed or "
              "deleted in them until now.",
        loses_zh="项目里的文件不受影响，但回退将无法恢复命令和 Agent 到目前为止改动或删除的内容。"),
    Category(
        "history", "Earlier versions of files", "文件的历史版本",
        "Earlier versions of project documents and of files that agents edited. They go with their conversation "
        "or project.",
        "项目文档和 Agent 编辑过的文件的历史版本，会随所属的对话或项目一起删除。",
        paths=("shadow-git", "project-file-history")),
    Category(
        "backups", "Backups", "备份",
        "Archives of this profile. The newest five automatic ones are kept, those you made until you delete them.",
        "这个 profile 的归档文件。自动备份只保留最新的五份，你创建的备份会保留到你删除为止。",
        paths=("backups", "pitr"), page="/settings/backup",
        loses="Automatic backups and those made before a restore are deleted, except the newest one. Backups you "
              "made or added stay.",
        loses_zh="自动备份和恢复之前创建的备份会被删除，只留下其中最新的一份。你自己创建或添加的备份不受影响。"),
    Category(
        "trash", "Trash", "回收站",
        "Files that agents and the Files page deleted, and sessions of other agents you deleted. Files go after "
        "30 days or above 5 GB; two settings change that.",
        "Agent 和文件页删除的文件，以及你删除的其他 Agent 的对话。文件在 30 天后或总量超过 5 GB 时清除，这两个限制可以在设置里修改。",
        paths=("trash",),
        loses="The deleted files and sessions can no longer be restored. What was deleted in the last ten minutes stays.",
        loses_zh="已删除的文件和对话将无法再恢复。最近十分钟内删除的内容会保留。"),
    Category(
        "caches", "Caches", "缓存",
        "Previews, search indexes of code and downloads for building updates.",
        "预览图、代码搜索索引，以及构建更新所用的下载内容。",
        paths=("cache/file-thumbnails", "cache/programs-catalog", "repo_index", "mcp/cache/npm/_cacache",
               "mcp/cache/npm/_logs", "runtime/toolchain", "runtime/trash"),
        loses="Nothing is lost. They are made or downloaded again when they are needed, which takes some time.",
        loses_zh="不会丢失内容。需要时会重新生成或下载，届时会花一些时间。",
        lossless=True),
    Category(
        "logs", "Logs", "日志",
        "What OpenProgram and its background service wrote about their work.",
        "OpenProgram 及其后台服务的运行记录。",
        paths=("logs", "worker.log", "web-dev-live.log"),
        loses="A problem report made after this can no longer say what happened before. The security audit log "
              "stays.",
        loses_zh="之后生成的问题报告将无法说明此前发生的情况。安全审计日志会保留。"),
    Category(
        "browser", "Browser data and recordings", "浏览器数据与录制",
        "Sign-ins, history and cached files of the App's browser tabs, unsaved drafts, and the screen and sound "
        "recordings of agents.",
        "App 浏览器标签页的登录信息、历史记录和缓存文件，未保存的草稿，以及 Agent 的屏幕和声音录制。",
        paths=("browser-states", "chrome-profile", "computer-use"), page="/settings/browser",
        loses="The screen and sound recordings of agents are deleted. Sign-ins, history and drafts stay; the App "
              "clears those in Settings, Browser.",
        loses_zh="Agent 的屏幕和声音录制会被删除。登录信息、历史记录和草稿不受影响，可以在 App 的“浏览器”设置里清除。"),
    Category(
        "features", "Optional features", "可选功能",
        "The background browser, speech and search models, and packages downloaded for them. Uninstall them on the "
        "Features page.",
        "后台浏览器、语音和搜索模型，以及为它们下载的包。可以在“功能”页卸载。",
        paths=("extras", "voice", "program-dependencies", "cache/office"), page="/settings/features"),
    Category(
        "versions", "Versions of OpenProgram", "OpenProgram 的版本",
        "The version in use and the last five, so an update can be undone. Older ones are removed by themselves.",
        "正在使用的版本和最近的五个版本，用于撤销更新。更早的版本会自动移除。",
        paths=("runtime", "self-updates", "source-repo", "release-source", "desktop-shell"), page="/settings/versions"),
    Category(
        "programs", "Programs, skills and plugins", "程序、Skill 与插件",
        "What you installed or wrote, with its data. Remove single ones on their pages.",
        "你安装或编写的内容及其数据。可以在各自的页面里逐个移除。",
        paths=("programs", "programs-cache", "workflows", "applications", "workflow_archives", "plugins",
               "plugin-data", "node_modules", "skills", "models", "references", "cache", "mcp")),
    Category(
        "recordings", "Recordings of tasks", "任务录制",
        "Tasks you showed once or recorded for a workflow, with their pictures, and recorded model requests. A task "
        "goes with the last conversation that shows it; the list of recordings deletes single ones.",
        "你演示一遍或为 workflow 录制的任务及其截图，以及录制的模型请求。任务录制会随最后一个显示它的对话一起删除，也可以在录制列表里逐个删除。",
        paths=("recordings",)),
    Category(
        "knowledge", "Knowledge collections", "知识库",
        "The search index, the notes and the text of the web pages of your collections. Remove single ones on their page.",
        "知识库的搜索索引、笔记和网页文本。可以在知识库页面里逐个移除。",
        paths=("knowledge",), page="/knowledge"),
    Category(
        "worktrees", "Work copies and sandboxes", "工作副本与沙箱",
        "Git worktrees and sandboxes in which agents work, with changes that may be nowhere else. `openprogram "
        "worktrees` lists and removes them.",
        "Agent 工作所在的 Git worktree 和沙箱，其中的改动可能没有保存在别处。用 `openprogram worktrees` 查看和移除。",
        paths=("worktrees", "sandboxes", "sandbox_snapshots.sqlite", "object_store")),
    Category(
        OTHER, "Memory, settings and records", "记忆、设置与记录",
        "Memory, agents, settings, projects, scheduled tasks, usage history and sign-ins.",
        "记忆、Agent、设置、项目、定时任务、用量记录和登录信息。"),
)

BY_ID: dict[str, Category] = {category.id: category for category in CATEGORIES}


def _by_path() -> dict[str, str]:
    return {path: category.id for category in CATEGORIES for path in category.paths}


def category_of(relative: str, known: dict[str, str] | None = None) -> str:
    """The category of a path below the state directory, written with ``/``."""
    known = _by_path() if known is None else known
    parts = relative.split("/")
    for length in range(len(parts), 0, -1):
        found = known.get("/".join(parts[:length]))
        if found:
            return found
    # worker.log.1 and what else is written beside a log.
    return "logs" if parts[0].startswith("worker.log.") else OTHER


__all__ = ["APP_DATA", "ATTACHMENTS", "BY_ID", "CATEGORIES", "CONVERSATIONS", "Category", "OTHER", "category_of"]
