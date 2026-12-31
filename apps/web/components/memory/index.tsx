"use client";

/**
 * Memory page — topics, timeline, recent, core.
 *
 * Four tabs for the four things memory holds. Topics is the only one
 * that is edited; timeline and recent are rebuilt from it after every
 * write, and core is the block on every system prompt.
 *
 * Split across:
 *   - types.ts           types + EditorState
 *   - markdown.ts        marked + wikilink expansion
 *   - format.ts          formatSize / buildTopicTree
 *   - icons.tsx          TYPE_COLORS, TypeBadge, DocIcon, ClockIcon
 *   - parts.tsx          TabButton, TopicTreeFolder, EditorPanel,
 *                        EmptyState, Placeholder
 *   - data/reads.ts      the four reads, kept across visits
 *
 * Each list draws the kept answer at once and is read again behind it;
 * until a first answer comes its place stays empty, and a failed read is
 * tried again quietly.
 */
import { Fragment, useState, useEffect, useCallback, useMemo, useRef } from "react";
import Link from "next/link";
import { ChevronLeft, ChevronRight, Pin, PinOff, Settings2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { SimpleSelect } from "@/components/ui/select";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { HoverTip } from "@/components/ui/tooltip";

import { renderMarkdown } from "./markdown/markdown";
import { buildTopicTree, formatSize, groupTimelineDays } from "./markdown/format";
import { parseTopicLinkHref, resolveTopicLink } from "./markdown/topic-links";
import { ClockIcon, TypeBadge } from "./icons";
import { useTranslation } from "@/lib/i18n";
import { agoText, countText } from "@/lib/i18n/format";
import { cn } from "@/lib/utils";
import {
  ActivityIcon,
  ClockIcon as TimelineIcon,
  FileTextIcon,
  RefreshCwIcon,
  SearchIcon,
  SparklesIcon,
} from "@/components/animated-icons";
import {
  DocGlyph,
  EmptyState,
  FolderGlyph,
  Placeholder,
  TopicTreeFolder,
} from "./parts";
import type {
  MemorySpacesResponse,
  RecentEvent,
  Tab,
  TimelineDay,
  TopicPage,
} from "./data/types";
import styles from "./memory-page.module.css";
import { RailAction, RailCount, RailGroupLabel, RailItem, RailSearch, SecondaryRail } from "@/components/ui/secondary-rail";
import { ManageEmptyState, ManageSubnav, type ManageTab } from "@/components/ui/manage-page";
import { MemorySourcePreview } from "./source-preview";
import { MemoryDocument } from "./document";
import { MemoryAgentContext, MemoryProjectContext, memoryUrl } from "./data/api";
import { RecallTester } from "./recall-tester";
import { WriterHealthBanner } from "./writer-health";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { showToast } from "@/lib/format-utils/toast";
import { errorDetailText } from "@/lib/net/error-text";
import { isAbort, lastKept, readKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { readCore, readRecent, readTimeline, readTimelineDay, readTopics, type CoreState } from "./data/reads";

/** The folders a topic list opens with: every top-level folder. */
function topicFolders(pages: TopicPage[]): Set<string> {
  const folders = new Set<string>();
  for (const p of pages) {
    const parts = p.path.split("/");
    if (parts.length > 1) folders.add(parts[0]);
  }
  return folders;
}

function quiet(what: string) {
  return (cause: unknown) => { if (!isAbort(cause)) console.warn(`[memory] ${what} read failed`, cause); };
}

function countSubstringMatches(haystack: string, needle: string): number {
  const q = needle.trim().toLowerCase();
  if (!q || !haystack) return 0;
  const low = haystack.toLowerCase();
  let count = 0;
  let pos = low.indexOf(q);
  while (pos >= 0) {
    count += 1;
    pos = low.indexOf(q, pos + q.length);
  }
  return count;
}

export function MemoryPage({
  embedded,
  query,
  projectId = null,
}: {
  embedded?: boolean;
  query?: string;
  /** Show this project's memory instead of the personal one. Give the page
   *  a `key` per project so its state starts over on a switch. */
  projectId?: string | null;
} = {}) {
  const { t, text } = useTranslation();
  // Standalone mode allows switching between Personal, Project, and Agent spaces.
  const [spaceKey, setSpaceKey] = useState<string>(() => (projectId ? `project:${projectId}` : "personal"));
  const [spaces, setSpaces] = useState<MemorySpacesResponse | null>(null);
  const activeProjectId = embedded
    ? projectId
    : spaceKey.startsWith("project:") ? spaceKey.slice("project:".length) : null;
  const activeAgentId = embedded
    ? null
    : spaceKey.startsWith("agent:") ? spaceKey.slice("agent:".length) : null;
  const api = useCallback((path: string) => memoryUrl(path, activeProjectId, activeAgentId), [activeProjectId, activeAgentId]);
  const [tab, setTab] = useState<Tab>("topics");
  const [recallSeedQuery, setRecallSeedQuery] = useState("");
  const [coreBlocksOpen, setCoreBlocksOpen] = useState(false);
  const [pinningBlockId, setPinningBlockId] = useState<string | null>(null);

  useEffect(() => {
    if (embedded) return;
    let alive = true;
    fetch("/api/memory/spaces")
      .then(async (r) => (r.ok ? await r.json() as MemorySpacesResponse : null))
      .then((data) => { if (alive && data) setSpaces(data); })
      .catch(() => { /* optional switcher */ });
    return () => { alive = false; };
  }, [embedded]);
  // Timeline years / months the user opened or closed; the rest use their
  // default (the newest year and its newest month start open).
  const [timelineOpen, setTimelineOpen] = useState<Record<string, boolean>>({});
  const isTimelineOpen = (key: string, fallback: boolean) => timelineOpen[key] ?? fallback;
  const toggleTimeline = (key: string, fallback: boolean) =>
    setTimelineOpen((current) => ({ ...current, [key]: !(current[key] ?? fallback) }));

  // Topics state
  const [topicPages, setTopicPages] = useState<TopicPage[]>(() => lastKept<TopicPage[]>(api("/api/memory/topics")) ?? []);
  const [topicsLoading, setTopicsLoading] = useState(() => lastKept(api("/api/memory/topics")) === undefined);
  const [selectedTopic, setSelectedTopic] = useState<TopicPage | null>(null);
  const [scrollToBlockId, setScrollToBlockId] = useState<string | null>(null);
  // Bumped when a topic save or delete lands, so the banner re-reads which
  // files are still held aside after the person fixes one in the editor.
  const [statusRevision, setStatusRevision] = useState(0);
  const refreshStatus = useCallback(() => setStatusRevision((value) => value + 1), []);
  const [expandedFolders, setExpandedFolders] = useState<Set<string>>(() => topicFolders(topicPages));
  const [search, setSearch] = useState("");
  const searchValue = query !== undefined ? query : search;
  const trimmedSearch = searchValue.trim();

  // Timeline state
  const [timelineDays, setTimelineDays] = useState<TimelineDay[]>(() => lastKept<TimelineDay[]>(api("/api/memory/timeline")) ?? []);
  const [timelineLoading, setTimelineLoading] = useState(() => lastKept(api("/api/memory/timeline")) === undefined);
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const [timelineContent, setTimelineContent] = useState("");

  // Recent state
  const [recentEvents, setRecentEvents] = useState<RecentEvent[]>(() => lastKept<{ events: RecentEvent[] }>(api("/api/memory/recent"))?.events ?? []);
  const [recentLimit, setRecentLimit] = useState(() => lastKept<{ limit: number | null }>(api("/api/memory/recent"))?.limit ?? 50);
  const [recentLoading, setRecentLoading] = useState(() => lastKept(api("/api/memory/recent")) === undefined);

  // Core state
  const [coreView, setCoreView] = useState<"injected" | "records">("injected");
  const [core, setCore] = useState<CoreState | null>(() => lastKept<CoreState>(api("/api/memory/core")) ?? null);
  const coreInjected = core?.injected ?? "";
  const coreMeta = core?.meta ?? null;
  const coreLoading = core === null;

  const showTopics = useCallback((pages: TopicPage[]) => {
    setTopicPages(pages);
    setExpandedFolders(topicFolders(pages));
    setTopicsLoading(false);
  }, []);
  // Refresh, and after a change here: one read; a failure keeps the list.
  const fetchTopics = useCallback(() => {
    const url = api("/api/memory/topics");
    readKept(url, () => readTopics(url)).then(showTopics).catch(quiet("topic list"));
  }, [api, showTopics]);
  const refreshTopics = (
    <RailAction label={t("sidebar.refresh")} onClick={fetchTopics}>
      <RefreshCwIcon size={14} />
    </RailAction>
  );

  // Opening: the four reads side by side, each tried again until it answers.
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const topics = api("/api/memory/topics");
    const timeline = api("/api/memory/timeline");
    const recent = api("/api/memory/recent");
    const coreUrl = api("/api/memory/core");
    readUntilAnswered(topics, () => readTopics(topics), signal).then(showTopics).catch(quiet("topic list"));
    readUntilAnswered(timeline, () => readTimeline(timeline), signal)
      .then((days) => { setTimelineDays(days); setTimelineLoading(false); })
      .catch(quiet("timeline"));
    readUntilAnswered(recent, () => readRecent(recent), signal)
      .then(({ events, limit }) => { setRecentEvents(events); if (limit) setRecentLimit(limit); setRecentLoading(false); })
      .catch(quiet("recent"));
    readUntilAnswered(coreUrl, () => readCore(coreUrl), signal).then(setCore).catch(quiet("core"));
    return () => controller.abort();
  }, [api, showTopics]);

  // After Core is saved: one read; a failure keeps what is shown.
  const fetchCore = useCallback(() => {
    const url = api("/api/memory/core");
    return readKept(url, () => readCore(url)).then(setCore).catch(quiet("core"));
  }, [api]);

  const refreshAll = useCallback(() => {
    fetchTopics();
    void fetchCore();
    const recentUrl = api("/api/memory/recent");
    readKept(recentUrl, () => readRecent(recentUrl))
      .then(({ events, limit }) => { setRecentEvents(events); if (limit) setRecentLimit(limit); })
      .catch(quiet("recent"));
    const timelineUrl = api("/api/memory/timeline");
    readKept(timelineUrl, () => readTimeline(timelineUrl)).then(setTimelineDays).catch(quiet("timeline"));
    refreshStatus();
  }, [api, fetchCore, fetchTopics, refreshStatus]);

  async function toggleCorePin(blockId: string, pinned: boolean) {
    if (pinningBlockId) return;
    setPinningBlockId(blockId);
    try {
      const response = await fetch(api("/api/memory/core/pin"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ block_id: blockId, pinned }),
      });
      const data = await response.json().catch(() => ({})) as { error?: unknown };
      if (!response.ok) {
        throw new Error(errorDetailText(data.error, `HTTP ${response.status}`));
      }
      await fetchCore();
    } catch (error) {
      showToast(errorDetailText(error, text("Could not update pin", "更新置顶失败")), { tone: "error" });
    } finally {
      setPinningBlockId(null);
    }
  }

  const openTopic = useCallback((page: TopicPage, blockId: string | null = null) => {
    setSelectedTopic(page);
    setScrollToBlockId(blockId);
  }, []);

  const openTopicByPath = useCallback((topicPath: string, blockId: string | null = null) => {
    const page = resolveTopicLink(topicPath, topicPages);
    setTab("topics");
    openTopic(page, blockId);
  }, [topicPages, openTopic]);

  // A topic deleted elsewhere closes, and the list is read again without it.
  const closeGoneTopic = useCallback(() => {
    setSelectedTopic(null);
    setScrollToBlockId(null);
    fetchTopics();
  }, [fetchTopics]);
  const showInjectedCore = useCallback(() => setCoreView("injected"), []);

  // Resolve a wikilink target to a known page (match by slug or title)
  const resolveWikilink = useCallback((target: string): TopicPage | null => {
    const q = target.toLowerCase().trim();
    return (
      topicPages.find((p) => p.path.toLowerCase() === q + ".md") ||
      topicPages.find((p) => p.path.toLowerCase().endsWith("/" + q + ".md")) ||
      topicPages.find((p) => (p.title || "").toLowerCase() === q) ||
      null
    );
  }, [topicPages]);

  async function deleteTopic(target?: { removed?: boolean }) {
    if (!selectedTopic) return;
    if (!(await confirmAction({
      title: text(`Delete "${selectedTopic.title || selectedTopic.path}"?`, `删除“${selectedTopic.title || selectedTopic.path}”？`),
      description: text("This cannot be undone.", "此操作无法撤销。"),
      confirmLabel: text("Delete", "删除"),
      destructive: true,
    }))) return;
    // A save that left only the title already removed the file; deleting
    // it is closing what is left in the editor.
    const r = target?.removed
      ? { ok: true as const }
      : await fetch(api(`/api/memory/topics/${selectedTopic.path}`), { method: "DELETE" });
    if (r.ok) {
      setSelectedTopic(null);
      setScrollToBlockId(null);
      fetchTopics();
      refreshStatus();
    } else {
      const detail = await r.json().catch(() => ({})) as { error?: unknown };
      showToast(errorDetailText(detail.error, text("Delete failed", "删除失败")), { tone: "error" });
    }
  }

  const selectedDay = useRef(selectedDate);
  selectedDay.current = selectedDate;
  // A day's record: the kept one at once, then read again.
  function openTimelineDay(date: string) {
    selectedDay.current = date;
    const url = api(`/api/memory/timeline/${date}`);
    setSelectedDate(date);
    setTimelineContent(lastKept<string>(url) ?? "");
    readKept(url, () => readTimelineDay(url))
      .then((content) => { if (selectedDay.current === date) setTimelineContent(content); })
      .catch(quiet("timeline day"));
  }

  function toggleFolder(folder: string) {
    setExpandedFolders((prev) => {
      const next = new Set(prev);
      if (next.has(folder)) next.delete(folder);
      else next.add(folder);
      return next;
    });
  }

  const filteredTopics = useMemo(() => {
    if (!trimmedSearch) return topicPages;
    const q = trimmedSearch.toLowerCase();
    return topicPages.filter(
      (p) => p.path.toLowerCase().includes(q) || (p.title || "").toLowerCase().includes(q) || (p.type || "").toLowerCase().includes(q)
    );
  }, [topicPages, trimmedSearch]);

  const topicTree = useMemo(() => buildTopicTree(filteredTopics), [filteredTopics]);
  const allTimelineGroups = useMemo(() => groupTimelineDays(timelineDays, text), [timelineDays, text]);

  const timelineGroups = useMemo(() => {
    if (!trimmedSearch) return allTimelineGroups;
    const q = trimmedSearch.toLowerCase();
    return allTimelineGroups.flatMap((year) => {
      const yearMatches = year.year.toLowerCase().includes(q);
      if (yearMatches) return [year];
      const entries = year.entries.filter(
        (entry) => entry.date.toLowerCase().includes(q) || entry.label.toLowerCase().includes(q),
      );
      const months = year.months.flatMap((month) => {
        if (month.key.toLowerCase().includes(q) || month.label.toLowerCase().includes(q)) return [month];
        const mEntries = month.entries.filter(
          (entry) => entry.date.toLowerCase().includes(q) || entry.label.toLowerCase().includes(q),
        );
        const days = month.days.filter(
          (day) =>
            day.date.toLowerCase().includes(q)
            || day.dayLabel.toLowerCase().includes(q)
            || day.weekday.toLowerCase().includes(q),
        );
        if (!mEntries.length && !days.length) return [];
        return [{ ...month, entries: mEntries, days }];
      });
      const entryCount = entries.length + months.reduce((acc, m) => acc + m.entries.length + m.days.length, 0);
      if (!entryCount) return [];
      return [{ ...year, entries, months, entryCount }];
    });
  }, [allTimelineGroups, trimmedSearch]);

  const filteredRecentEvents = useMemo(() => {
    if (!trimmedSearch) return recentEvents;
    const q = trimmedSearch.toLowerCase();
    return recentEvents.filter((event) =>
      event.content.toLowerCase().includes(q)
      || (event.topic_path || "").toLowerCase().includes(q)
      || (event.when || "").toLowerCase().includes(q),
    );
  }, [recentEvents, trimmedSearch]);

  const coreMatchCount = useMemo(
    () => (trimmedSearch ? countSubstringMatches(coreInjected, trimmedSearch) : 0),
    [coreInjected, trimmedSearch],
  );

  // Wikilink and relative `topics/<relpath>.md` link click handler
  const handlePreviewClick = useCallback((e: React.MouseEvent) => {
    const targetEl = e.target as HTMLElement;
    const wiki = targetEl.closest("a.wikilink") as HTMLAnchorElement | null;
    if (wiki) {
      e.preventDefault();
      const target = wiki.getAttribute("data-target");
      if (!target) return;
      const page = resolveWikilink(target);
      if (page) openTopic(page);
      return;
    }
    const anchor = targetEl.closest("a[href]") as HTMLAnchorElement | null;
    if (!anchor) return;
    const parsed = parseTopicLinkHref(anchor.getAttribute("href"));
    if (!parsed) return;
    e.preventDefault();
    e.stopPropagation();
    openTopicByPath(parsed.topicPath, parsed.blockId);
  }, [resolveWikilink, openTopic, openTopicByPath]);

  const sectionTabs: ManageTab[] = useMemo(() => [
    { id: "topics", label: text("Topics", "主题"), icon: FileTextIcon },
    { id: "timeline", label: text("Timeline", "时间线"), icon: TimelineIcon },
    { id: "recent", label: text("Recent", "最近"), icon: ActivityIcon },
    { id: "core", label: text("Core", "核心"), icon: SparklesIcon },
    { id: "recall", label: text("Recall", "检索"), icon: SearchIcon },
  ], [text]);

  const hasTree = tab === "topics" || tab === "timeline";
  const mobileDetailOpen =
    !hasTree
    || (tab === "topics" && (selectedTopic !== null || (!topicsLoading && topicPages.length === 0 && !trimmedSearch)))
    || (tab === "timeline" && (selectedDate !== null || (!timelineLoading && timelineDays.length === 0 && !trimmedSearch)));

  const topicBackButton = (
    <HoverTip label={text("Back to topics", "返回主题列表")}>
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        className={cn(styles.mobileBackBtn, "hidden shrink-0")}
        aria-label={text("Back to topics", "返回主题列表")}
        onClick={() => { setSelectedTopic(null); setScrollToBlockId(null); }}
      >
        <ChevronLeft size={16} aria-hidden="true" />
      </Button>
    </HoverTip>
  );

  const timelineBackButton = (
    <HoverTip label={text("Back to timeline", "返回时间线")}>
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        className={cn(styles.mobileBackBtn, "hidden shrink-0")}
        aria-label={text("Back to timeline", "返回时间线")}
        onClick={() => setSelectedDate(null)}
      >
        <ChevronLeft size={16} aria-hidden="true" />
      </Button>
    </HoverTip>
  );

  const spaceOptions = useMemo(() => {
    if (!spaces) return [];
    const groups: { label: string; options: { value: string; label: string }[] }[] = [
      {
        label: text("Personal", "个人"),
        options: [{
          value: "personal",
          label: `${spaces.personal.name} (${spaces.personal.topic_files})`,
        }],
      },
    ];
    if (spaces.projects.length > 0) {
      groups.push({
        label: text("Projects", "项目"),
        options: spaces.projects.map((p) => ({
          value: `project:${p.id}`,
          label: `${p.name} (${p.topic_files})`,
        })),
      });
    }
    if (spaces.agents.length > 0) {
      groups.push({
        label: text("Agents", "Agent 空间"),
        options: spaces.agents.map((a) => ({
          value: `agent:${a.id}`,
          label: `${a.name} (${a.topic_files})`,
        })),
      });
    }
    return groups;
  }, [spaces, text]);

  const view = (
    <div className={styles.view} style={embedded ? { flex: 1, minHeight: 0, height: "auto" } : undefined}>
      {!embedded && (
      <div className={styles.topbar}>
        <span className={styles.title}>{t("nav.memory")}</span>
        {spaceOptions.length > 0 && (
          <SimpleSelect
            aria-label={text("Memory workspace", "记忆空间")}
            size="sm"
            value={spaceKey}
            onValueChange={(next) => {
              setSelectedTopic(null);
              setScrollToBlockId(null);
              setSelectedDate(null);
              setSpaceKey(next);
            }}
            options={spaceOptions}
            className="w-auto max-w-60"
          />
        )}
        <Button asChild variant="elevated" className="ml-auto">
          <Link href="/settings/memory">
            <Settings2 size={16} />
            {text("Memory settings", "记忆设置")}
          </Link>
        </Button>
      </div>
      )}
      <WriterHealthBanner
        statusUrl={api("/api/memory/status")}
        revision={statusRevision}
        flushUrl={api("/api/memory/flush")}
        organizeUrl={api("/api/memory/organize")}
        onMutated={refreshAll}
      />

      <ManageSubnav
        tabs={sectionTabs}
        activeTab={tab}
        onTabChange={(id) => setTab(id as Tab)}
        ariaLabel={text("Memory sections", "记忆分区")}
        panelId="memory-tabpanel"
      />

      <div
        id="memory-tabpanel"
        role="tabpanel"
        className={styles.workspace}
        data-has-tree={hasTree ? "true" : "false"}
        data-mobile-view={mobileDetailOpen ? "detail" : "list"}
      >
        <div className={cn(styles.layout, "grid h-full min-h-0")}>
          {/* ── Topics ── */}
          {tab === "topics" && (
            <>
              <SecondaryRail as="aside" className={cn(styles.tree, "min-w-0 min-h-0")} label={text("Topics", "主题")}>
                {query === undefined ? (
                  <RailSearch
                    placeholder={text("Search topics...", "搜索主题...")}
                    value={search}
                    onChange={setSearch}
                    action={refreshTopics}
                  />
                ) : (
                  <RailGroupLabel action={refreshTopics}>
                    {text("Topics", "主题")}
                    {!topicsLoading && <RailCount>{filteredTopics.length}</RailCount>}
                  </RailGroupLabel>
                )}
                {topicsLoading ? (
                  <DelayedLoading loading rows={6} compact className="px-2 py-1" />
                ) : filteredTopics.length === 0 ? (
                  trimmedSearch ? (
                    <EmptyState
                      icon="doc"
                      text={text("No matches", "没有匹配结果")}
                      sub={text("Try a different query", "换一个查询试试")}
                    />
                  ) : null
                ) : (
                  <TopicTreeFolder
                    folder={topicTree}
                    depth={0}
                    expanded={expandedFolders}
                    onToggle={toggleFolder}
                    selected={selectedTopic}
                    onSelect={(page) => openTopic(page)}
                    forceOpen={!!trimmedSearch}
                  />
                )}
              </SecondaryRail>
              <div className={styles.rightPane}>
                {selectedTopic ? (
                  <MemoryDocument
                    title={selectedTopic.title || selectedTopic.path}
                    badge={selectedTopic.type ? <TypeBadge type={selectedTopic.type} /> : null}
                    leading={topicBackButton}
                    scrollToBlockId={scrollToBlockId}
                    meta={[
                      selectedTopic.path,
                      formatSize(selectedTopic.size),
                      text(`Modified ${agoText(text, selectedTopic.mtime)}`, `修改于 ${agoText(text, selectedTopic.mtime)}`),
                    ]}
                    key={selectedTopic.path}
                    path={selectedTopic.path}
                    url={api(`/api/memory/topics/${selectedTopic.path.split("/").map(encodeURIComponent).join("/")}`)}
                    onDelete={deleteTopic}
                    onSaved={refreshStatus}
                    onRemovedChange={fetchTopics}
                    onGone={closeGoneTopic}
                    onPreviewClick={handlePreviewClick}
                  />
                ) : !topicsLoading && topicPages.length === 0 && !trimmedSearch ? (
                  <ManageEmptyState
                    icon={<FileTextIcon size={20} />}
                    title={text("No topics yet", "还没有主题")}
                    description={text(
                      "Durable memory created from conversations and the background writer will appear here. Core rules are managed separately.",
                      "由对话和后台写入器生成的持久记忆会显示在这里；核心规则单独管理。",
                    )}
                    action={(
                      <Button asChild variant="elevated">
                        <Link href="/settings/memory">
                          {text("Open Memory settings", "打开记忆设置")}
                        </Link>
                      </Button>
                    )}
                  />
                ) : (
                  <Placeholder icon="doc" text={text("Select a topic to view or edit", "选择一个主题进行查看或编辑")} />
                )}
              </div>
            </>
          )}

          {/* ── Timeline ── */}
          {tab === "timeline" && (
            <>
              <SecondaryRail as="aside" className={cn(styles.tree, "min-w-0 min-h-0")} label={text("Timeline", "时间线")}>
                {query === undefined && (
                  <RailSearch
                    placeholder={text("Search timeline...", "搜索时间线...")}
                    value={search}
                    onChange={setSearch}
                  />
                )}
                {timelineLoading ? (
                  <DelayedLoading loading rows={6} compact className="px-2 py-1" />
                ) : timelineGroups.length === 0 ? (
                  <EmptyState
                    icon="clock"
                    text={trimmedSearch ? text("No matches", "没有匹配结果") : text("No timeline yet", "还没有时间线")}
                    sub={trimmedSearch ? text("Try a different query", "换一个查询试试") : text("Rebuilt from topics after every write", "每次写入后从主题重建")}
                  />
                ) : timelineGroups.map((year, yearIndex) => {
                  const yearOpen = Boolean(trimmedSearch) || isTimelineOpen(year.year, yearIndex === 0);
                  return (
                    <Fragment key={year.year}>
                      <RailItem
                        icon={<FolderGlyph open={yearOpen} />}
                        label={year.year}
                        trailing={(
                          <>
                            <RailCount>{year.entryCount}</RailCount>
                            <ChevronRight
                              size={12}
                              aria-hidden="true"
                              className={cn("text-text-muted op-disclosure-chev", yearOpen && "rotate-90")}
                            />
                          </>
                        )}
                        aria-expanded={yearOpen}
                        onClick={() => toggleTimeline(year.year, yearIndex === 0)}
                      />
                      <MotionDrawer open={yearOpen}>
                        <div className="flex flex-col gap-px">
                          {year.entries.map((entry) => (
                            <RailItem
                              key={entry.date}
                              depth={1}
                              icon={<DocGlyph />}
                              label={entry.label}
                              trailing={<RailCount>{formatSize(entry.size)}</RailCount>}
                              active={selectedDate === entry.date}
                              onClick={() => openTimelineDay(entry.date)}
                            />
                          ))}
                          {year.months.map((month, monthIndex) => {
                            const monthOpen = Boolean(trimmedSearch) || isTimelineOpen(month.key, yearIndex === 0 && monthIndex === 0);
                            return (
                              <Fragment key={month.key}>
                                <RailItem
                                  depth={1}
                                  icon={<FolderGlyph open={monthOpen} />}
                                  label={month.label}
                                  trailing={(
                                    <>
                                      <RailCount>{month.entries.length + month.days.length}</RailCount>
                                      <ChevronRight
                                        size={12}
                                        aria-hidden="true"
                                        className={cn("text-text-muted op-disclosure-chev", monthOpen && "rotate-90")}
                                      />
                                    </>
                                  )}
                                  aria-expanded={monthOpen}
                                  onClick={() => toggleTimeline(month.key, yearIndex === 0 && monthIndex === 0)}
                                />
                                <MotionDrawer open={monthOpen}>
                                  <div className="flex flex-col gap-px">
                                    {month.entries.map((entry) => (
                                      <RailItem
                                        key={entry.date}
                                        depth={2}
                                        icon={<DocGlyph />}
                                        label={entry.label}
                                        trailing={<RailCount>{formatSize(entry.size)}</RailCount>}
                                        active={selectedDate === entry.date}
                                        onClick={() => openTimelineDay(entry.date)}
                                      />
                                    ))}
                                    {month.days.map((day) => (
                                      <RailItem
                                        key={day.date}
                                        depth={2}
                                        icon={<DocGlyph />}
                                        label={<>{day.dayLabel} <span className={styles.timelineWeekday}>{day.weekday}</span></>}
                                        name={`${day.dayLabel} ${day.weekday}`}
                                        trailing={<RailCount>{formatSize(day.size)}</RailCount>}
                                        active={selectedDate === day.date}
                                        onClick={() => openTimelineDay(day.date)}
                                      />
                                    ))}
                                  </div>
                                </MotionDrawer>
                              </Fragment>
                            );
                          })}
                        </div>
                      </MotionDrawer>
                    </Fragment>
                  );
                })}
              </SecondaryRail>
              <div className={styles.rightPane}>
                {selectedDate ? (
                  <div className={styles.editor}>
                    <div className={styles.editorHeader}>
                      <div className={styles.editorHeaderLeft}>
                        {timelineBackButton}
                        <ClockIcon className={styles.fileIcon} size={14} />
                        <span className={styles.editorTitle}>{selectedDate}</span>
                      </div>
                      <div className={styles.editorActions}>
                        <span className={styles.fileMeta}>{timelineContent.length} {text("chars", "字符")}</span>
                      </div>
                    </div>
                    <div className="flex-1 overflow-y-auto min-h-0" onClick={handlePreviewClick}>
                      <div className={styles.markdown} dangerouslySetInnerHTML={{ __html: timelineContent ? renderMarkdown(timelineContent) : "" }} />
                    </div>
                  </div>
                ) : (
                  <Placeholder icon="clock" text={text("Select a day to see what memory recorded", "选择一天，查看记忆当天记录了什么")} />
                )}
              </div>
            </>
          )}

          {/* ── Recent ── */}
          {tab === "recent" && (
            <div className={styles.rightPane}>
              {recentLoading ? (
                <div className={styles.editor}>
                  <div className="p-6"><DelayedLoading loading rows={5} /></div>
                </div>
              ) : recentEvents.length === 0 ? (
                <Placeholder icon="clock" text={text("Nothing written yet", "还没有写入任何内容")} />
              ) : (
                <div className={styles.editor}>
                  <div className={styles.editorHeader}>
                    <div className={styles.editorHeaderLeft}>
                      <ActivityIcon size={14} />
                      <span className={styles.editorTitle}>{text("Recent", "最近")}</span>
                    </div>
                    <div className={styles.editorActions}>
                      <span className={styles.fileMeta}>
                        {trimmedSearch
                          ? text(`${filteredRecentEvents.length} of ${recentEvents.length} matches`, `${filteredRecentEvents.length} / ${recentEvents.length} 条匹配`)
                          : `${recentEvents.length} / ${recentLimit} ${text("records", "条记录")}`}
                      </span>
                    </div>
                  </div>
                  <div className="flex-1 overflow-y-auto min-h-0" onClick={handlePreviewClick}>
                    {filteredRecentEvents.length === 0 ? (
                      <ManageEmptyState
                        compact
                        icon={<ActivityIcon size={20} />}
                        title={text("No recent records match your search", "没有匹配的最近记录")}
                        description={text("Try a different search term.", "换一个搜索词试试。")}
                      />
                    ) : (
                      <div className={styles.markdown}>
                        {filteredRecentEvents.map((event) => (
                          <div key={event.memory_id} className={styles.recentEvent}>
                            <div className={styles.recentEventMeta}>
                              {event.when}
                              {event.when && event.topic_path ? " · " : null}
                              {event.topic_path ? (
                                <button
                                  type="button"
                                  className={styles.recentTopicLink}
                                  onClick={() => openTopicByPath(event.topic_path)}
                                >
                                  {event.topic_path}
                                </button>
                              ) : null}
                            </div>
                            <div
                              className={styles.recentEventContent}
                              dangerouslySetInnerHTML={{ __html: renderMarkdown(event.content) }}
                            />
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}

          {/* ── Core ── */}
          {tab === "core" && (
            <div className={styles.rightPane}>
              <div className={cn(styles.coreControls, "grid gap-[10px] mb-[10px] shrink-0 items-start")}>
                <ToggleGroup
                  type="single" variant="segmented"
                  className="self-start"
                  value={coreView}
                  onValueChange={(value: string) => { if (value) setCoreView(value as typeof coreView); }}
                  aria-label={text("Core view", "核心视图")}
                >
                  <ToggleGroupItem value="injected">{text("MEMORY.md as injected", "注入的 MEMORY.md")}</ToggleGroupItem>
                  <ToggleGroupItem value="records">{text("Source records", "源记录")}</ToggleGroupItem>
                </ToggleGroup>
                {coreMeta && (
                  <div className={styles.coreStatusCard}>
                    <div className={styles.coreStatusRow}>
                      <span className={coreMeta.injectionEnabled ? styles.coreStatusOn : styles.coreStatusOff}>
                        {coreMeta.injectionEnabled ? text("Injection enabled", "注入已开启") : text("Injection disabled", "注入已关闭")}
                      </span>
                      <div className="flex flex-wrap items-center gap-1.5">
                        {coreMeta.droppedBlocks.length > 0 && (
                          <Badge variant="warning" dot>
                            {text(
                              `${coreMeta.droppedBlocks.length} dropped`,
                              `${coreMeta.droppedBlocks.length} 条未注入`,
                            )}
                          </Badge>
                        )}
                        {coreMeta.mapTruncated && (
                          <Badge variant="warning">
                            {text("Map truncated", "地图已截断")}
                          </Badge>
                        )}
                        <span>{countText(text, coreMeta.coreInjectedTokens)} / {countText(text, coreMeta.budgetTokens)} tokens</span>
                      </div>
                    </div>
                    <div
                      className={styles.coreTokenMeter}
                      role="progressbar"
                      aria-label={text("Core token budget usage", "核心记忆 token 预算使用量")}
                      aria-valuemin={0}
                      aria-valuemax={coreMeta.budgetTokens}
                      aria-valuenow={coreMeta.coreInjectedTokens}
                    >
                      <span
                        className={(coreMeta.coreInjectedTokens > coreMeta.budgetTokens || coreMeta.droppedBlocks.length > 0) ? styles.coreTokenFillWarn : styles.coreTokenFill}
                        style={{ width: `${Math.min(100, coreMeta.budgetTokens > 0 ? (coreMeta.coreInjectedTokens / coreMeta.budgetTokens) * 100 : 0)}%` }}
                      />
                    </div>
                    <div className={styles.coreStatusFoot}>
                      {coreView === "injected" && coreMeta.renderedMtime <= 0
                        ? text("No prompt preview yet", "还没有提示词预览")
                        : coreView === "records" && coreMeta.mtime <= 0
                        ? text("No source records yet", "还没有源记录")
                        : coreView === "injected"
                        ? text(
                          `Preview rebuilt ${agoText(text, coreMeta.renderedMtime)}`
                          + (coreMeta.masterTokens > 0 ? ` · source ${countText(text, coreMeta.masterTokens)} stripped tok` : "")
                          + (coreMeta.mapBytes > 0 ? ` · map ${countText(text, coreMeta.mapBytes)} / ${countText(text, coreMeta.mapBudgetBytes)} B` : ""),
                          `预览重建于 ${agoText(text, coreMeta.renderedMtime)}`
                          + (coreMeta.masterTokens > 0 ? ` · 源正文 ${countText(text, coreMeta.masterTokens)} tok` : "")
                          + (coreMeta.mapBytes > 0 ? ` · 地图 ${countText(text, coreMeta.mapBytes)} / ${countText(text, coreMeta.mapBudgetBytes)} B` : ""),
                        )
                        : text(
                          `Source ${formatSize(coreMeta.size)} · modified ${agoText(text, coreMeta.mtime)}`,
                          `源记录 ${formatSize(coreMeta.size)} · 修改于 ${agoText(text, coreMeta.mtime)}`,
                        )}
                    </div>
                    {coreMeta.mapTruncated && (
                      <div className="mt-1.5 text-fs-2xs text-text-muted">
                        {text(
                          `MEMORY.md map exceeds ${countText(text, coreMeta.mapBudgetBytes)} bytes`
                          + (coreMeta.droppedSections.length > 0 ? ` (omitted: ${coreMeta.droppedSections.join(", ")})` : "")
                          + ".",
                          `MEMORY.md 地图超出 ${countText(text, coreMeta.mapBudgetBytes)} 字节预算`
                          + (coreMeta.droppedSections.length > 0 ? `（已省略：${coreMeta.droppedSections.join("、")}）` : "")
                          + "。",
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
              {coreMeta && coreView === "injected" && coreMeta.coreBlocks.length > 0 && (
                <div className="mb-2.5 shrink-0 rounded-lg border border-border bg-bg-primary px-3 py-2">
                  <button
                    type="button"
                    className="flex w-full items-center gap-1.5 text-left text-fs-xs font-medium text-text-primary"
                    aria-expanded={coreBlocksOpen || coreMeta.droppedBlocks.length > 0}
                    onClick={() => setCoreBlocksOpen((open) => !open)}
                  >
                    <ChevronRight
                      size={12}
                      aria-hidden="true"
                      className={cn("text-text-muted op-disclosure-chev", (coreBlocksOpen || coreMeta.droppedBlocks.length > 0) && "rotate-90")}
                    />
                    <span>
                      {text(
                        `Core items (${coreMeta.coreBlocks.length - coreMeta.droppedBlocks.length} injected, ${coreMeta.droppedBlocks.length} dropped, ${coreMeta.pinnedBlocks.length} pinned)`,
                        `核心条目（已注入 ${coreMeta.coreBlocks.length - coreMeta.droppedBlocks.length} · 未注入 ${coreMeta.droppedBlocks.length} · 已置顶 ${coreMeta.pinnedBlocks.length}）`,
                      )}
                    </span>
                  </button>
                  <MotionDrawer open={coreBlocksOpen || coreMeta.droppedBlocks.length > 0}>
                    <div className="mt-2 flex max-h-56 flex-col gap-1.5 overflow-y-auto">
                      {coreMeta.coreBlocks.map((block) => (
                        <div
                          key={block.memory_id}
                          className="flex items-start gap-2 rounded-md border border-border bg-bg-secondary px-2.5 py-2 text-fs-xs"
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Badge variant={block.kept ? "success" : "warning"} dot>
                                {block.kept ? text("Injected", "已注入") : text("Dropped", "未注入")}
                              </Badge>
                              {block.pinned && (
                                <Badge variant="accent">{text("Pinned", "已置顶")}</Badge>
                              )}
                              <span className="font-mono text-fs-2xs text-text-muted">^{block.memory_id}</span>
                              <span className="text-fs-2xs text-text-muted">{block.tokens} tok</span>
                            </div>
                            <p className="mt-1 mb-0 text-fs-xs text-text-primary">{block.preview}</p>
                          </div>
                          <Button
                            type="button"
                            variant="elevated"
                            size="xs"
                            disabled={pinningBlockId === block.memory_id}
                            onClick={() => void toggleCorePin(block.memory_id, !block.pinned)}
                          >
                            {block.pinned ? <PinOff size={12} aria-hidden="true" /> : <Pin size={12} aria-hidden="true" />}
                            {block.pinned ? text("Unpin", "取消置顶") : text("Pin", "置顶")}
                          </Button>
                        </div>
                      ))}
                    </div>
                  </MotionDrawer>
                </div>
              )}
              {coreLoading ? (
                <div className={styles.editor}>
                  <div className="p-6"><DelayedLoading loading rows={5} /></div>
                </div>
              ) : coreView === "records" ? (
                <MemoryDocument
                  title={text("Core source records", "核心源记录")}
                  meta={["topics/core.md"]}
                  key="core.md"
                  path="core.md"
                  url={api("/api/memory/core")}
                  onSaved={fetchCore}
                  onGone={showInjectedCore}
                  onPreviewClick={handlePreviewClick}
                />
              ) : (
                <div className={styles.editor}>
                  <div className={styles.editorHeader}>
                    <div className={styles.editorHeaderLeft}>
                      <SparklesIcon size={14} />
                      <span className={styles.editorTitle}>{text("MEMORY.md as injected", "注入的 MEMORY.md")}</span>
                    </div>
                    {trimmedSearch && coreInjected && (
                      <div className={styles.editorActions}>
                        <span className={styles.fileMeta}>
                          {coreMatchCount > 0
                            ? text(`${coreMatchCount} match${coreMatchCount === 1 ? "" : "es"}`, `${coreMatchCount} 处匹配`)
                            : text("No matches", "没有匹配")}
                        </span>
                      </div>
                    )}
                  </div>
                  <div className="flex-1 overflow-y-auto min-h-0" onClick={handlePreviewClick}>
                    {coreInjected ? (
                      trimmedSearch && coreMatchCount === 0 ? (
                        <ManageEmptyState
                          compact
                          icon={<SparklesIcon size={20} />}
                          title={text("No matches in Core memory", "核心记忆中没有匹配结果")}
                          description={text("Try a different search term.", "换一个搜索词试试。")}
                        />
                      ) : (
                        <div
                          className={styles.markdown}
                          dangerouslySetInnerHTML={{ __html: renderMarkdown(coreInjected) }}
                        />
                      )
                    ) : (
                      <ManageEmptyState
                        compact
                        icon={<SparklesIcon size={20} />}
                        title={text("No Core memory is currently injected", "当前没有注入核心记忆")}
                        description={text("Core rules you add are injected into every conversation's prompt.", "你添加的核心规则会注入每个对话的提示词。")}
                      />
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
          {/* ── Recall ── */}
          {tab === "recall" && (
            <div className={styles.rightPane}>
              <RecallTester
                key={`${activeProjectId ?? "personal"}:${activeAgentId ?? ""}:${recallSeedQuery}`}
                initialQuery={recallSeedQuery || trimmedSearch}
                onOpenTopic={(topicPath, blockId) => {
                  setRecallSeedQuery("");
                  openTopicByPath(topicPath, blockId);
                }}
              />
            </div>
          )}
        </div>
      </div>
    </div>
  );

  if (embedded) {
    return (
      <MemoryProjectContext.Provider value={activeProjectId}>
        <MemoryAgentContext.Provider value={activeAgentId}>
          <MemorySourcePreview>{view}</MemorySourcePreview>
        </MemoryAgentContext.Provider>
      </MemoryProjectContext.Provider>
    );
  }
  return (
    <div className="main" style={{ minWidth: 0, overflow: "hidden" }}>
      <MemoryProjectContext.Provider value={activeProjectId}>
        <MemoryAgentContext.Provider value={activeAgentId}>
          <MemorySourcePreview>{view}</MemorySourcePreview>
        </MemoryAgentContext.Provider>
      </MemoryProjectContext.Provider>
    </div>
  );
}
