/** Why a message did not reach its chat app, in words; `kind` is the
 *  `error_kind` of `delivery/_transport.py` and `_outbox.py`. */
export function deliveryFailureReason(
  kind: string, text: (english: string, chinese: string) => string,
): string {
  switch (kind) {
    case "auth": return text("the platform refused the bot's sign-in", "平台拒绝了 bot 的登录");
    case "bad_target": return text("the chat no longer exists or is closed to the bot", "聊天已不存在，或 bot 无权发送");
    case "network": return text("the connection broke while sending", "发送途中连接中断");
    case "expired": return text("the platform could not be reached for a day", "超过一天连不上平台");
    default: return kind;
  }
}
