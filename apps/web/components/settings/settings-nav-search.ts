export type SettingsSearchTab = {
  id: string;
  href: string;
  label: string;
};

export type SettingsSearchGroup<T extends SettingsSearchTab> = {
  label: string;
  tabs: T[];
};

/** Bilingual search keywords for every Settings subpage so users can jump
 *  directly to a setting (e.g. "sandbox", "proxy", "css", "port", "token")
 *  from the SecondaryRail search input. */
export const SETTINGS_TAB_KEYWORDS: Record<string, readonly string[]> = {
  general: [
    "language", "locale", "profile", "avatar", "name", "user", "notifications",
    "desktop attention", "web push", "port", "ports", "server", "web server",
    "host", "origins", "projects", "sessions", "archive", "suggestions",
    "predictions", "code editor", "vs code", "ide", "代码编辑器", "startup", "sign-in", "explorer", "right-click menu", "terminal", "default shell", "powershell", "command prompt", "git bash", "wsl", "keep terminal text", "restart", "add an editor", "windows integration", "open with", "启动", "集成", "用 openprogram 打开", "保留终端文本", "重启", "添加编辑器", "资源管理器", "右键菜单", "终端", "默认 shell", "语言", "头像", "姓名", "通知", "推送", "端口", "网页服务",
    "项目", "会话", "归档", "建议", "通用",
  ],
  permissions: [
    "security", "policy", "rules", "sandbox", "isolation", "approval",
    "permission mode", "deny", "allow", "ask", "audit", "posture", "presets",
    "screen recording", "accessibility", "microphone", "computer use",
    "desktop automation", "network", "domains", "env", "权限", "安全", "策略",
    "规则", "沙箱", "隔离", "审计", "屏幕录制", "辅助功能", "桌面自动化", "系统权限",
  ],
  features: [
    "optional", "install", "uninstall", "download", "embedding", "playwright",
    "addons", "功能", "可选", "安装", "卸载", "下载",
  ],
  appearance: [
    "theme", "dark", "light", "auto", "color", "style", "accent", "tab bar",
    "font", "typeface", "tabular", "digits", "chat width", "conversation view",
    "css", "custom css", "code rain", "gradient", "effects", "blur", "shadow",
    "transparency", "主题", "外观", "深色", "浅色", "跟随系统", "颜色", "强调色",
    "字体", "等宽数字", "宽度", "自定义 CSS", "代码雨", "渐变", "效果", "模糊",
  ],
  keyboard: [
    "shortcuts", "keybindings", "hotkey", "keys", "cmd", "ctrl", "alt", "opt",
    "shift", "chord", "快捷键", "按键", "热键", "绑定",
  ],
  providers: [
    "model", "models", "services", "api key", "openai", "anthropic", "claude",
    "deepseek", "gemini", "google", "groq", "openrouter", "ollama", "xai",
    "routing", "quota", "credentials", "fallback", "cache", "compact", "proxy",
    "base url", "summarize", "summary", "redact", "secrets", "hidden secrets", "hide from providers", "check a text", "placeholder", "mask", "privacy", "email", "usage limit", "rate limit",
    "continue", "resets", "auto", "automatic", "class", "自动选择", "模型等级", "模型", "服务商", "密钥", "凭据", "路由", "额度", "回退", "代理",
    "摘要", "压缩", "缓存", "隐去", "检查文本", "占位符", "脱敏", "隐私", "密码", "邮箱", "用量限制", "自动继续",
  ],
  usage: [
    "token", "tokens", "cost", "spend", "billing", "chart", "trend", "budget",
    "export", "csv", "用量", "费用", "花费", "账单", "趋势", "统计", "导出",
  ],
  harnesses: [
    "third-party", "clients", "claude code", "codex", "antigravity", "agy",
    "cursor", "sessions", "gateway", "trash", "acp", "opencode", "grok build", "goose", "copilot",
    "pi", "agent client protocol", "sign in", "signed in", "environment variables", "登录", "环境变量", "智能体",
    "gemini cli", "hermes", "deepseek harness", "第三方", "客户端", "会话", "网关",
  ],
  memory: [
    "recall", "writer", "retrieval", "bm25", "embedding", "semantic", "hybrid",
    "project memory", "core memory", "recent", "git", "记忆", "检索", "写入",
    "向量", "语义", "项目记忆", "核心记忆",
  ],
  search: [
    "web search", "tavily", "exa", "duckduckgo", "brave", "serp", "backend",
    "网页搜索", "搜索后端", "联网搜索",
  ],
  voice: [
    "speech", "whisper", "stt", "microphone", "dictation", "transcribe",
    "openai", "groq", "read aloud", "text to speech", "tts", "elevenlabs", "system voice", "hold to talk", "push to talk",
    "rewrite selected text", "voice conversation", "语音", "听写", "改写", "语音转文字", "麦克风", "识别", "朗读", "文字转语音",
    "语音对话", "按住说话", "系统语音",
    "test microphone", "input device", "muted", "测试麦克风", "输入设备", "静音",
  ],
  machines: [
    "devices", "ssh", "wsl", "docker", "remote", "tailscale", "lan", "wifi", "phone",
    "pairing", "qr", "computer", "设备", "远程", "电脑", "手机", "配对", "局域网",
  ],
  browser: [
    "bookmarks", "cookies", "history", "extension", "playwright", "clear data",
    "websites", "site rules", "domains", "allow", "ask", "block", "payment", "sign-in",
    "浏览器", "书签", "历史", "扩展", "清除数据", "网站", "网站规则", "域名", "允许", "询问", "阻止",
    "付款", "登录",
  ],
  channels: [
    "telegram", "discord", "slack", "wechat", "bot", "pairing", "dispatch",
    "group", "消息渠道", "机器人", "微信", "配对", "分发规则", "群聊",
  ],
  hooks: [
    "hook", "event", "events", "command", "commands", "script", "automation", "before", "after", "tool",
    "PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SessionStart", "Notification", "matcher", "lint", "format",
    "claude code", "codex", "cursor", "事件", "命令", "脚本", "自动运行", "工具", "拦截", "通知",
  ],
  import: [
    "claude code", "codex", "migrate", "history", "conversations", "transcript",
    "cursor", "antigravity", "hermes", "mcp", "skills", "instructions", "memories",
    "opencode", "goose", "copilot", "pi", "grok build",
    "claude desktop", "hooks", "plugins", "undo", "rule files", ".mcp.json",
    "导入", "对话", "迁移", "历史", "技能", "指令", "记忆", "插件", "撤销", "规则文件",
  ],
  backup: [
    "back up", "restore", "export", "archive", "move", "migrate", "automatic", "snapshots", "rewind",
    "备份", "恢复", "还原", "导出", "迁移", "自动备份", "快照", "回退",
  ],
  versions: [
    "updates", "release", "channel", "preview", "stable", "rollback", "undo",
    "upgrade", "cli", "problem", "bug", "feedback", "diagnostics", "报告问题", "反馈", "诊断", "版本", "更新", "通道", "回退", "升级",
  ],
};

export function matchesSettingsTab(
  tab: SettingsSearchTab,
  groupLabel: string,
  query: string,
): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const tokens = needle.split(/\s+/).filter(Boolean);
  const haystack = [
    tab.id,
    tab.label,
    groupLabel,
    ...(SETTINGS_TAB_KEYWORDS[tab.id] ?? []),
  ].join(" ").toLowerCase();
  return tokens.every((token) => haystack.includes(token));
}

export function filterSettingsGroups<
  G extends { readonly label: string; readonly tabs: readonly SettingsSearchTab[] },
>(
  groups: readonly G[],
  query: string,
): Array<SettingsSearchGroup<G["tabs"][number]>> {
  if (!query.trim()) {
    return groups.map((g) => ({ label: g.label, tabs: [...g.tabs] as G["tabs"][number][] }));
  }
  return groups
    .map((group) => ({
      label: group.label,
      tabs: group.tabs.filter((tab) => matchesSettingsTab(tab, group.label, query)) as G["tabs"][number][],
    }))
    .filter((group) => group.tabs.length > 0);
}
