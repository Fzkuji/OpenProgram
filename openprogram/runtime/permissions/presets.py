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
        description="Blocks destructive system commands and credential reads; prompts before privilege escalation, forced git rewrites, or network downloads.",
        description_zh="拦截高危系统破坏命令与本地凭据读取；在提权、强推改写仓库或网络下载前询问确认。",
        rules={
            "deny": (
                "bash(rm -rf /:*)",
                "bash(rm -rf ~:*)",
                "bash(mkfs:*)",
                "bash(dd if=:*)",
                "read_file(~/.ssh/**)",
                "read_file(~/.aws/**)",
                "read_file(~/.openprogram/web/**)",
                "read_file(~/.openprogram-*/web/**)",
            ),
            "ask": (
                "bash(sudo:*)",
                "bash(git push --force:*)",
                "bash(git push -f:*)",
                "bash(git reset --hard:*)",
                "bash(chmod 777:*)",
                "bash(curl:*)",
                "bash(wget:*)",
            ),
            "allow": (),
        },
    ),
    SecurityPreset(
        id="strict",
        name="Strict Production",
        name_zh="严格生产策略",
        description="Denies sudo, recursive deletion, force pushes, and reading or editing secrets (.env*, SSH/AWS/Kube/OpenProgram tokens); prompts on git push, publish, docker, web_fetch, and MCP servers.",
        description_zh="禁止 sudo、递归删除、强推以及读取/修改密钥与凭据（.env*、SSH/AWS/Kube/OpenProgram 令牌）；执行 git push、发布、docker、网页抓取或 MCP 工具前询问。",
        rules={
            "deny": (
                "bash(sudo:*)",
                "bash(rm -rf:*)",
                "bash(git push --force:*)",
                "bash(git push -f:*)",
                "read_file(**/.env)",
                "read_file(**/.env.*)",
                "write_file(**/.env)",
                "write_file(**/.env.*)",
                "edit_file(**/.env)",
                "edit_file(**/.env.*)",
                "read_file(~/.ssh/**)",
                "read_file(~/.aws/**)",
                "read_file(~/.kube/**)",
                "read_file(~/.openprogram/web/**)",
                "read_file(~/.openprogram-*/web/**)",
            ),
            "ask": (
                "bash(git push:*)",
                "bash(npm publish:*)",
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
        description="Blocks file modification tools and destructive or mutating shell commands while allowing read-only git inspection.",
        description_zh="禁用文件修改工具及变更/破坏型终端命令，允许只读 git 状态与历史检查。",
        rules={
            "deny": (
                "write_file",
                "edit_file",
                "apply_patch",
                "bash(rm:*)",
                "bash(mv:*)",
                "bash(git push:*)",
                "bash(git commit:*)",
                "bash(sudo:*)",
            ),
            "ask": (
                "bash",
                "web_fetch",
            ),
            "allow": (
                "bash(git status:*)",
                "bash(git log:*)",
                "bash(git diff:*)",
            ),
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
