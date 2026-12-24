import { HttpError } from "@/lib/net/fetch-client";
import { isMacPlatform } from "@/lib/shortcut-keys";

type Text = (en: string, zh: string) => string;

/** Why text could not be written into another program, or is on the clipboard instead: for the dictation box
 *  and the toolbar for selected text. The reasons are those of the Worker's /api/dictation/insert. */
export function insertReason(reason: string, text: Text): string {
  const paste = isMacPlatform() ? "⌘V" : "Ctrl+V";
  const copied = text(`Copied. Press ${paste} to paste.`, `已复制，按 ${paste} 粘贴。`);
  switch (reason) {
    case "copied":
    case "unsupported":
      return copied;
    case "password":
      return text("This is a password field. Nothing is typed there.", "这是密码框，不会在这里输入。");
    case "elevated":
      return text("This program runs as administrator. Nothing can be typed there.", "这个程序以管理员身份运行，无法在这里输入。");
    case "no-selection":
      return text("Select or copy some text first.", "请先选中或复制一段文字。");
    case "too-long":
      return text("The text is longer than 20,000 characters.", "这段文字超过 20,000 个字符。");
    case "selection-changed":
      return `${text("The selection changed.", "选中的内容变了。")} ${copied}`;
    case "not-pasted":
      return `${text("This program did not take the text.", "这个程序没有接收文字。")} ${copied}`;
    case "no-access":
      return `${copied} ${text(
        "To have it written for you, allow OpenProgram in System Settings → Privacy & Security → Accessibility.",
        "要自动写入，请在 系统设置 → 隐私与安全性 → 辅助功能 里允许 OpenProgram。",
      )}`;
    case "no-window":
      return `${text("The program is no longer there.", "原来的程序已经不在了。")} ${copied}`;
    case "keys-held":
      return `${text("The keys of the shortcut were still held down.", "快捷键一直没有松开。")} ${copied}`;
    case "blocked":
      return `${text("The system did not let the text through.", "系统没有放行这段输入。")} ${copied}`;
    case "written":
      return text("The rest was written.", "其余文字已写入。");
    default:
      return `${text("Nothing takes text here.", "这里不能输入文字。")} ${copied}`;
  }
}

/** Why the model gave no text: the Worker's sentence is English, its code says it in Chinese. */
export function modelFailure(error: unknown, text: Text): string {
  const reason = error instanceof Error ? error.message : String(error);
  if (error instanceof TypeError) return text("OpenProgram's Worker does not answer.", "OpenProgram 的后台没有响应。");
  const chinese: Record<string, string> = {
    no_model: "还没有用过任何模型。请先在 OpenProgram 里发一条消息，再试一次。",
    cut_off: "模型达到输出上限，文字没有写完，因此没有替换。请选中较短的文字。",
    no_text: "模型没有给出文字。",
    empty: "没有文字或修改要求。",
  };
  return text(reason, (error instanceof HttpError && error.code ? chinese[error.code] : undefined) ?? reason);
}
