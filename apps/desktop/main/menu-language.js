"use strict";
// Electron names the menu items it supplies itself (`role`) in English only.
// In a Chinese App they get a label here, and the Edit and Window menus their items.
const { text } = require("./app-language");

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

/** The menu template with a label for each item Electron would name in English. */
function menuInLanguage(template, mac = process.platform === "darwin") {
  return template.map((item) => {
    const submenu = item.submenu || text(undefined, SUPPLIED[item.role]?.(mac));
    const label = item.label ?? text(undefined, ROLES[item.role]);
    return {
      ...item,
      ...(label === undefined ? {} : { label }),
      ...(submenu ? { submenu: menuInLanguage(submenu, mac) } : {}),
    };
  });
}

module.exports = { menuInLanguage };
