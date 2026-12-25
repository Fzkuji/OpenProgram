"""Why a file action was refused: its code, and its sentence in the reader's language.

Whoever refuses names the code (:class:`Refusal`); the class of an error of the
system names it (:func:`system_code`). The sentence is kept for a repeated
request in English. The reply to the client is the only place where it becomes
a sentence of the reader's language. A sentence that is not listed, such as one
of the operating system, stays as it is.
"""
from __future__ import annotations

import re

from openprogram.host._platform.language import Both, chinese_of, tr


class Refusal(Both):
    """The sentence of a refused file action, with the ``code`` a client decides by."""

    code: str

    def __new__(cls, sentence: str, code: str, zh: str = "") -> Refusal:
        refusal = super().__new__(cls, sentence, zh)
        refusal.code = code
        return refusal


OUTSIDE = Refusal("path escapes project root", "INVALID_REQUEST")


def system_code(exc: Exception) -> str:
    """The code of an error of the system, or of a machine that is not reached."""
    if isinstance(exc, PermissionError):
        return "PERMISSION"
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return "NOT_FOUND"
    if isinstance(exc, FileExistsError):
        return "CONFLICT"
    return "UNREACHABLE" if isinstance(exc, ConnectionError) else "IO_ERROR"


def failed(exc: Exception) -> Refusal:
    """What an action answers that ended with ``exc``."""
    return Refusal(f"{type(exc).__name__}: {exc}", system_code(exc), chinese_of(exc))


_ZH = {
    "root is not accepted; use project_id and relative path": "不接受 root；请使用 project_id 和相对路径",
    "path escapes project root": "路径超出了项目的根文件夹",
    "path contains a symbolic link": "路径中包含符号链接",
    "path is ignored": "该路径已被忽略规则排除",
    "path is required": "需要 path",
    "path must name a file": "path 必须指向一个文件",
    "new_path is required": "需要 new_path",
    "project_id is required": "需要 project_id",
    "project_id and path are required": "需要 project_id 和 path",
    "query is required": "需要搜索内容",
    "kind must be 'file' or 'dir'": "kind 必须是 file 或 dir",
    "document changed on disk": "磁盘上的文档已被更改",
    "document publication could not be confirmed": "无法确认文档是否已保存",
    "invalid destination: a folder cannot be copied into itself": "目标无效：不能把文件夹复制到它自身之中",
    "refusing to delete project root": "不能删除项目的根文件夹",
    "the folder is on another machine; this computer's file manager cannot show it":
        "该文件夹在另一台机器上，这台电脑的文件管理器无法显示它",
    "project location unavailable: the folder is on another machine": "无法访问项目的位置：该文件夹在另一台机器上",
    "snapshot is too large": "文件和文件夹过多，无法列出",
    "permission denied while reading project files": "没有读取项目文件的权限",
    "project path not found or is not a directory": "没有找到项目中的这个路径，或它不是文件夹",
    "unable to read project files": "无法读取项目文件",
    "file operation state cannot be reconciled safely": "无法安全地确认文件操作的状态",
    "idempotency key is bound to another file operation": "这个请求标识已用于另一个文件操作",
}
#: Sentences that name something: what they begin with, and the same in Chinese.
_NAMED_ZH = (
    ("unknown project ", "没有项目 {}"),
    ("project location unavailable: ", "无法访问项目的位置：{}"),
    ("not a file: ", "不是文件：{}"),
    ("not a folder: ", "不是文件夹：{}"),
    ("already exists: ", "已存在：{}"),
    ("does not exist: ", "不存在：{}"),
    ("source does not exist: ", "源文件不存在：{}"),
    ("destination already exists: ", "目标已存在：{}"),
    ("parent directory does not exist for ", "{} 的上级文件夹不存在"),
)
_WINDOWS_NAME = re.compile(r"invalid file name (.+): Windows (does not allow a colon in a name|drops a dot or space at the end of a name)", re.S)


def in_reader_language(message: str) -> str:
    """``message`` for the person who asked."""
    whole = chinese_of(message) or _ZH.get(message)
    if whole:
        return tr(message, whole)
    if name := _WINDOWS_NAME.fullmatch(message):
        why = "Windows 不允许名称中有冒号" if "colon" in name[2] else "Windows 会去掉名称末尾的点或空格"
        return tr(message, f"文件名 {name[1]} 无效：{why}")
    for beginning, sentence in _NAMED_ZH:
        if message.startswith(beginning):
            return tr(message, sentence.replace("{}", message[len(beginning):]))
    return message


def reply(result: dict) -> dict:
    """A classified result as it is sent: its reason in the reader's language. Called where the
    command is answered, not on the executor's thread that did the work and knows no reader."""
    error = result.get("error")
    return {**result, "error": in_reader_language(error)} if isinstance(error, str) and error else result


__all__ = ["OUTSIDE", "Refusal", "failed", "in_reader_language", "reply", "system_code"]
