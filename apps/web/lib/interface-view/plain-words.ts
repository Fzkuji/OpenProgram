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
