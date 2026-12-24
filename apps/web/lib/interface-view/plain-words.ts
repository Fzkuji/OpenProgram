/**
 * What the Agent does, in the ordinary words of the simple view. The full
 * view names commands, search patterns and tools; here a step says what it
 * did for the person, with a file or a site by its name where there is one.
 *
 * The transcript's summaries choose these phrases with `plain`
 * (components/chat/messages/execution/tool-group-summary.ts); the terminal
 * interface draws the same ones. Pure, so both can load it.
 */
type Text = (en: string, zh: string) => string;

export interface PlainCall {
  kind: string;
  /** How many calls, and how many distinct things they concern. */
  calls: number;
  count: number;
  /** The one thing they concern, already shortened for display. */
  named?: string;
}

/** The kinds whose full wording is technical, once done. "" for the others. */
export function plainPast({ kind, calls, count, named }: PlainCall, text: Text): string {
  switch (kind) {
    case "command":
      // `named`: the Agent's own description of it, "Evaluate 100 samples".
      return calls === 1 ? (named ? text(`ran a command: ${named}`, `执行了命令：${named}`)
        : text("ran a command on the computer", "在电脑上执行了 1 条命令"))
        : text(`ran ${calls} commands on the computer`, `在电脑上执行了 ${calls} 条命令`);
    case "edit":
      return named ? text(`changed ${named}`, `修改了 ${named}`)
        : count === 1 ? text("changed a file", "修改了 1 个文件") : text(`changed ${count} files`, `修改了 ${count} 个文件`);
    case "list":
      return calls === 1 ? text("looked into a folder", "查看了 1 个文件夹") : text(`looked into ${calls} folders`, `查看了 ${calls} 个文件夹`);
    case "search":
      return text("searched the files", "在文件中查找了内容");
    case "fetch":
      return named ? text(`read ${named}`, `阅读了 ${named} 的网页`)
        : count === 1 ? text("read a web page", "阅读了 1 个网页") : text(`read ${count} web pages`, `阅读了 ${count} 个网页`);
    case "browser":
      return text("used the browser", "使用了浏览器");
    case "gui":
    case "computer":
      if (named) return text(`used ${named}`, `使用了 ${named}`);
      return count > 1 ? text(`used ${count} applications`, `使用了 ${count} 个应用`) : text("used an application", "使用了 1 个应用");
    case "agent":
      return count > 1 ? text(`had ${count} other Agents work on it`, `让另外 ${count} 个 Agent 参与处理`)
        : text("had another Agent work on it", "让另一个 Agent 参与处理");
    case "todo":
      return text("updated the task list", "更新了任务列表");
    case "memory":
      return text("used its memory", "使用了记忆");
    case "other":
      return calls === 1 ? text("used a tool", "使用了 1 个工具") : text(`used tools ${calls} times`, `使用了 ${calls} 次工具`);
    default:
      return "";
  }
}

/** The same for the call in progress; `named` is what it concerns. */
export function plainPresent({ kind, named }: Pick<PlainCall, "kind" | "named">, text: Text): string {
  switch (kind) {
    case "command": return named ? text(`running a command: ${named}`, `正在执行命令：${named}`)
      : text("running a command on the computer", "正在电脑上执行命令");
    case "edit": return named ? text(`changing ${named}`, `正在修改 ${named}`) : text("changing a file", "正在修改文件");
    case "list": return text("looking into a folder", "正在查看文件夹");
    case "search": return text("searching the files", "正在文件中查找");
    case "fetch": return named ? text(`reading ${named}`, `正在阅读 ${named} 的网页`) : text("reading a web page", "正在阅读网页");
    case "browser": return text("using the browser", "正在使用浏览器");
    case "gui":
    case "computer": return named ? text(`using ${named}`, `正在使用 ${named}`) : text("using an application", "正在使用应用");
    case "agent": return text("another Agent is working on it", "另一个 Agent 正在处理");
    case "todo": return text("updating the task list", "正在更新任务列表");
    case "memory": return text("using its memory", "正在使用记忆");
    case "other": return text("using a tool", "正在使用工具");
    default: return "";
  }
}

/** Tools that only look at something: allowing one changes nothing. */
const LOOKS = new Set(["read", "pdf", "list", "glob", "grep", "semble_search", "semble_find_related",
  "lsp_definition", "lsp_references", "lsp_diagnostics", "image_analyze", "read_conversation", "search_knowledge"]);
const COMMANDS = new Set(["bash", "terminal_use", "write_stdin", "execute_code", "ptc_execute", "shell", "exec_command"]);
const WRITERS = new Set(["write", "edit", "apply_patch", "notebook_edit", "multiedit", "notebookedit"]);
const WEB = new Set(["web_fetch", "web_search", "webfetch", "websearch"]);
/** Requests whose own text already says what is asked for. */
const SAY_IT = new Set(["permissions", "exit_plan_mode", "exitplanmode"]);
const OPERATES = new Set(["computer_use", "gui_agent", "vm_use", "browser_use", "web_use", "playwright_browser"]);

/** What allowing a request means, for somebody who does not read commands;
 *  "" when its own text says so. The request itself stays below it, whole. */
export function plainRequest(tool: string | undefined, text: Text): string {
  const name = (tool ?? "").replace(/:sandbox-escalation$/, "").toLowerCase();
  if (!name || SAY_IT.has(name)) return "";
  if (COMMANDS.has(name)) {
    return text(
      "The Agent wants to run the command below on this project's computer. A command can read, change or delete files, install programs and use the internet. If you do not recognise what it does, deny it with a note and ask.",
      "Agent 想在此项目所在的电脑上执行下面的命令。命令可以读取、修改或删除文件，安装程序，以及访问网络。如果看不出它的作用，可以选择“拒绝并说明”，在说明里询问。",
    );
  }
  if (WRITERS.has(name)) {
    return text(
      "The Agent wants to write the file named below. What it writes is shown in full.",
      "Agent 想写入下面这个文件，要写入的内容会完整显示。",
    );
  }
  if (name === "translate_document") {
    return text(
      "The Agent wants to translate the document named below into a new file beside it. The document stays as it is; its text is sent to the model.",
      "Agent 想把下面这个文档翻译成旁边的一个新文件。原文档保持不变，其文字会发送给模型。",
    );
  }
  if (LOOKS.has(name)) {
    return text(
      "The Agent wants to look at what is named below. It changes nothing; what it reads is sent to the model.",
      "Agent 想查看下面的内容。它不会更改任何东西，但读到的内容会发送给模型。",
    );
  }
  if (WEB.has(name)) {
    return text(
      "The Agent wants to open the address or run the web search below.",
      "Agent 想打开下面的网址或进行下面的网页搜索。",
    );
  }
  if (OPERATES.has(name)) {
    return text(
      "The Agent wants to use an application or a web page for you, with clicks and typing. The step is shown below.",
      "Agent 想代你操作应用或网页，包括点击和输入。具体操作见下方。",
    );
  }
  return text(
    "The Agent wants to use the tool named below. Everything it hands to the tool is shown.",
    "Agent 想使用下面的工具，交给工具的全部内容都会显示。",
  );
}

/** The names of a tool's parameters as a reader finds them on a form. A name
 *  that is not known is shown as it is, so nothing is left out. */
const PARAMETERS: Record<string, [string, string]> = {
  file_path: ["File", "文件"],
  path: ["File or folder", "文件或文件夹"],
  notebook_path: ["File", "文件"],
  content: ["Text", "内容"],
  old_string: ["Text now", "现有内容"],
  new_string: ["New text", "新内容"],
  patch: ["Changes", "修改内容"],
  url: ["Address", "网址"],
  query: ["Search for", "搜索内容"],
  pattern: ["Search for", "查找内容"],
  prompt: ["Instructions", "说明"],
  message: ["Message", "消息"],
  to: ["To", "收件方"],
  name: ["Name", "名称"],
  language: ["Language", "语言"],
  output_path: ["New file", "新文件"],
  glossary: ["Terms", "术语"],
  description: ["What it says it does", "对它的说明"],
};

/** Everything a request hands to its tool, a label and the whole value each. */
export function plainParameters(args: Record<string, unknown>, text: Text): { key: string; label: string; value: string }[] {
  return Object.entries(args).filter(([, value]) => value !== undefined && value !== null && value !== "").map(([key, value]) => ({
    key,
    label: Object.hasOwn(PARAMETERS, key) ? text(...PARAMETERS[key]!) : key,
    value: typeof value === "string" ? value : JSON.stringify(value, null, 2),
  }));
}
