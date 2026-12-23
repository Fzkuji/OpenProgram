import { isWindowsPlatform } from "../shortcut-keys.ts";

/** Why the microphone did not open, and where its permission is set. */
export function microphoneErrorText(error: unknown, text: (en: string, zh: string) => string): string {
  if (!(error instanceof DOMException && error.name === "NotAllowedError")) {
    return text(`Could not open the microphone: ${String(error)}`, `无法打开麦克风：${String(error)}`);
  }
  return isWindowsPlatform()
    ? text("Microphone access is off. In Settings → Privacy & security → Microphone, let desktop apps access your microphone.",
      "麦克风权限被关闭。请在 设置 → 隐私和安全性 → 麦克风 里允许桌面应用访问麦克风。")
    : text("Microphone access is off. Allow OpenProgram in System Settings → Privacy → Microphone.",
      "麦克风权限被关闭。请在 系统设置 → 隐私与安全性 → 麦克风 里允许 OpenProgram。");
}
