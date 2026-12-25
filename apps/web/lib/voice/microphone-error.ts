import { isMacPlatform, isWindowsPlatform } from "../shortcut-keys.ts";

/** Whether the page runs in the desktop App, whose microphone permission is the system's alone. */
function inApp(): boolean {
  return Boolean((globalThis as { window?: { openprogramDesktop?: unknown } }).window?.openprogramDesktop);
}

/** Why the microphone did not open, and what to do about it. */
export function microphoneErrorText(error: unknown, text: (en: string, zh: string) => string): string {
  switch (error instanceof DOMException ? error.name : "") {
    // The browser hides the microphone from this page (recorder.ts).
    case "SecurityError":
      return text("A browser gives the microphone only to a page with a secure address (https). On the computer, switch on Anywhere in Settings → Devices and open its link here.",
        "浏览器只允许安全地址（https）的页面使用麦克风。请在电脑的 设置 → 设备 里开启“任何地方”，再从这里打开它给出的链接。");
    case "NotFoundError":
    case "OverconstrainedError":
      return text("No microphone was found. Connect one and try again.", "没有找到麦克风，请接上后再试。");
    case "NotReadableError":
    case "AbortError":
      return text("The microphone could not be opened. Another program may be using it, or it was just disconnected.",
        "麦克风无法打开，可能正被其他程序占用，或者刚刚断开。");
    case "NotAllowedError":
      break;
    default:
      return text(`Could not open the microphone: ${String(error)}`, `无法打开麦克风：${String(error)}`);
  }
  if (!inApp()) {
    return text("This page may not use the microphone. Allow it in the browser's permissions for this site, and allow the browser in the system's microphone settings.",
      "这个页面没有麦克风权限。请在浏览器的网站权限里允许麦克风，并在系统的麦克风设置里允许这个浏览器。");
  }
  if (isWindowsPlatform()) {
    return text("Microphone access is off. In Settings → Privacy & security → Microphone, let desktop apps access your microphone.",
      "麦克风权限被关闭。请在 设置 → 隐私和安全性 → 麦克风 里允许桌面应用访问麦克风。");
  }
  return isMacPlatform()
    ? text("Microphone access is off. Allow OpenProgram in System Settings → Privacy & Security → Microphone.",
      "麦克风权限被关闭。请在 系统设置 → 隐私与安全性 → 麦克风 里允许 OpenProgram。")
    : text("The system refused the microphone. Check that the sound settings show one that is not muted.",
      "系统拒绝了麦克风。请在声音设置里确认有可用且未静音的麦克风。");
}
