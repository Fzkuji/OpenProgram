"use client";

// Cmd/Ctrl+K or the top-left sidebar Search row: unified floating palette
// built exclusively from OpenProgram's Radix-Nova UI kit primitives.

import { useEffect, useId, useMemo, useRef, useState, type ComponentType } from "react";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import {
  ArchiveRestore,
  Bug,
  Blocks,
  BookText,
  Bot,
  Brain,
  CalendarDays,
  Code2,
  Cpu,
  EyeOff,
  FolderKanban,
  FolderKey,
  CircleDot,
  GitPullRequest,
  Repeat2,
  HardDrive,
  History,
  Import,
  LayoutList,
  ListChecks,
  MessageSquare,
  MessageSquarePlus,
  Mic,
  Pin,
  Plug,
  PictureInPicture2,
  Puzzle,
  Server,
  Settings,
  Share2,
  ShieldCheck,
  Square,
  SquareTerminal,
  Workflow,
  type LucideProps,
} from "lucide-react";
import {
  Command,
  CommandDialog,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
  CommandShortcut,
} from "@/components/ui/command";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Button } from "@/components/ui/button";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import { MENU_TAG } from "@/components/ui/menu/menu-styles";
import { activityTs, displayTitle } from "@/components/sidebar/sessions/helpers";
import { ChannelLogo } from "@/components/channels/channel-logo";
import { ProjectIcon } from "@/components/projects/project-icon";
import { SolarIcon } from "@/components/solar-icons";
import { showToast } from "@/lib/format-utils/toast";
import { openProjectCommands } from "@/components/project-commands/open-commands";
import { openFolderReview } from "@/lib/projects/open-folder-review";
import { channelBrand } from "@/lib/channels/channel-brands";
import { agentName } from "@/lib/models/harnesses";
import { askToContinue } from "@/lib/own-computers/own-computers-state";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { openReportProblem } from "@/lib/support/report-problem";
import { pullRequestsOpener } from "@/components/chat/top-bar/chips/git-chip-registry";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { toggleHidePersonal, toggleSimpleView } from "@/lib/interface-view/save";
import { useHidePersonal, useSimpleView } from "@/lib/interface-view/store";
import { useSessionStore, type AgenticFunction } from "@/lib/session-store";
import { conversationRows } from "@/lib/session-store/conversation-table";
import { useFunctions } from "@/lib/abilities/functions-store";
import { openFunctionForm } from "@/lib/abilities/functions-actions";
import { setPendingRunFunction } from "@/lib/execution/use-pending-run-function";
import { listSessionProjects } from "@/lib/projects/list-projects";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { decodeHtmlEntities, stripPreviewMarkdown } from "@/lib/format-utils/inline-text";
import { useSmallWindowAction } from "@/lib/desktop/small-window";
import { openNewChat, openNewPrivateChat, openSession } from "@/lib/tabs/navigation/open-session";
import { openSessionAtMessage } from "@/lib/chat/history/reveal-message";
import { indexPendingText } from "@/lib/chat/search-index-pending";
import { parseSessionLink } from "@/lib/session-link";
import { openRoutines, saveAsRoutine, showOnce } from "@/lib/routines/menu-actions";
import { stopRecording, useRecordingStore } from "@/lib/recording/recording-store";
import { useShowOnceAvailable } from "@/lib/recording/use-recording-available";
import { wsRequest } from "@/lib/net/ws/ws-request";
import {
  COMMAND_PALETTE_OPEN_EVENT,
  PALETTE_TABS,
  matchesPaletteTokens,
  paletteOpensFrom,
  paletteSessions,
  sessionStatusTone,
  shortenHomePath,
  splitHighlightTokens,
  stepPaletteTab,
  type PaletteSessionTone,
  type PaletteTab,
} from "@/lib/command-palette";
import { registerShortcut } from "@/lib/keybindings/registry";
import { useKeybindings, useShortcutCaps } from "@/lib/keybindings/use-keybindings";
import { categoryShortcutKeys } from "./command-palette/shortcut-hints";

interface ServerSearchHit {
  session_id: string;
  session_title?: string;
  message_id?: string | null;
  preview?: string;
  archived?: boolean;
  project?: string;
  updated_at?: number;
  timestamp?: number;
  channel?: string | null;
  match_kind?: "title" | "message" | "link";
}

interface PaletteProject {
  id: string;
  name: string;
  path?: string;
  is_default?: boolean;
  hidden?: boolean;
  icon?: string | null;
  logo_url?: string | null;
  session_count?: number;
  unarchived_session_count?: number;
  session_ids?: string[];
}

type Icon = ComponentType<LucideProps>;

const IDLE_ALL_SESSIONS = 7;

function cleanPreviewText(raw: string | null | undefined): string {
  return raw ? stripPreviewMarkdown(decodeHtmlEntities(raw)) : "";
}

const INDICATOR_DOT_CLASS: Record<PaletteSessionTone, string> = {
  working: "indicator-dot sm --ok pulse-opacity",
  needs_input: "indicator-dot sm --warn",
  failed: "indicator-dot sm --err",
  unread: "indicator-dot sm --neutral",
};

function HighlightText({ text, query }: { text: string; query: string }) {
  // Split into marks, a name could no longer be found and covered.
  const hidePersonal = useHidePersonal();
  if (!query || hidePersonal) return <>{text}</>;
  const segments = splitHighlightTokens(text, query);
  return (
    <>
      {segments.map((seg, i) =>
        seg.match ? (
          <mark key={i} className="bg-transparent font-semibold text-text-bright">
            {seg.text}
          </mark>
        ) : (
          <span key={i}>{seg.text}</span>
        ),
      )}
    </>
  );
}

/** Zero-idle-cost shell: only holds `open` and shortcut/event listeners until opened. */
export function CommandPalette() {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    // Capture, so a focused editor cannot swallow the shortcut first.
    const offKey = registerShortcut("app.commandPalette", (event) => {
      if (!paletteOpensFrom(event.target)) return false;
      setOpen((value) => !value);
      return true;
    }, { capture: true });
    // A focused native web tab never delivers the key here; the desktop shell
    // forwards it instead.
    const offWebTab = desktopBridge()?.webTab.onCommand?.((command) => {
      if (command.command === "palette") {
        setOpen((value) => !value);
      }
    });
    const onOpenEvent = () => setOpen(true);
    window.addEventListener(COMMAND_PALETTE_OPEN_EVENT, onOpenEvent);
    return () => {
      offKey();
      offWebTab?.();
      window.removeEventListener(COMMAND_PALETTE_OPEN_EVENT, onOpenEvent);
    };
  }, []);

  if (!open) return null;
  return <CommandPaletteDialog onClose={() => setOpen(false)} />;
}

export function CommandPaletteDialog({ onClose }: { onClose: () => void }) {
  const { t, text, locale } = useTranslation();
  const { resolved } = useKeybindings();
  const newChatKeys = useShortcutCaps("app.newChat");
  const newPrivateChatKeys = useShortcutCaps("app.newPrivateChat");
  const modEnterCap = resolved.platform === "mac" ? "⌘↵" : "Ctrl+↵";

  const [activeTab, setActiveTab] = useState<PaletteTab>("all");
  const [search, setSearch] = useState("");
  const [selectedValue, setSelectedValue] = useState("");
  const [projects, setProjects] = useState<PaletteProject[]>([]);
  const [serverSearch, setServerSearch] = useState<{
    query: string;
    loading: boolean;
    results: ServerSearchHit[];
    indexPending?: number;
  }>({ query: "", loading: false, results: [] });
  const commandRef = useRef<HTMLDivElement>(null);

  const conversations = useSessionStore((s) => conversationRows(s.conversations));
  const runningTasks = useSessionStore((s) => s.runningTasks);
  const appActive = useAppActivity((s) => s.bySession);
  const functions = useFunctions((s) => s.functions);

  const handleOpenChange = (next: boolean) => {
    if (!next) onClose();
  };

  const handleSearchChange = (next: string) => {
    setSearch(next);
    setSelectedValue("");
    const trimmed = next.trim();
    if (trimmed.length < 2) {
      setServerSearch((prev) =>
        prev.query || prev.loading || prev.results.length
          ? { query: "", loading: false, results: [] }
          : prev,
      );
      return;
    }
    setServerSearch((prev) => ({
      query: trimmed,
      loading: true,
      results: prev.query === trimmed ? prev.results : [],
    }));
  };

  const trimmedSearch = search.trim();
  const wantsSessionSearch = activeTab === "all" || activeTab === "sessions";

  useEffect(() => {
    let cancelled = false;
    void listSessionProjects<{ projects?: PaletteProject[]; session_id?: string | null }>("").then((data) => {
      if (!cancelled && Array.isArray(data?.projects)) {
        setProjects(data.projects);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  // Names this field, so its newer query replaces one still waiting on the server.
  const searchScope = useId();
  useEffect(() => {
    if (!wantsSessionSearch || trimmedSearch.length < 2) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void wsRequest<{ results?: ServerSearchHit[]; index_pending?: number }>(
        "search_messages",
        {
          query: trimmedSearch,
          search_scope: searchScope,
          include_titles: true,
          include_archived: true,
          group_by_session: true,
          limit: 25,
        },
        "search_results",
        { requestId: true, signal: controller.signal },
      )
        .then((res) => {
          if (controller.signal.aborted) return;
          setServerSearch({
            query: trimmedSearch,
            loading: false,
            results: Array.isArray(res?.results) ? res.results : [],
            indexPending: res?.index_pending,
          });
        })
        .catch(() => {
          if (!controller.signal.aborted) {
            setServerSearch({ query: trimmedSearch, loading: false, results: [] });
          }
        });
    }, 180);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [wantsSessionSearch, trimmedSearch, searchScope]);

  const defaultProject = useMemo(
    () => projects.find((p) => p.is_default),
    [projects],
  );

  const projectOwners = useMemo(() => {
    const map = new Map<string, PaletteProject>();
    for (const project of projects) {
      for (const sessionId of project.session_ids || []) {
        if (!map.has(sessionId)) map.set(sessionId, project);
      }
    }
    return map;
  }, [projects]);

  const enrichedConversations = useMemo(
    () =>
      conversations.map((conv) => {
        const owner = projectOwners.get(conv.id);
        return {
          ...conv,
          project: owner?.name || conv.project,
        };
      }),
    [conversations, projectOwners],
  );

  const allMatchedSessions = useMemo(
    () => paletteSessions(enrichedConversations, search),
    [enrichedConversations, search],
  );

  const parsedLink = useMemo(() => parseSessionLink(trimmedSearch), [trimmedSearch]);

  const allExtraServerHits = useMemo(() => {
    if (
      trimmedSearch.length < 2 ||
      serverSearch.query !== trimmedSearch ||
      !serverSearch.results.length
    ) {
      return [];
    }
    const localIds = new Set(allMatchedSessions.map((s) => s.id));
    return serverSearch.results
      .filter((h) => {
        if (!h.session_id) return false;
        if (!localIds.has(h.session_id)) return true;
        if (h.match_kind === "message") return true;
        if (h.match_kind === "link" && h.message_id) {
          const handledLocally =
            Boolean(parsedLink?.explicitLink) &&
            parsedLink?.sessionId === h.session_id &&
            parsedLink?.messageId === h.message_id;
          return !handledLocally;
        }
        return false;
      })
      .sort((a, b) => (a.match_kind === "link" ? 0 : 1) - (b.match_kind === "link" ? 0 : 1));
  }, [trimmedSearch, serverSearch, allMatchedSessions, parsedLink]);

  const allMatchedProjects = useMemo(
    () =>
      projects
        .filter((p) => !p.hidden)
        .filter((p) => matchesPaletteTokens(`${p.name} ${p.path || ""}`, search)),
    [projects, search],
  );

  const allMatchedPrograms = useMemo(
    () =>
      functions.filter((fn) =>
        matchesPaletteTokens(`${fn.name} ${fn.category || ""} ${fn.description || ""}`, search),
      ),
    [functions, search],
  );

  const simpleView = useSimpleView();
  const hidePersonal = useHidePersonal();
  const activeChatKey = useSessionStore((s) => s.activeChatKey);
  const openPulls = pullRequestsOpener(activeChatKey ?? null);
  const savedChat = useSessionStore((s) => (s.activeChatKey && s.conversations?.[s.activeChatKey] ? s.activeChatKey : null));
  const canShowOnce = useShowOnceAvailable();
  const recording = useRecordingStore((s) => Boolean(s.active));
  const smallWindow = useSmallWindowAction();
  const pages: Array<{ id: string; label: string; path: string; icon: Icon; keywords?: string[]; open?: () => void }> = useMemo(
    () => [
      { id: "agents", label: t("nav.agents"), path: "/agents", icon: Bot },
      { id: "programs", label: text("Programs", "程序"), path: "/programs", icon: Code2, keywords: ["programs", "程序"] },
      { id: "skills", label: t("nav.skills"), path: "/skills", icon: Cpu },
      { id: "mcp", label: "MCP", path: "/mcp", icon: Plug, keywords: ["mcp", "connect", "services", "gmail", "calendar", "drive", "slack", "microsoft 365", "notion", "github", "连接", "服务", "邮件", "日历"] },
      { id: "knowledge", label: t("nav.knowledge"), path: "/knowledge", icon: BookText, keywords: ["knowledge", "collections", "documents", "notes", "知识库", "资料", "文档", "笔记"] },
      { id: "plugins", label: text("Plugins", "插件"), path: "/plugins", icon: Puzzle, keywords: ["plugins", "插件"] },
      { id: "applications", label: text("Applications", "应用"), path: "/applications", icon: Blocks },
      { id: "projects", label: t("nav.projects"), path: "/projects", icon: FolderKanban },
      { id: "project-board", label: text("Project board", "项目看板"), path: "/projects?tab=board", icon: ListChecks, keywords: ["board", "kanban", "tasks", "看板", "任务"] },
      { id: "history", label: t("nav.history"), path: "/history", icon: History },
      { id: "memory", label: t("nav.memory"), path: "/memory", icon: Brain },
      { id: "tasks", label: t("nav.tasks"), path: "/tasks", icon: CalendarDays },
      { id: "permissions", label: `${t("settings.title")} · ${t("settings.tab.permissions")}`, path: "/settings/permissions", icon: ShieldCheck, keywords: ["permissions", "access", "accessibility", "screen recording", "权限", "屏幕录制", "辅助功能"] },
      { id: "voice", label: `${t("settings.title")} · ${t("settings.tab.voice")}`, path: "/settings/voice", icon: Mic, keywords: ["voice", "microphone", "dictation", "read aloud", "speech", "语音", "麦克风", "听写", "朗读"] },
      { id: "backup", label: `${t("settings.title")} · ${t("settings.tab.backup")}`, path: "/settings/backup", icon: ArchiveRestore, keywords: ["backup", "restore", "备份", "恢复"] },
      { id: "storage", label: `${t("settings.title")} · ${t("settings.tab.storage")}`, path: "/settings/storage", icon: HardDrive, keywords: ["storage", "disk", "space", "cache", "clear", "存储", "磁盘", "空间", "缓存", "清除"] },
      { id: "shares", label: `${t("settings.title")} · ${t("settings.tab.shares")}`, path: "/settings/shares", icon: Share2, keywords: ["share", "link", "shared links", "views", "分享", "链接"] },
      ...(savedChat ? [{ id: "share-chat", label: text("Share this chat by a link", "用链接分享此对话"), path: "", icon: Share2, keywords: ["share", "link", "publish", "分享", "链接"], open: () => openShareDialog({ kind: "conversation", sessionId: savedChat }) }] : []),
      { id: "devices", label: `${t("settings.title")} · ${t("settings.tab.machines")}`, path: "/settings/machines", icon: Server, keywords: ["devices", "computers", "pair", "phone", "same setup", "sync", "设备", "电脑", "配对", "手机", "相同配置", "同步"] },
      ...(savedChat ? [{ id: "continue-elsewhere", label: text("Continue this chat on another computer", "在另一台电脑上继续此对话"), path: "", icon: Server, keywords: ["continue", "move", "computer", "handoff", "继续", "移动", "电脑"], open: () => askToContinue(savedChat) }] : []),
      { id: "import", label: `${t("settings.title")} · ${t("settings.tab.import")}`, path: "/settings/import", icon: Import, keywords: ["import", "claude code", "codex", "cursor", "导入"] },
      { id: "hooks", label: `${t("settings.title")} · ${t("settings.tab.hooks")}`, path: "/settings/hooks", icon: Workflow, keywords: ["hooks", "events", "automation", "事件", "自动运行"] },
      { id: "settings", label: t("settings.title"), path: "/settings/general", icon: Settings },
      { id: "simple-view", label: simpleView ? text("Switch to the full view", "切换到完整视图") : text("Switch to the simple view", "切换到简洁视图"), path: "", icon: LayoutList, keywords: ["simple view", "full view", "beginner", "interface", "简洁视图", "完整视图", "界面"], open: () => { void toggleSimpleView(); } },
      { id: "hide-personal", label: hidePersonal ? text("Show personal information", "显示个人信息") : text("Hide personal information", "隐藏个人信息"), path: "", icon: EyeOff, keywords: ["privacy", "screen sharing", "name", "email", "account", "隐私", "共享屏幕", "姓名", "邮箱", "账号"], open: () => { void toggleHidePersonal(); } },
      { id: "project-commands", label: text("Commands of this project", "此项目的命令"), path: "", icon: SquareTerminal, keywords: ["run", "start", "test", "build", "install", "prepare", "worktree", "运行", "启动", "测试", "构建", "安装", "准备"], open: () => { if (!openProjectCommands()) showToast(text("Open a chat first", "请先打开一个对话"), { tone: "warn" }); } },
      { id: "folder-trust", label: text("Files this folder brings", "这个文件夹带有的文件"), path: "", icon: FolderKey, keywords: ["trust", "review", "agents.md", "hooks", "mcp", "信任", "查看", "指令"], open: () => { if (!openFolderReview(null)) showToast(text("Open a chat first", "请先打开一个对话"), { tone: "warn" }); } },
      { id: "report-problem", label: text("Report a problem", "报告问题"), path: "", icon: Bug, keywords: ["bug", "feedback", "diagnostics", "反馈", "诊断"], open: openReportProblem },
      { id: "routines", label: text("Routines", "Routine"), path: "", icon: Repeat2, keywords: ["routine", "repeat", "schedule", "workflow", "recurring", "重复", "定时", "流程"], open: () => openRoutines() },
      ...(savedChat ? [{ id: "save-routine", label: text("Save this chat as a routine", "将此对话存为 routine"), path: "", icon: Repeat2, keywords: ["routine", "repeat", "重复", "流程"], open: () => saveAsRoutine(savedChat) }] : []),
      ...(recording ? [{ id: "stop-recording", label: text("Stop recording", "停止录制"), path: "", icon: Square, keywords: ["record", "demonstrate", "finish", "录制", "演示", "结束"], open: stopRecording }] : []),
      ...(canShowOnce && !recording ? [{ id: "show-once", label: text("Show a task once in the App's browser", "在 App 的浏览器里演示一遍"), path: "", icon: CircleDot, keywords: ["record", "routine", "demonstrate", "录制", "演示"], open: showOnce }] : []),
      ...(smallWindow ? [{ id: "small-window", label: smallWindow.label, path: "", icon: PictureInPicture2, keywords: ["small window", "mini window", "always on top", "floating", "小窗口", "置顶", "悬浮"], open: () => smallWindow.run() }] : []),
      ...(openPulls ? [{ id: "pull-requests", label: text("Pull requests of this repository", "此仓库的拉取请求"), path: "", icon: GitPullRequest, keywords: ["pull requests", "github", "merge requests", "gitlab", "review", "merge", "pr", "mr", "拉取请求", "合并请求", "合并", "审阅"], open: openPulls }] : []),
    ],
    [t, text, openPulls, simpleView, hidePersonal, savedChat, canShowOnce, recording, smallWindow],
  );

  const allMatchedNewSession = matchesPaletteTokens(
    `${t("nav.new_chat")} new chat session 新会话`,
    search,
  );
  const allMatchedNewPrivateChat = matchesPaletteTokens("new private chat session incognito 新建私密对话 会话", search);

  const allMatchedPages = useMemo(
    () =>
      pages.filter((p) =>
        matchesPaletteTokens(`${p.label} ${p.id} ${(p.keywords ?? []).join(" ")}`, search),
      ),
    [pages, search],
  );

  const sessions = useMemo(() => {
    if (!wantsSessionSearch) return [];
    if (activeTab === "all" && !trimmedSearch) return allMatchedSessions.slice(0, IDLE_ALL_SESSIONS);
    return allMatchedSessions;
  }, [wantsSessionSearch, activeTab, trimmedSearch, allMatchedSessions]);

  const extraServerHits = wantsSessionSearch ? allExtraServerHits : [];

  const filteredProjects = useMemo(() => {
    if (activeTab !== "projects" && !(activeTab === "all" && trimmedSearch)) return [];
    return allMatchedProjects.slice(0, activeTab === "projects" ? 40 : 8);
  }, [activeTab, trimmedSearch, allMatchedProjects]);

  const filteredPrograms = useMemo(() => {
    if (activeTab !== "programs" && !(activeTab === "all" && trimmedSearch)) return [];
    return allMatchedPrograms.slice(0, activeTab === "programs" ? 40 : 8);
  }, [activeTab, trimmedSearch, allMatchedPrograms]);

  const showNewSession =
    (activeTab === "all" || activeTab === "pages" || activeTab === "sessions") &&
    allMatchedNewSession;

  const showNewPrivateChat =
    (activeTab === "all" || activeTab === "pages" || activeTab === "sessions") &&
    allMatchedNewPrivateChat;

  const filteredPages = useMemo(() => {
    if (activeTab !== "pages" && !(activeTab === "all" && trimmedSearch)) return [];
    return allMatchedPages;
  }, [activeTab, trimmedSearch, allMatchedPages]);

  const tabCounts: Record<PaletteTab, number> = {
    sessions: allMatchedSessions.length + allExtraServerHits.length,
    projects: allMatchedProjects.length,
    programs: allMatchedPrograms.length,
    pages: (allMatchedNewSession ? 1 : 0) + (allMatchedNewPrivateChat ? 1 : 0) + allMatchedPages.length,
    all: 0,
  };
  tabCounts.all = tabCounts.sessions + tabCounts.projects + tabCounts.programs + tabCounts.pages;

  const serverPending =
    wantsSessionSearch &&
    trimmedSearch.length >= 2 &&
    (serverSearch.loading || serverSearch.query !== trimmedSearch);
  const indexPending = wantsSessionSearch && trimmedSearch.length >= 2 && !serverPending
    ? indexPendingText(text, serverSearch.indexPending)
    : null;

  const run = (action: () => void) => {
    onClose();
    action();
  };

  const newChatInProject = (projectId: string) => {
    run(() => {
      const draftId = openNewChat({ fresh: true });
      useSessionStore.getState().setPendingProject(draftId, projectId);
      window.dispatchEvent(new Event("project-changed"));
    });
  };

  const runProgram = (fn: AgenticFunction) => {
    run(() => {
      const pathname = window.location.pathname;
      const onChat = pathname === "/chat" || pathname.startsWith("/s/");
      if (!onChat) {
        setPendingRunFunction({ name: fn.name, cat: fn.category || "" });
        navigate("/chat");
        return;
      }
      void openFunctionForm(fn.name);
    });
  };

  const tabLabels: Record<PaletteTab, string> = {
    all: text("All", "全部"),
    sessions: text("Sessions", "会话"),
    projects: text("Projects", "项目"),
    programs: text("Programs", "程序"),
    pages: text("Pages", "页面"),
  };

  const selectTab = (tab: PaletteTab) => {
    setActiveTab(tab);
    setSelectedValue("");
    requestAnimationFrame(() => {
      commandRef.current?.querySelector<HTMLInputElement>('[data-slot="command-input"]')?.focus();
    });
  };

  const handleInputKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if ((event.key === "ArrowLeft" || event.key === "ArrowRight") && (!search || event.altKey)) {
      event.preventDefault();
      setActiveTab((prev) => stepPaletteTab(prev, event.key === "ArrowLeft" ? -1 : 1));
      setSelectedValue("");
      return;
    }
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      if (selectedValue.startsWith("session:")) {
        event.preventDefault();
        const sessionId = selectedValue.slice("session:".length);
        run(() => openSession(sessionId, { newTab: true }));
      } else if (selectedValue.startsWith("project:")) {
        event.preventDefault();
        const projectId = selectedValue.slice("project:".length);
        newChatInProject(projectId);
      }
    }
  };

  const visibleCount =
    sessions.length +
    extraServerHits.length +
    filteredProjects.length +
    filteredPrograms.length +
    (showNewSession ? 1 : 0) +
    (showNewPrivateChat ? 1 : 0) +
    filteredPages.length;
  const totalCount = tabCounts[activeTab];

  const sessionSelected = selectedValue.startsWith("session:");
  const projectSelected = selectedValue.startsWith("project:");

  const statusLabel = (tone: PaletteSessionTone | null): string | null => {
    if (tone === "working") return text("Running", "运行中");
    if (tone === "needs_input") return text("Needs input", "待输入");
    if (tone === "failed") return text("Failed", "失败");
    return null;
  };

  const visibleProjectLabel = (sessionId: string, fallbackProject?: string): string | undefined => {
    const owner = projectOwners.get(sessionId);
    if (owner) return owner.is_default ? undefined : owner.name;
    if (!fallbackProject || fallbackProject === defaultProject?.name) return undefined;
    return fallbackProject;
  };

  return (
    <CommandDialog
      open
      onOpenChange={handleOpenChange}
      title={text("Search", "搜索")}
      description={text("Search sessions, projects, programs, and pages", "搜索会话、项目、程序和页面")}
      className="top-1/2 -translate-y-1/2 sm:max-w-[580px]"
    >
      <Command
        ref={commandRef}
        shouldFilter={false}
        loop
        value={selectedValue}
        onValueChange={setSelectedValue}
      >
        <CommandInput
          autoFocus
          value={search}
          onValueChange={handleSearchChange}
          onKeyDown={handleInputKeyDown}
          aria-label={text("Search", "搜索")}
          placeholder={text(
            "Search sessions, paste a link, projects, programs, or pages…",
            "搜索会话、粘贴链接、项目、程序或页面…",
          )}
        />

        <div className="overflow-x-auto px-1 pt-2 pb-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
          <ToggleGroup
            type="single"
            variant="segmented"
            value={activeTab}
            onValueChange={(value) => {
              if (value) selectTab(value as PaletteTab);
            }}
            aria-label={text("Search categories", "搜索分类")}
            className="w-max min-w-full sm:w-full"
          >
            {PALETTE_TABS.map((tab) => (
              <ToggleGroupItem key={tab} value={tab} className="shrink-0 whitespace-nowrap px-2.5 sm:flex-1 sm:px-2">
                <span>{tabLabels[tab]}</span>
                {trimmedSearch ? (
                  <span className="hidden text-fs-xs font-normal text-text-muted sm:inline">
                    {tabCounts[tab]}
                  </span>
                ) : null}
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
        </div>

        <CommandList className="h-[min(52vh,360px)] max-h-none">
          {visibleCount === 0 ? (
            <div className="flex h-full flex-col items-center justify-center gap-3 py-10 text-center text-fs-sm text-text-muted">
              <span>
                {serverPending
                  ? text("Searching history…", "正在搜索历史…")
                  : trimmedSearch
                    ? text(`No matches for “${trimmedSearch}”`, `未找到与「${trimmedSearch}」匹配的内容`)
                    : text("No items in this category", "此分类下暂无内容")}
              </span>
              {activeTab !== "all" && tabCounts.all > 0 ? (
                <Button
                  type="button"
                  variant="elevated"
                  size="sm"
                  onClick={() => selectTab("all")}
                >
                  {text(`Search in All (${tabCounts.all})`, `在「全部」中查看 (${tabCounts.all})`)}
                </Button>
              ) : null}
            </div>
          ) : null}

          {sessions.length > 0 && (
            <CommandGroup
              heading={
                !trimmedSearch && activeTab === "all"
                  ? text("Recents", "最近")
                  : text("Sessions", "会话")
              }
            >
              {sessions.map((conv) => {
                const title = displayTitle(conv) || text("Untitled", "未命名");
                const running = Boolean(runningTasks[conv.id] || appActive[conv.id]);
                const tone = sessionStatusTone(conv, running);
                const statusWord = statusLabel(tone);
                const projectLabel = visibleProjectLabel(conv.id, conv.project);
                const harnessLabel = agentName(conv.harness);
                const revealMsgId =
                  parsedLink?.explicitLink && parsedLink.messageId && conv.id === parsedLink.sessionId
                    ? parsedLink.messageId
                    : undefined;
                return (
                  <CommandItem
                    key={conv.id}
                    value={`session:${conv.id}`}
                    onSelect={() =>
                      run(() =>
                        revealMsgId ? openSessionAtMessage(conv.id, revealMsgId) : openSession(conv.id),
                      )
                    }
                  >
                    {conv.channel ? (
                      <ChannelLogo channel={conv.channel} size={16} />
                    ) : projectLabel || conv.harness ? (
                      <Code2 aria-hidden="true" />
                    ) : (
                      <MessageSquare aria-hidden="true" />
                    )}
                    <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                      <span className="flex min-w-0 items-center gap-1.5">
                        {conv.channel ? (
                          <span className="sr-only">{channelBrand(conv.channel)}: </span>
                        ) : null}
                        <span className="truncate">
                          <HighlightText text={title} query={trimmedSearch} />
                        </span>
                        {conv.pinned ? (
                          <Pin className="size-3 shrink-0 text-text-muted" aria-hidden="true" />
                        ) : null}
                        {projectLabel ? (
                          <span className="max-w-[140px] shrink-0 truncate text-fs-xs text-text-muted">
                            · <HighlightText text={projectLabel} query={trimmedSearch} />
                          </span>
                        ) : null}
                        {harnessLabel ? (
                          <span className={MENU_TAG}>{harnessLabel}</span>
                        ) : null}
                        {conv.archived ? (
                          <span className={MENU_TAG}>{text("Archived", "已归档")}</span>
                        ) : null}
                      </span>
                      {(() => {
                        const preview = trimmedSearch ? cleanPreviewText(conv.preview) : "";
                        return preview ? (
                          <span className="truncate text-fs-xs text-text-muted">
                            <HighlightText text={preview} query={trimmedSearch} />
                          </span>
                        ) : null;
                      })()}
                    </span>
                    <CommandShortcut className="inline-flex shrink-0 items-center gap-1.5 tracking-normal">
                      {tone ? (
                        <span className={INDICATOR_DOT_CLASS[tone]} aria-hidden="true" />
                      ) : null}
                      <span>
                        {statusWord ?? formatRelativeTime(activityTs(conv), locale)}
                      </span>
                    </CommandShortcut>
                  </CommandItem>
                );
              })}
            </CommandGroup>
          )}

          {extraServerHits.length > 0 && (
            <CommandGroup heading={text("Message & archive matches", "正文与已归档命中")}>
              {extraServerHits.map((hit) => {
                const title = hit.session_title || hit.session_id;
                const ts = hit.updated_at || hit.timestamp || 0;
                const projectLabel = visibleProjectLabel(hit.session_id, hit.project);
                return (
                  <CommandItem
                    key={`hit:${hit.session_id}:${hit.message_id ?? "title"}`}
                    value={`hit:${hit.session_id}:${hit.message_id ?? "title"}`}
                    onSelect={() =>
                      run(() => openSessionAtMessage(hit.session_id, hit.message_id ?? undefined))
                    }
                  >
                    {hit.channel ? (
                      <ChannelLogo channel={hit.channel} size={16} />
                    ) : (
                      <MessageSquare aria-hidden="true" />
                    )}
                    <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                      <span className="flex min-w-0 items-center gap-1.5">
                        <span className="truncate">
                          <HighlightText text={title} query={trimmedSearch} />
                        </span>
                        {projectLabel ? (
                          <span className="max-w-[140px] shrink-0 truncate text-fs-xs text-text-muted">
                            · <HighlightText text={projectLabel} query={trimmedSearch} />
                          </span>
                        ) : null}
                        {hit.archived ? (
                          <span className={MENU_TAG}>{text("Archived", "已归档")}</span>
                        ) : null}
                      </span>
                      {(() => {
                        const preview = cleanPreviewText(hit.preview);
                        return preview ? (
                          <span className="truncate text-fs-xs text-text-muted">
                            <HighlightText text={preview} query={trimmedSearch} />
                          </span>
                        ) : null;
                      })()}
                    </span>
                    <CommandShortcut className="shrink-0 tracking-normal">
                      {formatRelativeTime(ts, locale)}
                    </CommandShortcut>
                  </CommandItem>
                );
              })}
            </CommandGroup>
          )}

          {filteredProjects.length > 0 && (
            <CommandGroup heading={text("Projects", "项目")}>
              {filteredProjects.map((project) => {
                const count = project.unarchived_session_count ?? project.session_count;
                const shortPath = shortenHomePath(project.path);
                return (
                  <CommandItem
                    key={`project:${project.id}`}
                    value={`project:${project.id}`}
                    onSelect={() =>
                      run(() => navigate(`/projects?project=${encodeURIComponent(project.id)}`))
                    }
                  >
                    <ProjectIcon logoUrl={project.logo_url} icon={project.icon} size={16} />
                    <span className="flex min-w-0 flex-1 items-center gap-1.5">
                      <span className="truncate">
                        <HighlightText text={project.name} query={trimmedSearch} />
                      </span>
                      {shortPath ? (
                        <span className="truncate text-fs-xs text-text-muted">
                          · <HighlightText text={shortPath} query={trimmedSearch} />
                        </span>
                      ) : null}
                    </span>
                    {typeof count === "number" ? (
                      <CommandShortcut className="shrink-0 tracking-normal">
                        {text(`${count} chats`, `${count} 个会话`)}
                      </CommandShortcut>
                    ) : null}
                  </CommandItem>
                );
              })}
            </CommandGroup>
          )}

          {filteredPrograms.length > 0 && (
            <CommandGroup heading={text("Programs", "程序")}>
              {filteredPrograms.map((fn) => (
                <CommandItem
                  key={`program:${fn.name}`}
                  value={`program:${fn.name}`}
                  onSelect={() => runProgram(fn)}
                >
                  <Code2 aria-hidden="true" />
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="truncate">
                      <HighlightText text={fn.name} query={trimmedSearch} />
                    </span>
                    {fn.description ? (
                      <span className="truncate text-fs-xs text-text-muted">
                        <HighlightText text={fn.description} query={trimmedSearch} />
                      </span>
                    ) : null}
                  </span>
                  {fn.category ? (
                    <CommandShortcut className="shrink-0 tracking-normal">
                      {fn.category}
                    </CommandShortcut>
                  ) : null}
                </CommandItem>
              ))}
            </CommandGroup>
          )}

          {(showNewSession || showNewPrivateChat || filteredPages.length > 0) && (
            <CommandGroup
              heading={activeTab === "pages" ? text("Pages", "页面") : text("Actions", "操作")}
            >
              {showNewSession ? (
                <CommandItem
                  value="action:new-chat"
                  onSelect={() => run(() => { openNewChat(); })}
                >
                  <MessageSquarePlus aria-hidden="true" />
                  <span>{t("nav.new_chat")}</span>
                  {newChatKeys ? (
                    <CommandShortcut>{newChatKeys}</CommandShortcut>
                  ) : null}
                </CommandItem>
              ) : null}
              {showNewPrivateChat ? (
                <CommandItem
                  value="action:new-private-chat"
                  onSelect={() => run(() => { openNewPrivateChat(); })}
                >
                  <SolarIcon name="ghost" size={16} aria-hidden="true" />
                  <span>{text("New private chat", "新建私密对话")}</span>
                  {newPrivateChatKeys ? (
                    <CommandShortcut>{newPrivateChatKeys}</CommandShortcut>
                  ) : null}
                </CommandItem>
              ) : null}
              {filteredPages.map((page) => (
                <CommandItem
                  key={page.id}
                  value={`page:${page.id}`}
                  onSelect={() => run(page.open ?? (() => navigate(page.path)))}
                >
                  <page.icon aria-hidden="true" />
                  <span className="truncate">
                    <HighlightText text={page.label} query={trimmedSearch} />
                  </span>
                </CommandItem>
              ))}
            </CommandGroup>
          )}
        </CommandList>

        <CommandSeparator />
        {indexPending ? (
          <div className="px-2.5 pt-2 text-fs-xs text-text-muted">{indexPending}</div>
        ) : null}
        <div className="flex items-center justify-between gap-2 px-2.5 py-2 text-fs-xs text-text-muted">
          <div className="flex flex-wrap items-center gap-x-3.5 gap-y-1">
            <span className="inline-flex items-center gap-1.5">
              <Kbd>Esc</Kbd>
              <span>{text("Close", "关闭")}</span>
            </span>
            <span className="inline-flex items-center gap-1.5">
              <KbdGroup>
                {categoryShortcutKeys(search.length > 0, resolved.platform).map((cap) => (
                  <Kbd key={cap}>{cap}</Kbd>
                ))}
              </KbdGroup>
              <span>{text("Category", "分类")}</span>
            </span>
            {sessionSelected ? (
              <span className="inline-flex items-center gap-1.5">
                <Kbd>{modEnterCap}</Kbd>
                <span>{text("New tab", "新标签页")}</span>
              </span>
            ) : projectSelected ? (
              <span className="inline-flex items-center gap-1.5">
                <Kbd>{modEnterCap}</Kbd>
                <span>{text("New chat", "新建会话")}</span>
              </span>
            ) : null}
            <span className="inline-flex items-center gap-1.5">
              <Kbd>↵</Kbd>
              <span>{text("Open", "打开")}</span>
            </span>
          </div>
          {serverPending ? (
            <span className="shrink-0 whitespace-nowrap">{text("Searching history…", "正在搜索历史…")}</span>
          ) : trimmedSearch ? (
            <span className="shrink-0 whitespace-nowrap">
              {visibleCount < totalCount
                ? text(`Showing ${visibleCount} of ${totalCount}`, `显示 ${visibleCount} / ${totalCount} 项`)
                : text(visibleCount === 1 ? "1 result" : `${visibleCount} results`, `${visibleCount} 条结果`)}
            </span>
          ) : null}
        </div>
      </Command>
    </CommandDialog>
  );
}
