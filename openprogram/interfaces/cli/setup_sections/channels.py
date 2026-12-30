"""Channels section: list / add / edit / delete per-channel accounts."""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import said, tr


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


def _add_telegram_account(account_id: str) -> None:
    from openprogram.interfaces.cli.setup_sections.prompts import _password
    from openprogram.interfaces.channels import accounts as _accts
    if _accts.get("telegram", account_id) is None:
        _accts.create("telegram", account_id)
    tok = _password(tr(f"Telegram bot token for account `{account_id}`:", f"账号 `{account_id}` 的 Telegram Bot Token："))
    if tok:
        _accts.update_credentials("telegram", account_id, {"bot_token": tok})


def _add_discord_account(account_id: str) -> None:
    from openprogram.interfaces.cli.setup_sections.prompts import _password
    from openprogram.interfaces.channels import accounts as _accts
    if _accts.get("discord", account_id) is None:
        _accts.create("discord", account_id)
    tok = _password(tr(f"Discord bot token for account `{account_id}`:", f"账号 `{account_id}` 的 Discord Bot Token："))
    if tok:
        _accts.update_credentials("discord", account_id, {"bot_token": tok})


def _add_slack_account(account_id: str) -> None:
    from openprogram.interfaces.cli.setup_sections.prompts import _password
    from openprogram.interfaces.channels import accounts as _accts
    if _accts.get("slack", account_id) is None:
        _accts.create("slack", account_id)
    bot = _password(tr(f"Slack bot token (xoxb-...) for `{account_id}`:", f"`{account_id}` 的 Slack Bot Token（xoxb-...）："))
    app = _password(tr(f"Slack app-level token (xapp-...) for `{account_id}`:", f"`{account_id}` 的 Slack App-Level Token（xapp-...）："))
    patch: dict[str, Any] = {}
    if bot:
        patch["bot_token"] = bot
    if app:
        patch["app_token"] = app
    if patch:
        _accts.update_credentials("slack", account_id, patch)


def _add_wechat_account(account_id: str) -> None:
    from openprogram.interfaces.channels import accounts as _accts
    from openprogram.interfaces.channels.implementations.wechat import login_account
    if _accts.get("wechat", account_id) is None:
        _accts.create("wechat", account_id)
    print(tr(f"[wechat] logging in account `{account_id}` — scan the QR with your phone",
             f"[wechat] 正在登录账号 `{account_id}`，请用手机扫描二维码"))
    login_account(account_id)


def _add_feishu_account(account_id: str) -> None:
    from openprogram.interfaces.cli.setup_sections.prompts import _password, _text
    from openprogram.interfaces.channels import accounts as _accts
    if _accts.get("feishu", account_id) is None:
        _accts.create("feishu", account_id)
    app_id = _text(tr(f"Feishu / Lark App ID for `{account_id}`:", f"`{account_id}` 的飞书 / Lark App ID："), default="")
    app_secret = _password(tr(f"Feishu / Lark App Secret for `{account_id}`:", f"`{account_id}` 的飞书 / Lark App Secret："))
    patch: dict[str, Any] = {}
    if app_id:
        patch["app_id"] = app_id.strip()
    if app_secret:
        patch["app_secret"] = app_secret.strip()
    if patch:
        _accts.update_credentials("feishu", account_id, patch)


def _add_dingtalk_account(account_id: str) -> None:
    from openprogram.interfaces.cli.setup_sections.prompts import _password, _text
    from openprogram.interfaces.channels import accounts as _accts
    if _accts.get("dingtalk", account_id) is None:
        _accts.create("dingtalk", account_id)
    app_key = _text(tr(f"DingTalk AppKey for `{account_id}`:", f"`{account_id}` 的钉钉 AppKey："), default="")
    app_secret = _password(tr(f"DingTalk AppSecret for `{account_id}`:", f"`{account_id}` 的钉钉 AppSecret："))
    patch: dict[str, Any] = {}
    if app_key:
        patch["app_key"] = app_key.strip()
    if app_secret:
        patch["app_secret"] = app_secret.strip()
    if patch:
        _accts.update_credentials("dingtalk", account_id, patch)


_NEW_ACCOUNT_FN = {
    "telegram": _add_telegram_account,
    "discord": _add_discord_account,
    "slack": _add_slack_account,
    "wechat": _add_wechat_account,
    "feishu": _add_feishu_account,
    "dingtalk": _add_dingtalk_account,
}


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
        fn = _NEW_ACCOUNT_FN.get(channel)
        if fn is not None:
            fn(account_id)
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
            try:
                _accts.create(new_channel, new_id)
            except ValueError as e:
                print(tr("[warn] ", "[警告] ") + said(e))
                continue
            fn = _NEW_ACCOUNT_FN.get(new_channel)
            if fn is not None:
                fn(new_id)
            print(tr(f"{new_channel}:{new_id} saved", f"{new_channel}:{new_id} 已保存"))
            continue
        _manage_channel_account(accounts[picked].channel, accounts[picked].account_id)
