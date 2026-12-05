"use client";

// Cmd/Ctrl+K: jump to a session or a page, or start a new chat, without
// reaching for the sidebar. Sessions are matched on their title, preview and
// project, the same fields the History page searches.

import { useEffect, useMemo, useState, type ComponentType } from "react";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { defaultFilter } from "cmdk";
import {
  Blocks,
  Bot,
  Brain,
  CalendarDays,
  Code2,
  Cpu,
  FolderKanban,
  History,
  MessageSquare,
  MessageSquarePlus,
  Plug,
  Puzzle,
  Settings,
  ShieldCheck,
  type LucideProps,
} from "lucide-react";
import {
  CommandDialog,
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandShortcut,
} from "@/components/ui/command";
import { activityTs, displayTitle } from "@/components/sidebar/sessions/helpers";
import { ChannelLogo } from "@/components/channels/channel-logo";
import { channelBrand } from "@/lib/channels/channel-brands";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { useSessionStore } from "@/lib/session-store";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { openNewChat, openSession } from "@/lib/tabs/navigation/open-session";
import { openSessionAtMessage } from "@/lib/chat/history/reveal-message";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { paletteOpensFrom, paletteSessions } from "@/lib/command-palette";
import { registerShortcut } from "@/lib/keybindings/registry";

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
  match_kind?: "title" | "message";
}

type Icon = ComponentType<LucideProps>;

// Items carry their searchable words in `keywords`; the item value is an id
// and must not take part in matching.
const filterByKeywords = (_value: string, search: string, keywords?: string[]) =>
  defaultFilter((keywords ?? []).join(" "), search);

export function CommandPalette() {
  const { t, text, locale } = useTranslation();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [serverSearch, setServerSearch] = useState<{ query: string; results: ServerSearchHit[] }>({ query: "", results: [] });
  const conversations = useSessionStore((s) => s.conversations);
  const runningTasks = useSessionStore((s) => s.runningTasks);
  const appActive = useAppActivity((s) => s.bySession);

  const handleOpenChange = (next: boolean) => {
    setOpen(next);
    if (!next) {
      setSearch("");
      setServerSearch({ query: "", results: [] });
    }
  };

  useEffect(() => {
    const q = search.trim();
    if (!open || q.length < 2) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void wsRequest<{ results?: ServerSearchHit[] }>(
        "search_messages",
        {
          query: q,
          include_titles: true,
          include_archived: true,
          group_by_session: true,
          limit: 25,
        },
        "search_results",
        { requestId: true, signal: controller.signal },
      ).then((res) => {
        if (controller.signal.aborted) return;
        setServerSearch({ query: q, results: Array.isArray(res?.results) ? res.results : [] });
      }).catch(() => {
        if (!controller.signal.aborted) setServerSearch({ query: q, results: [] });
      });
    }, 180);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [open, search]);

  useEffect(() => {
    // Capture, so a focused editor cannot swallow the shortcut first.
    const offKey = registerShortcut("app.commandPalette", (event) => {
      if (!paletteOpensFrom(event.target)) return false;
      setOpen((value) => {
        if (value) {
          setSearch("");
          setServerSearch({ query: "", results: [] });
        }
        return !value;
      });
      return true;
    }, { capture: true });
    // A focused native web tab never delivers the key here; the desktop shell
    // forwards it instead.
    const offWebTab = desktopBridge()?.webTab.onCommand?.((command) => {
      if (command.command === "palette") {
        setOpen((value) => {
          if (value) {
            setSearch("");
            setServerSearch({ query: "", results: [] });
          }
          return !value;
        });
      }
    });
    return () => {
      offKey();
      offWebTab?.();
    };
  }, []);

  const sessions = useMemo(
    () => (open ? paletteSessions(Object.values(conversations), search) : []),
    [open, conversations, search],
  );
  const extraServerHits = useMemo(() => {
    const q = search.trim();
    if (!open || q.length < 2 || serverSearch.query !== q || !serverSearch.results.length) return [];
    const localIds = new Set(sessions.map((s) => s.id));
    return serverSearch.results.filter((h) => h.session_id && (!localIds.has(h.session_id) || h.match_kind === "message"));
  }, [open, search, serverSearch, sessions]);

  const pages: Array<{ id: string; label: string; path: string; icon: Icon; keywords?: string[] }> = [
    { id: "agents", label: t("nav.agents"), path: "/agents", icon: Bot },
    { id: "programs", label: text("Programs", "程序"), path: "/programs", icon: Code2, keywords: ["programs", "程序"] },
    { id: "skills", label: t("nav.skills"), path: "/skills", icon: Cpu },
    { id: "mcp", label: "MCP", path: "/mcp", icon: Plug, keywords: ["mcp"] },
    { id: "plugins", label: text("Plugins", "插件"), path: "/plugins", icon: Puzzle, keywords: ["plugins", "插件"] },
    { id: "applications", label: text("Applications", "应用"), path: "/applications", icon: Blocks },
    { id: "projects", label: t("nav.projects"), path: "/projects", icon: FolderKanban },
    { id: "history", label: t("nav.history"), path: "/chats", icon: History },
    { id: "memory", label: t("nav.memory"), path: "/memory", icon: Brain },
    { id: "tasks", label: t("nav.tasks"), path: "/tasks", icon: CalendarDays },
    { id: "permissions", label: `${t("settings.title")} · ${t("settings.tab.permissions")}`, path: "/settings/permissions", icon: ShieldCheck, keywords: ["permissions", "access", "accessibility", "screen recording", "权限", "屏幕录制", "辅助功能"] },
    { id: "settings", label: t("settings.title"), path: "/settings/general", icon: Settings },
  ];

  const run = (action: () => void) => {
    handleOpenChange(false);
    action();
  };

  return (
    <CommandDialog
      open={open}
      onOpenChange={handleOpenChange}
      title={text("Command palette", "命令面板")}
      description={text("Search sessions and pages", "搜索会话和页面")}
    >
      <Command filter={filterByKeywords} loop>
        <CommandInput
          value={search}
          onValueChange={setSearch}
          placeholder={text("Search sessions and pages…", "搜索会话和页面…")}
        />
        <CommandList>
          <CommandEmpty>{text("No matches", "没有匹配项")}</CommandEmpty>
          <CommandGroup heading={text("Actions", "操作")}>
            <CommandItem
              value="action:new-chat"
              keywords={[t("nav.new_chat"), "new chat", "新会话"]}
              onSelect={() => run(() => { openNewChat(); })}
            >
              <MessageSquarePlus />
              <span>{t("nav.new_chat")}</span>
            </CommandItem>
            {pages.map((page) => (
              <CommandItem
                key={page.id}
                value={`page:${page.id}`}
                keywords={[page.label, page.id, ...(page.keywords ?? [])]}
                onSelect={() => run(() => navigate(page.path))}
              >
                <page.icon />
                <span>{page.label}</span>
              </CommandItem>
            ))}
          </CommandGroup>
          {sessions.length > 0 && (
            <CommandGroup heading={text("Sessions", "会话")}>
              {sessions.map((conv) => {
                const title = displayTitle(conv) || text("Untitled", "未命名");
                return (
                  <CommandItem
                    key={conv.id}
                    value={`session:${conv.id}`}
                    keywords={[title, conv.preview || "", conv.project || "", channelBrand(conv.channel)]}
                    onSelect={() => run(() => openSession(conv.id))}
                  >
                    {conv.channel ? <ChannelLogo channel={conv.channel} size={16} /> : <MessageSquare />}
                    <span className="min-w-0 truncate">
                      {conv.channel ? <span className="sr-only">{channelBrand(conv.channel)}: </span> : null}
                      {title}
                    </span>
                    {runningTasks[conv.id] || appActive[conv.id] ? (
                      <CommandShortcut>{text("Running", "运行中")}</CommandShortcut>
                    ) : (
                      <CommandShortcut>{formatRelativeTime(activityTs(conv), locale)}</CommandShortcut>
                    )}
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
                return (
                  <CommandItem
                    key={`hit:${hit.session_id}:${hit.message_id ?? "title"}`}
                    value={`hit:${hit.session_id}:${hit.message_id ?? "title"}`}
                    keywords={[title, hit.preview || "", hit.project || "", search]}
                    onSelect={() => run(() => openSessionAtMessage(hit.session_id, hit.message_id ?? undefined))}
                  >
                    {hit.channel ? <ChannelLogo channel={hit.channel} size={16} /> : <MessageSquare />}
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="flex items-center gap-1.5 min-w-0">
                        <span className="truncate">{title}</span>
                        {hit.archived ? (
                          <span className="shrink-0 rounded border border-border px-1 text-[10px] text-text-muted">
                            {text("Archived", "已归档")}
                          </span>
                        ) : null}
                      </span>
                      {hit.preview ? (
                        <span className="truncate text-fs-xs text-text-muted">{hit.preview}</span>
                      ) : null}
                    </span>
                    <CommandShortcut>
                      {hit.project ? `${hit.project} · ` : ""}{formatRelativeTime(ts, locale)}
                    </CommandShortcut>
                  </CommandItem>
                );
              })}
            </CommandGroup>
          )}
        </CommandList>
      </Command>
    </CommandDialog>
  );
}
