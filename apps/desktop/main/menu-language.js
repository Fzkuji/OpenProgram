"use strict";
// The App's menu bar in Chinese. main.js builds the menu with English labels;
// `menuInLanguage` replaces them when the interface is Chinese. Electron names
// the items it supplies itself (`role`) in English only, so those get a label
// here, and the Edit and Window menus their items.

const LABELS = {
  File: "文件", View: "显示", Tab: "标签页",
  "New Chat": "新对话", "Quick Entry": "快捷悬浮输入", "New Tab": "新标签页", "Close Tab": "关闭标签页",
  "Reopen Closed Tab or Window": "重新打开关闭的标签页或窗口",
  "Move Conversation to a Small Window or Back": "将对话移至小窗口或移回",
  Settings: "设置", "Settings…": "设置…", "Go back to a previous version": "回到之前的版本",
  "Unread Chats": "未读对话", Reload: "重新加载", "Force Reload": "忽略缓存重新加载",
  "Actual Size": "实际大小", "Zoom In": "放大", "Zoom Out": "缩小",
  "Next Tab": "下一个标签页", "Previous Tab": "上一个标签页", "Last Tab": "最后一个标签页",
};
// What stands before a name or a number.
const PREFIXES = [
  [/^Cancel Scheduled Update to (.+)$/, "取消更新到 $1 的计划"], [/^Restart to Update to (.+)$/, "重启以更新到 $1"],
  [/^Update to (.+) Now$/, "立即更新到 $1"], [/^Update to (.+)$/, "更新到 $1"],
  [/^Tab (\d+)$/, "标签页 $1"], [/^About (.+)$/, "关于 $1"], [/^Hide (.+)$/, "隐藏 $1"], [/^Quit (.+)$/, "退出 $1"],
];
const ROLES = {
  services: "服务", hideOthers: "隐藏其他", unhide: "全部显示", close: "关闭窗口", toggleDevTools: "切换开发者工具",
  togglefullscreen: "切换全屏", editMenu: "编辑", windowMenu: "窗口",
  undo: "撤销", redo: "重做", cut: "剪切", copy: "复制", paste: "粘贴", pasteAndMatchStyle: "粘贴并匹配样式",
  delete: "删除", selectAll: "全选", startSpeaking: "开始朗读", stopSpeaking: "停止朗读",
  minimize: "最小化", zoom: "缩放", front: "前置全部窗口",
};
const line = { type: "separator" };
const roles = (...names) => names.map((name) => (name ? { role: name } : line));
/** What Electron puts into these two menus. */
const SUPPLIED = {
  editMenu: (mac) => [
    ...roles("undo", "redo", "", "cut", "copy", "paste"),
    ...(mac
      ? [...roles("pasteAndMatchStyle", "delete", "selectAll", ""), { label: "语音", submenu: roles("startSpeaking", "stopSpeaking") }]
      : roles("delete", "", "selectAll")),
  ],
  windowMenu: (mac) => roles("minimize", "zoom", ...(mac ? ["", "front"] : ["close"])),
};

function label(item) {
  if (item.label === undefined) return ROLES[item.role];
  const [pattern, words] = PREFIXES.find(([each]) => each.test(item.label)) || [];
  return LABELS[item.label] ?? (pattern ? item.label.replace(pattern, words) : item.label);
}

/** The menu template with its labels in the interface's language. */
function menuInLanguage(template, { chinese, mac = process.platform === "darwin" }) {
  if (!chinese) return template;
  return template.map((item) => {
    const submenu = item.submenu || SUPPLIED[item.role]?.(mac);
    const name = label(item);
    return {
      ...item,
      ...(name === undefined ? {} : { label: name }),
      ...(submenu ? { submenu: menuInLanguage(submenu, { chinese, mac }) } : {}),
    };
  });
}

module.exports = { menuInLanguage };
