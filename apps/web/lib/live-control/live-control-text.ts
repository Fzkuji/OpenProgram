/** What the user is told when Live Control cannot start, is not sent a step, or is refused by the server. */
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { HttpError } from "@/lib/net/fetch-client";
import { isMacPlatform } from "@/lib/shortcut-keys";
import { microphoneErrorText } from "@/lib/voice/microphone-error";
import { VOICE_ENDED } from "./duplex-audio";
import type { LiveControlJob, LiveControlNotice, LiveControlSnapshot } from "./live-control-application";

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
    "OpenProgram cannot detect the mouse and keyboard here, so it could not wait while you use them. Restart OpenProgram, then try again.",
    "OpenProgram 无法检测鼠标和键盘输入，因此无法在你使用时等待。请重启 OpenProgram 后再试。",
  ],
  guide_needs_voice: [
    "Guide mode answers by live voice, which is not connected. Turn the microphone on, or switch to background control.",
    "引导模式用实时语音回答，但现在没有连接。请打开麦克风，或者换成后台控制。",
  ],
  unsupported: [
    "Live Control needs macOS, or Windows 10 version 2004 or later.",
    "实时控制需要 macOS，或者 Windows 10 2004 及以上版本。",
  ],
  not_finished: [
    "The task ended before it was done. Give the instruction again, or name the next step.",
    "任务没有完成就结束了。请重新下达指令，或说明下一步要做什么。",
  ],
};

/** Ends the user did not ask for. Their own stop needs no message. */
const ENDS: Record<string, [en: string, zh: string]> = {
  double_escape: ["Live Control ended: Esc was pressed twice.", "实时控制已结束：连按了两次 Esc。"],
  unwatched: [
    "Live Control ended: its bar had been without a connection to OpenProgram for over 20 seconds.",
    "实时控制已结束：控制条与 OpenProgram 后台断开超过 20 秒。",
  ],
};

/** Why the server ended the session, or "" when the user need not be told. */
export function liveControlEndText(reason: string | null | undefined): string {
  const known = reason && Object.hasOwn(ENDS, reason) ? ENDS[reason] : undefined;
  return known ? translateText(...known) : "";
}

/** The sentence for a code of the server, or "" for one without its own sentence. */
export function liveControlRefusal(code: string | null | undefined): string {
  const known = code && Object.hasOwn(REFUSALS, code) ? REFUSALS[code] : undefined;
  return known ? translateText(...known) : "";
}

/** Paused sessions accept typed instructions even while listening. */
export function liveControlPauseText(by: LiveControlSnapshot["paused_by"], talking = false): string {
  if (talking) {
    return by === "voice_command"
      ? translateText("You said stop. Say or type what to do next", "你说了停，说出或输入接下来要做的事")
      : translateText("Paused. Press Resume, say “continue” or type a new instruction", "已暂停，点继续、说「继续」或输入新指令");
  }
  switch (by) {
    case "user":
      return translateText("You pressed Pause. Press Resume or type a new instruction", "你点了暂停，点继续或直接输入新指令");
    case "voice_command":
      return translateText("You said stop. Say or type what to do next", "你说了停，说出或输入接下来要做的事");
    case "escape":
      return translateText("You pressed Esc. Press Resume or type a new instruction", "你按了 Esc，点继续或直接输入新指令");
    default:
      return translateText("Paused. Press Resume or type a new instruction", "已暂停，点继续或直接输入新指令");
  }
}

/** What the empty input box asks for: to speak only while the microphone is on. */
export function liveControlPlaceholder({ paused, micOn }: { paused: boolean; micOn: boolean }): string {
  if (paused) return translateText("Paused — click Resume or type a new instruction…", "已暂停，点「继续」或输入新指令…");
  return micOn
    ? translateText("Speak or type to steer live control…", "直接说话或输入指令，随时可打断或改向…")
    : translateText("Type an instruction, or click the mic to speak…", "输入指令，或点麦克风说话…");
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
  if (reason === VOICE_ENDED) {
    return translateText("The live voice connection ended. Press the microphone to connect again; typing works as before.",
      "实时语音连接已断开。按麦克风可重新连接，输入文字不受影响。");
  }
  if (/\b(device|microphone)\b/i.test(reason)) {
    return translateText("The microphone was disconnected. Connect one, then press the microphone again.",
      "麦克风已断开。请接上麦克风，再按一次麦克风按钮。");
  }
  return reason;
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

/** At most `length` characters of a text on one line. */
function short(text: string, length = 40): string {
  const line = text.replace(/\\[nrt]|\s+/g, " ").trim();
  return line.length > length ? `${line.slice(0, length).trimEnd()}…` : line;
}

function keyNames(chord: string): string {
  return chord.split("+").map((key) => {
    const name = heldInputName(key.toLowerCase());
    return name.charAt(0).toUpperCase() + name.slice(1).replace(/_/g, " ");
  }).join("+");
}

/** Opening a program, a file or a page, of whose address the name of the site is enough. */
function placeText(place: string): string {
  const name = short(/^https?:/.test(place) && URL.canParse(place) ? new URL(place).host : place);
  return name ? translateText(`Open ${name}`, `打开 ${name}`) : translateText("Open", "打开");
}

/** What a step on a page of the built-in browser did. */
function pageStepText(action: string, on: string, said: string, rest: string): string {
  switch (action) {
    case "open":
    case "go":
      return placeText(said);
    case "tabs":
      return translateText("Look at the open pages", "查看打开的网页");
    case "read":
    case "more":
      return translateText("Read the page", "阅读网页");
    case "find":
      return translateText(`Find “${short(said)}” on the page`, `在网页里查找「${short(said)}」`);
    case "back":
      return translateText("Go back a page", "返回上一页");
    case "forward":
      return translateText("Go forward a page", "前进一页");
    case "reload":
      return translateText("Reload the page", "重新加载网页");
    case "close":
      return translateText("Close the page", "关闭网页");
    default:
      return stepText(action, on, said, rest);
  }
}

/** What a step did, or "" for one without words of its own. The names are those of a quick step and of the tool `computer_use`. */
function stepText(verb: string, on: string, said: string, rest: string): string {
  switch (verb) {
    case "click":
      return translateText(on ? `Click “${on}”` : "Click", on ? `点击「${on}」` : "点击");
    case "double":
    case "double_click":
      return translateText(on ? `Double-click “${on}”` : "Double-click", on ? `双击「${on}」` : "双击");
    case "type":
    case "type_text":
    case "set_value":
    case "paste":
      return said ? translateText(`Type “${short(said)}”`, `输入「${short(said)}」`) : translateText("Type", "输入文字");
    case "press":
    case "press_key":
      return translateText(`Press ${keyNames(said || rest)}`, `按 ${keyNames(said || rest)}`);
    case "open":
    case "open_file":
    case "navigate":
    case "create_tab":
      return placeText(said || rest);
    case "move":
    case "hover":
      return translateText("Move the pointer", "移动鼠标");
    case "drag":
      return translateText("Drag", "拖动");
    case "scroll":
      return translateText("Scroll", "滚动");
    case "wait":
      return translateText("Wait a moment", "等待片刻");
    case "inspect":
      return translateText("Look closer", "放大查看");
    case "get_state":
    case "screenshot":
    case "find":
      return translateText("Look at the screen", "查看屏幕");
    case "annotate":
    case "overlay":
      return translateText("Draw on the screen", "在屏幕上标注");
    default:
      return "";
  }
}

/** A command line in plain words, or "" where it has none. */
function commandText(command: string, label = ""): string {
  const [verb = "", ...args] = command.trim().split(/\s+/);
  const name = verb.toLowerCase();
  const said = /"((?:[^"\\]|\\.)*)"/.exec(command)?.[1]?.replace(/\\(["\\])/g, "$1") ?? "";
  const on = short(label || said);
  return name === "page"
    ? pageStepText(args[0]?.toLowerCase() ?? "", on, said || (args[1] ?? ""), args.slice(1).join(" "))
    : stepText(name, on, said, args.join(" "));
}

/** A step in plain words. */
export function liveControlStepText(step: { command: string; ok?: boolean; count?: number; label?: string | null }): string {
  if (!step.command.trim()) return "";
  const words = commandText(step.command, step.label ?? "") || translateText("Operate the screen", "操作屏幕");
  const line = step.ok === false ? translateText(`Not done: ${words}`, `未执行：${words}`) : words;
  return step.count && step.count > 1 ? `${line} · ${translateText(`${step.count} steps`, `共 ${step.count} 步`)}` : line;
}

/** How a task stands. */
export function liveControlJobText({ status, doing, text }: Pick<LiveControlJob, "status" | "doing" | "text">): string {
  switch (status) {
    case "queued":
      return translateText("Starting on it…", "准备开始…");
    case "running":
      return commandText(doing) || translateText("Working on it…", "正在处理…");
    case "done":
      return translateText("Answered", "已回复");
    case "asking":
      return text || translateText("It has a question", "它有个问题");
    case "stopped":
      return translateText("Stopped", "已停止");
    default:
      return text ? translateText(`Not finished: ${text}`, `没有做完：${text}`) : translateText("Not finished", "没有做完");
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
      return translateText(
        "A password field has the keyboard, or a program keeps what is typed to itself. Type the password yourself, or leave that field, then ask again.",
        "输入焦点在密码框中，或者有程序开启了安全键盘输入。请自己输入密码，或离开该输入框，再重新下达指令。",
      );
    case "busy":
      return translateText("Another task is operating the screen. Ask again when it is done.", "另一个任务正在操作屏幕，请等它完成后重新下达指令。");
    case "user_active":
      return translateText("You are using the mouse or the keyboard. It goes on when you stop.", "你正在使用鼠标或键盘，停下后它会接着做。");
    case "covered":
      return translateText("The bar lies over the place to click. Drag it aside, then ask again.", "控制条挡住了要点击的位置，请把它拖开后重新下达指令。");
    case "hold_ended": {
      const held = notice.app.split(", ").map(heldInputName).join(translateText(" and ", "、"));
      return translateText(
        `Released: ${held}. It had been held for too long.`,
        `已释放：${held}。按住的时间过长。`,
      );
    }
    case "no_input_monitor":
      return translateText(
        "OpenProgram cannot detect your keyboard and mouse, so Esc does not stop Live Control. Restart OpenProgram, or stop with the button of this bar.",
        "OpenProgram 无法检测你的键盘和鼠标，因此按 Esc 不能停止实时控制。请重启 OpenProgram，或用控制条上的按钮停止。",
      );
    case "held":
      return liveControlRefusal("screen_held");
    case "not_allowed":
      return translateText(
        `${app} was not operated: a permission rule does not allow it.`,
        `没有操作 ${app}：权限规则不允许。`,
      );
    default:
      return translateText("A step was not sent.", "有一步操作没有发送。");
  }
}
