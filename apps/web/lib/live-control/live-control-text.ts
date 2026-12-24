/** What the user is told when Live Control cannot start, is not sent a step, or is refused by the server. */
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { HttpError } from "@/lib/net/fetch-client";
import { isMacPlatform } from "@/lib/shortcut-keys";
import { microphoneErrorText } from "@/lib/voice/microphone-error";
import type { LiveControlConfirmation, LiveControlNotice } from "./live-control-application";

const REFUSALS: Record<string, [en: string, zh: string]> = {
  screen_held: [
    "The screen is locked, or Windows asks for permission in a prompt no program can read or operate. Unlock it or answer the prompt, then try again.",
    "屏幕已锁定，或者 Windows 正在显示权限确认窗口，任何程序都无法读取或操作它。请先解锁或答复该窗口，再试一次。",
  ],
  no_model: [
    "Live Control needs a model that reads pictures. Connect one in Settings → Model services.",
    "实时控制需要能识别图片的模型，请在 设置 → 模型服务 里连接一个。",
  ],
  input_monitor_unavailable: [
    "OpenProgram cannot detect the mouse and keyboard here, so it could not stop when you take over. Restart OpenProgram, then try again.",
    "OpenProgram 无法检测鼠标和键盘输入，因此无法在你接管时停下。请重启 OpenProgram 后再试。",
  ],
  screen_unreadable: [
    "The screen could not be read. Give the instruction again; if it fails again, restart OpenProgram.",
    "无法读取屏幕。请重新下达指令；如果仍然失败，请重启 OpenProgram。",
  ],
  no_frame_available: [
    "The screen could not be read. Give the instruction again; if it fails again, restart OpenProgram.",
    "无法读取屏幕。请重新下达指令；如果仍然失败，请重启 OpenProgram。",
  ],
  unsupported: [
    "Live Control needs macOS, or Windows 10 version 2004 or later.",
    "实时控制需要 macOS，或者 Windows 10 2004 及以上版本。",
  ],
};

/** The sentence for a code of the server, or "" for one without its own sentence. */
export function liveControlRefusal(code: string | null | undefined): string {
  const known = code && Object.hasOwn(REFUSALS, code) ? REFUSALS[code] : undefined;
  return known ? translateText(...known) : "";
}

/** A failed request or device as text; `fallback` when it says nothing about itself. */
export function liveControlErrorText(error: unknown, fallback: string): string {
  if (typeof DOMException !== "undefined" && error instanceof DOMException) return microphoneErrorText(error, translateText);
  if (error instanceof HttpError) {
    if (error.status === 404 && error.body?.includes("live_control_not_enabled")) {
      return translateText("Live Control is turned off. Turn it on in Applications.", "实时控制已停用，请在 应用 里启用。");
    }
    const refusal = liveControlRefusal(error.code);
    if (refusal) return refusal;
  }
  return errorDetailText(error, fallback);
}

/** What ended the live voice connection (duplex-audio.ts), or a message of the service at its other end. */
export function liveVoiceErrorText(reason: string): string {
  if (reason === "Realtime voice connection error.") {
    return translateText("The live voice connection ended. Press the microphone to connect again; typing works as before.",
      "实时语音连接已断开。按麦克风可重新连接，输入文字不受影响。");
  }
  if (/\b(device|microphone)\b/i.test(reason)) {
    return translateText("The microphone was disconnected. Connect one, then press the microphone again.",
      "麦克风已断开。请接上麦克风，再按一次麦克风按钮。");
  }
  return reason;
}

/** Why one step needs the user's answer. */
export function liveControlQuestion(prompt: Pick<LiveControlConfirmation, "code" | "detail" | "reason">): string {
  const detail = prompt.detail ?? "";
  switch (prompt.code) {
    case "button":
      return translateText(`Press “${detail}”?`, `要点击“${detail}”吗？`);
    case "keys":
      return translateText(`Press ${detail}? It can close, delete or send something.`, `要按下 ${detail} 吗？它可能会关闭、删除或发送内容。`);
    case "clipboard":
      return translateText("Paste what is on the clipboard?", "要粘贴剪贴板中的内容吗？");
    case "drag":
      return translateText("Drag this to another place?", "要把它拖到另一个位置吗？");
    case "held":
      return translateText("Do this step while a key or mouse button is held?", "要在按住按键或鼠标键的同时执行这一步吗？");
    case "risk":
      return translateText("This step may not be reversible. Do it?", "这一步可能无法撤销，要执行吗？");
    default:
      return prompt.reason || translateText("Confirm sensitive desktop action", "确认高危桌面操作");
  }
}

/** The key or the mouse button a session held, as the server names it. */
function heldInputName(name: string): string {
  switch (name) {
    case "mouse":
      return translateText("the mouse button", "鼠标键");
    case "ctrl":
      return "Ctrl";
    case "shift":
      return "Shift";
    case "opt":
      return isMacPlatform() ? "Option" : "Alt";
    case "cmd":
      return isMacPlatform() ? "Command" : translateText("the Windows key", "Windows 键");
    default:
      return name;
  }
}

/** A step that was not sent, or input that ended by itself, and what the user can do about it. */
export function liveControlNoticeText(notice: LiveControlNotice): string {
  const app = notice.app || translateText("This program", "该程序");
  switch (notice.code) {
    case "elevated":
      return translateText(
        `${app} runs as administrator. Windows lets no other program operate it, so this step is yours. While it is in front, stop Live Control with this bar: Windows does not pass on Esc.`,
        `${app} 以管理员身份运行，Windows 不允许其他程序操作它，这一步请自己完成。它在最前面时请用控制条停止实时控制，因为 Windows 不会传递 Esc 按键。`,
      );
    case "protected":
      return translateText(
        `${app} is protected. Password managers and security windows are hidden from the model and never operated.`,
        `${app} 受保护：密码管理器和安全窗口不会展示给模型，也不会被操作。`,
      );
    case "password":
      return translateText("A password field has the keyboard. Type the password yourself.", "输入焦点在密码框中，请自己输入密码。");
    case "covered":
      return translateText("OpenProgram lies over the place to click. Drag it aside, then ask again.", "OpenProgram 挡住了要点击的位置，请把它拖开后重新下达指令。");
    case "own_page":
      return translateText(
        "OpenProgram’s own page has the keyboard, and Live Control does not operate it. Click the window to work in, then ask again.",
        "输入焦点在 OpenProgram 自己的页面中，实时控制不会操作它。请先点击要操作的窗口，再重新下达指令。",
      );
    case "hold_ended": {
      const held = notice.app.split(", ").map(heldInputName).join(translateText(" and ", "、"));
      return translateText(
        `Released: ${held}. It had been held for too long.`,
        `已释放：${held}。按住的时间过长。`,
      );
    }
    case "no_input_monitor":
      return translateText(
        "OpenProgram cannot detect your keyboard and mouse, so Esc does not stop Live Control and it cannot ask you. Restart OpenProgram, or stop with the button of this bar.",
        "OpenProgram 无法检测你的键盘和鼠标，因此按 Esc 不能停止实时控制，也无法向你确认。请重启 OpenProgram，或用控制条上的按钮停止。",
      );
    case "held":
      return liveControlRefusal("screen_held");
    case "not_allowed":
      return translateText(
        `${app} was not operated: you or a permission rule did not allow it.`,
        `没有操作 ${app}：你或权限规则不允许。`,
      );
    default:
      return translateText("A step was not sent.", "有一步操作没有发送。");
  }
}
