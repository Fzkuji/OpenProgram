/** What the page says about a send that ran nothing. The words are fixed:
 *  the Worker's own detail names scopes and other conversations. */
import { SEND_REFUSALS } from "../../net/ws/wire.generated.ts";

type SendRefusalCode = keyof typeof SEND_REFUSALS;

const ZH: Record<SendRefusalCode, string> = {
  forbidden: "消息未发送：你的访问权限不允许在这个对话中发送消息。",
  invalid_request: "消息未发送：Worker 无法读取这次请求。",
  machine_unreachable: "消息未发送：保存这个对话的电脑没有连接。",
  ui_verification_active: "消息未发送：OpenProgram 正在检查更新，检查结束后可以重新发送。",
  unknown_action: "消息未发送：这个 Worker 不接收消息。",
  worker_stopping: "消息未发送：OpenProgram 正在重启，重新连接后可以重新发送。",
};

export function isSendRefusal(code: unknown): code is SendRefusalCode {
  return typeof code === "string" && Object.hasOwn(SEND_REFUSALS, code);
}

/** Undefined for a code that is no refusal of a send. */
export function sendRefusalNotice(code: unknown, text: (...variants: string[]) => string): string | undefined {
  return isSendRefusal(code) ? text(SEND_REFUSALS[code].message, ZH[code]) : undefined;
}
