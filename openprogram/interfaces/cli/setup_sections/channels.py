"""Channels section: list / add / edit / delete per-channel accounts."""
from __future__ import annotations

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli.commands.background_processes.channels import _login_account


_CHANNEL_LABELS = {
    "telegram": ("Telegram", "Telegram"),
    "discord":  ("Discord", "Discord"),
    "slack":    ("Slack (Socket Mode)", "Slack（Socket Mode）"),
    "wechat":   ("WeChat (personal, QR login)", "微信（个人号，扫码登录）"),
    "feishu":   ("Feishu / Lark (Enterprise App)", "飞书 / Lark（企业自建应用）"),
    "dingtalk": ("DingTalk (Enterprise App)", "钉钉（企业内部应用）"),
}


def _channel_label(channel: str) -> str:
    return tr(*_CHANNEL_LABELS.get(channel, (channel, channel)))


def _state(enabled: bool, configured: bool) -> str:
    parts = (tr("enabled", "已启用") if enabled else tr("disabled", "已停用"),
             tr("configured", "已配置") if configured else tr("needs credentials", "缺少凭据"))
    return tr(f"({', '.join(parts)})", f"（{'，'.join(parts)}）")


def _ask_channel() -> str | None:
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    return _choose_key(tr("Pick a channel:", "选择渠道："), {key: _channel_label(key) for key in _CHANNEL_LABELS}, "telegram")


def _manage_channel_account(channel: str, account_id: str) -> None:
    """Top-level action menu for an existing channel account."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    from openprogram.interfaces.channels import accounts as _accts
    from openprogram.interfaces.channels import bindings as _bindings
    configured = _accts.is_configured(channel, account_id)
    enabled = _accts.is_enabled(channel, account_id)
    pick = _choose_key(f"{_channel_label(channel)}:{account_id} {_state(enabled, configured)}", {
        "credentials": tr("Re-enter credentials", "重新输入凭据"),
        **({"disable": tr("Disable", "停用")} if enabled else {"enable": tr("Enable", "启用")}),
        "delete": tr("Delete this account (credentials + bindings)", "删除此账号（包括凭据和绑定）"),
        "back": tr("Back", "返回"),
    }, "back")
    if pick == "credentials":
        _login_account(channel, account_id)
        return
    if pick == "disable":
        _accts.set_enabled(channel, account_id, False)
        print(tr(f"{channel}:{account_id} disabled", f"{channel}:{account_id} 已停用"))
        return
    if pick == "enable":
        _accts.set_enabled(channel, account_id, True)
        print(tr(f"{channel}:{account_id} enabled", f"{channel}:{account_id} 已启用"))
        return
    if pick == "delete":
        confirm = _choose_key(
            tr(f"Delete {channel}:{account_id} and its bindings?", f"删除 {channel}:{account_id} 及其绑定？"),
            {"keep": tr("Keep", "保留"), "delete": tr("Delete", "删除")}, "keep",
        )
        if confirm == "delete":
            _bindings.cleanup_account_bindings(channel, account_id)
            _accts.delete(channel, account_id)
            print(tr(f"{channel}:{account_id} removed", f"{channel}:{account_id} 已移除"))


def run_channels_section() -> int:
    """List every channel account, add new ones, or edit existing.

    Account-oriented: each row is a ``(channel, account_id)`` pair.
    Multiple accounts per channel work out of the box.
    """
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key, _text
    from openprogram.interfaces.channels import accounts as _accts
    while True:
        accounts = {f"{acct.channel}:{acct.account_id}": acct for acct in _accts.list_all_accounts()}
        picked = _choose_key(tr("Channel accounts:", "渠道账号："), {
            **{key: f"{_channel_label(acct.channel)}:{acct.account_id}  "
                    + _state(_accts.is_enabled(acct.channel, acct.account_id), _accts.is_configured(acct.channel, acct.account_id))
               for key, acct in accounts.items()},
            "add": tr("+ Add a channel account", "+ 添加渠道账号"),
            "done": tr("Finished", "完成"),
        }, "done")
        if picked in (None, "done"):
            return 0
        if picked == "add":
            new_channel = _ask_channel()
            if new_channel is None:
                continue
            new_id = _text(
                tr("Account id (letters/numbers/-_, e.g. personal, work):", "账号 ID（字母、数字、- 和 _，如 personal、work）："),
                default="default",
            )
            if not new_id:
                continue
            _login_account(new_channel, new_id)
            continue
        _manage_channel_account(accounts[picked].channel, accounts[picked].account_id)
