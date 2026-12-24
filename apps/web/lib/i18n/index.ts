/**
 * Minimal i18n helper. Stores the locale in localStorage and exposes
 * a `useTranslation()` hook returning a `t(key)` function + the
 * current locale + a setter that broadcasts to subscribers.
 *
 * Scope: shared UI labels that have been migrated to this helper.
 * Components opt in by adding stable keys to the dictionary below.
 */
"use client";

import { useCallback, useEffect, useLayoutEffect, useState } from "react";

/**
 * 支持的语言，**顺序即 text() 的实参顺序**：text(en, zh)。
 * 加一门语言＝在这里追加一项，然后所有 text() 调用点在末尾补一个实参
 * （不补也不会崩，缺参回落到 LOCALES[0]）。
 */
export const LOCALES = ["en", "zh"] as const;
export type Locale = (typeof LOCALES)[number];

/** 从变体数组里按当前语言取一条，缺失回落到第一门语言（英文）。 */
function pick(loc: Locale, variants: string[]): string {
  const i = LOCALES.indexOf(loc);
  return variants[i] ?? variants[0];
}

const STORAGE_KEY = "agentic_locale";

// Module-level subscribers — Zustand-lite. Each component using
// `useTranslation()` re-renders when the locale changes.
const subscribers = new Set<(loc: Locale) => void>();

function readStored(): Locale {
  if (typeof window === "undefined") return LOCALES[0];
  const v = localStorage.getItem(STORAGE_KEY);
  if (v && (LOCALES as readonly string[]).includes(v)) return v as Locale;
  // 没存过就看浏览器语言（zh* → zh，其余英文）。layout.tsx 的
  // pre-paint 脚本用的是同一套判断，两处要一起改。
  const nav = typeof navigator !== "undefined" ? navigator.language : "";
  return /^zh/i.test(nav || "") ? ("zh" as Locale) : LOCALES[0];
}

let current: Locale = "en";

/** The Worker reads the page's language from this cookie, with every request, and answers in it
 *  (interfaces/server/client_language.py). app/layout.tsx writes it on every load. */
function keepCookie(locale: Locale): void {
  document.cookie = `${STORAGE_KEY}=${locale}; path=/; max-age=31536000; samesite=lax`;
}

/** The language the page is shown in, also before its first component has drawn. */
export function pageLocale(): Locale {
  return readStored();
}

/** Calls back when the language is changed; returns the stop. */
export function onLocaleChange(listener: (next: Locale) => void): () => void {
  subscribers.add(listener);
  return () => { subscribers.delete(listener); };
}

export function setLocale(next: Locale): void {
  if (next === current) return;
  current = next;
  if (typeof window !== "undefined") {
    localStorage.setItem(STORAGE_KEY, next);
    keepCookie(next);
    document.documentElement.setAttribute("lang", next === "zh" ? "zh-CN" : "en");
  }
  subscribers.forEach((s) => s(next));
}

export function getLocale(): Locale {
  return current;
}

export function translateText(...variants: string[]): string {
  return pick(current, variants);
}

// Per-key dictionary. Top-level keys are stable identifiers; the
// inner record holds the per-locale string. Falls back to English
// when a translation is missing.
const DICT = {
  // /settings/general page
  "general.title": { en: "General", zh: "通用" },
  "general.meta": {
    en: "App-wide preferences. Language is per-browser. How the interface looks is in Appearance; the version and updates are in Versions and Updates.",
    zh: "应用级偏好。语言按浏览器保存。界面外观在「外观」里，版本和更新在「版本与更新」里。",
  },
  // /settings/appearance page
  "appearance.title": { en: "Appearance", zh: "外观" },
  "appearance.meta": {
    en: "How the interface looks: colours, theme, text, conversation layout, effects and custom CSS. Saved in this browser.",
    zh: "界面的样子：颜色、主题、文字、对话布局、效果和自定义 CSS。保存在本浏览器。",
  },
  "general.section.preferences": { en: "Preferences", zh: "偏好设置" },
  "general.appearance": { en: "Appearance", zh: "外观" },
  "general.theme.light": { en: "Light", zh: "浅色" },
  "general.theme.auto": { en: "Auto", zh: "跟随系统" },
  "general.theme.dark": { en: "Dark", zh: "深色" },
  "general.font": { en: "Font", zh: "字体" },
  "general.language": { en: "Language", zh: "语言" },
  "general.section.application": { en: "Application", zh: "应用信息" },
  "general.version": { en: "Version", zh: "版本" },
  "general.framework": { en: "Framework", zh: "框架" },
  "general.section.you": { en: "User", zh: "用户" },
  "general.you.name.placeholder": { en: "User", zh: "用户" },
  "general.profile.name": { en: "Display name", zh: "显示名称" },
  "general.avatar.initial": { en: "Avatar initial", zh: "头像字符" },
  "general.avatar.initial.hint": {
    en: "One character shown in the round avatar.",
    zh: "圆形头像里显示的一个字符。",
  },
  "general.avatar.color": { en: "Avatar color", zh: "头像颜色" },
  "general.profile.preview": { en: "Preview", zh: "预览" },
  "general.avatar": { en: "Avatar", zh: "头像" },

  // Settings shell + tab labels
  "settings.title": { en: "Settings", zh: "设置" },
  "settings.tab.providers": { en: "Model Services", zh: "模型服务" },
  "settings.tab.usage": { en: "Token Usage", zh: "Token 用量" },
  "settings.tab.harnesses": { en: "Third-Party Clients", zh: "第三方客户端" },
  "settings.tab.hooks": { en: "Hooks", zh: "Hook" },
  "settings.tab.import": { en: "Import", zh: "导入" },
  "settings.tab.backup": { en: "Backup", zh: "备份" },
  "settings.tab.shares": { en: "Shared links", zh: "分享链接" },
  "settings.tab.storage": { en: "Storage", zh: "存储" },
  "settings.tab.search": { en: "Web Search", zh: "网页搜索" },
  "settings.tab.machines": { en: "Devices", zh: "设备" },
  "settings.tab.voice": { en: "Voice", zh: "语音" },
  "settings.tab.keyboard": { en: "Keyboard shortcuts", zh: "快捷键" },
  "settings.tab.channels": { en: "Channels", zh: "消息渠道" },
  "settings.tab.memory": { en: "Memory", zh: "记忆" },
  "settings.tab.permissions": { en: "Permissions", zh: "权限" },
  "settings.tab.general": { en: "General", zh: "通用" },
  "settings.tab.appearance": { en: "Appearance", zh: "外观" },
  "settings.tab.versions": { en: "Versions and Updates", zh: "版本与更新" },
  "settings.tab.browser": { en: "Browser", zh: "浏览器" },
  "settings.tab.features": { en: "Features", zh: "功能" },

  // Token usage page
  "usage.desc": {
    en: "Every LLM call's tokens and cost, recorded at the provider chokepoint across chat, exec, tools, memory and compaction. Cost is estimated from the model catalog's pricing where the model is known.",
    zh: "在 provider 收口处记录的每一次大模型调用的 Token 与成本，覆盖 chat、exec、工具、记忆与压缩。成本按模型目录中的定价估算（仅对已知定价的模型）。",
  },
  "usage.empty": {
    en: "No per-model usage recorded yet. Models that don't report usage (some OpenAI-compatible backends) won't appear here.",
    zh: "暂无按模型记录的用量。不回报 usage 的模型（部分 OpenAI 兼容后端）不会出现在这里。",
  },
  "usage.trend": { en: "Daily trend", zh: "每日趋势" },
  "usage.dim.kind": { en: "By source", zh: "按来源" },
  "usage.dim.model": { en: "By model", zh: "按模型" },
  "usage.dim.label": { en: "By function", zh: "按函数" },
  "usage.byKind": { en: "By source", zh: "按来源" },
  "usage.byModel": { en: "By model", zh: "按模型" },
  "usage.card.input": { en: "Input tokens", zh: "输入 Token" },
  "usage.card.output": { en: "Output tokens", zh: "输出 Token" },
  "usage.card.cache": { en: "Cache read", zh: "缓存读取" },
  "usage.card.total": { en: "Total tokens", zh: "总 Token" },
  "usage.card.cost": { en: "Est. cost", zh: "预估成本" },
  "usage.card.calls": { en: "LLM calls", zh: "调用次数" },
  "usage.col.model": { en: "Model", zh: "模型" },
  "usage.col.provider": { en: "Provider", zh: "Provider" },
  "usage.col.input": { en: "Input", zh: "输入" },
  "usage.col.output": { en: "Output", zh: "输出" },
  "usage.col.cacheRead": { en: "Cache read", zh: "缓存读取" },
  "usage.col.calls": { en: "Calls", zh: "调用次数" },
  "usage.col.cost": { en: "Est. cost", zh: "预估成本" },
  "usage.col.source": { en: "Source", zh: "来源" },
  "usage.col.function": { en: "Function", zh: "函数" },

  // Left sidebar nav (AppShell)
  "nav.new_chat": { en: "New chat", zh: "新会话" },
  "nav.functions": { en: "Functions", zh: "函数" },
  "nav.programs": { en: "Programs", zh: "程序" },
  "nav.agents": { en: "Agents", zh: "Agents" },
  "nav.skills": { en: "Skills", zh: "技能" },
  "nav.projects": { en: "Projects", zh: "项目" },
  "nav.plugins": { en: "Plugins", zh: "插件" },
  "nav.mcp": { en: "MCP Servers", zh: "MCP 服务器" },
  "nav.mcp_short": { en: "MCP", zh: "MCP" },
  "nav.knowledge": { en: "Knowledge", zh: "知识库" },
  "nav.ability": { en: "Abilities", zh: "能力" },
  "nav.memory": { en: "Memory", zh: "记忆" },
  "nav.tasks": { en: "Tasks", zh: "任务" },
  "nav.chats": { en: "Chats", zh: "会话历史" },
  "nav.history": { en: "History", zh: "历史" },

  // Sidebar secondary labels and actions
  "sidebar.refresh": { en: "Refresh", zh: "刷新" },
  "sidebar.show": { en: "Show", zh: "显示" },
  "sidebar.hide": { en: "Hide", zh: "隐藏" },
  "sidebar.no_conversations": { en: "No conversations yet", zh: "暂无会话" },
  "sidebar.delete_chat": { en: "Delete chat", zh: "删除会话" },
  "sidebar.cancel": { en: "Cancel", zh: "取消" },
  "sidebar.delete": { en: "Delete", zh: "删除" },
  "sidebar.untitled": { en: "Untitled", zh: "未命名" },
  "sidebar.running": { en: "running", zh: "运行中" },
  // Conversation context menu + Recents filter
  "sidebar.auto_rename": { en: "Auto rename", zh: "自动命名" },
  "sidebar.rename": { en: "Rename", zh: "重命名" },
  "sidebar.pin": { en: "Pin", zh: "置顶" },
  "sidebar.unpin": { en: "Unpin", zh: "取消置顶" },
  "sidebar.move_to_group": { en: "Move to group", zh: "移动到分组" },
  "sidebar.move_to_project": { en: "Move to project", zh: "移动到项目" },
  "sidebar.new_group": { en: "New group…", zh: "新建分组…" },
  "sidebar.new_group_prompt": { en: "Group name", zh: "分组名称" },
  "sidebar.ungrouped": { en: "Ungrouped", zh: "未分组" },
  "sidebar.remove_from_group": { en: "Remove from group", zh: "移出分组" },
  "sidebar.link_copy_failed": { en: "Could not copy link:", zh: "未能复制链接：" },
  "sidebar.copy_link": { en: "Copy link", zh: "复制链接" },
  "sidebar.link_copied": { en: "Link copied", zh: "已复制链接" },
  "sidebar.export": { en: "Export", zh: "导出" },
  "sidebar.save_routine": { en: "Save as routine", zh: "存为 routine" },
  "sidebar.export_markdown": { en: "Markdown (.md)", zh: "Markdown (.md)" },
  "sidebar.export_html": { en: "HTML (.html)", zh: "HTML (.html)" },
  "sidebar.export_pdf": { en: "PDF (.pdf)", zh: "PDF (.pdf)" },
  "sidebar.share": { en: "Share by link…", zh: "用链接分享…" },
  "sidebar.archive": { en: "Archive", zh: "归档" },
  "sidebar.unarchive": { en: "Unarchive", zh: "取消归档" },
  "sidebar.pinned": { en: "Pinned", zh: "已置顶" },
  "sidebar.recents": { en: "Recents", zh: "最近" },
  "sidebar.needs_input": { en: "Needs input", zh: "等待输入" },
  "sidebar.unread": { en: "New result", zh: "有新结果" },
  "sidebar.failed": { en: "Failed", zh: "运行失败" },
  "sidebar.today": { en: "Today", zh: "今天" },
  "sidebar.yesterday": { en: "Yesterday", zh: "昨天" },
  "sidebar.older": { en: "Older", zh: "更早" },
  "sidebar.no_projects": { en: "No projects yet", zh: "暂无项目" },
  "sidebar.no_environments": { en: "No environments yet", zh: "暂无环境" },
  "sidebar.filter": { en: "Filter & sort", zh: "筛选与排序" },
  "sidebar.status": { en: "Status", zh: "状态" },
  "sidebar.status_active": { en: "Active", zh: "活跃" },
  "sidebar.status_archived": { en: "Archived", zh: "已归档" },
  "sidebar.status_all": { en: "All", zh: "全部" },
  "sidebar.project": { en: "Project", zh: "项目" },
  "sidebar.all_projects": { en: "All projects", zh: "全部项目" },
  "sidebar.environment": { en: "Environment", zh: "环境" },
  "sidebar.last_activity": { en: "Last activity", zh: "最近活动" },
  "sidebar.activity_all": { en: "All", zh: "全部" },
  "sidebar.activity_1d": { en: "Today", zh: "今天" },
  "sidebar.activity_7d": { en: "Past 7 days", zh: "近 7 天" },
  "sidebar.activity_30d": { en: "Past 30 days", zh: "近 30 天" },
  "sidebar.filter_all": { en: "All", zh: "全部" },
  "sidebar.group_by": { en: "Group by", zh: "分组方式" },
  "sidebar.group_date": { en: "Date", zh: "日期" },
  "sidebar.group_none": { en: "None", zh: "无" },
  "sidebar.group_state": { en: "State", zh: "状态" },
  "sidebar.group_project": { en: "Project", zh: "项目" },
  "sidebar.working": { en: "Working", zh: "进行中" },
  "sidebar.completed": { en: "Completed", zh: "已完成" },
  "sidebar.sort_by": { en: "Sort by", zh: "排序方式" },
  "sidebar.sort_title": { en: "Alphabetically", zh: "按字母顺序" },
  "sidebar.sort_created": { en: "Created time", zh: "创建时间" },
  "sidebar.sort_recency": { en: "Recency", zh: "最近" },

  // User footer menu
  "user.local_instance": { en: "Local instance", zh: "本地实例" },
  "user.settings": { en: "Settings", zh: "设置" },
  "user.about": { en: "About", zh: "关于" },

  // Chat topbar agent selector
  "agent.chat": { en: "Chat", zh: "对话" },
  "agent.exec": { en: "Exec", zh: "执行" },
  "agent.no_enabled_models": { en: "No enabled models", zh: "没有启用的模型" },
  "agent.enable_models": { en: "enable some in Settings", zh: "去设置中启用模型" },
  "agent.switch_failed": { en: "Agent switch failed: ", zh: "Agent 切换失败：" },

  // Right sidebar panels
  "right.resize_panel": { en: "Drag to resize panel", zh: "拖动调整面板宽度" },
  "right.executions": { en: "Executions", zh: "执行" },
  "right.context_tooltip": {
    en: "Compacted context the next LLM turn will see",
    zh: "下一次大模型调用会读取的压缩上下文",
  },
  "right.no_execution": { en: "No execution selected.", zh: "未选择执行记录。" },
  "right.no_execution_hint": {
    en: "Click a node in the conversation tree to inspect its context and output.",
    zh: "点击会话树中的节点查看它的上下文和输出。",
  },
  "right.branches": { en: "Branches", zh: "分支" },
  "right.selected": { en: "selected", zh: "已选择" },
  "right.base": { en: "base", zh: "基准" },
  "right.attach_to": { en: "Attach to", zh: "附加到" },
  "right.attach_title": {
    en: "Attach selected branch(es) to another branch",
    zh: "把选中的分支附加到另一个分支",
  },
  "right.this_session": { en: "This session", zh: "当前会话" },
  "right.other_session": { en: "Other session...", zh: "其他会话..." },
  "right.no_other_branches": {
    en: "No other branches in this session.",
    zh: "当前会话没有其他分支。",
  },
  "right.merge_ellipsis": { en: "Merge...", zh: "合并..." },
  "right.merge": { en: "Merge", zh: "合并" },
  "right.clear_selection": { en: "Clear selection", zh: "清除选择" },
  "right.job_running_merge_wait": {
    en: "Job is running; wait for it to finish before merging",
    zh: "任务正在运行，完成后才能合并",
  },
  "right.deselect_base_hint": {
    en: "Click again to deselect; Cmd-click to mark as base",
    zh: "再次点击取消选择；按住 Cmd 点击可标为基准",
  },
  "right.select_merge_hint": {
    en: "Select for merge (Cmd-click to mark as base)",
    zh: "选择用于合并（按住 Cmd 点击可标为基准）",
  },
  "right.delete_branch_confirm": {
    en: "Delete this branch and its messages? This cannot be undone.",
    zh: "删除这个分支及其消息？此操作无法撤销。",
  },
  "right.rename_branch": { en: "Rename branch", zh: "重命名分支" },
  "right.delete_branch": { en: "Delete branch", zh: "删除分支" },
  "right.head": { en: "HEAD", zh: "当前" },
  "right.running": { en: "running", zh: "运行中" },
  "right.equal_merge": { en: "Equal merge", zh: "平等合并" },
  "right.equal_merge_desc": {
    en: "write a new turn whose parents are all selected branches. Reply lands as a fresh branch tip.",
    zh: "写入一个新回合，父节点为所有已选分支；回复会落在新的分支末端。",
  },
  "right.attach_base": { en: "Attach into base", zh: "附加到基准" },
  "right.attach_base_desc": {
    en: "reply continues the base branch, and the other selections are loaded as context. Cmd-click a row to pick the base.",
    zh: "回复继续写入基准分支，其他已选分支作为上下文读取。按住 Cmd 点击行可选择基准。",
  },
  "right.merge_instruction_placeholder": {
    en: "Optional instruction for the merge agent (how to reconcile)",
    zh: "可选：给合并 Agent 的指令（如何整合）",
  },
  "right.merge_shortcut_hint": { en: "Cmd/Ctrl + Enter to merge", zh: "Cmd/Ctrl + Enter 合并" },
} as const;

type Key = keyof typeof DICT;

// The exported HTML is English. The head script in app/layout.tsx hides a
// Chinese page (data-locale-pending) until hydration; switching here in a
// layout effect re-renders before the first paint, so the English text is
// never shown, and the attribute comes off in the same task.
const useHydrateLayoutEffect = typeof window === "undefined" ? useEffect : useLayoutEffect;

export function revealLocalizedPage() {
  if (typeof document !== "undefined") document.documentElement.removeAttribute("data-locale-pending");
}

export function useTranslation() {
  const [loc, setLoc] = useState<Locale>(current);
  useHydrateLayoutEffect(() => {
    // Hydrate from localStorage once the client mounts (SSR-safe).
    const stored = readStored();
    if (stored !== current) {
      current = stored;
      if (typeof document !== "undefined") {
        document.documentElement.setAttribute("lang", stored === "zh" ? "zh-CN" : "en");
      }
    }
    setLoc(current);
    revealLocalizedPage();
    const sub = (v: Locale) => setLoc(v);
    subscribers.add(sub);
    return () => { subscribers.delete(sub); };
  }, []);

  const t = useCallback((key: Key): string => {
    const row = DICT[key];
    return (row && (row[loc] ?? row.en)) || String(key);
  }, [loc]);
  // 变参：实参顺序对齐 LOCALES。现有 1069 个 text(en, zh) 调用点不用改。
  const text = useCallback(
    (...variants: string[]): string => pick(loc, variants),
    [loc],
  );
  return { t, text, locale: loc, setLocale };
}
