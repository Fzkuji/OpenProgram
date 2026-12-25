/**
 * Slash-command catalogue used by the Composer.
 *
 * Each command has a `run` that gets the rest of the input string plus
 * a context object the Composer wires up. Adding a new command means
 * adding an entry here — no Composer changes needed.
 */

import { translateText } from "@/lib/i18n";
import { setHidePersonal, setSimpleView } from "@/lib/interface-view/save";
import { interfaceView } from "@/lib/interface-view/store";
import { showToast } from "@/lib/format-utils/toast";
import { openRewindPicker } from "@/lib/chat/rewind/rewind-actions";
import { openProjectCommands } from "@/components/project-commands/open-commands";
import { openFolderReview } from "@/lib/projects/open-folder-review";
import { navigate } from "@/lib/nav/navigate";
import { askToContinue } from "@/lib/own-computers/own-computers-state";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { exportConversation, type ExportFormat } from "@/lib/chat/export-conversation";
import { setSideQuestionsOpen } from "@/lib/chat/side-question-state";

export interface SlashContext {
  sessionId: string | null;
  /** Raw socket write; false when the socket did not take the frame. */
  send: (payload: unknown) => boolean;
  /** Send `text` as a chat turn through the composer's normal send path
   *  (optimistic bubble, the chat's permission mode and Agent). During a
   *  run, while a request waits or while disconnected it is queued for
   *  the next turn. */
  sendChat: (text: string) => boolean;
  /** Send `text` as a backend-run command (/goal, /rename …) of this
   *  composer's conversation. When idle it is that conversation's message:
   *  a draft's first one carries the draft's own id and settings, so the
   *  command runs in the draft and the tab becomes that conversation, and
   *  its bubble shows at once. During a run or a waiting request it goes
   *  at once beside the turn (the server runs it before reserving one). */
  sendCommand: (text: string) => boolean;
  /** This conversation has a turn running or a request waiting. */
  busy: boolean;
  newConversation: () => void;
  newPrivateConversation: () => void;
  /** Start a voice conversation with this chat, or end the one it has. */
  toggleVoice: () => void;
  /** Choose several models for this chat's next message, or give the choice up unless `keep`. */
  toggleCompare: (keep: boolean) => void;
  setInput: (value: string, focus?: boolean) => void;
  /** Show `text` as a transient system row in this conversation. */
  showLocalReply: (text: string) => void;
  /** 打开 /context 分类分解面板（token breakdown）。 */
  openContextPanel?: () => void;
}

export interface SlashCommand {
  name: string;
  args?: string;
  /** In the language of the page; a command of this file words it each time it is read. */
  description: string;
  /** Where the command comes from: "builtin" (also when absent), "skill",
   *  "plugin", "user", "project" — picks the menu's default icon. */
  source?: string;
  /** Changes the conversation's history, so it waits for an idle chat. */
  needsIdle?: boolean;
  /** While a turn runs the command does nothing and says nothing. */
  ignoredWhileBusy?: boolean;
  /** False when the command could not be carried out (the socket refused
   *  its frame); the draft then stays for a retry. */
  run: (rest: string, ctx: SlashContext) => boolean;
}

/** What a submit did with a slash command: ran it, ran it and wrote the box
 *  itself ("filled": that text stays), or recognised it but could not run it
 *  (the draft stays). `null`: the text names no command. */
export type SlashOutcome = "ran" | "filled" | "failed" | null;

/** Warn and keep the draft: a command that cannot run returns false, so the
 *  text stays in the box to fix (use-slash-menu.ts → "failed"). */
const refuse = (en: string, zh: string): false => {
  showToast(translateText(en, zh), { tone: "warn" });
  return false;
};

/** `[on|off]`, and without it the other way round. */
function switchTo(rest: string, name: string, now: boolean, set: (on: boolean) => Promise<void>): boolean {
  const word = rest.trim().toLowerCase();
  if (word && word !== "on" && word !== "off" && word !== "toggle") {
    return refuse(`Usage: ${name} [on|off]`, `用法：${name} [on|off]`);
  }
  void set(word === "on" || (word !== "off" && !now));
  return true;
}

const startFirst = () => refuse("Start a conversation first", "先开始一段对话再执行此命令");

/** The prompt of `/task [--clean|--inherit] [--async|--sync] [label]: prompt`,
 *  read as the server reads it (runtime/conversation/turn_admission/chat_input.py): flags first,
 *  then the text after the first `:`, or all of it when there is none. */
export function taskPrompt(rest: string): string {
  let text = rest.trim();
  for (;;) {
    const flag = /^--(clean|inherit|async|sync)(?=$|\s|:)/i.exec(text);
    if (!flag) break;
    text = text.slice(flag[0].length).trimStart();
  }
  const colon = text.indexOf(":");
  return (colon >= 0 ? text.slice(colon + 1) : text).trim();
}

export const SLASH_COMMANDS: SlashCommand[] = [
  {
    name: "/compact",
    args: "[keep_recent_tokens]",
    get description() {
      return translateText("Summarise older history; keep recent N tokens verbatim (default: window-adaptive)",
        "总结较早的历史；最近 N 个 Token 原样保留（默认按窗口自适应）");
    },
    needsIdle: true,
    run(rest, { sessionId, send }) {
      if (!sessionId) return startFirst();
      const n = parseInt(rest.trim(), 10);
      return send({
        action: "compact",
        session_id: sessionId,
        ...(Number.isFinite(n) && n > 0 ? { keep_recent_tokens: n } : {}),
      });
    },
  },
  {
    // The shared registry's /keybindings (runtime/commands/keybindings.py)
    // shows and edits the file in text; here it opens the Settings page.
    name: "/keybindings",
    get description() { return translateText("Show or change keyboard shortcuts (Settings → Keyboard shortcuts)", "查看或更改快捷键（设置 → 快捷键）"); },
    run() {
      navigate("/settings/keyboard");
      return true;
    },
  },
  // The shared registry has both too (runtime/commands/interface_view.py);
  // here they change this window at once and write nothing in the conversation.
  {
    name: "/simple-view",
    args: "[on|off]",
    get description() {
      return translateText("Tell steps in ordinary words and leave out branches, diffs, tool details and terminals",
        "用日常用语说明步骤，不显示分支、差异、工具详情和终端");
    },
    run: (rest) => switchTo(rest, "/simple-view", interfaceView().simple, setSimpleView),
  },
  {
    name: "/hide-personal",
    args: "[on|off]",
    get description() {
      return translateText("Cover your name, e-mail addresses, account labels and computer names on screen",
        "在屏幕上遮住你的姓名、邮箱地址、账号名称和电脑名称");
    },
    run: (rest) => switchTo(rest, "/hide-personal", interfaceView().hidePersonal, setHidePersonal),
  },
  {
    name: "/context",
    get description() {
      return translateText("Show this conversation's input-token breakdown (messages / system / tools / per-tool)",
        "显示此对话的输入 Token 构成（消息、系统、工具、各工具）");
    },
    run(_rest, { openContextPanel }) {
      openContextPanel?.();
      return true;
    },
  },
  {
    name: "/share",
    get description() { return translateText("Share this conversation by a link this computer serves", "通过这台电脑提供的链接分享此对话"); },
    run(_rest, { sessionId }) {
      if (!sessionId) return startFirst();
      openShareDialog({ kind: "conversation", sessionId });
      return true;
    },
  },
  {
    name: "/continue-on",
    get description() { return translateText("Continue this conversation on another of your computers, with its project", "在你的另一台电脑上继续此对话及其项目"); },
    run(_rest, { sessionId }) {
      if (!sessionId) return startFirst();
      askToContinue(sessionId);
      return true;
    },
  },
  {
    name: "/computers",
    get description() { return translateText("Keep the setup the same on your paired computers (Settings → Devices)", "让已配对的电脑使用相同配置（设置 → 设备）"); },
    run() {
      navigate("/settings/machines");
      return true;
    },
  },
  {
    name: "/export",
    args: "[md|html|pdf]",
    get description() {
      return translateText("Save this conversation as a file: Markdown (default), HTML or PDF",
        "将此对话保存为文件：Markdown（默认）、HTML 或 PDF");
    },
    run(rest, { sessionId }) {
      const format = rest.trim().toLowerCase() || "md";
      if (!sessionId) return startFirst();
      if (!["md", "html", "pdf"].includes(format)) return refuse("Usage: /export [md|html|pdf]", "用法：/export [md|html|pdf]");
      exportConversation(sessionId, format as ExportFormat);
      return true;
    },
  },
  {
    name: "/clear",
    get description() { return translateText('Start a fresh conversation (equivalent to "New chat")', "开始新对话（等同于“新对话”）"); },
    run(_rest, { newConversation }) {
      newConversation();
      return true;
    },
  },
  {
    name: "/new",
    get description() { return translateText("Alias of /clear: open a brand-new conversation", "/clear 的别名：打开一个全新对话"); },
    run(_rest, { newConversation }) {
      newConversation();
      return true;
    },
  },
  {
    name: "/private",
    get description() {
      return translateText("Open a private chat: not in the list, search, memory or exports, and deleted when it is closed",
        "打开私密对话：不进入对话列表、搜索、记忆和导出，关闭后删除");
    },
    run(_rest, { newPrivateConversation }) {
      newPrivateConversation();
      return true;
    },
  },
  {
    name: "/branch",
    args: "[name]",
    get description() {
      return translateText("Name the current branch of this conversation; without a name the model suggests one",
        "为此对话的当前分支命名；不写名称时由模型拟定");
    },
    run(rest, { sessionId, send }) {
      if (!sessionId) return startFirst();
      // A branch in this DAG IS a named leaf — there is no separate
      // "create" step, a fork happens when a turn is written off a
      // non-tip node. So naming the active head is what "/branch" means;
      // both handlers resolve head_msg_id from the session's head.
      const name = rest.trim();
      return send(
        name
          ? { action: "rename_branch", session_id: sessionId, name }
          : { action: "auto_name_branch", session_id: sessionId },
      );
    },
  },
  {
    name: "/skill",
    args: "<name>",
    get description() { return translateText("Run a registered skill by name", "按名称运行已注册的 Skill"); },
    run(rest, { sendChat }) {
      const name = rest.trim();
      if (!name) return refuse("Name a skill: /skill <name>", "请写上技能名称：/skill <名称>");
      return sendChat(`/skill ${name}`);
    },
  },
  {
    name: "/memory",
    get description() { return translateText("Open the memory page in a new tab", "在新标签页打开记忆页面"); },
    run() {
      window.open("/memory", "_blank");
      return true;
    },
  },
  {
    name: "/task",
    args: "[--clean] [--async] [label]: <prompt>",
    get description() {
      return translateText("Run another agent in this session as a new branch. Default inherits this conversation; --clean starts at a new root. Add --async to spawn a background job.",
        "在此对话的新分支中运行另一个 Agent。默认继承此对话；--clean 从新的根开始；--async 放到后台运行。");
    },
    run(rest, { sendChat }) {
      if (!taskPrompt(rest)) {
        return refuse("Write what the task should do: /task [label]: <prompt>", "请写上任务内容：/task [标签]: <内容>");
      }
      return sendChat("/task " + rest.trim());
    },
  },
  {
    name: "/compare",
    args: "[message]",
    get description() {
      return translateText("Send the next message to two to four models and go on from the reply you choose",
        "把下一条消息发给两到四个模型，从你选择的回复继续");
    },
    run(rest, { toggleCompare, setInput }) {
      toggleCompare(Boolean(rest.trim()));
      if (rest.trim()) setInput(rest.trim());
      return true;
    },
  },
  {
    // Runs beside a turn, so it neither waits for an idle chat nor is sent.
    name: "/btw",
    args: "[question]",
    get description() {
      return translateText("Ask a side question: answered beside the running task and kept out of the conversation",
        "旁支提问：在运行中的任务旁边回答，不写入对话");
    },
    run(rest, { sessionId }) {
      if (!sessionId) return startFirst();
      setSideQuestionsOpen(sessionId, true);
      if (rest.trim()) void import("@/lib/chat/side-question").then((m) => m.askSideQuestion(sessionId, rest));
      return true;
    },
  },
  {
    name: "/voice",
    get description() {
      return translateText("Start or end a voice conversation: what you say is sent when you pause, and replies are read aloud",
        "开始或结束语音对话：说完停顿即发送，回复会读给你听");
    },
    run(_rest, { toggleVoice }) {
      toggleVoice();
      return true;
    },
  },
  {
    name: "/merge",
    args: "<sid|sid:head> [...]: <message>",
    get description() {
      return translateText("Merge N peer branches into a reply on this session. Same-session: 'sid:head_id'. Mark base with '*' prefix.",
        "把多个同级分支合并为此对话的一条回复。同一对话的格式为 sid:head_id；用 * 前缀标记基准。");
    },
    run(rest, { sendChat }) {
      return sendChat("/merge " + rest);
    },
  },
  {
    name: "/help",
    get description() { return translateText("Open the command list (built-ins, plugin commands, skills)", "打开命令列表（内置命令、插件命令、Skill）"); },
    run(_rest, { setInput }) {
      // Just opens the slash menu — the filtered list IS the help.
      setInput("/", true);
      return true;
    },
  },
  {
    name: "/sandbox",
    get description() { return translateText("Toggle system sandbox: restrict bash to cwd writes only", "切换系统沙箱：bash 只能写入当前目录"); },
    run(_rest, { send }) {
      return send({ action: "sandbox" });
    },
  },
  {
    name: "/rewind",
    get description() { return translateText("Go back to an earlier message: pick it from a list", "回到较早的消息：从列表中选择"); },
    ignoredWhileBusy: true,
    run(rest, { sessionId }) {
      if (!sessionId) return startFirst();
      if (rest.trim()) {
        return refuse("/rewind takes no arguments. Send it alone and pick a message.", "/rewind 不带参数，直接发送后选择消息。");
      }
      void openRewindPicker(sessionId);
      return true;
    },
  },
  {
    name: "/run",
    args: "[command]",
    get description() {
      return translateText("Run a command of this project, or choose one: start, test, build, prepare the folder",
        "运行此项目的命令，或从中选择：启动、测试、构建、准备文件夹");
    },
    run(rest) {
      return openProjectCommands(rest.trim()) || refuse("Open a chat first", "请先打开一个对话");
    },
  },
  {
    name: "/trust",
    get description() {
      return translateText("Review the files of this folder that instruct the agent or run programs",
        "检查此文件夹中指示 Agent 或运行程序的文件");
    },
    run(_rest, { sessionId }) {
      return openFolderReview(sessionId) || refuse("Open a chat first", "请先打开一个对话");
    },
  },
  {
    name: "/doctor",
    get description() {
      return translateText("Run health checks: python, node, skills, plugins, providers, mcp, cache",
        "运行健康检查：Python、Node、Skill、插件、Provider、MCP、缓存");
    },
    // A local check: the report is shown here, never sent to the model.
    run(_rest, { sessionId, showLocalReply }) {
      (async () => {
        try {
          const r = await fetch("/api/doctor");
          const data = await r.json() as {
            results: Array<{ ok: boolean; label: string; detail: string }>;
            all_ok: boolean;
          };
          const lines = data.results.map(
            (x) => `${x.ok ? "✓" : "✗"} ${x.label} - ${x.detail}`,
          );
          const text =
            translateText("Doctor report", "Doctor 检查报告") + "\n\n" + lines.join("\n") +
            (data.all_ok
              ? "\n\n" + translateText("All checks passed.", "所有检查通过。")
              : "\n\n" + translateText("Some checks failed.", "部分检查失败。"));
          if (sessionId) showLocalReply(text);
          else showToast(text, { tone: "info" });
        } catch (e) {
          showToast(translateText("Doctor check failed: ", "Doctor 检查失败：") + String(e), { tone: "error" });
        }
      })();
      return true;
    },
  },
];
