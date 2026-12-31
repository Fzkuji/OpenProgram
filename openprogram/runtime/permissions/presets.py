"""Built-in security policy presets (curated deny/ask/allow rule bundles)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SecurityPreset:
    id: str
    name: str
    name_zh: str
    description: str
    description_zh: str
    rules: dict[str, tuple[str, ...]]

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "name_zh": self.name_zh,
            "description": self.description,
            "description_zh": self.description_zh,
            "rules": {k: list(v) for k, v in self.rules.items()},
        }


PRESETS: tuple[SecurityPreset, ...] = (
    SecurityPreset(
        id="standard",
        name="Standard Guardrails",
        name_zh="标准安全基线",
        description="Blocks commands that destroy a home folder, a system folder or a disk, or run a downloaded script, and reads of credentials; prompts before every other command rated dangerous, such as sudo, a forced push, a hard reset or publishing a package.",
        description_zh="拦截破坏主目录、系统目录或磁盘以及直接运行下载脚本的命令，并拦截读取凭据；其他危险命令（如 sudo、强制推送、硬重置、发布软件包）运行前询问。",
        rules={
            "deny": (
                "bash(risk:critical)",
                "read(~/.ssh/**)",
                "read(~/.aws/**)",
                "read(~/.openprogram/web/**)",
                "read(~/.openprogram-*/web/**)",
            ),
            "ask": ("bash(risk:high)",),
            "allow": (),
        },
    ),
    SecurityPreset(
        id="strict",
        name="Strict Production",
        name_zh="严格生产策略",
        description="Denies sudo, recursive deletion, force pushes, and reading or editing secrets (.env*, SSH/AWS/Kube/OpenProgram tokens); prompts on other commands rated dangerous, git push, docker, web_fetch, and MCP servers.",
        description_zh="禁止 sudo、递归删除、强推以及读取/修改密钥与凭据（.env*、SSH/AWS/Kube/OpenProgram 令牌）；其他危险命令、git push、docker、网页抓取和 MCP 工具运行前询问。",
        rules={
            "deny": (
                "bash(sudo:*)",
                "bash(risk:critical)",
                "bash(risk:recursive remove)",
                "bash(risk:forced git push)",
                "read(**/.env)",
                "read(**/.env.*)",
                "write(**/.env)",
                "write(**/.env.*)",
                "edit(**/.env)",
                "edit(**/.env.*)",
                "read(~/.ssh/**)",
                "read(~/.aws/**)",
                "read(~/.kube/**)",
                "read(~/.openprogram/web/**)",
                "read(~/.openprogram-*/web/**)",
            ),
            "ask": (
                "bash(risk:high)",
                "bash(git push:*)",
                "bash(docker:*)",
                "web_fetch",
                "mcp__*",
            ),
            "allow": (),
        },
    ),
    SecurityPreset(
        id="readonly",
        name="Read-Only Audit",
        name_zh="只读审计模式",
        description="Blocks file modification tools, deletes, moves, commits and pushes; commands that only read run, and every other command and web fetch prompts.",
        description_zh="禁用文件修改工具以及删除、移动、提交和推送命令；只读命令直接运行，其他命令和网页抓取运行前询问。",
        rules={
            "deny": (
                "write",
                "edit",
                "apply_patch",
                "bash(rm:*)",
                "bash(mv:*)",
                "bash(git push:*)",
                "bash(git commit:*)",
                "bash(sudo:*)",
            ),
            "ask": (
                "bash(risk:medium)",
                "web_fetch",
            ),
            "allow": (),
        },
    ),
)

_PRESETS_BY_ID: dict[str, SecurityPreset] = {preset.id: preset for preset in PRESETS}


def list_presets() -> list[dict]:
    """Return all built-in security policy presets as serializable dicts."""
    return [preset.to_dict() for preset in PRESETS]


def get_preset(preset_id: str) -> SecurityPreset | None:
    """Return one preset by id, or None if unknown."""
    if not isinstance(preset_id, str):
        return None
    return _PRESETS_BY_ID.get(preset_id.strip().lower())


def merge_preset_rules(existing: dict | None, preset_id: str) -> tuple[dict[str, list[str]], int]:
    """Append missing rules from ``preset_id`` onto ``existing`` without duplicates.

    Returns ``(merged_rules_dict, added_count)``.
    """
    preset = get_preset(preset_id)
    if preset is None:
        raise ValueError(f"Unknown security preset: {preset_id}")
    base = existing if isinstance(existing, dict) else {}
    merged: dict[str, list[str]] = {
        behavior: [str(item) for item in (base.get(behavior) or []) if str(item).strip()]
        for behavior in ("allow", "deny", "ask")
    }
    added = 0
    for behavior in ("deny", "ask", "allow"):
        current = merged[behavior]
        for rule in preset.rules.get(behavior, ()):
            if rule not in current:
                current.append(rule)
                added += 1
    return merged, added
