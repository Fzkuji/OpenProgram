"""The Codex row's policies for its ChatGPT accounts.

Routing, Keep Signed In, Usage Caps, Credits, Weights and Access Token Only.

After yetone/magpie ``internal/provider/routing.go`` (the routings),
``provider.go`` (``Routing``, ``KeepLogin``, ``KeepLoginAs``,
``SwitchOnly``), ``keep_login_as.go`` (``keptAs``, ``keepsLogin``),
``codex_switch.go`` (``SpentShareOf``, ``returnsToFirst``),
``account_caps.go`` (``AccountCap``, ``ParseCap``), ``codex_credits.go``
(``CodexCreditsMode``), ``account_weight.go`` and ``codex_access_only.go``
(``SetLoginAccessOnly``) (MIT License, Copyright (c) yetone).

Each is a kept choice of the Codex row (``kept_picks.py``), so it outlives
disconnecting: ``routing`` one value, ``keep`` one value, and ``caps``,
``credits``, ``weights`` and ``access_only`` one line per account, as
``<account key>=<value>`` (a bare key for Access Token Only). An account
named twice in one of them takes the line that holds it most (the lowest
cap, credits off before last before first, the highest weight).

**Routing** is how Codex's turns on ChatGPT's own models spread over the
account Codex is on and those in turn (``codex_accounts.turn_order``):
``""`` Quota first (magpie's Smart, the default), ``order``, ``drain``,
``pace-drain``, ``rotate``, ``usage``, ``pace``, ``weight``, ``free`` and
``fast``, as magpie offers them for a subscription. In order, Until used up
and Before expiry, one by one count an account spent at 100% of a window,
the others at 98% (:func:`spent_share`).

**Keep Signed In** (``keep``): ``""`` moves Codex's sign-in on to an account
with room once the one it is on is spent; ``on`` keeps it on the account it
is on (magpie's KeepLogin, "the first account"), back on it at once when
OpenProgram moved it off; an account's key keeps it on that one wherever
it stands in turn (KeepLoginAs); ``only`` has OpenProgram only move Codex's
sign-in, its turns going to OpenAI on that one account alone, with no move
on to the others in turn (SwitchOnly). Kept on one, the gateway still
spreads Codex's turns as Routing says.
"""
from __future__ import annotations

from typing import Optional

#: The routings besides Quota first, as magpie's provider editor offers them
#: (``ROUTINGS``), with what each does to Codex's turns.
ROUTINGS = [
    ("order", "In order",
     "Codex's turns go to the account it is on; the next in turn takes over when the one before runs out of quota, "
     "hits a rate limit or fails"),
    ("drain", "Until used up",
     "Codex's turns stay on one account until it is used up, then go to the next in turn and stay there: one before "
     "it that renews meanwhile doesn't take them back"),
    ("pace-drain", "Before expiry, one by one",
     "Codex's turns go to the account with the most left per hour until it is lost, as Use before expiry picks, and "
     "stay on it until it is used up or fails; then the next is picked the same way"),
    ("rotate", "In turn",
     "Each message you send goes to the next account, round the list; Codex's tool calls for it stay on the same "
     "one. A move costs some prompt cache"),
    ("usage", "Least used first",
     "Each turn goes to the account with the most of its allowance left"),
    ("pace", "Use before expiry",
     "Each turn goes to the account with the most left per hour until it is lost at its reset; one at 90% of its "
     "five hours waits until the others can't answer, a week at 90% is still spent before its reset"),
    ("weight", "By weight",
     "Turns spread over the accounts by the weight set beside each (Weights): one weighing 3 takes three turns for "
     "every one weighing 1 takes, evenly over a few turns"),
    ("free", "Free first",
     "A turn on a model that costs nothing on some accounts (Codex's auto-review on a paid plan) goes to those "
     "first, in their order; the rest in their order"),
    ("fast", "Speed first",
     "Turns go to the account that has answered fastest lately, by its time to the first token; those within a "
     "tenth of each other keep their order. One not measured lately gets one turn in five"),
]
ROUTINGS_ZH = {
    "order": ("按顺序", "Codex 的请求使用它登录的账号；前一个账号额度用尽、达到速率限制或失败时，由轮换中的下一个接替"),
    "drain": ("用尽为止", "Codex 的请求一直使用一个账号，直到用尽，然后转到轮换中的下一个并留在那里：排在它前面的账号在此期间恢复额度时不会切换回去"),
    "pace-drain": ("到期前逐个使用", "Codex 的请求使用每小时将失效的剩余额度最多的账号（选择方式与“到期前使用”相同），直到用尽或失败；然后以同样方式选择下一个"),
    "rotate": ("轮流", "你发送的每条消息依次使用列表中的下一个账号；Codex 为它进行的工具调用留在同一账号上。切换会损失一部分提示词缓存"),
    "usage": ("用量最少的优先", "每次请求使用剩余额度最多的账号"),
    "pace": ("到期前使用", "每次请求使用重置前每小时将失效的剩余额度最多的账号；5 小时用量达到 90% 的账号等到其他账号都无法回答时才使用，"
             "每周用量达到 90% 的账号仍会在重置前用完"),
    "weight": ("按权重", "请求按每个账号旁设置的权重（Weights）分配：权重为 3 的账号处理的请求是权重为 1 的三倍，在几次请求之内平均分布"),
    "free": ("免费的优先", "在某些账号上免费的模型（付费套餐中 Codex 的自动审查）优先使用这些账号，按它们的顺序；其余按各自的顺序"),
    "fast": ("速度优先", "请求使用最近回答最快的账号，按首个 token 的时间衡量；相差不到十分之一的保持原来的顺序。最近没有测量过的账号每五次得到一次请求"),
}
ROUTING_VALUES = frozenset(value for value, *_ in ROUTINGS)
#: The routings that stay on an account until it is used up (magpie ``SpentShareOf``).
UNTIL_USED_UP = ("order", "drain", "pace-drain")
SPENT_SHARE = 98.0

#: The usage caps the row offers (magpie ``CAP_SHARES``), and their bounds.
CAP_SHARES = (50, 60, 70, 80, 90)
MIN_CAP, MAX_CAP = 1, 99
#: Ways an account spends its credits besides in its place (magpie ``CreditsFirst`` and so on).
CREDITS_FIRST, CREDITS_LAST, CREDITS_OFF, CREDITS_ON = "first", "last", "off", "on"
#: The weights the row offers beside the default 1.
WEIGHTS = (2, 3, 5)

#: What an account kept access token only says once its token has run out (magpie ``accessOnlyLapse``).
ACCESS_ONLY_LAPSE = ("{who}'s access token has expired, and it is kept access token only, so OpenProgram doesn't "
                     "renew it: sign in to it again")
#: Why Codex is never signed in to an account kept access token only (magpie ``errCodexAccessOnlySwitch``).
ACCESS_ONLY_SWITCH = ("{who} is kept access token only: OpenProgram's turns use it, but Codex itself isn't signed in "
                      "to it, as Codex would renew its sign-in")
ACCESS_ONLY_SWITCH_ZH = "{who} 只保存了访问令牌：OpenProgram 的请求使用它，但 Codex 本身不登录这个账号，因为 Codex 会续期登录"


def _kept() -> dict[str, str]:
    from ..kept_picks import kept
    return kept("codex")


def _lines(name: str) -> list[str]:
    return [line.strip() for line in _kept().get(name, "").splitlines() if line.strip()]


def _pairs(name: str) -> list[tuple[str, str]]:
    out = []
    for line in _lines(name):
        key, _, value = line.rpartition("=")
        if key:
            out.append((key.strip(), value.strip()))
    return out


def routing() -> str:
    """The Codex row's Routing, ``""`` for Quota first (magpie ``Provider.Routing``)."""
    value = _kept().get("routing", "").strip()
    return value if value in ROUTING_VALUES else ""


def spent_share(route: Optional[str] = None) -> float:
    """The share of a window past which an account counts spent (magpie ``SpentShareOf``)."""
    return 100.0 if (routing() if route is None else route) in UNTIL_USED_UP else SPENT_SHARE


def keep() -> str:
    """Keep Signed In: ``""``, ``on``, ``only`` or an account's key."""
    return _kept().get("keep", "").strip()


def switch_only() -> bool:
    """OpenProgram only moves Codex's sign-in (magpie ``SwitchOnly``)."""
    return keep() == "only"


def keeps_login() -> bool:
    """Codex is kept signed in to one account (magpie ``keepsLogin``)."""
    return keep() not in ("", "only")


def kept_as() -> str:
    """The account Codex is kept signed in to in place of the one it is on,
    ``""`` for none (magpie ``keptAs``)."""
    value = keep()
    return "" if value in ("", "only", "on") else value


def returns_to_first() -> bool:
    """Codex is signed back in to the account OpenProgram moved it off once
    that has room again (magpie ``returnsToFirst``): In order, kept signed in,
    or with the sign-in following the gateway, not Until used up nor Before
    expiry, one by one."""
    route = routing()
    return route == "order" or keeps_login() or (not switch_only() and route not in ("drain", "pace-drain"))


def cap(key: str) -> int:
    """The account's usage cap, 1–99, 0 for none (magpie ``AccountCap``)."""
    found = 0
    for who, value in _pairs("caps"):
        if who != key:
            continue
        try:
            n = int(value.rstrip("%"))
        except ValueError:
            continue
        if MIN_CAP <= n <= MAX_CAP and (not found or n < found):
            found = n
    return found


def credits(key: str) -> str:
    """How the account spends its credits: ``on`` (in its place, the default),
    ``first``, ``last`` or ``off`` (magpie ``CodexCreditsMode``)."""
    said = {value for who, value in _pairs("credits") if who == key}
    for mode in (CREDITS_OFF, CREDITS_LAST, CREDITS_FIRST):
        if mode in said:
            return mode
    return CREDITS_ON


def weight(key: str) -> int:
    """The account's weight under By weight, 1 when none is set."""
    best = 1
    for who, value in _pairs("weights"):
        if who == key:
            try:
                best = max(best, int(value))
            except ValueError:
                continue
    return best


def access_only(key: str) -> bool:
    """The account is kept access token only (magpie ``savedLogin.AccessOnly``)."""
    return bool(key) and key in _lines("access_only")


def access_only_keys() -> list[str]:
    return _lines("access_only")


def set_access_only(keys: list[str]) -> None:
    from ..kept_picks import keep as keep_picks
    keep_picks("codex", {"access_only": "\n".join(dict.fromkeys(k for k in keys if k))})


def set_keep(value: str) -> None:
    from ..kept_picks import keep as keep_picks
    keep_picks("codex", {"keep": value})
