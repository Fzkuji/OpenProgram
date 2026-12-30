"""``openprogram channels`` accounts + bindings dispatchers + login flow."""
from __future__ import annotations

import sys

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli import terminal


def _yes(value: bool) -> str:
    return tr(str(value), "是" if value else "否")


def _dispatch_accounts_verb(args, parser) -> None:
    from openprogram.interfaces.channels import accounts as _acc
    verb = getattr(args, "accounts_verb", None)
    if verb == "list":
        rows = _acc.list_all_accounts()
        if not rows:
            print(tr("No channel accounts. "
                     "Run `openprogram channels accounts add <channel>`.",
                     "没有渠道账号。请运行 `openprogram channels accounts add <渠道>`。"))
            return
        fit = terminal.fit
        print(f"{fit(tr('channel', '渠道'), 10)} {fit(tr('account', '账号'), 14)} {fit(tr('name', '名称'), 20)} "
              f"{fit(tr('enabled', '已启用'), 8)} {tr('configured', '已配置')}")
        for a in rows:
            print(f"{a.channel:10} {a.account_id:14} {a.name[:19]:20} "
                  f"{fit(_yes(_acc.is_enabled(a.channel, a.account_id)), 8)} "
                  f"{_yes(_acc.is_configured(a.channel, a.account_id))}")
        return
    if verb == "add":
        try:
            _acc.create(args.channel, args.id)
        except ValueError as e:
            print(tr("[error] ", "[错误] ") + said(e))
            sys.exit(1)
        print(tr(f"Created {args.channel}:{args.id}. "
                 f"Now set credentials with "
                 f"`openprogram channels accounts login {args.channel} "
                 f"--id {args.id}`.",
                 f"已创建 {args.channel}:{args.id}。接下来设置凭据："
                 f"`openprogram channels accounts login {args.channel} --id {args.id}`。"))
        return
    if verb == "rm":
        from openprogram.interfaces.channels import bindings as _b
        _b.cleanup_account_bindings(args.channel, args.account_id)
        _acc.delete(args.channel, args.account_id)
        print(tr(f"Removed {args.channel}:{args.account_id} (and its bindings)", f"已移除 {args.channel}:{args.account_id} 及其绑定"))
        return
    if verb == "login":
        _login_account(args.channel, args.id)
        return
    if verb == "set":
        try:
            _acc.set_setting(args.channel, args.id, args.key, args.value)
        except ValueError as e:
            print(tr("[error] ", "[错误] ") + said(e))
            sys.exit(1)
        print(f"{args.channel}:{args.id} {args.key} = {args.value}"
              + tr(" (restart the worker to apply)", "（重启 Worker 后生效）"))
        return
    if verb == "group-users":
        _dispatch_group_users_verb(args, parser)
        return
    parser.print_commands()
    sys.exit(2)


def _dispatch_group_users_verb(args, parser) -> None:
    from openprogram.interfaces.channels.inbound import _access
    from openprogram.interfaces.channels import accounts as _acc
    verb = getattr(args, "group_users_verb", None)
    if verb not in ("list", "add", "remove", "reset"):
        parser.print_commands()
        sys.exit(2)
    if _acc.get(args.channel, args.id) is None:
        print(tr(f"[error] no account {args.channel}:{args.id}", f"[错误] 没有账号 {args.channel}:{args.id}"))
        sys.exit(1)
    group = (args.group or "").strip()
    where = tr(f"group {group}", f"群组 {group}") if group else tr("the account's lists", "账号的名单")
    target = f"{args.channel}:{args.id}"
    if verb == "add":
        try:
            user_id = _access.add_group_user(args.channel, args.id, args.user_id,
                                             args.access, chat_id=group)
        except ValueError as e:
            print(tr("[error] ", "[错误] ") + said(e))
            sys.exit(1)
        print(tr(f"{user_id} has {args.access} access on {target} ({where})",
                 f"{user_id} 在 {target} 上拥有 {args.access} 权限（{where}）"))
        return
    if verb == "remove":
        removed = _access.remove_group_user(args.channel, args.id, args.user_id,
                                            chat_id=group)
        print(tr(f"Removed {args.user_id} from {target} ({where})", f"已从 {target} 移除 {args.user_id}（{where}）") if removed
              else tr(f"{args.user_id} was not on {target} ({where})", f"{target} 上没有 {args.user_id}（{where}）"))
        return
    if verb == "reset":
        if not group:
            print(tr("[error] reset needs --group", "[错误] reset 需要 --group"))
            sys.exit(1)
        reset = _access.reset_group_users(args.channel, args.id, group)
        print(tr(f"Group {group} now uses the account's lists on {target}", f"{target} 上的群组 {group} 现在使用账号的名单") if reset
              else tr(f"Group {group} has no lists of its own on {target}", f"{target} 上的群组 {group} 没有自己的名单"))
        return
    data = _access.group_users(args.channel, args.id, chat_id=group)
    heading = tr(f"{where} (its own lists)", f"{where}（自己的名单）") if data["own_lists"] else tr("the account's lists", "账号的名单")
    print(tr(f"{target}: {heading}", f"{target}：{heading}"))
    print(tr("  bound contacts always have full access: see `channels access list`",
             "  已绑定的联系人始终拥有 full 权限：见 `channels access list`"))
    for label, key in (("full", "group_full_access"), ("chat", "group_chat_only")):
        for uid, row in sorted(data[key].items()):
            print(f"  {label:6} {uid:24} {row.get('display', '')}")


def _dispatch_access_verb(args, parser) -> None:
    from openprogram.interfaces.channels.inbound import _access
    verb = getattr(args, "access_verb", None)
    if verb == "list":
        from openprogram.interfaces.channels import accounts as _acc
        channels = [args.channel] if getattr(args, "channel", None) else None
        rows = []
        for acct in _acc.list_all_accounts():
            if channels and acct.channel not in channels:
                continue
            rows.append((acct.channel, acct.account_id,
                         _access.describe(acct.channel, acct.account_id)))
        if not rows:
            print(tr("No channel accounts.", "没有渠道账号。"))
            return
        for channel, account_id, data in rows:
            print(f"{channel}:{account_id}  " + tr(f"policy={data['policy']}", f"策略：{data['policy']}"))
            for uid, row in sorted(data["allowlist"].items()):
                print(f"  {terminal.fit(tr('allowed', '已允许'), 7)}  {uid:24} {row.get('display','')}")
            for uid, row in sorted(data["pending"].items()):
                print(f"  {terminal.fit(tr('pending', '待处理'), 7)}  {uid:24} {row.get('display','')}  "
                      + tr(f"code={row.get('code','')}", f"配对码：{row.get('code','')}"))
        return
    if verb == "approve":
        try:
            uid = _access.approve(args.channel, args.id, args.code)
        except ValueError as e:
            print(tr("[error] ", "[错误] ") + said(e))
            sys.exit(1)
        if uid is None:
            print(tr(f"[error] no pending pairing with code {args.code!r} "
                     f"on {args.channel}:{args.id} (codes expire after 1h)",
                     f"[错误] {args.channel}:{args.id} 上没有配对码为 {args.code!r} 的待处理配对（配对码 1 小时后失效）"))
            sys.exit(1)
        print(tr(f"Approved {uid} on {args.channel}:{args.id}", f"已批准 {uid} 使用 {args.channel}:{args.id}"))
        return
    if verb == "allow":
        try:
            _access.approve_user(args.channel, args.id, args.user_id)
        except ValueError as e:
            print(tr("[error] ", "[错误] ") + said(e))
            sys.exit(1)
        print(tr(f"Allowlisted {args.user_id} on {args.channel}:{args.id}", f"已将 {args.user_id} 加入 {args.channel}:{args.id} 的允许名单"))
        return
    if verb == "revoke":
        try:
            removed = _access.revoke(args.channel, args.id, args.user_id)
        except ValueError as e:
            print(tr("[error] ", "[错误] ") + said(e))
            sys.exit(1)
        if removed:
            print(tr(f"Revoked {args.user_id} on {args.channel}:{args.id}", f"已从 {args.channel}:{args.id} 的允许名单移除 {args.user_id}"))
        else:
            print(tr(f"{args.user_id} was not on {args.channel}:{args.id}", f"{args.channel}:{args.id} 的名单中没有 {args.user_id}"))
        return
    parser.print_commands()
    sys.exit(2)


def _login_account(channel: str, account_id: str) -> None:
    """Interactive credential entry for one account.

    Telegram/Discord/Slack take tokens (env paste); WeChat does the QR flow.
    """
    from openprogram.interfaces.channels import accounts as _acc
    from openprogram.interfaces.cli.terminal import read_secret
    if _acc.get(channel, account_id) is None:
        _acc.create(channel, account_id)
    if channel == "wechat":
        from openprogram.interfaces.channels.implementations.wechat import login_account
        login_account(account_id)
        return
    prompts = {
        "telegram": {"bot_token": tr("Telegram bot token: ", "Telegram bot 令牌：")},
        "discord": {"bot_token": tr("Discord bot token: ", "Discord bot 令牌：")},
        "slack": {"bot_token": tr("Slack bot token (xoxb-...): ", "Slack bot 令牌（xoxb-...）："),
                  "app_token": tr("Slack app-level token (xapp-...): ", "Slack 应用级令牌（xapp-...）：")},
        "feishu": {"app_id": tr("Feishu / Lark App ID (cli_...): ", "飞书 / Lark App ID（cli_...）："),
                   "app_secret": tr("Feishu / Lark App Secret: ", "飞书 / Lark App Secret："),
                   "verification_token": tr("Verification token (optional): ", "Verification Token（可选）："),
                   "encrypt_key": tr("Encrypt key (optional): ", "Encrypt Key（可选）：")},
        "dingtalk": {"app_key": tr("DingTalk AppKey (Client ID): ", "钉钉 AppKey（Client ID）："),
                     "app_secret": tr("DingTalk AppSecret (Client Secret): ", "钉钉 AppSecret（Client Secret）：")},
    }.get(channel)
    if prompts is None:
        print(tr(f"Unknown channel {channel!r}", f"没有渠道 {channel!r}"))
        sys.exit(1)
    given: dict = {}
    for field, prompt in prompts.items():
        try:
            given[field] = read_secret(prompt).strip()
        except EOFError:
            break
    given = {field: value for field, value in given.items() if value}
    if not given:
        print(tr(f"[error] No token given; {channel}:{account_id} has no new credentials. "
                 "Run this in a terminal, or pipe the token in, one per line.",
                 f"[错误] 没有给出令牌；{channel}:{account_id} 没有新的凭据。"
                 "请在终端中运行，或通过管道传入令牌，每行一个。"), file=sys.stderr)
        sys.exit(1)
    _acc.update_credentials(channel, account_id, given)
    print(tr(f"{channel}:{account_id} credentials saved", f"已保存 {channel}:{account_id} 的凭据"))


def _dispatch_bindings_verb(args, parser) -> None:
    from openprogram.interfaces.channels import bindings as _b
    verb = getattr(args, "bindings_verb", None)
    if verb == "list":
        rows = _b.list_all()
        if not rows:
            print(tr("No bindings. Inbound messages route to the default "
                     "agent until you add one with `openprogram channels "
                     "bindings add <agent_id> --channel <channel>`.",
                     "没有绑定。添加绑定之前，入站消息发送给默认 Agent："
                     "`openprogram channels bindings add <agent_id> --channel <渠道>`。"))
            return
        fit = terminal.fit
        print(f"{'id':18} {tr('agent', 'Agent'):14} {fit(tr('channel', '渠道'), 10)} {fit(tr('account', '账号'), 12)} "
              f"{tr('peer', '对端')}")
        for r in rows:
            m = r["match"]
            peer = m.get("peer") or {}
            peer_str = (f"{peer.get('kind','?')}:{peer.get('id','?')}"
                        if peer else "-")
            print(f"{r['id']:18} {r['agent_id']:14} "
                  f"{m.get('channel','*'):10} "
                  f"{m.get('account_id','*'):12} {peer_str}")
        return
    if verb == "add":
        match: dict = {"channel": args.channel}
        if args.account:
            match["account_id"] = args.account
        if args.peer:
            match["peer"] = {"kind": args.peer_kind, "id": args.peer}
        entry = _b.add(args.agent_id, match)
        print(tr(f"Binding {entry['id']}: {match} → {args.agent_id}", f"绑定 {entry['id']}：{match} → {args.agent_id}"))
        return
    if verb == "rm":
        removed = _b.remove(args.binding_id)
        if removed:
            print(tr(f"Removed binding {args.binding_id}", f"已移除绑定 {args.binding_id}"))
        else:
            print(tr(f"No binding {args.binding_id!r}", f"没有绑定 {args.binding_id!r}"))
        return
    parser.print_commands()
    sys.exit(2)
