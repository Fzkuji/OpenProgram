/**
 * What allowing a tool means, in the ordinary words of the simple view, for
 * the card that asks for it (plain-approval.tsx). What the Agent did is said
 * by plain-words.ts.
 */
type Text = (en: string, zh: string) => string;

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
