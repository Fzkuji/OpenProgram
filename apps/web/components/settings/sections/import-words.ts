/** The words of the setup import: what an item is called, and what a person should know of it. */
import type { ImportFailure, ImportItem, ImportKind, ImportNote, ImportScan, Renamed, UndoStatus } from "@/lib/settings/app-import";

type Text = (en: string, zh: string) => string;

export function itemTitle(item: ImportItem, text: Text): string {
  if (item.kind !== "setting") return item.name;
  switch (item.detail) {
    case "output_style": return text(`Output style: ${item.name}`, `输出风格：${item.name}`);
    case "active_output_style": return text(`Use the output style ${item.name}`, `使用输出风格 ${item.name}`);
    case "vim_mode": return text("Vim mode in the message box", "消息输入框的 Vim 模式");
    case "permission_deny": return text("Commands and tools never allowed", "始终禁止的命令和工具");
    case "permission_ask": return text("Commands and tools to ask about", "需要询问的命令和工具");
    case "permission_allow": return text("Commands and tools allowed without asking", "无需询问即可运行的命令和工具");
    case "permission_mode": return text(`Default permission mode: ${item.name}`, `默认权限模式：${item.name}`);
    case "model": return text(`New conversations start on ${item.name}`, `新对话使用 ${item.name}`);
    default: return item.name;
  }
}

export function itemDetail(item: ImportItem, text: Text): string {
  if (item.kind === "setting") return "";
  if (item.kind === "memory") return text(`${item.detail} memories`, `${item.detail} 条记忆`);
  return item.detail;
}

export function noteText(note: ImportNote, text: Text): string {
  switch (note.code) {
    case "renamed": return text(`Another one has this name here. Added as ${note.name}.`, `这里已有同名的另一项，将以 ${note.name} 添加。`);
    case "own_name": return text(`OpenProgram uses this name itself. Added as ${note.name}.`, `OpenProgram 自己使用这个名称，将以 ${note.name} 添加。`);
    case "same_name": return text(`Another one in this list has this name. Added as ${note.name}.`, `列表中的另一项使用这个名称，将以 ${note.name} 添加。`);
    case "edited": return text("You edited the copy here. The update replaces it; the import can be undone.", "你修改过这里的副本。更新会替换它，可以撤销这次导入。");
    case "removed_here": return text("Imported before, and removed here.", "之前导入过，已在这里移除。");
    case "plugin_taken": return text("Another plugin of this name is installed. Uninstall it first.", "已安装同名的另一个插件，请先卸载它。");
    case "rule_files": return text("Applies when the agent opens one of these files.", "Agent 打开这些文件时生效。");
    case "rule_described": return text("The agent reads it when the description fits the task.", "描述与任务相符时，Agent 会读取它。");
    case "replaces": return text(`Replaces the present value: ${note.value}.`, `将替换当前的值：${note.value}。`);
    case "cwd": return text(`Was started in ${note.folder}. Here it starts in OpenProgram's own folder.`, `原来在 ${note.folder} 中启动，在这里从 OpenProgram 自己的文件夹启动。`);
    case "off": return text("Switched off there, and here.", "在原应用中已停用，在这里也停用。");
    case "sign_in": return text("If it asks for a sign-in, a Sign in button appears after the import.", "如果它要求登录，导入后会显示“登录”按钮。");
    case "extension": return text("Runs from Claude Desktop's own folder, and stops working when the extension is removed there.", "从 Claude Desktop 自己的文件夹运行，在那里移除扩展后将无法使用。");
    case "size": return text(`AGENTS.md grows to ${note.kilobytes} KB. ${note.limit} KB of all instructions reach the model.`, `AGENTS.md 将增至 ${note.kilobytes} KB，所有指令合计只有 ${note.limit} KB 会发给模型。`);
    case "rules": {
      const rules = note.rules.join(", ");
      return note.left_out
        ? text(`${rules}. Not copied: ${note.left_out} without a counterpart here.`, `${rules}。未复制：${note.left_out} 条在这里没有对应的规则。`)
        : rules;
    }
  }
}

/** What has another name here than in the app it is from. */
export function renamedText({ from, to }: Renamed, text: Text): string {
  return text(`${from} is ${to} here.`, `${from} 在这里的名称是 ${to}。`);
}

export function leftOutText({ app, count, reason }: ImportScan["left_out"][number], label: string, text: Text): string {
  const name = label || app;
  switch (reason) {
    case "hook_kind": return text(
      `${name}: ${count} hooks are not listed. OpenProgram does not have their event or type.`,
      `${name}：${count} 个 hook 未列出，OpenProgram 没有它们使用的事件或类型。`);
    case "plugin": return text(
      `${name}: ${count} plugins are not listed. They hold nothing OpenProgram can use.`,
      `${name}：${count} 个插件未列出，其中没有 OpenProgram 可以使用的内容。`);
    case "rule": return text(
      `${name}: ${count} permission rules are not listed. They have no counterpart here.`,
      `${name}：${count} 条权限规则未列出，在这里没有对应的规则。`);
  }
}

/** Why an item was not imported: in the person's language where the reason is one of ours, else as the server said it. */
export function failureText({ code, values, error }: ImportFailure, text: Text): string {
  switch (code) {
    case "hook_secret": return text(
      "It does not run without its secret. Tick the secret as well.", "没有密钥它无法运行，请同时勾选密钥。");
    case "name_taken": return text(`The name ${values?.name} was taken in the meantime. Try again.`, `名称 ${values?.name} 已被占用，请重试。`);
    case "folder_name": return text(`This system cannot name a folder ${values?.name}.`, `此系统不能把文件夹命名为 ${values?.name}。`);
    case "plugin_taken": return text(
      `Another plugin named ${values?.name} is installed. Uninstall it first.`, `已安装另一个名为 ${values?.name} 的插件，请先卸载它。`);
    case "link": return text(
      `${values?.path} is a link to another file. Add the text there yourself.`, `${values?.path} 是指向另一个文件的链接，请自行在那里添加文本。`);
    case "style_first": return text("Choose the output style of that name as well.", "请同时选择同名的输出风格。");
    case "memory_partly": return text(
      `${values?.saved} of ${values?.records} records were saved. Import it again for the rest. ${values?.reason}`,
      `已保存 ${values?.records} 条记录中的 ${values?.saved} 条，请再次导入其余记录。${values?.reason}`);
    case "gone": return text("It is no longer in the other app.", "它已不在另一个应用中。");
    default: return error ?? "";
  }
}

const COUNTED: Record<ImportKind, [string, string, string]> = {
  mcp: ["MCP server", "MCP servers", "个 MCP 服务器"], skill: ["skill", "skills", "个技能"],
  command: ["command", "commands", "个命令"], plugin: ["plugin", "plugins", "个插件"], hook: ["hook", "hooks", "个 hook"],
  instructions: ["instruction file", "instruction files", "份指令"], rule_file: ["rule file", "rule files", "个规则文件"],
  memory: ["memory file", "memory files", "份记忆"], setting: ["setting", "settings", "项设置"],
};

/** "2 skills, 1 MCP server", with the conversations of the same import. */
export function countedKinds(kinds: ImportKind[], conversations: number, text: Text): string {
  const parts = (Object.keys(COUNTED) as ImportKind[]).flatMap((kind) => {
    const count = kinds.filter((k) => k === kind).length;
    const [one, many, zh] = COUNTED[kind];
    return count ? [text(`${count} ${count === 1 ? one : many}`, `${count} ${zh}`)] : [];
  });
  if (conversations) parts.push(text(`${conversations} conversation${conversations === 1 ? "" : "s"}`, `${conversations} 个对话`));
  return parts.join(text(", ", "、"));
}

export function undoText(status: UndoStatus, text: Text): string {
  switch (status) {
    case "undone": return text("Taken back", "已撤销");
    case "kept": return text("Changed here since, and kept", "之后在这里改动过，已保留");
    case "gone": return text("No longer here", "已不在这里");
    case "failed": return text("Not taken back", "未能撤销");
  }
}
