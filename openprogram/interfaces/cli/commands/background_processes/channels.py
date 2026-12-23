"""``openprogram channels`` accounts + bindings dispatchers + login flow."""
from __future__ import annotations

import sys


def _dispatch_accounts_verb(args, parser) -> None:
    from openprogram.interfaces.channels import accounts as _acc
    verb = getattr(args, "accounts_verb", None)
    if verb == "list":
        rows = _acc.list_all_accounts()
        if not rows:
            print("No channel accounts. "
                  "Run `openprogram channels accounts add <channel>`.")
            return
        print(f"{'channel':10} {'account':14} {'name':20} "
              f"{'enabled':8} configured")
        for a in rows:
            print(f"{a.channel:10} {a.account_id:14} {a.name[:19]:20} "
                  f"{str(_acc.is_enabled(a.channel, a.account_id)):8} "
                  f"{_acc.is_configured(a.channel, a.account_id)}")
        return
    if verb == "add":
        try:
            _acc.create(args.channel, args.id)
        except ValueError as e:
            print(f"[error] {e}")
            sys.exit(1)
        print(f"Created {args.channel}:{args.id}. "
              f"Now set credentials with "
              f"`openprogram channels accounts login {args.channel} "
              f"--id {args.id}`.")
        return
    if verb == "rm":
        from openprogram.interfaces.channels import bindings as _b
        _b.cleanup_account_bindings(args.channel, args.account_id)
        _acc.delete(args.channel, args.account_id)
        print(f"Removed {args.channel}:{args.account_id} (and its bindings)")
        return
    if verb == "login":
        _login_account(args.channel, args.id)
        return
    if verb == "set":
        try:
            _acc.set_setting(args.channel, args.id, args.key, args.value)
        except ValueError as e:
            print(f"[error] {e}")
            sys.exit(1)
        print(f"{args.channel}:{args.id} {args.key} = {args.value} "
              f"(restart the worker to apply)")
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
        print(f"[error] no account {args.channel}:{args.id}")
        sys.exit(1)
    group = (args.group or "").strip()
    where = f"group {group}" if group else "the account's lists"
    target = f"{args.channel}:{args.id}"
    if verb == "add":
        try:
            user_id = _access.add_group_user(args.channel, args.id, args.user_id,
                                             args.access, chat_id=group)
        except ValueError as e:
            print(f"[error] {e}")
            sys.exit(1)
        print(f"{user_id} has {args.access} access on {target} ({where})")
        return
    if verb == "remove":
        removed = _access.remove_group_user(args.channel, args.id, args.user_id,
                                            chat_id=group)
        print(f"Removed {args.user_id} from {target} ({where})" if removed
              else f"{args.user_id} was not on {target} ({where})")
        return
    if verb == "reset":
        if not group:
            print("[error] reset needs --group")
            sys.exit(1)
        reset = _access.reset_group_users(args.channel, args.id, group)
        print(f"Group {group} now uses the account's lists on {target}" if reset
              else f"Group {group} has no lists of its own on {target}")
        return
    data = _access.group_users(args.channel, args.id, chat_id=group)
    heading = f"{where} (its own lists)" if data["own_lists"] else "the account's lists"
    print(f"{target}: {heading}")
    print("  bound contacts always have full access: see `channels access list`")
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
            print("No channel accounts.")
            return
        for channel, account_id, data in rows:
            print(f"{channel}:{account_id}  policy={data['policy']}")
            for uid, row in sorted(data["allowlist"].items()):
                print(f"  allowed  {uid:24} {row.get('display','')}")
            for uid, row in sorted(data["pending"].items()):
                print(f"  pending  {uid:24} {row.get('display','')}  "
                      f"code={row.get('code','')}")
        return
    if verb == "approve":
        try:
            uid = _access.approve(args.channel, args.id, args.code)
        except ValueError as e:
            print(f"[error] {e}")
            sys.exit(1)
        if uid is None:
            print(f"[error] no pending pairing with code {args.code!r} "
                  f"on {args.channel}:{args.id} (codes expire after 1h)")
            sys.exit(1)
        print(f"Approved {uid} on {args.channel}:{args.id}")
        return
    if verb == "allow":
        try:
            _access.approve_user(args.channel, args.id, args.user_id)
        except ValueError as e:
            print(f"[error] {e}")
            sys.exit(1)
        print(f"Allowlisted {args.user_id} on {args.channel}:{args.id}")
        return
    if verb == "revoke":
        try:
            removed = _access.revoke(args.channel, args.id, args.user_id)
        except ValueError as e:
            print(f"[error] {e}")
            sys.exit(1)
        if removed:
            print(f"Revoked {args.user_id} on {args.channel}:{args.id}")
        else:
            print(f"{args.user_id} was not on {args.channel}:{args.id}")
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
        "telegram": {"bot_token": "Telegram bot token: "},
        "discord": {"bot_token": "Discord bot token: "},
        "slack": {"bot_token": "Slack bot token (xoxb-...): ", "app_token": "Slack app-level token (xapp-...): "},
    }.get(channel)
    if prompts is None:
        print(f"Unknown channel {channel!r}")
        sys.exit(1)
    given: dict = {}
    for field, prompt in prompts.items():
        try:
            given[field] = read_secret(prompt).strip()
        except EOFError:
            break
    given = {field: value for field, value in given.items() if value}
    if not given:
        print(f"[error] No token given; {channel}:{account_id} has no new credentials. "
              "Run this in a terminal, or pipe the token in, one per line.", file=sys.stderr)
        sys.exit(1)
    _acc.update_credentials(channel, account_id, given)
    print(f"{channel}:{account_id} credentials saved")


def _dispatch_bindings_verb(args, parser) -> None:
    from openprogram.interfaces.channels import bindings as _b
    verb = getattr(args, "bindings_verb", None)
    if verb == "list":
        rows = _b.list_all()
        if not rows:
            print("No bindings. Inbound messages route to the default "
                  "agent until you add one with `openprogram channels "
                  "bindings add <agent_id> --channel <channel>`.")
            return
        print(f"{'id':18} {'agent':14} {'channel':10} {'account':12} "
              f"peer")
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
        print(f"Binding {entry['id']}: {match} → {args.agent_id}")
        return
    if verb == "rm":
        removed = _b.remove(args.binding_id)
        if removed:
            print(f"Removed binding {args.binding_id}")
        else:
            print(f"No binding {args.binding_id!r}")
        return
    parser.print_commands()
    sys.exit(2)
