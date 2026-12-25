"""What a person reads of a failed reply: one sentence, in English and Chinese.

The only place that words a failure. It reads the values a failed reply keeps
(``models/providers/failures/errors.py``) when its row is read and when its
error frame is sent; the sentence is not stored.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

#: By cause, else by reason. An ``invalid`` or ``unknown`` failure has none: its own text is the best there is.
_SAID: dict[str, tuple[str, str]] = {
    "invalid_key": ("The API key or the sign-in was rejected. Check it in Settings → Model Services.",
                    "API 密钥或登录被拒绝。请在“设置 → 模型服务”中检查。"),
    "not_available": ("This model is not part of your plan, or not offered in your region.",
                      "你的套餐不包含这个模型，或你所在的地区不提供它。"),
    "quota_exhausted": ("The usage limit or the credit of this account is used up.", "这个账号的用量或余额已用完。"),
    "unreachable": ("The model's server could not be reached. Check the network, then try again.",
                    "无法连接模型服务。请检查网络后重试。"),
    "auth": ("The sign-in was refused or has expired. Sign in again.", "登录被拒绝或已过期。请重新登录。"),
    "authz": ("Not authorized. Check your plan and your access to this model.", "无权限。请检查套餐和这个模型的访问权限。"),
    "blocked": ("The provider's network refused the address you connect from. Switch your proxy node or turn off the VPN, "
                "then try again.", "模型服务的网络拒绝了你当前的出口地址。请更换代理节点或关闭 VPN 后重试。"),
    "context": ("This conversation is too long. Compact it or start a new chat.", "对话太长。请压缩或新开对话。"),
    "policy": ("The provider blocked this request (content policy).", "提供商按内容政策拦截了此请求。"),
    "provider": ("Temporary provider error. Try again.", "提供商临时错误，请重试。"),
    "transport": ("Temporary network error. Try again.", "网络临时错误，请重试。"),
    "timeout": ("The request timed out. Try again.", "请求超时，请重试。"),
    "rate_limit": ("Rate limited. Try again shortly.", "请求过于频繁，请稍后重试。"),
}
#: What :func:`headline` reads of a stored reply, in its order.
_KEPT = ("error_reason", "error_cause", "error_retry_after_s", "error_detail")
#: Of a failed reply without a headline. ``scripts/generators/wire_types.py`` writes it for the phone App.
UNSAID = ("This reply could not be completed.", "本次回复未能完成。")

#: A provider names the tool and the place in its schema only in the text of its refusal.
_REJECTED_TOOL = re.compile(
    r"""Invalid schema for function\s+['"]([^'"]+)['"].*?At schema path\s+(?:/properties/(?=[^/,.;]+,))?([^,.;]+),""",
    re.IGNORECASE | re.DOTALL)


def headline(reason: Optional[str], cause: Any = None, retry_after_s: Any = None,
             detail: Any = None) -> Optional[tuple[str, str]]:
    """What happened, in English and Chinese; None where only the failure's own text (``detail``) says it."""
    if rejected := _REJECTED_TOOL.search(str(detail or "")):
        tool, field = rejected.groups()
        return (f"The model rejected the definition of {tool}’s {field} parameter before it could reply.",
                f"模型未能开始回复，因为 {tool} 工具的参数 {field} 定义无效。")
    cause = cause if isinstance(cause, dict) else {}
    if cause.get("message"):
        return cause["message"], cause.get("message_zh") or cause["message"]
    if said := _SAID.get(cause.get("cause") or ""):
        return said
    if reason == "rate_limit" and isinstance(retry_after_s, (int, float)) and retry_after_s > 0:
        seconds = -int(-retry_after_s // 1)
        return f"Rate limited. Try again in {seconds}s.", f"请求过于频繁，请在 {seconds} 秒后重试。"
    return _SAID.get(reason or "")


def headline_fields(reply: Mapping[str, Any]) -> dict[str, str]:
    """:func:`headline` of what a stored reply keeps, as an error frame carries it."""
    said = headline(*map(reply.get, _KEPT))
    return {"error_headline": said[0], "error_headline_zh": said[1]} if said else {}


def words_of(reply: Mapping[str, Any], text: Any) -> tuple[Any, Any]:
    """What one line shows of a reply, for a reader of English and of Chinese: its ``text``, or why it failed.

    ``reply`` is a message row, or the attributes of a node with its ``status``.
    The text of a failed reply is the raw error, which is shown only as its details.
    """
    if reply.get("status") not in ("error", "failed") and reply.get("type") != "error":
        return text, text
    kept = {**reply, "error_detail": reply.get("error_detail") or text}
    return headline(*map(kept.get, _KEPT)) or UNSAID


__all__ = ["UNSAID", "headline", "headline_fields", "words_of"]
