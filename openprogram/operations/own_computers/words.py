"""The refusals and failures in Chinese, by their code. The English sentence is written where one arises."""
from __future__ import annotations

_CHINESE = {
    "gone": "它已不存在。",
    "unpaired": "这台电脑与它不再配对。请在“设置 > 设备”中重新配对。",
    "not_asked": "{name} 是你的吗？请先在“设置 > 设备”中回答。如果那里没有提问，请重新配对这两台电脑。",
    "not_mine": "{name} 只连接了这台电脑，不在你的设备中。如果它是你的，请在“设置 > 设备”中把它加入，或重新配对。",
    "switched_off": "{name} 已在“设置 > 设备”中关闭。",
    "offline": "无法连接 {name}。它可能已关机、休眠或在另一个网络中。",
    "revoked": "{name} 已吊销这台电脑。请在“设置 > 设备”中重新配对。",
    "old": "请先更新 {name} 上的 OpenProgram。",
    "not_encrypted": "与 {name} 的连接没有加密。请在那台电脑的“设置 > 设备”中打开“任何地方”，然后重新配对。",
    "no_answer": "{name} 没有响应。",
    "other_side": "{name} 已经在保持与这台电脑相同的配置。请先在那台电脑上关闭，或由那台电脑继续同步。",
    "private": "私密对话不会保存，因此无法移动。",
    "running": "它正在工作。请停止它或等它回答完，再移动。",
    "channel": "它回复的聊天应用消息会送达它所在的电脑，因此不能移动。",
    "empty": "它还没有消息。请在另一台电脑上新建对话。",
    "moving": "它正在移动到另一台电脑。请等待完成，或在“设置 > 设备”中取消。",
    "arrived": "对话已在另一台电脑上。请重试，以便标记这一份。",
    "unknown": "无法连接 {name}，因此不确定对话是否已在那里。请在那台电脑开启后再取消。",
    "no_room": "磁盘空间不足。",
    "damaged": "有文件在传输中损坏。请重试。",
    "changed": "那里的项目期间有改动。请重新选择。",
    "in_the_way": "那里有一个未提交的文件（例如被 Git 忽略的文件）会被替换，因此没有改动任何内容。请选择 worktree 或新文件夹。",
    "folder_taken": "该文件夹已存在且不为空。请选择其他文件夹。",
    "bad_folder": "请输入新文件夹的完整路径。",
    "project_gone": "该项目已不在那台电脑上。",
    "too_large": "项目超过 4 GB。请先在另一台电脑上克隆它，并让 Git 忽略大文件；或仅移动对话。",
}


def in_chinese(code: str | None, name: str = "") -> str:
    """The sentence for ``code``, "" when only the English one can say what happened."""
    return _CHINESE.get(code or "", "").replace("{name}", name or "另一台电脑")


__all__ = ["in_chinese"]
