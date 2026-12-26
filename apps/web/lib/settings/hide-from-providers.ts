import { showToast } from "@/lib/format-utils/toast";
import { changeRedaction, redactionError } from "./request-redaction";

/** Send providers a placeholder for `selected` from the next request on, as
 *  an entry of the user's own in Settings; the notice takes it back. */
export async function hideFromProviders(selected: string, text: (en: string, zh: string) => string) {
  try {
    const { added, enabled } = await changeRedaction("own", { kind: "value", text: selected, name: text("Selected in a chat", "在对话中选取") });
    const link = { label: text("Settings", "设置"), href: "/settings/providers?show=behavior#request-redaction" };
    showToast(enabled
      ? text("Providers get a placeholder for this text from the next request on.", "从下一个请求起，服务商收到的是这段文字的占位符。")
      : text("Saved, but Redact secrets in requests is off: nothing is hidden.", "已保存，但“隐去请求里的密钥”已关闭，不会隐去任何内容。"), {
      tone: enabled ? "info" : "warn",
      duration: 8000,
      ...(added ? { action: { label: text("Undo", "撤销"), run: () => {
        void changeRedaction(`own/${added}`, undefined, "DELETE").catch((error) => showToast(redactionError(error, text), { tone: "error" }));
      } } } : { link }),
      ...(enabled ? {} : { link }),
    });
  } catch (error) {
    showToast(redactionError(error, text), { tone: "error" });
  }
}
