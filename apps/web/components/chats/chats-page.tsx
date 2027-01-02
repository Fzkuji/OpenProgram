"use client";

/**
 * /chats — list of past conversations.
 *
 * Shell mirrors /programs and /memory: sticky topbar with title +
 * toolbar (search, New chat), a SecondaryRail on the left with quick
 * date / channel filters, content column on the right showing chats
 * grouped by recency.
 *
 * Data comes from the SAME source as the sidebar Recents list: the
 * session store, which the runtime-bridge keeps authoritative from the
 * `sessions_list` WS event. This page used to open a second WebSocket
 * and maintain its own summary map, which drifted from the sidebar
 * (dropped `archived` / `updated_at`, so the status filter was dead and
 * recency was computed off creation time).
 */
import { useEffect, useId, useMemo, useRef, useState } from "react";
import styles from "./chats-page.module.css";
import { SearchInput } from "@/components/ui/search-input";
import { RailCount, RailGroupLabel, RailItem, SecondaryRail } from "@/components/ui/secondary-rail";
import {
  CheckSquare,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  ChevronUp,
  MoreHorizontal,
  Pin,
  SlidersHorizontal,
  Square,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { HoverTip } from "@/components/ui/tooltip";
import { copyText } from "@/lib/clipboard";
import { useContinueElsewhere } from "@/lib/own-computers/use-continue-elsewhere";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { indexPendingText } from "@/lib/chat/search-index-pending";
import { decodeHtmlEntities, stripPreviewMarkdown } from "@/lib/format-utils/inline-text";
import { showToast } from "@/lib/format-utils/toast";
import { cn } from "@/lib/utils";
import { ChannelLogo } from "@/components/channels/channel-logo";
import { channelBrand } from "@/lib/channels/channel-brands";
import { Card, CardContent } from "@/components/ui/card";
import { useTranslation } from "@/lib/i18n";
import { agoText, lastDays } from "@/lib/i18n/format";
import { useHidePersonal } from "@/lib/interface-view/store";
import { usePhoneViewport } from "@/lib/layout/phone";
import { parseAttachments } from "@/lib/chat/transcript/message-attachments";
import { AGO, LOCAL_DAY, useNow } from "@/lib/clock/use-now";
import { pushPath } from "@/lib/nav/shallow-nav";
import { useSessionStore, type ConvSummary } from "@/lib/session-store";
import { conversationRows } from "@/lib/session-store/conversation-table";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { requestMoreSessions } from "@/lib/net/ws/session-list-requests";
import { wsFire, wsRequest } from "@/lib/net/ws/ws-request";
import { moveChatToProject } from "@/lib/projects/move-chat";
import { openSessionAtMessage } from "@/lib/chat/history/reveal-message";
import { parseSessionLink } from "@/lib/session-link";
import {
  type BucketKey,
  activityTs,
  bucketIsOlder,
  bucketKey,
  bucketLabel,
  bucketSortKey,
  displayTitle,
  labelFor,
} from "@/components/sidebar/sessions/helpers";
import {
  ClockIcon,
  MessageCircleIcon,
} from "@/components/animated-icons";
import { SimpleSelect } from "@/components/ui/select";
import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { agentName, OPENPROGRAM_HARNESS, outsideAgent } from "@/lib/models/harnesses";

type SortKey = "recent" | "oldest" | "title";
type StatusFilter = "all" | "active" | "archived";

/** Where a chat comes from: an outside agent it runs in or whose app it
 *  was synced from (Codex, Claude, DeepSeek Harness), else OpenProgram. */
function sourceOf(conv: ConvSummary): string {
  return outsideAgent(conv) ?? OPENPROGRAM_HARNESS;
}

type FilterId = "all" | "today" | "past7" | "older";

/** An open group lists this many chats, then "Show all N". */
const GROUP_PREVIEW = 8;
/** Initial and incremental page size for flat/ungrouped chat lists. */
export const FLAT_PAGE_SIZE = 60;
const GROUP_CHOICE_KEY = "chatsGroupsOpen";

function readGroupChoice(): Record<string, boolean> {
  try {
    const raw = window.localStorage.getItem(GROUP_CHOICE_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? (parsed as Record<string, boolean>) : {};
  } catch {
    return {};
  }
}

function writeGroupChoice(choice: Record<string, boolean>) {
  try { window.localStorage.setItem(GROUP_CHOICE_KEY, JSON.stringify(choice)); } catch { /* per-viewer convenience only */ }
}

interface ServerChatHit {
  session_id: string;
  session_title?: string;
  message_id?: string | null;
  preview?: string;
  archived?: boolean;
  project?: string;
  updated_at?: number;
  timestamp?: number;
  channel?: string | null;
  harness?: string | null;
  match_kind?: "title" | "message" | "link";
}

interface ServerSearchAnswer {
  results?: ServerChatHit[];
  has_more?: boolean;
  next_offset?: number | null;
  index_pending?: number;
}

export function ChatsPage({
  embedded,
  query: queryProp,
  include,
  projectId,
  projects,
  rail = true,
}: {
  embedded?: boolean;
  query?: string;
  /** Keep only these chats, e.g. one project's. */
  include?: (conv: ConvSummary) => boolean;
  /** Project ID for scoped server-side full-text search. */
  projectId?: string;
  /** Available target projects for bulk move in organize mode. */
  projects?: readonly { id: string; name: string }[];
  /** The left rail of recency filters; off inside a project, where the
   *  list stays grouped by recency instead. */
  rail?: boolean;
} = {}) {
  const { t, text } = useTranslation();
  // Same store the sidebar Recents list reads — one pipeline, no second
  // WebSocket. Adds / renames / deletes / archive flags land here the
  // moment the runtime-bridge processes `sessions_list`.
  const conversations = useSessionStore((s) => conversationRows(s.conversations));
  const runningTasks = useSessionStore((s) => s.runningTasks ?? EMPTY_RUNNING);
  const archivedLoaded = useSessionStore((s) => s.archivedLoaded);
  const loadingMoreSessions = useSessionStore((s) => s.loadingMoreSessions);
  const wsOpen = useSessionStore((s) => s.wsStatus === "open");
  const [localQuery, setLocalQuery] = useState("");
  const query = queryProp !== undefined ? queryProp : localQuery;
  const setQuery = setLocalQuery;
  const [filter, setFilter] = useState<FilterId>("all");
  const [sort, setSort] = useState<SortKey>("recent");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [sourceFilter, setSourceFilter] = useState<string>("all");
  const [serverSearch, setServerSearch] = useState<{
    query: string;
    results: ServerChatHit[];
    hasMore: boolean;
    nextOffset: number | null;
    indexPending?: number;
  }>({ query: "", results: [], hasMore: false, nextOffset: null });
  const [loadingMoreHits, setLoadingMoreHits] = useState(false);
  const phone = usePhoneViewport();
  const contentRef = useRef<HTMLDivElement>(null);
  const [narrowContainer, setNarrowContainer] = useState(false);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [organize, setOrganize] = useState(false);
  const compactFilters = phone || narrowContainer;

  useEffect(() => {
    const el = contentRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const sync = (width: number) => {
      if (width > 0) setNarrowContainer(width <= 520);
    };
    sync(el.clientWidth);
    const observer = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect.width ?? el.clientWidth;
      sync(width);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false);
  const [pendingDeleteChat, setPendingDeleteChat] = useState<ConvSummary | null>(null);
  const [moveProjectId, setMoveProjectId] = useState("");
  const requestedArchiveRef = useRef(false);

  // Hydrate archived sessions on demand when History is opened.
  useEffect(() => {
    if (!wsOpen || archivedLoaded) {
      requestedArchiveRef.current = false;
      return;
    }
    if (!loadingMoreSessions && !requestedArchiveRef.current) {
      requestedArchiveRef.current = true;
      requestMoreSessions({ includeArchived: true });
    }
  }, [wsOpen, archivedLoaded, loadingMoreSessions]);

  // Names this field, so its newer query replaces one still waiting on the server.
  const searchScope = useId();
  // Debounced server-side full-text search across titles, message content, and archived chats.
  useEffect(() => {
    const q = query.trim();
    if (q.length < 2) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void wsRequest<ServerSearchAnswer>(
        "search_messages",
        {
          query: q,
          search_scope: searchScope,
          project_id: projectId,
          include_titles: true,
          include_archived: true,
          group_by_session: true,
          limit: 50,
          offset: 0,
        },
        "search_results",
        { requestId: true, signal: controller.signal },
      ).then((res) => {
        if (controller.signal.aborted) return;
        setServerSearch({
          query: q,
          results: Array.isArray(res?.results) ? res.results : [],
          hasMore: !!res?.has_more,
          nextOffset: typeof res?.next_offset === "number" ? res.next_offset : null,
          indexPending: res?.index_pending,
        });
      }).catch(() => {
        if (!controller.signal.aborted) {
          setServerSearch({ query: q, results: [], hasMore: false, nextOffset: null });
        }
      });
    }, 180);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [query, projectId, searchScope]);

  const activeSearchQuery = query.trim();
  const searchingServer = activeSearchQuery.length >= 2 && serverSearch.query !== activeSearchQuery;
  const canLoadMoreHits = activeSearchQuery.length >= 2
    && serverSearch.query === activeSearchQuery
    && serverSearch.hasMore
    && serverSearch.nextOffset !== null;

  const indexPending = activeSearchQuery.length >= 2 && !searchingServer
    ? indexPendingText(text, serverSearch.indexPending)
    : null;

  async function loadMoreServerHits() {
    if (!canLoadMoreHits || loadingMoreHits) return;
    const targetQuery = activeSearchQuery;
    const offset = serverSearch.nextOffset ?? serverSearch.results.length;
    setLoadingMoreHits(true);
    try {
      const res = await wsRequest<ServerSearchAnswer>(
        "search_messages",
        {
          query: targetQuery,
          project_id: projectId,
          include_titles: true,
          include_archived: true,
          group_by_session: true,
          limit: 50,
          offset,
        },
        "search_results",
        { requestId: true },
      );
      setServerSearch((prev) => {
        if (prev.query !== targetQuery) return prev;
        const incoming = Array.isArray(res?.results) ? res.results : [];
        const seen = new Set(prev.results.map((r) => `${r.session_id}:${r.message_id ?? ""}`));
        const merged = [...prev.results];
        for (const item of incoming) {
          const key = `${item.session_id}:${item.message_id ?? ""}`;
          if (!seen.has(key)) {
            seen.add(key);
            merged.push(item);
          }
        }
        return {
          query: targetQuery,
          results: merged,
          hasMore: !!res?.has_more,
          nextOffset: typeof res?.next_offset === "number" ? res.next_offset : null,
          indexPending: res?.index_pending,
        };
      });
    } catch {
      // Ignore transient pagination errors; user can retry.
    } finally {
      setLoadingMoreHits(false);
    }
  }

  const serverHits = useMemo(() => {
    const q = query.trim();
    return q.length >= 2 && serverSearch.query === q ? serverSearch.results : [];
  }, [query, serverSearch]);

  const serverHitMap = useMemo(() => {
    const m = new Map<string, ServerChatHit>();
    for (const h of serverHits) {
      if (h.session_id && !m.has(h.session_id)) m.set(h.session_id, h);
    }
    return m;
  }, [serverHits]);

  // Buckets are calendar days; every row in one pass is bucketed against
  // the same instant, renewed at local midnight so a page left open
  // overnight does not keep yesterday's rows under "Today".
  const nowTs = Math.floor(useNow(LOCAL_DAY) / 1000);

  const untitled = t("sidebar.untitled");

  const linkRef = useMemo(() => {
    const trimmed = query.trim();
    return trimmed ? parseSessionLink(trimmed) : null;
  }, [query]);

  // Per-bucket counts for the nav badges (always computed against the
  // search-filtered list so the counts agree with what's visible).
  const searched = useMemo(() => {
    const q = query.trim().toLowerCase();
    const byId = new Map<string, ConvSummary>();
    for (const c of conversations) {
      if (include && !include(c)) continue;
      if (
        !q ||
        `${channelBrand(c.channel)} ${labelFor(c, untitled)} ${c.id}`.toLowerCase().includes(q) ||
        (linkRef !== null && c.id.toLowerCase() === linkRef.sessionId.toLowerCase()) ||
        serverHitMap.has(c.id)
      ) {
        byId.set(c.id, c);
      }
    }
    if (q) {
      for (const hit of serverHits) {
        if (!hit.session_id || byId.has(hit.session_id)) continue;
        byId.set(hit.session_id, {
          id: hit.session_id,
          title: hit.session_title || hit.session_id,
          updated_at: hit.updated_at || hit.timestamp || 0,
          archived: !!hit.archived,
          project: hit.project || "",
          channel: hit.channel || undefined,
          harness: hit.harness || undefined,
          preview: hit.preview || null,
        });
      }
    }
    let arr = Array.from(byId.values());
    if (sourceFilter !== "all") arr = arr.filter((c) => sourceOf(c) === sourceFilter);
    if (statusFilter === "active") {
      arr = arr.filter((c) => !c.archived);
    } else if (statusFilter === "archived") {
      arr = arr.filter((c) => !!c.archived);
    }
    arr = [...arr].sort((a, b) => {
      // "recent" / "oldest" follow last activity, like the sidebar's
      // recency sort — a conversation you replied in today is recent
      // even if it was created months ago. Pinned chats surface first
      // under recent sort so they match the sidebar mental model.
      if (sort === "recent") {
        const pinDelta = Number(Boolean(b.pinned)) - Number(Boolean(a.pinned));
        if (pinDelta) return pinDelta;
        return activityTs(b) - activityTs(a);
      }
      if (sort === "oldest") return activityTs(a) - activityTs(b);
      return labelFor(a, untitled).localeCompare(labelFor(b, untitled));
    });
    return arr;
  }, [conversations, include, query, statusFilter, sourceFilter, sort, untitled, serverHits, serverHitMap]);

  const scopedTotal = useMemo(() => {
    if (!include) return conversations.length;
    let total = 0;
    for (const c of conversations) {
      if (include(c)) total += 1;
    }
    return total;
  }, [conversations, include]);

  // The agents chats here come from; the Source select shows only when
  // there is more than OpenProgram.
  const sources = useMemo(() => {
    const found = new Set<string>();
    for (const c of conversations) found.add(sourceOf(c));
    found.delete(OPENPROGRAM_HARNESS);
    return [...found].sort();
  }, [conversations]);

  const counts = useMemo(() => {
    const c: Record<FilterId, number> = { all: searched.length, today: 0, past7: 0, older: 0 };
    for (const x of searched) {
      const k = bucketKey(activityTs(x), nowTs);
      c[bucketIsOlder(k) ? "older" : (k as FilterId)]++;
    }
    return c;
  }, [searched, nowTs]);

  // Apply the active filter on top of the searched list.
  const items = useMemo(() => {
    if (filter === "all") return searched;
    return searched.filter((c) => {
      const k = bucketKey(activityTs(c), nowTs);
      return filter === "older" ? bucketIsOlder(k) : k === filter;
    });
  }, [searched, filter, nowTs]);

  // The project's Chats tab counts unarchived chats only; the list's own
  // count says how many of its rows are archived.
  const archivedCount = useMemo(() => items.filter((c) => c.archived).length, [items]);

  // Group items by recency bucket when showing "All" so the user gets
  // visual date headers — same shape as Functions' category sections.
  const grouped = useMemo(() => {
    if (filter !== "all") return null;
    const out = new Map<BucketKey, ConvSummary[]>();
    for (const c of items) {
      const b = bucketKey(activityTs(c), nowTs);
      if (!out.has(b)) out.set(b, []);
      out.get(b)!.push(c);
    }
    return Array.from(out.entries()).sort((a, b) =>
      bucketSortKey(a[0]).localeCompare(bucketSortKey(b[0])),
    );
  }, [items, filter, nowTs]);

  // Which recency groups are open. The viewer's own choices are kept per
  // bucket; a group with no choice opens when it is this week's (Today,
  // Last 7 days) or the newest one, so a long history starts folded.
  const [groupChoice, setGroupChoice] = useState<Record<string, boolean>>(readGroupChoice);
  const [showAll, setShowAll] = useState<Set<string>>(() => new Set());
  const searching = query.trim() !== "";
  const isGroupOpen = (b: BucketKey, index: number) =>
    searching || (groupChoice[b] ?? (b === "today" || b === "past7" || index === 0));
  const setGroupsOpen = (keys: BucketKey[], open: boolean) => setGroupChoice((current) => {
    const next = { ...current };
    for (const key of keys) next[key] = open;
    writeGroupChoice(next);
    return next;
  });
  const visibleGroups = grouped?.filter(([, rows]) => rows.length) ?? [];
  const anyGroupClosed = visibleGroups.some(([b], index) => !isGroupOpen(b, index));

  // Progressive windowing for flat/ungrouped lists: render FLAT_PAGE_SIZE rows
  // initially and auto-load more on scroll (or click), resetting whenever
  // filter, sort, status, source, or search query changes.
  const flatResetKey = `${filter}\0${sort}\0${statusFilter}\0${sourceFilter}\0${activeSearchQuery}`;
  const [flatPage, setFlatPage] = useState<{ key: string; limit: number }>({
    key: flatResetKey,
    limit: FLAT_PAGE_SIZE,
  });
  if (flatPage.key !== flatResetKey) {
    setFlatPage({ key: flatResetKey, limit: FLAT_PAGE_SIZE });
  }
  const flatLimit = flatPage.key === flatResetKey ? flatPage.limit : FLAT_PAGE_SIZE;
  const flatItems = grouped ? items : items.slice(0, flatLimit);
  const flatHasMore = !grouped && flatItems.length < items.length;
  const flatSentinelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!flatHasMore) return;
    const sentinel = flatSentinelRef.current;
    if (!sentinel || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        setFlatPage((prev) => ({
          key: flatResetKey,
          limit: (prev.key === flatResetKey ? prev.limit : FLAT_PAGE_SIZE) + FLAT_PAGE_SIZE,
        }));
      },
      { root: contentRef.current, rootMargin: "240px 0px" },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [flatHasMore, flatResetKey]);

  // Same open path as the sidebar's switchTo: focus-or-create the
  // session's center tab, THEN navigate. When a server content hit matched
  // a specific message, open directly at that message.
  function openChat(c: ConvSummary) {
    if (organize) {
      setSelectedIds((prev) => {
        const next = new Set(prev);
        if (next.has(c.id)) next.delete(c.id);
        else next.add(c.id);
        return next;
      });
      return;
    }
    const hit = query.trim().length >= 2 ? serverHitMap.get(c.id) : undefined;
    if (hit?.message_id) {
      openSessionAtMessage(c.id, hit.message_id);
      return;
    }
    if (linkRef?.explicitLink && linkRef.messageId && c.id === linkRef.sessionId) {
      openSessionAtMessage(c.id, linkRef.messageId);
      return;
    }
    useCenterTabs.getState().openSessionTab(c.id, labelFor(c, untitled));
    pushPath(`/s/${c.id}`);
  }

  function runBulkArchive(archived: boolean) {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    wsFire("batch_update_sessions", { session_ids: ids, archived });
    setSelectedIds(new Set());
    setOrganize(false);
  }

  async function runBulkMove(targetProjectId: string) {
    const ids = Array.from(selectedIds);
    if (!ids.length || !targetProjectId) {
      setMoveProjectId("");
      return;
    }
    try {
      for (const id of ids) {
        await moveChatToProject(id, targetProjectId);
      }
      setSelectedIds(new Set());
      setOrganize(false);
    } finally {
      setMoveProjectId("");
    }
  }

  function runBulkDelete() {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    wsFire("batch_delete_sessions", { session_ids: ids });
    setSelectedIds(new Set());
    setOrganize(false);
    setConfirmBulkDelete(false);
  }

  function patchRowFlags(conv: ConvSummary, fields: { pinned?: boolean; archived?: boolean }) {
    const storeState = useSessionStore.getState();
    const prev = storeState.conversations?.[conv.id] ?? conv;
    storeState.upsertConversation?.({ ...prev, ...fields, id: conv.id });
    wsFire("update_session_flags", { session_id: conv.id, ...fields });
  }

  function copyChatLink(conv: ConvSummary) {
    const url = `${window.location.origin}/s/${encodeURIComponent(conv.id)}`;
    void copyText(url).then((ok) => {
      showToast(ok ? t("sidebar.link_copied") : `${t("sidebar.link_copy_failed")} ${url}`);
    });
  }

  function confirmDeleteSingleChat() {
    if (!pendingDeleteChat) return;
    wsFire("batch_delete_sessions", { session_ids: [pendingDeleteChat.id] });
    setPendingDeleteChat(null);
  }

  const moveTargets = useMemo(
    () => (projects ?? []).filter((p) => p.id !== projectId),
    [projects, projectId],
  );

  const navGroups: Array<{
    label: string;
    items: Array<{ id: FilterId; name: string }>;
  }> = [
    {
      label: text("Library", "对话库"),
      items: [
        { id: "all", name: text("All chats", "全部对话") },
      ],
    },
    {
      label: text("By recency", "按时间"),
      items: [
        { id: "today", name: text("Today", "今天") },
        { id: "past7", name: lastDays(text, 7) },
        { id: "older", name: text("Older", "更早") },
      ],
    },
  ];
  const fixedLabels = {
    today: text("Today", "今天"),
    past7: lastDays(text, 7),
  };

  const sortOptions = useMemo(() => [
    { value: "recent" as SortKey, label: text("Sort: Recent", "排序：最近") },
    { value: "oldest" as SortKey, label: text("Sort: Oldest", "排序：最早") },
    { value: "title" as SortKey, label: text("Sort: Title", "排序：标题") },
  ], [text]);

  const statusOptions = useMemo(() => [
    // Same `archived` flag as the sidebar's Recents → Status filter;
    // prefixed like the sort select so the trigger says what it filters.
    { value: "all" as StatusFilter, label: text(`Status: ${t("sidebar.status_all")}`, `状态：${t("sidebar.status_all")}`) },
    { value: "active" as StatusFilter, label: text(`Status: ${t("sidebar.status_active")}`, `状态：${t("sidebar.status_active")}`) },
    { value: "archived" as StatusFilter, label: text(`Status: ${t("sidebar.status_archived")}`, `状态：${t("sidebar.status_archived")}`) },
  ], [text, t]);

  const sourceOptions = useMemo(() => [
    { value: "all", label: text("Source: All", "来源：全部") },
    { value: OPENPROGRAM_HARNESS, label: text("Source: OpenProgram", "来源：OpenProgram") },
    ...sources.map((id) => ({ value: id, label: text(`Source: ${agentName(id) ?? id}`, `来源：${agentName(id) ?? id}`) })),
  ], [sources, text]);

  const activeFilterCount =
    (sort !== "recent" ? 1 : 0)
    + (statusFilter !== "all" ? 1 : 0)
    + (sourceFilter !== "all" ? 1 : 0);

  const showToolbarControls = scopedTotal > 0 || searching || statusFilter !== "all" || sourceFilter !== "all";

  const selects = showToolbarControls ? (
    <>
      {compactFilters ? (
        <Popover open={filtersOpen} onOpenChange={setFiltersOpen}>
          <PopoverTrigger asChild>
            <Button type="button" variant="elevated" size="sm" aria-label={text("Filter chats", "筛选对话")}>
              <SlidersHorizontal size={14} aria-hidden="true" />
              {text("Filters", "筛选")}
              {activeFilterCount > 0 ? <span className="text-text-muted">({activeFilterCount})</span> : null}
            </Button>
          </PopoverTrigger>
          {filtersOpen ? (
            <PopoverContent align="end" className="w-64">
              <div className="flex flex-col gap-2">
                <SimpleSelect
                  size="sm"
                  className="w-full"
                  aria-label={text("Sort", "排序")}
                  value={sort}
                  onValueChange={setSort}
                  options={sortOptions}
                />
                <SimpleSelect
                  size="sm"
                  className="w-full"
                  aria-label={text("Status", "状态")}
                  value={statusFilter}
                  onValueChange={setStatusFilter}
                  options={statusOptions}
                />
                {sources.length ? (
                  <SimpleSelect
                    size="sm"
                    className="w-full"
                    aria-label={text("Source", "来源")}
                    value={sourceFilter}
                    onValueChange={setSourceFilter}
                    options={sourceOptions}
                  />
                ) : null}
              </div>
            </PopoverContent>
          ) : null}
        </Popover>
      ) : (
        <>
          <SimpleSelect
            size="sm"
            className="w-fit"
            aria-label={text("Sort", "排序")}
            value={sort}
            onValueChange={setSort}
            options={sortOptions}
          />
          <SimpleSelect
            size="sm"
            className="w-fit"
            aria-label={text("Status", "状态")}
            value={statusFilter}
            onValueChange={setStatusFilter}
            options={statusOptions}
          />
          {sources.length ? (
            <SimpleSelect
              size="sm"
              className="w-fit"
              aria-label={text("Source", "来源")}
              value={sourceFilter}
              onValueChange={setSourceFilter}
              options={sourceOptions}
            />
          ) : null}
        </>
      )}
      <Button
        type="button"
        variant={organize ? "default" : "elevated"}
        size="sm"
        onClick={() => {
          setOrganize((v) => !v);
          setSelectedIds(new Set());
          setMoveProjectId("");
        }}
      >
        {organize ? text("Done", "完成") : text("Organize", "批量整理")}
      </Button>
    </>
  ) : null;

  const view = (
      <div className="h-full flex flex-col overflow-visible" style={embedded ? { flex: 1, minHeight: 0, height: "auto" } : undefined}>
        {/* Embedded: the hub header already owns title + search, so the
            64px topbar would render as an empty band — the selects move
            to the top of the content column instead. */}
        {!embedded && (
          <div className={styles.topbar}>
            <span className={styles.title}>{t("nav.chats")}</span>
            <div className="flex items-center gap-[10px] ml-[auto]">
              {queryProp === undefined && (
                <SearchInput
                  className="flex-1 max-w-[320px]"
                  placeholder={text("Search chats...", "搜索对话...")}
                  value={query}
                  onChange={setQuery}
                />
              )}
              {selects}
            </div>
          </div>
        )}

        <div className={rail ? styles.body : `${styles.body} ${styles.bodyNoRail}`}>
          {rail && (
          <SecondaryRail label={text("Chat filters", "对话筛选")}>
            {navGroups.map((group) => (
              <div key={group.label}>
                <RailGroupLabel>{group.label}</RailGroupLabel>
                {group.items.map((it) => (
                  <ChatsNavRow
                    key={it.id}
                    id={it.id}
                    name={it.name}
                    count={counts[it.id]}
                    active={filter === it.id}
                    onSelect={() => setFilter(it.id)}
                  />
                ))}
              </div>
            ))}
          </SecondaryRail>
          )}

          <div ref={contentRef} className={`${styles.content} min-w-0 overflow-y-auto flex flex-col gap-[24px] p-[20px_24px_32px]`}>
            {embedded && (
              <div className="flex flex-wrap items-center gap-2">
                <h3 className="mr-auto flex min-w-0 items-baseline gap-2 text-fs-md font-medium text-text-primary">
                  {navGroups.flatMap((group) => group.items).find((it) => it.id === filter)?.name}
                  <span className="text-fs-base font-normal text-text-muted">
                    {items.length}
                    {statusFilter === "all" && archivedCount > 0 && text(` (${archivedCount} archived)`, `（${archivedCount} 个已归档）`)}
                  </span>
                </h3>
                {visibleGroups.length > 1 && !searching && (
                  <HoverTip label={anyGroupClosed ? text("Expand all groups", "展开全部分组") : text("Collapse all groups", "折叠全部分组")}>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-sm"
                      className="text-text-secondary"
                      aria-label={anyGroupClosed ? text("Expand all groups", "展开全部分组") : text("Collapse all groups", "折叠全部分组")}
                      onClick={() => setGroupsOpen(visibleGroups.map(([b]) => b), anyGroupClosed)}
                    >
                      {anyGroupClosed ? <ChevronsUpDown size={14} aria-hidden="true" /> : <ChevronsDownUp size={14} aria-hidden="true" />}
                    </Button>
                  </HoverTip>
                )}
                {selects}
              </div>
            )}
            {organize ? (() => {
              const allSelected = items.length > 0 && items.every((c) => selectedIds.has(c.id));
              return (
              <div className="flex flex-wrap items-center gap-2 rounded-2xl border border-border bg-bg-secondary p-2 text-fs-xs">
                <span className="font-medium text-text-primary mr-auto pl-1">
                  {text(`${selectedIds.size} selected`, `已选 ${selectedIds.size} 个`)}
                </span>
                <Button
                  type="button"
                  variant="elevated"
                  size="sm"
                  disabled={items.length === 0}
                  onClick={() => setSelectedIds(allSelected ? new Set() : new Set(items.map((c) => c.id)))}
                >
                  {allSelected ? text("Deselect all", "取消全选") : text("Select all", "全选")}
                </Button>
                <Button
                  type="button"
                  variant="elevated"
                  size="sm"
                  disabled={!selectedIds.size}
                  onClick={() => runBulkArchive(true)}
                >
                  {text("Archive", "归档")}
                </Button>
                <Button
                  type="button"
                  variant="elevated"
                  size="sm"
                  disabled={!selectedIds.size}
                  onClick={() => runBulkArchive(false)}
                >
                  {text("Unarchive", "取消归档")}
                </Button>
                {projects && projects.length > 1 ? (
                  <SimpleSelect
                    size="sm"
                    className="w-fit"
                    disabled={!selectedIds.size}
                    aria-label={text("Move to project", "移到项目")}
                    value={moveProjectId}
                    onValueChange={(pid) => {
                      if (!pid || !selectedIds.size) {
                        setMoveProjectId("");
                        return;
                      }
                      setMoveProjectId(pid);
                      void runBulkMove(pid);
                    }}
                    options={[
                      { value: "", label: text("Move to project…", "移到项目…") },
                      ...moveTargets.map((p) => ({ value: p.id, label: p.name })),
                    ]}
                  />
                ) : null}
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  disabled={!selectedIds.size}
                  onClick={() => setConfirmBulkDelete(true)}
                >
                  {text("Delete", "删除")}
                </Button>
              </div>
              );
            })() : null}
            {items.length === 0 ? (
              <ManageEmptyState
                compact
                icon={<MessageCircleIcon size={20} />}
                title={query
                  ? text("No chats match your search", "没有匹配的对话")
                  : filter === "all"
                    ? include
                      ? text("No chats in this project yet", "这个项目还没有对话")
                      : text("No conversations yet", "还没有对话")
                    : text("Nothing in this range", "这个时间范围内没有内容")}
                description={query
                  ? text("Try a different search term or status filter.", "换个关键词或状态筛选试试。")
                  : filter === "all"
                    ? include
                      ? text("Chats started in this project appear here, grouped by recency.", "在这个项目里开始的对话会按时间分组显示在这里。")
                      : text(`Use ${t("nav.new_chat")} in the sidebar; conversations appear here grouped by recency.`, `使用侧栏的“${t("nav.new_chat")}”开始；对话会按时间分组显示在这里。`)
                    : text("Pick another range on the left.", "在左侧选择其他时间范围。")}
              />
            ) : grouped ? (
              <>
                {visibleGroups.map(([b, rows], index) => {
                  const open = isGroupOpen(b, index);
                  const all = showAll.has(b) || rows.length <= GROUP_PREVIEW + 2;
                  const shown = all ? rows : rows.slice(0, GROUP_PREVIEW);
                  const panelId = `chat-group-${b}`;
                  return (
                    <section className="flex flex-col gap-3" key={b}>
                      <h4 className="flex">
                        <button
                          type="button"
                          aria-expanded={open}
                          aria-controls={panelId}
                          onClick={() => setGroupsOpen([b], !open)}
                          className="group/head -mx-2 flex items-center gap-1.5 rounded-md px-2 py-1 text-fs-base font-medium text-text-primary outline-none hover:bg-muted/60 focus-visible:bg-muted/60"
                        >
                          <ChevronRight
                            aria-hidden="true"
                            className={cn("size-4 text-text-muted op-disclosure-chev", open && "rotate-90")}
                          />
                          {bucketLabel(b, text, fixedLabels)}
                          <span className="font-normal text-text-muted">{rows.length}</span>
                        </button>
                      </h4>
                      <MotionDrawer open={open}>
                        <ChatCard id={panelId}>
                          {shown.map((c) => (
                            <ChatRow
                              key={c.id}
                              conv={c}
                              running={Boolean(runningTasks[c.id])}
                              untitled={untitled}
                              matchSnippet={activeSearchQuery.length >= 2 ? serverHitMap.get(c.id)?.preview : undefined}
                              highlightQuery={activeSearchQuery.length >= 2 ? activeSearchQuery : undefined}
                              selectable={organize}
                              selected={selectedIds.has(c.id)}
                              moveTargets={moveTargets}
                              onClick={() => openChat(c)}
                              onTogglePin={() => patchRowFlags(c, { pinned: !c.pinned })}
                              onToggleArchive={() => patchRowFlags(c, { archived: !c.archived })}
                              onMoveToProject={(pid) => { void moveChatToProject(c.id, pid); }}
                              onCopyLink={() => copyChatLink(c)}
                              onDelete={() => setPendingDeleteChat(c)}
                            />
                          ))}
                          {rows.length > GROUP_PREVIEW + 2 && (
                            <button
                              type="button"
                              onClick={() => setShowAll((current) => {
                                const next = new Set(current);
                                if (next.has(b)) next.delete(b); else next.add(b);
                                return next;
                              })}
                              className="flex w-full items-center gap-3 px-4 py-2.5 text-left text-fs-base text-text-muted outline-none hover:bg-muted/60 hover:text-text-primary focus-visible:bg-muted/60"
                            >
                              <span className="flex size-4 shrink-0 items-center justify-center" aria-hidden="true">
                                {all ? <ChevronUp className="size-4" /> : <ChevronDown className="size-4" />}
                              </span>
                              <MorphLabel
                                text={all
                                  ? text("Show fewer", "收起")
                                  : text(`Show all ${rows.length}`, `显示全部 ${rows.length} 个`)}
                              />
                            </button>
                          )}
                        </ChatCard>
                      </MotionDrawer>
                    </section>
                  );
                })}
              </>
            ) : (
              <ChatCard>
                {flatItems.map((c) => (
                  <ChatRow
                    key={c.id}
                    conv={c}
                    running={Boolean(runningTasks[c.id])}
                    untitled={untitled}
                    matchSnippet={activeSearchQuery.length >= 2 ? serverHitMap.get(c.id)?.preview : undefined}
                    highlightQuery={activeSearchQuery.length >= 2 ? activeSearchQuery : undefined}
                    selectable={organize}
                    selected={selectedIds.has(c.id)}
                    moveTargets={moveTargets}
                    onClick={() => openChat(c)}
                    onTogglePin={() => patchRowFlags(c, { pinned: !c.pinned })}
                    onToggleArchive={() => patchRowFlags(c, { archived: !c.archived })}
                    onMoveToProject={(pid) => { void moveChatToProject(c.id, pid); }}
                    onCopyLink={() => copyChatLink(c)}
                    onDelete={() => setPendingDeleteChat(c)}
                  />
                ))}
                {flatHasMore ? (
                  <div ref={flatSentinelRef} data-flat-chats-more="">
                    <button
                      type="button"
                      onClick={() => setFlatPage((prev) => ({
                        key: flatResetKey,
                        limit: (prev.key === flatResetKey ? prev.limit : FLAT_PAGE_SIZE) + FLAT_PAGE_SIZE,
                      }))}
                      className="flex w-full items-center gap-3 px-4 py-2.5 text-left text-fs-base text-text-muted outline-none hover:bg-muted/60 hover:text-text-primary focus-visible:bg-muted/60"
                    >
                      <span className="flex size-4 shrink-0 items-center justify-center" aria-hidden="true">
                        <ChevronDown className="size-4" />
                      </span>
                      <span>
                        {text(
                          `Show more (${items.length - flatItems.length} remaining)`,
                          `显示更多（剩余 ${items.length - flatItems.length} 个）`,
                        )}
                      </span>
                    </button>
                  </div>
                ) : null}
              </ChatCard>
            )}
            {indexPending ? (
              <div className="px-1 text-fs-xs text-text-muted">{indexPending}</div>
            ) : null}
            {searchingServer ? (
              <div className="px-1 text-fs-xs text-text-muted">
                {text("Searching history & archives…", "正在搜索历史与已归档对话…")}
              </div>
            ) : canLoadMoreHits ? (
              <div className="flex justify-center pt-1">
                <Button
                  type="button"
                  size="sm"
                  variant="elevated"
                  disabled={loadingMoreHits}
                  onClick={() => void loadMoreServerHits()}
                >
                  {loadingMoreHits
                    ? text("Loading more matches…", "正在加载更多匹配…")
                    : text("Load more matches…", "加载更多匹配…")}
                </Button>
              </div>
            ) : null}
          </div>
        </div>
        {confirmBulkDelete ? (
          <ConfirmDialog
            title={text("Delete selected chats", "删除所选对话")}
            description={text(
              `Delete ${selectedIds.size} selected conversations permanently? This cannot be undone.`,
              `确定要永久删除选中的 ${selectedIds.size} 个对话吗？此操作无法撤销。`,
            )}
            confirmLabel={t("sidebar.delete")}
            destructive
            onCancel={() => setConfirmBulkDelete(false)}
            onConfirm={runBulkDelete}
          />
        ) : null}
        {pendingDeleteChat ? (
          <ConfirmDialog
            title={t("sidebar.delete_chat")}
            description={text(
              `Delete "${decodeHtmlEntities(labelFor(pendingDeleteChat, untitled))}" permanently? This cannot be undone.`,
              `确定要永久删除“${decodeHtmlEntities(labelFor(pendingDeleteChat, untitled))}”吗？此操作无法撤销。`,
            )}
            confirmLabel={t("sidebar.delete")}
            destructive
            onCancel={() => setPendingDeleteChat(null)}
            onConfirm={confirmDeleteSingleChat}
          />
        ) : null}
      </div>
  );

  if (embedded) return view;
  return <div className="main">{view}</div>;
}

/** "5 min ago", renewed when it would read differently. */
function ActivityTime({ ts }: { ts: number }) {
  const { text } = useTranslation();
  const now = useNow(ts ? AGO : null, ts * 1000);
  return <span className="shrink-0 text-fs-xs text-text-muted">{agoText(text, ts, now)}</span>;
}

function HighlightText({ text: raw, query }: { text: string; query?: string }) {
  const q = (query || "").trim();
  // Split into marks, a name could no longer be found and covered.
  const hidePersonal = useHidePersonal();
  if (!q || q.length < 2 || hidePersonal) return <>{raw}</>;
  const low = raw.toLowerCase();
  const needle = q.toLowerCase();
  const idx = low.indexOf(needle);
  if (idx < 0) return <>{raw}</>;
  const parts: React.ReactNode[] = [];
  let cursor = 0;
  let pos = idx;
  let k = 0;
  while (pos >= 0 && parts.length < 24) {
    if (pos > cursor) parts.push(raw.slice(cursor, pos));
    parts.push(
      <mark key={k++} className="rounded-xs bg-accent-orange/20 px-0.5 text-text-bright">
        {raw.slice(pos, pos + q.length)}
      </mark>,
    );
    cursor = pos + q.length;
    pos = low.indexOf(needle, cursor);
  }
  if (cursor < raw.length) parts.push(raw.slice(cursor));
  return <>{parts}</>;
}

const EMPTY_RUNNING: Record<string, unknown> = {};

function ChatRow({
  conv,
  running,
  untitled,
  matchSnippet,
  highlightQuery,
  selectable,
  selected,
  moveTargets,
  onClick,
  onTogglePin,
  onToggleArchive,
  onMoveToProject,
  onCopyLink,
  onDelete,
}: {
  conv: ConvSummary;
  running?: boolean;
  untitled: string;
  matchSnippet?: string;
  highlightQuery?: string;
  selectable?: boolean;
  selected?: boolean;
  moveTargets: readonly { id: string; name: string }[];
  onClick: () => void;
  onTogglePin: () => void;
  onToggleArchive: () => void;
  onMoveToProject: (projectId: string) => void;
  onCopyLink: () => void;
  onDelete: () => void;
}) {
  const { t, text } = useTranslation();
  const elsewhere = useContinueElsewhere(conv.id, conv);
  const [menuOpen, setMenuOpen] = useState(false);
  // Same label the sidebar renders: placeholder titles resolved to the
  // preview, "[attached: …]" markers stripped, HTML entities decoded.
  const title = decodeHtmlEntities(labelFor(conv, untitled));
  // The second line is the matched search snippet (if any) or the latest
  // question asked, cleaned of Markdown syntax and HTML entities.
  const latest = displayTitle(conv) && conv.preview ? parseAttachments(String(conv.preview)) : null;
  const rawAsked = matchSnippet || (latest ? latest.text.trim() || latest.attachments[0]?.filename || "" : "");
  const asked = stripPreviewMarkdown(rawAsked);
  const menuRowClass = cn(itemCls(false), MENU_ITEM_STATES);
  const dangerRowClass = cn(
    itemCls(false, true),
    MENU_ITEM_STATES,
    "data-[highlighted]:bg-[color-mix(in_srgb,var(--accent-red)_15%,transparent)] data-[highlighted]:text-accent-red",
  );
  // A real <button> to open; the time is last activity, the same timestamp
  // the list sorts and buckets by, so a row can't contradict its section.
  return (
    <div
      className={cn(
        "group/row relative flex w-full min-w-0 items-center transition-colors hover:bg-muted/60 focus-within:bg-muted/60",
        conv.archived && "opacity-80",
      )}
      onContextMenu={!selectable ? (event) => {
        event.preventDefault();
        setMenuOpen(true);
      } : undefined}
    >
      <button
        type="button"
        onClick={onClick}
        className="flex min-w-0 flex-1 items-center gap-3 px-4 py-3 text-left outline-none"
      >
        {selectable ? (
          <span className="flex shrink-0 text-text-secondary" aria-hidden="true">
            {selected ? <CheckSquare size={16} /> : <Square size={16} />}
          </span>
        ) : (
          <span className="flex shrink-0 text-text-muted" aria-hidden="true">
            {conv.channel ? <ChannelLogo channel={conv.channel} size={16} /> : <MessageCircleIcon size={16} />}
          </span>
        )}
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex min-w-0 items-center gap-1.5">
            {running ? (
              <span
                className="size-1.5 shrink-0 rounded-full bg-[var(--status-working)]"
                aria-label={text("Running", "运行中")}
              />
            ) : null}
            <span
              className={cn(
                "min-w-0 truncate text-fs-base font-medium",
                conv.archived ? "text-text-secondary" : "text-text-primary",
              )}
            >
              {conv.channel ? <span className="sr-only">{channelBrand(conv.channel)}: </span> : null}
              <HighlightText text={title} query={highlightQuery} />
            </span>
            {conv.pinned ? (
              <Badge variant="accent" className="h-[18px] px-1.5 text-fs-2xs">
                <Pin size={12} aria-hidden="true" />
                {text("Pinned", "已置顶")}
              </Badge>
            ) : null}
            {conv.archived ? (
              <Badge variant="muted" className="h-[18px] px-1.5 text-fs-2xs">
                {text("Archived", "已归档")}
              </Badge>
            ) : null}
          </span>
          {asked ? (
            <span className="truncate text-fs-base text-text-muted">
              <HighlightText text={asked} query={highlightQuery} />
            </span>
          ) : null}
        </span>
        {conv.harness ? (
          // The agent it runs in, by its own logo, as the sidebar marks it.
          <span className="flex shrink-0" aria-label={agentName(conv.harness) ?? conv.harness}>
            <AgentMark harness={conv.harness} size={14} fit="contain" />
          </span>
        ) : null}
        <ActivityTime ts={activityTs(conv)} />
      </button>
      {!selectable ? (
        <div className="relative flex shrink-0 items-center pr-2">
          <DropdownMenu open={menuOpen} onOpenChange={setMenuOpen}>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={text("Chat actions", "对话操作")}
                className="text-text-muted opacity-0 transition-opacity group-hover/row:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100 max-[760px]:opacity-100"
              >
                <MoreHorizontal size={14} aria-hidden="true" />
              </Button>
            </DropdownMenuTrigger>
            {menuOpen ? (
              <DropdownMenuContent
                align="end"
                side="bottom"
                className={cn(MENU_PANEL, "min-w-[190px] text-text-primary")}
              >
                <DropdownMenuItem className={menuRowClass} onSelect={onTogglePin}>
                  <MenuRow glyph="pin" label={conv.pinned ? t("sidebar.unpin") : t("sidebar.pin")} />
                </DropdownMenuItem>
                <DropdownMenuItem className={menuRowClass} onSelect={onToggleArchive}>
                  <MenuRow
                    glyph={conv.archived ? "archive-up" : "archive"}
                    label={conv.archived ? t("sidebar.unarchive") : t("sidebar.archive")}
                  />
                </DropdownMenuItem>
                {moveTargets.length > 0 ? (
                  <DropdownMenuSub>
                    <DropdownMenuSubTrigger className={menuRowClass}>
                      <MenuRow glyph="folder-with-files" label={t("sidebar.move_to_project")} submenu />
                    </DropdownMenuSubTrigger>
                    <DropdownMenuSubContent className={cn(MENU_PANEL, "min-w-[180px] text-text-primary")}>
                      {moveTargets.map((target) => (
                        <DropdownMenuItem
                          key={target.id}
                          className={menuRowClass}
                          onSelect={() => onMoveToProject(target.id)}
                        >
                          <MenuRow glyph="folder" iconClassName="text-[var(--folder-color)]" label={target.name} />
                        </DropdownMenuItem>
                      ))}
                    </DropdownMenuSubContent>
                  </DropdownMenuSub>
                ) : null}
                <DropdownMenuItem className={menuRowClass} onSelect={onCopyLink}>
                  <MenuRow glyph="link" label={t("sidebar.copy_link")} />
                </DropdownMenuItem>
                <DropdownMenuItem className={menuRowClass} onSelect={() => openShareDialog({ kind: "conversation", sessionId: conv.id })}>
                  <MenuRow glyph="square-share-line" label={t("sidebar.share")} />
                </DropdownMenuItem>
                {elsewhere ? (
                  <DropdownMenuItem className={menuRowClass} onSelect={elsewhere.run}>
                    <MenuRow glyph="monitor" label={elsewhere.label} />
                  </DropdownMenuItem>
                ) : null}
                <DropdownMenuSeparator className={MENU_SEPARATOR} />
                <DropdownMenuItem className={dangerRowClass} onSelect={onDelete}>
                  <MenuRow glyph="trash-bin-trash" label={t("sidebar.delete")} danger />
                </DropdownMenuItem>
              </DropdownMenuContent>
            ) : null}
          </DropdownMenu>
        </div>
      ) : null}
    </div>
  );
}

/** One recency group's chats on a Card, rows divided by hairlines, as on
 *  the Settings page (SettingsSection). Border stays inside the box so
 *  MotionDrawer's overflow: hidden never clips any edge. */
function ChatCard({ id, children }: { id?: string; children: React.ReactNode }) {
  return (
    <Card id={id} className="gap-0 border border-border py-0 ring-0">
      <CardContent className="divide-y divide-border px-0">{children}</CardContent>
    </Card>
  );
}

/** One left-rail filter row. "All chats" shows the chat-bubble glyph; the
 *  "by recency" buckets share the clock. */
function ChatsNavRow({
  id,
  name,
  count,
  active,
  onSelect,
}: {
  id: FilterId;
  name: string;
  count: number;
  active: boolean;
  onSelect: () => void;
}) {
  const Icon = id === "all" ? MessageCircleIcon : ClockIcon;
  return (
    <RailItem
      icon={<Icon size={16} />}
      label={name}
      trailing={<RailCount>{count}</RailCount>}
      active={active}
      onClick={onSelect}
    />
  );
}
