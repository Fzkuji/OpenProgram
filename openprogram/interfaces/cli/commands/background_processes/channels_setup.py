"""Channels setup wizard — one command runs the full enrollment.

Replaces the four-step ``accounts add`` → ``accounts login`` →
``bindings add`` → ``channels start`` ceremony with a single
interactive flow:

    $ openprogram channels setup

    ? Which channel?
      ❯ wechat / telegram / discord / slack
    ? Account name? default
    [scan QR / enter token]
    ? Which agent should handle messages? main
    ? Routing? Catch-all / per-peer / skip
    ? Start the worker? Y/n

Prompts through the setup wizard's questionary helpers
(:mod:`openprogram.interfaces.cli.setup_sections.prompts`) so the look
matches ``openprogram setup``.
"""
from __future__ import annotations

from typing import Optional

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.channels import accounts as _accounts
from openprogram.interfaces.channels import bindings as _bindings
from openprogram.operations import worker as _worker
from openprogram.interfaces.cli.setup_sections.prompts import _choose_one, _confirm, _password, _text


SUPPORTED = ("wechat", "telegram", "discord", "slack", "feishu", "dingtalk")


def run() -> int:
    """Drive the interactive flow. Returns shell-style exit code:
    0 = OK, 1 = aborted, 2 = unknown error."""
    print()
    print(tr("OpenProgram channels setup", "OpenProgram 渠道设置"))
    print("─" * 30)

    try:
        channel = _pick_channel()
        if channel is None:
            return 1

        account_id = _pick_account_id(channel)
        if account_id is None:
            return 1

        # Login flow if we don't have working credentials yet.
        if not _accounts.is_configured(channel, account_id):
            ok = _run_login(channel, account_id)
            if not ok:
                print(tr(f"\n[setup] login for {channel}:{account_id} did not complete.", f"\n[设置] {channel}:{account_id} 的登录没有完成。"))
                return 1
        else:
            print(tr(f"\n[setup] {channel}:{account_id} already has saved "
                     f"credentials — skipping login.",
                     f"\n[设置] {channel}:{account_id} 已有保存的凭据，跳过登录。"))

        # Routing — pick agent + match rule
        agent_id = _pick_agent()
        if agent_id is None:
            return 1

        if not _add_binding(channel, account_id, agent_id):
            return 1

        # Start the worker?
        running = _worker.current_worker_pid() is not None
        if running:
            print(tr("\n[setup] the background service is running — "
                     "it starts this account within a few seconds.",
                     "\n[设置] 后台服务正在运行，几秒内会启动这个账号。"))
        else:
            if _confirm(tr("Start the channels worker now?", "现在启动渠道 Worker 吗？"), default=True):
                pid = _worker.spawn_detached()
                print(tr(f"\n[setup] worker started, PID {pid}", f"\n[设置] Worker 已启动，PID {pid}"))
                print(tr("[setup] log: ~/.openprogram/channels/worker.log", "[设置] 日志：~/.openprogram/channels/worker.log"))
            else:
                print(tr("\n[setup] worker not started — channels run inside "
                         "the background service; start it by running "
                         "`openprogram`.",
                         "\n[设置] 没有启动 Worker。渠道在后台服务中运行；运行 `openprogram` 即可启动后台服务。"))

        print(tr("\n✅ Setup complete. Send a message from the channel — "
                 "watch the conversation appear in /resume.",
                 "\n✅ 设置完成。从渠道发送一条消息，对话会出现在 /resume 中。"))
        print(tr("\n[setup] access control: unknown senders get a pairing "
                 "code instead of an agent reply (default policy). Your "
                 "first message returns a code — approve yourself with:",
                 "\n[设置] 访问控制：按默认策略，未知发送方会收到配对码，而不是 Agent 的回复。"
                 "你的第一条消息会返回一个配对码，用以下命令批准自己："))
        print(tr(f"  openprogram channels access approve {channel} <code>", f"  openprogram channels access approve {channel} <配对码>")
              + (f" --id {account_id}" if account_id != "default" else ""))
        print(tr("[setup] run the approval command for each contact you want "
                 "to authorize. Approved contacts share this agent and its "
                 "memory, which records who said what.",
                 "[设置] 对每个要授权的联系人运行一次批准命令。获得批准的联系人共用这个 Agent 及其记忆，"
                 "记忆会记录每句话是谁说的。"))
        return 0
    except (KeyboardInterrupt, EOFError):
        print(tr("\n[setup] aborted.", "\n[设置] 已中止。"))
        return 1
    except Exception as e:  # noqa: BLE001
        print(tr(f"\n[setup] unexpected error: {type(e).__name__}: {e}", f"\n[设置] 意外错误：{type(e).__name__}：{said(e)}"))
        return 2


# ---------------------------------------------------------------------------
# Step pickers
# ---------------------------------------------------------------------------

def _pick_channel() -> Optional[str]:
    return _choose_one(tr("Which channel do you want to connect?", "要连接哪个渠道？"),
                        list(SUPPORTED), default="wechat")


def _pick_account_id(channel: str) -> Optional[str]:
    """Pick which account_id to set up. Existing accounts are listed
    so re-running setup updates instead of duplicating."""
    existing = [a.account_id for a in _accounts.list_accounts(channel)]
    NEW_LABEL = tr("[+ new account]", "[+ 新账号]")
    name_question = tr("Account name (a label, like 'personal' or 'work')", "账号名称（用于区分，例如 personal 或 work）")

    if not existing:
        # No accounts yet — straight to "name your account".
        name = _text(name_question,
                     default="default")
        if not name:
            return None
        name = name.strip().lower()
        if not name:
            return None
        # Create the account row so subsequent steps find it.
        try:
            _accounts.create(channel, name)
        except ValueError as e:
            print(tr("[setup] ", "[设置] ") + said(e))
            return None
        return name

    accounts = {tr(f"{aid} (existing)", f"{aid}（已有）"): aid for aid in existing}
    choices = [*accounts, NEW_LABEL]
    pick = _choose_one(
        tr(f"This {channel} channel has existing accounts. Use one or add a new one?",
           f"{channel} 渠道已有账号。使用其中一个，还是添加新账号？"),
        choices, default=choices[0])
    if pick is None:
        return None
    if pick == NEW_LABEL:
        name = _text(name_question,
                     default="default" if "default" not in existing else "")
        if not name:
            return None
        name = name.strip().lower()
        if not name:
            return None
        try:
            _accounts.create(channel, name)
        except ValueError as e:
            print(tr("[setup] ", "[设置] ") + said(e))
            return None
        return name
    return accounts[pick]


def _run_login(channel: str, account_id: str) -> bool:
    """Channel-specific login: WeChat scans QR, telegram/discord/slack
    each have their own enrollment. WeChat is the only one currently
    wired into the wizard — others surface a helpful message."""
    if channel == "wechat":
        from openprogram.interfaces.channels.implementations.wechat import login_account
        creds = login_account(account_id)
        return creds is not None
    if channel == "telegram":
        return _telegram_login(account_id)
    if channel == "discord":
        return _discord_login(account_id)
    if channel == "slack":
        return _slack_login(account_id)
    if channel == "feishu":
        return _feishu_login(account_id)
    if channel == "dingtalk":
        return _dingtalk_login(account_id)
    return False


def _telegram_login(account_id: str) -> bool:
    print(tr("\n[telegram] Open https://t.me/BotFather, run /newbot, then paste"
             " the token below. (Existing tokens fine — just paste the same.)",
             "\n[telegram] 打开 https://t.me/BotFather，运行 /newbot，然后在下面粘贴令牌。（也可以粘贴已有的令牌。）"))
    token = _password(tr("Bot token:", "Bot 令牌："))
    if not token or not token.strip():
        return False
    _accounts.save_credentials("telegram", account_id,
                                {"bot_token": token.strip()})
    print(tr(f"[telegram] saved token for telegram:{account_id}", f"[telegram] 已保存 telegram:{account_id} 的令牌"))
    return True


def _discord_login(account_id: str) -> bool:
    print(tr("\n[discord] Create a Discord application + bot at "
             "https://discord.com/developers/applications. Paste the bot token "
             "below.",
             "\n[discord] 在 https://discord.com/developers/applications 创建 Discord 应用和 bot，然后在下面粘贴 bot 令牌。"))
    token = _password(tr("Bot token:", "Bot 令牌："))
    if not token or not token.strip():
        return False
    _accounts.save_credentials("discord", account_id,
                                {"bot_token": token.strip()})
    print(tr(f"[discord] saved token for discord:{account_id}", f"[discord] 已保存 discord:{account_id} 的令牌"))
    return True


def _slack_login(account_id: str) -> bool:
    """Slack Socket Mode 需要双 token — bot_token (xoxb-) 发消息,
    app_token (xapp-, scope connections:write) 挂 Socket Mode 长连接.
    accounts.is_configured 与 SlackChannel.__init__ 都要求两个齐全,
    只存 bot_token 的账号永远起不来."""
    print(tr("\n[slack] Create a Slack app at https://api.slack.com/apps, "
             "install it to your workspace, then paste the Bot User OAuth Token "
             "(starts with xoxb-).",
             "\n[slack] 在 https://api.slack.com/apps 创建 Slack 应用并安装到你的工作区，"
             "然后粘贴 Bot User OAuth Token（以 xoxb- 开头）。"))
    bot = _password(tr("Bot token (xoxb-...):", "Bot 令牌（xoxb-...）："))
    if not bot or not bot.strip():
        return False
    print(tr("[slack] Now the app-level token: app settings → Basic Information "
             "→ App-Level Tokens → Generate (scope: connections:write). "
             "Starts with xapp-. Also enable Socket Mode for the app.",
             "[slack] 接下来是应用级令牌：应用设置 → Basic Information → App-Level Tokens → Generate"
             "（scope：connections:write）。它以 xapp- 开头。还要为应用启用 Socket Mode。"))
    app = _password(tr("App-level token (xapp-...):", "应用级令牌（xapp-...）："))
    if not app or not app.strip():
        return False
    _accounts.save_credentials("slack", account_id,
                                {"bot_token": bot.strip(),
                                 "app_token": app.strip()})
    print(tr(f"[slack] saved bot + app tokens for slack:{account_id}", f"[slack] 已保存 slack:{account_id} 的 bot 令牌和应用级令牌"))
    return True


def _feishu_login(account_id: str) -> bool:
    print(tr("\n[feishu] Create a custom app in Feishu / Lark Open Platform "
             "(https://open.feishu.cn or https://open.larksuite.com) and paste "
             "its App ID and App Secret below.",
             "\n[feishu] 在飞书 / Lark 开放平台（https://open.feishu.cn 或 https://open.larksuite.com）"
             "创建企业自建应用，并在下面粘贴 App ID 和 App Secret。"))
    domain = _choose_one(
        tr("Platform domain:", "平台域名："),
        ["feishu", "lark"],
        default="feishu",
    ) or "feishu"
    app_id = _text(tr("App ID (cli_...):", "App ID（cli_...）："), default="")
    if not app_id or not app_id.strip():
        return False
    app_secret = _password(tr("App Secret:", "App Secret："))
    if not app_secret or not app_secret.strip():
        return False
    verification_token = _password(tr("Verification token (optional, press Enter to skip):",
                                      "Verification Token（可选，直接回车跳过）：")) or ""
    encrypt_key = _password(tr("Encrypt key (optional, press Enter to skip):",
                               "Encrypt Key（可选，直接回车跳过）：")) or ""
    creds = {
        "domain": domain,
        "app_id": app_id.strip(),
        "app_secret": app_secret.strip(),
    }
    if verification_token.strip():
        creds["verification_token"] = verification_token.strip()
    if encrypt_key.strip():
        creds["encrypt_key"] = encrypt_key.strip()
    _accounts.save_credentials("feishu", account_id, creds)
    print(tr(f"[feishu] saved credentials for feishu:{account_id}", f"[feishu] 已保存 feishu:{account_id} 的凭据"))
    return True


def _dingtalk_login(account_id: str) -> bool:
    print(tr("\n[dingtalk] Create an Enterprise Internal App bot in DingTalk Open Platform "
             "(https://open-dev.dingtalk.com) and paste its AppKey and AppSecret below.",
             "\n[dingtalk] 在钉钉开放平台（https://open-dev.dingtalk.com）创建企业内部应用机器人，"
             "并在下面粘贴 AppKey 和 AppSecret。"))
    app_key = _text(tr("AppKey (Client ID):", "AppKey（Client ID）："), default="")
    if not app_key or not app_key.strip():
        return False
    app_secret = _password(tr("AppSecret (Client Secret):", "AppSecret（Client Secret）："))
    if not app_secret or not app_secret.strip():
        return False
    _accounts.save_credentials("dingtalk", account_id, {
        "app_key": app_key.strip(),
        "app_secret": app_secret.strip(),
    })
    print(tr(f"[dingtalk] saved credentials for dingtalk:{account_id}", f"[dingtalk] 已保存 dingtalk:{account_id} 的凭据"))
    return True


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _pick_agent() -> Optional[str]:
    """List existing agents; let the user pick one. Bail with a helpful
    message if there are none configured."""
    try:
        from openprogram.runtime.agent_registry import manager as _agents
        listed = _agents.list_all() if hasattr(_agents, "list_all") else []
    except Exception:
        listed = []
    ids = [a.id if hasattr(a, "id") else a.get("id") for a in listed]
    ids = [i for i in ids if i]
    if not ids:
        print(tr("\n[setup] no agents configured. Run "
                 "`openprogram agents add main` first, then re-run "
                 "`openprogram channels setup`.",
                 "\n[设置] 还没有 Agent。请先运行 `openprogram agents add main`，再重新运行 `openprogram channels setup`。"))
        return None
    pick = _choose_one(tr("Which agent should handle messages from this channel?", "由哪个 Agent 处理这个渠道的消息？"),
                       ids, default=ids[0])
    return pick


def _add_binding(channel: str, account_id: str, agent_id: str) -> bool:
    SKIP = tr("Skip — bind to a specific TUI chat later via /channel", "跳过：以后用 /channel 绑定到终端界面中的某个对话")
    CATCHALL = tr(f"Catch-all: every message on {channel}:{account_id} "
                  f"goes to {agent_id}",
                  f"全部匹配：{channel}:{account_id} 的每条消息都发送给 {agent_id}")
    PER_PEER = tr("Per-peer: only specified peers route here", "按对端：只有指定对端的消息发送到这里")

    pick = _choose_one(
        tr("Routing rule for inbound messages?\n"
           "  (TIP: to route messages into a specific TUI conversation rather "
           "than just an agent, run `openprogram` and use /channel — that "
           "gives you the live attach-current-chat option this CLI can't.)",
           "入站消息的路由规则？\n"
           "  （提示：要把消息发送到终端界面中的某个对话，而不只是某个 Agent，请运行 `openprogram` 并使用 /channel，"
           "那里可以绑定当前对话，这个命令不能。）"),
        [CATCHALL, PER_PEER, SKIP], default=CATCHALL)
    if pick is None:
        return False
    if pick == SKIP:
        print(tr("\n[setup] no binding added.", "\n[设置] 没有添加绑定。"))
        print(tr("[setup] open the TUI (`openprogram`) and use /channel to "
                 "attach a specific chat, or run "
                 "`openprogram channels bindings add` for an agent-level rule.",
                 "[设置] 可以打开终端界面（`openprogram`）并用 /channel 绑定某个对话，"
                 "或运行 `openprogram channels bindings add` 添加 Agent 级规则。"))
        return True
    if pick == CATCHALL:
        try:
            _bindings.add(agent_id, {
                "channel": channel,
                "account_id": account_id,
            })
            print(tr(f"\n[setup] catch-all binding added: "
                     f"{channel}:{account_id} → {agent_id}",
                     f"\n[设置] 已添加全部匹配的绑定：{channel}:{account_id} → {agent_id}"))
        except Exception as e:  # noqa: BLE001
            print(tr(f"[setup] binding failed: {e}", f"[设置] 绑定失败：{said(e)}"))
            return False
        return True
    # Per-peer: walk the user through adding one or more peer ids
    return _add_per_peer_bindings(channel, account_id, agent_id)


def _add_per_peer_bindings(channel: str, account_id: str,
                            agent_id: str) -> bool:
    print(tr("\nEnter peer IDs (one per line, blank line to finish).", "\n输入对端 ID（每行一个，空行结束）。"))
    print(tr("For WeChat the peer id looks like wxid_xxx; you'll see them in "
             "the worker log once messages start arriving.",
             "微信的对端 ID 形如 wxid_xxx；收到消息后可以在 Worker 日志中看到。"))
    added = 0
    while True:
        peer_id = _text(tr("Peer ID (or blank to stop)", "对端 ID（留空结束）"), default="")
        if peer_id is None:
            break
        peer_id = peer_id.strip()
        if not peer_id:
            break
        try:
            _bindings.add(agent_id, {
                "channel": channel,
                "account_id": account_id,
                "peer": {"kind": "direct", "id": peer_id},
            })
            print(f"  ✅ {channel}:{account_id}:{peer_id} → {agent_id}")
            added += 1
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {peer_id}{tr(': ', '：')}{said(e)}")
    if added == 0:
        print(tr("\n[setup] no per-peer bindings added — channel is connected "
                 "but no inbound routing yet.",
                 "\n[设置] 没有添加按对端的绑定：渠道已连接，但还没有入站路由。"))
    return True
