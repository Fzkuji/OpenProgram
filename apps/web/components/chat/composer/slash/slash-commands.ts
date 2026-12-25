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
    description:
      "Summarise older history; keep recent N tokens verbatim (default: window-adaptive)",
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
    description: "Show or change keyboard shortcuts (Settings → Keyboard shortcuts)",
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
    description: "Tell steps in ordinary words and leave out branches, diffs, tool details and terminals",
    run: (rest) => switchTo(rest, "/simple-view", interfaceView().simple, setSimpleView),
  },
  {
    name: "/hide-personal",
    args: "[on|off]",
    description: "Cover your name, e-mail addresses, account labels and computer names on screen",
    run: (rest) => switchTo(rest, "/hide-personal", interfaceView().hidePersonal, setHidePersonal),
  },
  {
    name: "/context",
    description:
      "Show this conversation's input-token breakdown (messages / system / tools / per-tool)",
    run(_rest, { openContextPanel }) {
      openContextPanel?.();
      return true;
    },
  },
  {
    name: "/share",
    description: "Share this conversation by a link this computer serves",
    run(_rest, { sessionId }) {
      if (!sessionId) return startFirst();
      openShareDialog({ kind: "conversation", sessionId });
      return true;
    },
  },
  {
    name: "/continue-on",
    description: "Continue this conversation on another of your computers, with its project",
    run(_rest, { sessionId }) {
      if (!sessionId) return startFirst();
      askToContinue(sessionId);
      return true;
    },
  },
  {
    name: "/computers",
    description: "Keep the setup the same on your paired computers (Settings → Devices)",
    run() {
      navigate("/settings/machines");
      return true;
    },
  },
  {
    name: "/export",
    args: "[md|html|pdf]",
    description: "Save this conversation as a file: Markdown (default), HTML or PDF",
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
    description: 'Start a fresh conversation (equivalent to "New chat")',
    run(_rest, { newConversation }) {
      newConversation();
      return true;
    },
  },
  {
    name: "/new",
    description: "Alias of /clear — open a brand-new conversation",
    run(_rest, { newConversation }) {
      newConversation();
      return true;
    },
  },
  {
    name: "/private",
    description:
      "Open a private chat — not in the list, search, memory or exports, and deleted when it is closed",
    run(_rest, { newPrivateConversation }) {
      newPrivateConversation();
      return true;
    },
  },
  {
    name: "/branch",
    args: "[name]",
    description:
      "Name the current branch (this conversation's head). No name = "
      + "let the model summarise one",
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
    description: "Run a registered skill by name",
    run(rest, { sendChat }) {
      const name = rest.trim();
      if (!name) return refuse("Name a skill: /skill <name>", "请写上技能名称：/skill <名称>");
      return sendChat(`/skill ${name}`);
    },
  },
  {
    name: "/memory",
    description: "Open the memory page in a new tab",
    run() {
      window.open("/memory", "_blank");
      return true;
    },
  },
  {
    name: "/task",
    args: "[--clean] [--async] [label]: <prompt>",
    description:
      "Run another agent in this session as a new branch. Default "
      + "inherits this conversation; --clean starts at a new root "
      + "(agent sees only the prompt). Add --async to spawn the "
      + "job to the background runner — the Branches panel "
      + "animates the row while it runs and you can keep chatting. "
      + "Without --async this blocks until the spawned agent "
      + "finishes (legacy behaviour).",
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
    description: "Send the next message to two to four models and go on from the reply you choose",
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
    description: "Ask a side question: answered beside the running task and kept out of the conversation",
    run(rest, { sessionId }) {
      if (!sessionId) return startFirst();
      setSideQuestionsOpen(sessionId, true);
      if (rest.trim()) void import("@/lib/chat/side-question").then((m) => m.askSideQuestion(sessionId, rest));
      return true;
    },
  },
  {
    name: "/voice",
    description: "Talk with the assistant: what you say is sent when you pause, and replies are read aloud",
    run(_rest, { toggleVoice }) {
      toggleVoice();
      return true;
    },
  },
  {
    name: "/merge",
    args: "<sid|sid:head> [...]: <message>",
    description:
      "Merge N peer branches into a reply on this session. "
      + "Same-session: 'sid:head_id'. Mark base with '*' prefix.",
    run(rest, { sendChat }) {
      return sendChat("/merge " + rest);
    },
  },
  {
    name: "/help",
    description:
      "Open the command list (built-ins, plugin commands, skills)",
    run(_rest, { setInput }) {
      // Just opens the slash menu — the filtered list IS the help.
      setInput("/", true);
      return true;
    },
  },
  {
    name: "/sandbox",
    description: "Toggle system sandbox — restrict bash to cwd writes only",
    run(_rest, { send }) {
      return send({ action: "sandbox" });
    },
  },
  {
    name: "/rewind",
    description: "Go back to an earlier message: pick it from a list",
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
    description: "Run a command of this project, or choose one: start, test, build, prepare the folder",
    run(rest) {
      return openProjectCommands(rest.trim()) || refuse("Open a chat first", "请先打开一个对话");
    },
  },
  {
    name: "/trust",
    description: "Review the files of this folder that instruct the agent or run programs",
    run(_rest, { sessionId }) {
      return openFolderReview(sessionId) || refuse("Open a chat first", "请先打开一个对话");
    },
  },
  {
    name: "/doctor",
    description:
      "Run health checks: python, node, skills, plugins, providers, mcp, cache",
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
