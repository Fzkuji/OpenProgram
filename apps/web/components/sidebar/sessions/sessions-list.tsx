"use client";

/**
 * Sessions list (the "Recents" panel in the sidebar).
 *
 * Reads conversations from the React store (`store.conversations`), which
 * the runtime-bridge keeps authoritative from the `sessions_list` WS event
 * (see conv-store-mirror). Layers Claude.ai-style management on top:
 *   - per-row right-click / ⋯ context menu (rename, pin, move to group,
 *     copy link, archive, delete) — see `conv-menu.tsx`
 *   - Recents-header filter (status / group-by / sort) — see
 *     `recents-filter.tsx`, read here via `useRecentsView`
 *
 * Group-by modes: Date (default), State and Flat render classic labelled
 * sections via `buildSections`. Group-by → Project instead renders the
 * registry-backed folder tree (nav-row project headers + dense child
 * rows): sessions are joined against `list_projects` → `projects_list`
 * `session_ids` (alive-filtered server-side); unclaimed sessions belong
 * to the DEFAULT project group — the same fallback the backend's
 * project_for_session applies.
 *
 * Flags (pinned / archived / group) and renames are persisted server-
 * side (meta.json) through WS actions; we optimistically patch the store
 * (and the `runtimeState.conversations` heavy map the top-bar still
 * reads) for instant feedback before the server's echo lands.
 */

import { copyText } from "@/lib/clipboard";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { X } from "lucide-react";
import { SearchIcon, type AnimatedNavIconHandle } from "@/components/animated-icons";
import { SearchInput } from "@/components/ui/search-input";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { useCurrentSessionId } from "../use-window-globals";
import { writeLocal } from "@/lib/storage/local-storage";
import { useSessionStore } from "@/lib/session-store";
import type { ConvSummary } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useTranslation } from "@/lib/i18n";
import { pinnedProjectIds, useRecentsView, setRecentsView } from "@/lib/prefs/recents-view";
import { autoRenameSession } from "@/lib/chat/session-auto-rename";
import { wsFire, wsRequest } from "@/lib/net/ws/ws-request";
import { listSessionProjects } from "@/lib/projects/list-projects";
import { projectGroups, moveProject, filterProjectItems } from "@/lib/projects/project-groups";
import { EMPTY_SELECTION, pickChat, type ChatSelection } from "@/lib/sidebar/chat-selection";
import { RecentsFilter } from "./recents-filter";
import { SectionHeader } from "./section-header";
import styles from "../sidebar.module.css";
import { ProjectMenu, ProjectSectionHeading } from "../projects/project-menu";
import type { EditableProject } from "../projects/project-editor";
import { useProjectDrag } from "./use-project-drag";
import { useChatDrag } from "./use-chat-drag";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { pushPath } from "@/lib/nav/shallow-nav";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { deleteSessionAndRefocus, forgetSessionAndRefocus } from "@/lib/tabs/navigation/open-session";
import { type LegacyConv, wsSend, labelFor } from "./helpers";
import { recentsConversationsEqual, runningIdSetEqual } from "./recents-select";
import { useStoreWithEqualityFn } from "zustand/traditional";
import { sessionsWithBranchRun, useOtherBranchRuns } from "@/lib/chat/run/other-branch-runs";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { buildSections } from "./sections";
import { ProjectGroupHeader } from "./project-group-header";
import { ConvRow, type ConvRowActivity, type ConvRowSource } from "./conv-item";
import { ConvRowHolder, useRowWindow, WINDOW_MIN_ROWS } from "./use-row-window";
import { ActivityBell, ActivityMenu, HEADER_ACTION_BUTTON } from "./activity-header";
import { ArchiveStaleDialog } from "./archive-stale-dialog";
import { activitySections, unreadIds, type ActivityState } from "./activity";
import { markSessionReadLocally, requestMoreSessions } from "@/lib/runtime-bridge/session/chat-handlers";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { SYNCED_SOURCES } from "@/lib/models/harnesses";
import { openSessionAtMessage } from "@/lib/chat/history/reveal-message";

interface SidebarProject extends EditableProject {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  /** The machine the project's folder is on. */
  machine_id?: string;
  session_count: number;
  unarchived_session_count?: number;
  session_ids?: string[];
  custom_name?: boolean;
  status?: string;
}

const COLLAPSED_PROJECTS_KEY = "sidebar_collapsed_projects";

function readCollapsedProjects(): Set<string> {
  try {
    const raw = localStorage.getItem(COLLAPSED_PROJECTS_KEY);
    return new Set(raw ? (JSON.parse(raw) as string[]) : []);
  } catch {
    return new Set();
  }
}

/** The last project list the server sent and the last collapsed projects
 *  read or written. The list unmounts with the collapsed sidebar and mounts
 *  again when it opens; starting from these, a reply or a read that brings
 *  nothing new changes nothing, so the list does not render again (and
 *  restyle every row) while the sidebar is still sliding open. The first
 *  mount starts empty, as the server render does. */
let lastProjects: SidebarProject[] = [];
let lastCollapsedProjects = new Set<string>();
function sameIdList(a?: readonly string[], b?: readonly string[]): boolean {
  if (a === b) return true;
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
  return true;
}
function sameProjects(a: SidebarProject[], b: SidebarProject[]): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const x = a[i];
    const y = b[i];
    if (
      x.id !== y.id
      || x.name !== y.name
      || x.path !== y.path
      || x.is_default !== y.is_default
      || x.machine_id !== y.machine_id
      || x.session_count !== y.session_count
      || x.unarchived_session_count !== y.unarchived_session_count
      || x.hidden !== y.hidden
      || x.icon !== y.icon
      || x.logo_url !== y.logo_url
      || x.logo_version !== y.logo_version
      || x.status !== y.status
      || !sameIdList(x.session_ids, y.session_ids)
    ) {
      return false;
    }
  }
  return true;
}
const sameSet = (a: Set<string>, b: Set<string>) =>
  a.size === b.size && [...a].every((item) => b.has(item));

export const SessionsList = memo(function SessionsList({ onNewChat }: { onNewChat: (options?: { fresh?: boolean }) => string }) {
  const router = useAppRouter();
  const { t, text, locale } = useTranslation();
  // Recents only cares about list fields + which ids are running. Other
  // summary writes (workspace_alignment, running-task payloads) must not
  // rebuild the table.
  const conversations = useSessionStore((s) => s.conversations, recentsConversationsEqual);
  const upsertConversation = useSessionStore((s) => s.upsertConversation);
  const clearConversations = useSessionStore((s) => s.clearConversations);
  const currentId = useCurrentSessionId();
  const lastId = useSessionStore((s) => s.lastSessionId);
  const anchorId = currentId || lastId;
  const runningTasks = useSessionStore((s) => s.runningTasks, runningIdSetEqual);
  // A turn on a branch other than the selected one (a Goal that follows its
  // own branch, a message sent to another branch) is work in this
  // conversation too: its row shows running whichever branch is selected.
  const branchRuns = useStoreWithEqualityFn(
    useOtherBranchRuns, (s) => sessionsWithBranchRun(s.runs), runningIdSetEqual);
  // A conversation being answered in its own app (the Claude app, Codex) is running too.
  const appActive = useStoreWithEqualityFn(useAppActivity, (s) => s.bySession, runningIdSetEqual);
  const isRunning = useCallback((id: string) => !!runningTasks[id] || !!branchRuns[id] || !!appActive[id],
    [runningTasks, branchRuns, appActive]);
  const view = useRecentsView();

  /* ---- project mode (Group-by → Project): registry-backed tree ---- */

  // Activity (the bell) takes the list's place; its rows are not dragged
  // between projects.
  const activityMode = view.activity;
  const projectMode = view.groupBy === "project" && !activityMode;
  const [orderNotice, setOrderNotice] = useState("");
  const [selection, setSelection] = useState<ChatSelection>(EMPTY_SELECTION);
  // Rows in the order this render lays them out, for Shift-click runs.
  const rowOrder: string[] = [];
  const lastRowOrder = useRef<string[]>([]);
  useEffect(() => { lastRowOrder.current = rowOrder; });
  useEffect(() => {
    if (!selection.ids.length) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") setSelection(EMPTY_SELECTION); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selection.ids.length]);
  const { draggingProject, projectOffset, headerProps } = useProjectDrag(projectMode, reorderProject);
  const { draggingChat, dropProject, dropGrow, rowProps, headerOffset: chatHeaderOffset } = useChatDrag(projectMode, view.sort === "recency",
    (sessionId, projectId, prevId, nextId) => void dropChat(sessionId, projectId, prevId, nextId));
  // In project lists a chat dragged to a place sorts by that place's time
  // until it has activity of its own again (sort_at / sort_since).
  const placedAt = (c: LegacyConv) => projectMode && c.sort_at && (c.updated_at || 0) <= (c.sort_since || 0)
    ? c.sort_at : (c.updated_at || c.created_at || 0);
  const reducedMotion = useReducedMotion();

  const [projects, setProjects] = useState<SidebarProject[]>(() => lastProjects);
  const refreshProjects = useCallback(async (): Promise<boolean> => {
    // The shared read: a new conversation's set change, or a reader in the
    // page asking for the same list, reuses the answer the page already
    // has; `project-changed` (every binding change) drops it first.
    const data = await listSessionProjects<{ projects: SidebarProject[]; session_id?: string | null }>("");
    if (data?.projects) {
      const next = data.projects;
      // Even an updater that returns the same list renders the list once.
      if (!sameProjects(lastProjects, next)) {
        lastProjects = next;
        setProjects(next);
      }
      return true;
    }
    return false;
  }, []);

  // The registry supplies both project grouping and stable-ID filtering. It
  // re-reads when the session SET changes (create / delete — tracked via
  // membershipVersion without O(N log N) key sorting on every render).
  const membershipVersion = useSessionStore((s) => s.membershipVersion);
  const projectsAnswered = useRef(false);
  const socketOpen = useSessionStore(s => s.wsStatus === "open");
  useEffect(() => {
    let cancelled = false;
    refreshProjects().then((ok) => { if (!cancelled) projectsAnswered.current = ok; });
    const onChanged = () => void refreshProjects();
    window.addEventListener("project-changed", onChanged);
    return () => {
      cancelled = true;
      window.removeEventListener("project-changed", onChanged);
    };
  }, [projectMode, membershipVersion, refreshProjects]);
  useEffect(() => {
    if (!socketOpen || projectsAnswered.current) return;
    let cancelled = false;
    refreshProjects().then((ok) => { if (!cancelled) projectsAnswered.current = ok; });
    return () => { cancelled = true; };
  }, [socketOpen, refreshProjects]);

  // Per-project collapse state, persisted per browser.
  const [collapsedProjects, setCollapsedProjects] = useState<Set<string>>(
    () => lastCollapsedProjects,
  );
  useEffect(() => {
    const stored = readCollapsedProjects();
    if (sameSet(lastCollapsedProjects, stored)) return;
    lastCollapsedProjects = stored;
    setCollapsedProjects(stored);
  }, []);
  function writeCollapsedProjects(next: Set<string>) {
    lastCollapsedProjects = next;
    try {
      localStorage.setItem(
        COLLAPSED_PROJECTS_KEY,
        JSON.stringify(Array.from(next)),
      );
    } catch {
      /* ignore */
    }
  }
  function toggleProjectCollapse(id: string) {
    setCollapsedProjects((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      writeCollapsedProjects(next);
      return next;
    });
  }

  // Auto-expand the group that owns the ACTIVE session — once per
  // session switch (the ref guard), so the user can still collapse it
  // manually afterwards without a projects refetch re-expanding it.
  const autoExpandedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!projectMode || !currentId || autoExpandedFor.current === currentId)
      return;
    const owner = projects.find((p) =>
      (p.session_ids || []).includes(currentId),
    );
    if (!owner) return; // registry not loaded yet — retry on next answer
    autoExpandedFor.current = currentId;
    setCollapsedProjects((prev) => {
      if (!prev.has(owner.id)) return prev;
      const next = new Set(prev);
      next.delete(owner.id);
      writeCollapsedProjects(next);
      return next;
    });
  }, [projectMode, currentId, projects]);

  // ＋ on a group header creates a distinct provisional chat and records
  // this project against that chat key until its chat_ack arrives. Never a
  // reused draft: that one may already belong to another project.
  function newSessionInProject(projectId: string) {
    const draftId = onNewChat({ fresh: true });
    useSessionStore.getState().setPendingProject(draftId, projectId);
    // Same event the project picker fires — the topbar chip re-reads
    // the pending choice.
    window.dispatchEvent(new Event("project-changed"));
  }

  // On-demand mini filter bar (hidden by default; expanded via search button).
  const [quickFilterOpen, setQuickFilterOpen] = useState(false);
  const [archiveStaleOpen, setArchiveStaleOpen] = useState(false);
  useEffect(() => {
    const onOpen = () => setArchiveStaleOpen(true);
    window.addEventListener("openprogram:archive-stale-dialog", onOpen);
    return () => window.removeEventListener("openprogram:archive-stale-dialog", onOpen);
  }, []);
  const [quickQuery, setQuickQuery] = useState("");
  const quickInputRef = useRef<HTMLInputElement>(null);
  const searchIconRef = useRef<AnimatedNavIconHandle>(null);
  const [quickServerHits, setQuickServerHits] = useState<Array<{
    session_id: string;
    session_title?: string;
    message_id?: string | null;
    preview?: string;
    archived?: boolean;
    project?: string;
    updated_at?: number;
  }>>([]);
  const quickSearchActive = quickQuery.trim().length > 0;
  // Ephemeral per-project row expansion (in-memory only so reload returns tidy).
  const PROJECT_PREVIEW = 8;
  const PROJECT_STEP = 15;
  const [projectLimits, setProjectLimits] = useState<Record<string, number>>({});
  const FLAT_STEP = 50;
  const [flatLimit, setFlatLimit] = useState(FLAT_STEP);

  const ARCHIVE_HINT_DISMISS_KEY = "openprogram_archive_hint_dismissed_at";
  const ARCHIVE_HINT_COOLDOWN_MS = 30 * 86400 * 1000;
  const ARCHIVE_HINT_THRESHOLD = 250;
  const [archiveHintDismissed, setArchiveHintDismissed] = useState<boolean>(() => {
    try {
      if (typeof localStorage === "undefined") return false;
      const raw = localStorage.getItem(ARCHIVE_HINT_DISMISS_KEY);
      if (!raw) return false;
      const ts = Number(raw);
      return Number.isFinite(ts) && Date.now() - ts < ARCHIVE_HINT_COOLDOWN_MS;
    } catch {
      return false;
    }
  });
  function dismissArchiveHint() {
    setArchiveHintDismissed(true);
    writeLocal(ARCHIVE_HINT_DISMISS_KEY, String(Date.now()));
  }

  const archivedLoaded = useSessionStore((s) => s.archivedLoaded);
  const totalActive = useSessionStore((s) => s.totalActive);
  const hasMoreSessions = useSessionStore((s) => s.hasMoreSessions);
  const loadingMoreSessions = useSessionStore((s) => s.loadingMoreSessions);
  const requestedArchiveRef = useRef(false);
  useEffect(() => {
    if (projectMode || (view.status !== "archived" && view.status !== "all")) return;
    if (archivedLoaded || loadingMoreSessions || requestedArchiveRef.current) return;
    requestedArchiveRef.current = true;
    requestMoreSessions({ includeArchived: true });
  }, [projectMode, view.status, archivedLoaded, loadingMoreSessions]);
  useEffect(() => {
    if (!socketOpen) requestedArchiveRef.current = false;
  }, [socketOpen]);

  // Debounced server search when quick filter has >= 2 chars (covers unloaded older & archived).
  useEffect(() => {
    const q = quickQuery.trim();
    if (!quickFilterOpen || q.length < 2) {
      setQuickServerHits((prev) => (prev.length ? [] : prev));
      return;
    }
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void wsRequest<{
        results?: Array<{
          session_id?: string;
          session_title?: string;
          message_id?: string | null;
          preview?: string;
          archived?: boolean;
          project?: string;
          updated_at?: number;
        }>;
      }>("search_messages", {
        query: q,
        include_titles: true,
        include_archived: true,
        group_by_session: true,
        limit: 15,
      }, "search_results", { requestId: true, signal: controller.signal }).then((res) => {
        if (controller.signal.aborted) return;
        const rows = (res?.results ?? [])
          .filter((r): r is typeof r & { session_id: string } => typeof r.session_id === "string" && !!r.session_id)
          .map((r) => ({
            session_id: r.session_id,
            session_title: r.session_title,
            message_id: r.message_id,
            preview: r.preview,
            archived: r.archived,
            project: r.project,
            updated_at: r.updated_at,
          }));
        setQuickServerHits(rows);
      }).catch(() => {
        if (!controller.signal.aborted) setQuickServerHits([]);
      });
    }, 200);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [quickFilterOpen, quickQuery]);

  // Transient "Link copied" toast.
  const [toast, setToast] = useState<string | null>(null);
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  function showToast(msg: string) {
    setToast(msg);
    if (toastTimer.current) clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(null), 1500);
  }
  useEffect(() => () => { if (toastTimer.current) clearTimeout(toastTimer.current); }, []);

  function switchTo(id: string, title: string, newTab = false) {
    // Navigate the active session tab before the route guard. From a web
    // or file tab this creates a session tab even if the route is unchanged.
    // A chat whose turn is still running keeps its tab: the clicked chat
    // opens beside it instead of replacing what the user is watching.
    const tabs = useCenterTabs.getState();
    const active = tabs.tabs.find((tab) => tab.id === tabs.activeId);
    const activeRunning = active?.kind === "session" && !!active.sessionId
      && !active.navigationRoute && !!useSessionStore.getState().runningTasks[active.sessionId];
    tabs.openSessionTab(id, title, { newTab: newTab || activeRunning });
    // Read at the click, not subscribed to: the list draws nothing from the
    // route, so a navigation elsewhere (Settings, another page) must not
    // render it again.
    if (id === currentId && window.location.pathname === "/s/" + id) return;
    pushPath("/s/" + id);
  }

  const [confirm, setConfirm] = useState<{
    title: string;
    message: string;
    run: () => void;
  } | null>(null);

  // Activity's times are relative ("3m ago"): count on while it is shown.
  const [, setMinute] = useState(0);
  useEffect(() => {
    if (!activityMode) return;
    const timer = setInterval(() => setMinute((n) => n + 1), 60_000);
    return () => clearInterval(timer);
  }, [activityMode]);

  /* ---- action senders (optimistic patch + WS) ------------------- */

  // Optimistically patch BOTH the store (drives this sidebar) and the
  // runtimeState.conversations heavy map (still read by the top-bar
  // title / status-source badge machinery) so a rename / pin shows
  // instantly everywhere before the server's session_updated echo lands.
  function patchConv(id: string, fields: Partial<ConvSummary>) {
    const conv = runtimeState.conversations[id];
    if (conv) Object.assign(conv, fields);
    const prev = conversations[id];
    if (prev) upsertConversation({ ...prev, ...fields, id });
  }

  function renameSession(id: string, title: string) {
    const clean = title.trim();
    if (!clean) return;
    patchConv(id, { title: clean });
    wsSend({ action: "rename_session", session_id: id, title: clean });
  }
  function setFlags(id: string, fields: { pinned?: boolean; archived?: boolean; group?: string }) {
    patchConv(id, fields);
    wsSend({ action: "update_session_flags", session_id: id, ...fields });
  }
  function copyLink(id: string) {
    const url = `${location.origin}/s/${encodeURIComponent(id)}`;
    void copyText(url).then(success => showToast(
      success ? t("sidebar.link_copied") : `${t("sidebar.link_copy_failed")} ${url}`,
    ));
  }
  // The endpoint answers with Content-Disposition: attachment and rides
  // the same session cookie as every other call, so pointing the browser
  // at it downloads the file — no fetch/blob dance needed.
  function exportSession(id: string, format: "md" | "html") {
    const a = document.createElement("a");
    a.href = `/api/sessions/${encodeURIComponent(id)}/export?format=${format}`;
    a.download = `${id}.${format}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }
  function del(id: string) {
    const conv = conversations[id] as { title?: string } | undefined;
    const title = conv?.title || t("sidebar.untitled");
    setConfirm({
      title: t("sidebar.delete_chat"),
      message: locale === "zh"
        ? `确定要删除「${title}」吗？`
        : `Are you sure you want to delete "${title}"?`,
      run: () => deleteSessionAndRefocus(id),
    });
  }
  function batchDelete(ids: string[]) {
    if (!ids.length) return;
    setConfirm({
      title: t("sidebar.delete_chat"),
      message: locale === "zh"
        ? `确定要删除选中的 ${ids.length} 个会话吗？`
        : `Are you sure you want to delete ${ids.length} selected chats?`,
      run: () => {
        setSelection(EMPTY_SELECTION);
        wsFire("batch_delete_sessions", { session_ids: ids });
        for (const id of ids) forgetSessionAndRefocus(id);
      },
    });
  }

  // Activity's "Mark all as read": the dots go at once, the server clears
  // the flags and tells every other window.
  function markAllRead(ids: string[]) {
    if (!ids.length) return;
    for (const id of ids) markSessionReadLocally(id);
    wsSend({ action: "mark_sessions_read", session_ids: ids });
  }

  function clearAll() {
    const count = Object.keys(conversations).length;
    if (!count) return;
    setConfirm({
      title: t("sidebar.delete_all_chats"),
      message: locale === "zh"
        ? `确定要删除全部 ${count} 个会话吗？${t("sidebar.delete_all_irreversible")}`
        : `Are you sure you want to delete all ${count} conversations? ${t("sidebar.delete_all_irreversible")}`,
      run: () => {
        wsSend({ action: "clear_sessions" });
        for (const k of Object.keys(runtimeState.conversations)) {
          delete runtimeState.conversations[k];
        }
        clearConversations();
        newSession();
      },
    });
  }

  /* ---- filter / sort / group ------------------------------------ */

  // `conversations` is the React store map: every write replaces the
  // object (immutable updates), so the derived views below are memoized on
  // it and on the view settings. Time windows and date buckets move with
  // the clock, so they also key on the current minute: a render within the
  // same minute reuses them, a later one recomputes.
  const nowTs = Date.now() / 1000;
  const nowMinute = Math.floor(nowTs / 60);
  const convArr = useMemo(() => Object.values(conversations) as LegacyConv[], [conversations]);

  const allGroups = useMemo(() => {
    const s = new Set<string>();
    for (const c of convArr) if (c.group) s.add(c.group);
    return Array.from(s).sort((a, b) => a.localeCompare(b));
  }, [convArr]);

  const visible = useMemo(() => {
    // Read the clock here: the memo keys on the minute, not on every render.
    const nowTs = Date.now() / 1000;
    let arr = convArr;
    // All sessions are shown — no filtering of empty/placeholder rows.
    if (projectMode || view.status === "active") arr = arr.filter((c) => !c.archived);
    else if (view.status === "archived") arr = arr.filter((c) => !!c.archived);
    // Source filter (OpenProgram / External agents / Channels).
    if (view.source === "openprogram") {
      arr = arr.filter((c) => !c.channel && !c.harness && !(c.source && SYNCED_SOURCES.includes(c.source)));
    } else if (view.source === "external") {
      arr = arr.filter((c) => !!c.harness || !!(c.source && SYNCED_SOURCES.includes(c.source)));
    } else if (view.source === "channel") {
      arr = arr.filter((c) => !!c.channel);
    }
    // Last-activity window — updated_at（后端随消息追加维护），老行
    // 无 updated_at 时退回 created_at。"all" = no window.
    if (view.lastActivity !== "all") {
      const days = view.lastActivity === "1d" ? 1 : view.lastActivity === "7d" ? 7 : 30;
      const cutoff = nowTs - days * 86400;
      arr = arr.filter((c) => (c.updated_at || c.created_at || 0) >= cutoff);
    }
    // Match registry membership by ID so renaming a project preserves the filter.
    if (view.project && view.project !== "all") {
      arr = filterProjectItems(projects, arr, view.project);
    }
    const q = quickQuery.trim().toLowerCase();
    if (q) {
      arr = arr.filter((c) => {
        const hay = `${labelFor(c, "")} ${c.preview || ""} ${c.project || ""} ${c.channel || ""}`.toLowerCase();
        return hay.includes(q);
      });
    }
    const cmp = (a: LegacyConv, b: LegacyConv) => {
      if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1;
      if (view.sort === "title") {
        return labelFor(a, "").localeCompare(labelFor(b, "")) * (view.sortDirection === "asc" ? 1 : -1);
      }
      // "created" 按创建时间；"recency" 按最后活跃（updated_at，随消息
      // 追加更新），老行缺 updated_at 时退回 created_at。缺失时间戳一律
      // 按 0（最旧）处理，不能退回 nowTs——否则 null 时间戳的老行会压过
      // 刚建的会话。
      if (view.sort === "created") {
        return ((b.created_at || 0) - (a.created_at || 0)) * (view.sortDirection === "asc" ? -1 : 1);
      }
      return (placedAt(b) - placedAt(a)) * (view.sortDirection === "asc" ? -1 : 1);
    };
    return [...arr].sort(cmp);
    // placedAt reads only projectMode.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [convArr, projectMode, view.status, view.source, view.lastActivity, view.project, view.sort, view.sortDirection, projects, nowMinute, quickQuery]);

  const isOldBucketKey = (key: string) => key.startsWith("b-") || key.startsWith("c-");
  const [closedDefaultOldBuckets, setClosedDefaultOldBuckets] = useState<string[]>([]);
  const [closedActiveBuckets, setClosedActiveBuckets] = useState<{ sessionId: string | null; keys: string[] }>({
    sessionId: null,
    keys: [],
  });
  const closedActiveBucketKeys = closedActiveBuckets.sessionId === anchorId ? closedActiveBuckets.keys : [];

  // No empty-state early return here: an empty list is rendered as a
  // plain (non-collapsible) section header reading "No conversations
  // yet" — same font / size / indent as the Recents bucket headers, so
  // it reads as a peer of Favorite Functions / Recents rather than a
  // stray hint. (Handled below where `visible.length === 0`.)

  /* ---- project-mode grouping (registry join) ---------------------- */

  // Any narrowing filter active → matched-only view: groups auto-expand
  // around their matches. (status "all" widens, so it doesn't count;
  // "archived" narrows.) Empty and archived-only projects are always hidden.
  const filtering =
    (!projectMode && view.status === "archived") ||
    view.source !== "all" ||
    view.lastActivity !== "all" ||
    (view.project !== "" && view.project !== "all") ||
    quickSearchActive;

  // Recomputed per render like `visible` — the list is small and the
  // inputs (visible, projects) change together anyway. Sessions with no
  // explicit project claim belong to the DEFAULT project (the backend's
  // project_for_session falls back to it) — there is no separate
  // "Ungrouped" bucket in this mode. Manual project order does not alter
  // membership or the session order from `visible`.
  const defaultProjectId = projects.find((p) => p.is_default)?.id;
  const pinnedIds = useMemo(() => pinnedProjectIds(view, defaultProjectId), [view, defaultProjectId]);
  const projectSection = (id: string) => pinnedIds.includes(id) ? "__pinned__" : (view.projectSectionNames.includes(view.projectSections[id]) ? view.projectSections[id] : "");
  const sectionOrder = ["__pinned__", ...view.projectSectionNames, ""];
  const groupedProjects = useMemo(() => projectMode ? projectGroups(projects, visible, view.projectOrder, { sort: view.projectSort, pinned: pinnedIds, activityItems: convArr })
    .sort((a,b) => sectionOrder.indexOf(projectSection(a.key)) - sectionOrder.indexOf(projectSection(b.key))) : [],
    // projectSection and sectionOrder read only view and pinnedIds.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [projectMode, projects, visible, view, pinnedIds, convArr]);
  function reorderProject(source: string, target: string, side: "before" | "after") {
    // Include hidden/empty projects so filtering cannot discard their position.
    const displayed = projectGroups(projects, convArr, view.projectOrder, { sort: view.projectSort, pinned: pinnedIds, includeEmpty: true, includeHidden: true }).map(g => g.key);
    const fallback = [...projects].sort((a, b) => Number(b.is_default) - Number(a.is_default) || a.name.localeCompare(b.name));
    const ids = new Set(projects.map((p) => p.id));
    const order = [...new Set([...displayed, ...view.projectOrder.filter((id) => ids.has(id)), ...fallback.map((p) => p.id)])];
    if (source === target || !ids.has(source) || !ids.has(target)) return;
    try {
      setRecentsView({ projectSort: "manual", projectOrder: moveProject(order, source, target, side),
        pinnedProjects: pinnedIds.includes(target) ? [...new Set([...view.pinnedProjects,source])] : view.pinnedProjects.filter(id=>id!==source),
        // Dropped among the pinned or out of them, the default project is pinned or not like any other.
        defaultUnpinned: source === defaultProjectId ? !pinnedIds.includes(target) : view.defaultUnpinned,
        projectSections: pinnedIds.includes(target) ? view.projectSections : {...view.projectSections,[source]:view.projectSections[target]||""},
      });
      setOrderNotice(text("Project order saved", "项目顺序已保存"));
    } catch {
      setOrderNotice(text("Order changed, but could not be saved on this device", "顺序已更改，但无法保存在此设备上"));
    }
  }

  // A chat moved into another project: the server moves its repository and
  // records the move; the groups update here at once so the row does not
  // wait for the round trip, and the registry answer settles them.
  async function moveChat(sessionId: string, projectId: string) {
    const target = projects.find((p) => p.id === projectId);
    if (!target || (target.session_ids || []).includes(sessionId)) return false;
    setProjects((items) => items.map((p) => ({
      ...p,
      session_ids: p.id === projectId
        ? [...(p.session_ids || []), sessionId]
        : (p.session_ids || []).filter((id) => id !== sessionId),
    })));
    const reply = await wsRequest<{ ok: boolean; error?: string | null }>(
      "move_session_to_project", { session_id: sessionId, project_id: projectId }, "session_moved");
    if (reply?.ok) {
      setOrderNotice(text(`Moved to ${target.name}`, `已移到“${target.name}”`));
      window.dispatchEvent(new Event("project-changed"));
      return true;
    }
    void refreshProjects();
    showToast(/running/.test(reply?.error || "")
      ? text("This chat is running; wait for it to finish before moving it.", "这个聊天正在运行，等它结束再移动。")
      : text("Could not move the chat.", "没能移动这个聊天。"));
    return false;
  }
  async function moveChats(ids: string[], projectId: string) {
    const target = projects.find((p) => p.id === projectId);
    let moved = 0;
    for (const id of ids) if (await moveChat(id, projectId)) moved += 1;
    if (target && moved > 1) setOrderNotice(text(`Moved ${moved} chats to ${target.name}`, `已把 ${moved} 个聊天移到“${target.name}”`));
  }
  // A dropped chat: into the other project first, then at the place it
  // was let go.
  async function dropChat(sessionId: string, projectId: string, prevId: string | null, nextId: string | null) {
    if (projectId !== projectOf(sessionId) && !(await moveChat(sessionId, projectId))) return;
    placeChat(sessionId, prevId, nextId);
  }
  // The chat takes a time between its new neighbours' (now, at the top),
  // so the list stays in time order: later activity elsewhere passes it,
  // and its own next activity ends the placement. Pinned rows come first
  // regardless, so a neighbour of the other kind is no neighbour.
  function placeChat(id: string, prevId: string | null, nextId: string | null) {
    const me = conversations[id] as LegacyConv | undefined;
    if (!me) return;
    const same = (other: LegacyConv | undefined) => other && !!other.pinned === !!me.pinned ? other : undefined;
    const prev = same(prevId ? conversations[prevId] as LegacyConv : undefined);
    const next = same(nextId ? conversations[nextId] as LegacyConv : undefined);
    const now = Date.now() / 1000;
    const sortAt = prev && next ? (placedAt(prev) + placedAt(next)) / 2
      : prev ? placedAt(prev) - 1 : next ? Math.max(now, placedAt(next) + 1) : now;
    patchConv(id, { sort_at: sortAt, sort_since: me.updated_at || 0 });
    wsSend({ action: "update_session_flags", session_id: id, sort_at: sortAt });
  }
  /** A project header's drag props, moved aside for a carried chat. */
  const shiftedBy = (props: React.HTMLAttributes<HTMLDivElement>, y: number) =>
    y ? { ...props, style: { ...props.style, transform: `translateY(${y}px)` } } : props;
  // The project a chat sits in, by the registry; unclaimed chats are the
  // home project's.
  const projectOwners = useMemo(() => {
    const owners = new Map<string, string>();
    // The first project that lists a chat owns it, as a search in order would find.
    for (const p of projects) for (const id of p.session_ids || []) if (!owners.has(id)) owners.set(id, p.id);
    return owners;
  }, [projects]);
  const projectOf = (sessionId: string) =>
    projectOwners.get(sessionId) ?? defaultProjectId ?? "";
  // What each row's menus list, computed once per render, not per row.
  const visibleProjects = useMemo(
    () => projects.filter((p) => !p.hidden).map((p) => ({ id: p.id, name: p.name })), [projects]);
  const moveTargets = new Map<string, { id: string; name: string }[]>();
  const moveTargetsFor = (home: string) => {
    let list = moveTargets.get(home);
    if (!list) {
      list = visibleProjects.filter((p) => p.id !== home);
      moveTargets.set(home, list);
    }
    return list;
  };

  // What each row was last given: a row that is drawn the same does not
  // render again (ConvRow), and runs these handlers when one is used.
  const rowSource = useRef<ConvRowSource["current"]>(new Map());
  rowSource.current = new Map();
  const renderRow = (c: LegacyConv) => renderConvRow(c);
  function renderConvRow(c: LegacyConv, activity?: ConvRowActivity) {
    const label = labelFor(c, t("sidebar.untitled"));
    const home = projectOf(c.id);
    const index = rowOrder.length;
    rowOrder.push(c.id);
    // Out of the window: a box of the row's height, still in the drag.
    if (rowWindow.held(c.id, index)) {
      return <ConvRowHolder key={c.id} id={c.id} height={rowWindow.heightOf(c.id)}
        dragProps={projectMode ? rowProps(c.id, home) : undefined} />;
    }
    const inSelection = selection.ids.includes(c.id);
    const bulkIds = inSelection && selection.ids.length > 1 ? selection.ids : null;
    const row = (
      <ConvRow
        key={c.id}
        source={rowSource}
        conv={c}
        label={label}
        active={c.id === currentId}
        selected={inSelection}
        bulk={bulkIds ? {
          count: bulkIds.length,
          projects: projects.length > 1 ? visibleProjects : undefined,
          onMoveToProject: (projectId) => { setSelection(EMPTY_SELECTION); void moveChats(bulkIds, projectId); },
          onMoveToGroup: (group) => {
            setSelection(EMPTY_SELECTION);
            for (const id of bulkIds) patchConv(id, { group });
            wsFire("batch_update_sessions", { session_ids: bulkIds, group });
          },
          onArchive: () => {
            setSelection(EMPTY_SELECTION);
            for (const id of bulkIds) patchConv(id, { archived: true });
            wsFire("batch_update_sessions", { session_ids: bulkIds, archived: true });
          },
          onDelete: () => batchDelete(bulkIds),
          onClear: () => setSelection(EMPTY_SELECTION),
        } : undefined}
        running={isRunning(c.id)}
        groups={allGroups}
        projects={projects.length > 1 ? moveTargetsFor(home) : undefined}
        onMoveToProject={(projectId) => void moveChat(c.id, projectId)}
        dragProps={projectMode ? rowProps(c.id, home) : undefined}
        activity={activity}
        onClick={(event) => {
          if (event && (event.metaKey || event.ctrlKey || event.shiftKey)) {
            setSelection(pickChat(lastRowOrder.current, selection, currentId, c.id, event.shiftKey ? "range" : "toggle"));
            return;
          }
          if (selection.ids.length) setSelection(EMPTY_SELECTION);
          switchTo(c.id, label);
        }}
        onOpenInNewTab={() => switchTo(c.id, label, true)}
        onRename={(title) => renameSession(c.id, title)}
        onAutoRename={() => void autoRenameSession(c.id)}
        onTogglePin={() => setFlags(c.id, { pinned: !c.pinned })}
        onToggleArchive={() => setFlags(c.id, { archived: !c.archived })}
        onMoveToGroup={(g) => setFlags(c.id, { group: g })}
        onCopyLink={() => copyLink(c.id)}
        onExport={(format) => exportSession(c.id, format)}
        onDelete={() => del(c.id)}
      />
    );
    const { source: _source, ...given } = row.props;
    rowSource.current.set(c.id, given);
    return row;
  }

  // Build the sectioned list. Each section is { key, label, items };
  // an empty label renders a flat (header-less) run of rows. Mirrors
  // Claude's rich Recents logic — date buckets by default, Working /
  // Completed when grouping by state. (Group-by → Project bypasses
  // this entirely — the registry-backed tree above renders instead.)
  const sections = useMemo(() => projectMode
    ? []
    : buildSections(visible, {
        groupBy: view.groupBy,
        sort: view.sort,
        sortDirection: view.sortDirection,
        nowTs: Date.now() / 1000,
        locale,
        isWorking: isRunning,
        labels: {
          pinned: t("sidebar.pinned"),
          recents: t("sidebar.recents"),
          today: t("sidebar.today"),
          past7: t("sidebar.activity_7d"),
          working: t("sidebar.working"),
          completed: t("sidebar.completed"),
        },
      }),
    // The clock is read inside; the minute keys it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [projectMode, visible, view.groupBy, view.sort, view.sortDirection, nowMinute, locale, isRunning, t]);

  const firstDateSection = !projectMode && !activityMode && view.groupBy === "none"
    ? sections.find((s) => s.key !== "pinned")
    : undefined;
  const defaultOpenOldBucketKey = firstDateSection && isOldBucketKey(firstDateSection.key)
    ? firstDateSection.key
    : null;

  const activeOldBucketKey = !projectMode && !activityMode && anchorId
    ? (sections.find((s) => isOldBucketKey(s.key) && s.items.some((item) => item.id === anchorId))?.key ?? null)
    : null;

  const isSectionCollapsed = (key: string): boolean => {
    if (quickSearchActive) return false;
    if (isOldBucketKey(key)) {
      if (view.openedOldBuckets.includes(key)) return false;
      if (key === defaultOpenOldBucketKey && !closedDefaultOldBuckets.includes(key)) return false;
      if (key === activeOldBucketKey && !closedActiveBucketKeys.includes(key)) return false;
      return true;
    }
    return view.collapsedGroups.includes(key);
  };

  function toggleGroupCollapse(name: string) {
    if (isOldBucketKey(name)) {
      if (!isSectionCollapsed(name)) {
        if (view.openedOldBuckets.includes(name)) {
          setRecentsView({
            openedOldBuckets: view.openedOldBuckets.filter((k) => k !== name),
          });
        }
        if (name === defaultOpenOldBucketKey) {
          setClosedDefaultOldBuckets((prev) => (prev.includes(name) ? prev : [...prev, name]));
        }
        if (name === activeOldBucketKey) {
          setClosedActiveBuckets((prev) => ({
            sessionId: anchorId ?? null,
            keys: prev.sessionId === anchorId
              ? (prev.keys.includes(name) ? prev.keys : [...prev.keys, name])
              : [name],
          }));
        }
      } else {
        setClosedDefaultOldBuckets((prev) => (prev.includes(name) ? prev.filter((k) => k !== name) : prev));
        setClosedActiveBuckets((prev) =>
          prev.sessionId === anchorId && prev.keys.includes(name)
            ? { sessionId: prev.sessionId, keys: prev.keys.filter((k) => k !== name) }
            : prev);
        if (!view.openedOldBuckets.includes(name)) {
          setRecentsView({
            openedOldBuckets: [...view.openedOldBuckets, name],
          });
        }
      }
      return;
    }
    const collapsed = view.collapsedGroups.includes(name);
    setRecentsView({
      collapsedGroups: collapsed
        ? view.collapsedGroups.filter((k) => k !== name)
        : [...view.collapsedGroups, name],
    });
  }

  const loadMoreRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = loadMoreRef.current;
    if (!el || !hasMoreSessions || loadingMoreSessions || activityMode || quickSearchActive) return;
    if (typeof IntersectionObserver === "undefined") return;
    const obs = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        requestMoreSessions();
      }
    }, { rootMargin: "200px" });
    obs.observe(el);
    return () => obs.disconnect();
  }, [hasMoreSessions, loadingMoreSessions, activityMode, quickSearchActive]);

  const collapseAllProjects = useCallback(() => {
    const next = new Set(collapsedProjects);
    for (const g of groupedProjects) next.add(g.key);
    writeCollapsedProjects(next);
    setCollapsedProjects(next);
  }, [collapsedProjects, groupedProjects]);

  const expandRecentProjects = useCallback(() => {
    const cutoff = Date.now() / 1000 - 7 * 86400;
    const next = new Set<string>();
    for (const g of groupedProjects) {
      const latest = Math.max(0, ...g.items.map((c) => c.updated_at || c.created_at || 0));
      if (latest < cutoff) next.add(g.key);
    }
    writeCollapsedProjects(next);
    setCollapsedProjects(next);
  }, [groupedProjects]);

  // The filter button rides on the FIRST section header's right (Claude
  // layout — no separate "Recents" bar). When the list is flat (title
  // sort → one header-less section) or empty, a thin right-aligned row
  // carries it instead so it's always reachable.
  // Every labelled section is collapsible — date buckets (Today /
  // Past 7 days / …) just as much as State / Project — each with the
  // small right-side ⌄ toggle. (A flat title-sort run has no header,
  // so nothing to collapse there.)
  const collapsible = true;
  const isEmpty = visible.length === 0;
  const firstHasHeader = sections.length > 0 && sections[0].label !== "";
  // Pinned, custom sections, and Projects are peer lists with independent folds.
  const PROJECTS_SECTION_KEY = "__projects__";
  const projectSectionKey = (section: string) => section ? `project-section:${section}` : PROJECTS_SECTION_KEY;
  const visibleProjectGroups = groupedProjects.filter(group => !isSectionCollapsed(projectSectionKey(projectSection(group.key))));
  // The search toggle, bell, and filter ride together on the first header.
  const toggleQuickFilter = () => {
    setQuickFilterOpen((open) => {
      const next = !open;
      if (next) requestAnimationFrame(() => quickInputRef.current?.focus());
      else setQuickQuery("");
      return next;
    });
  };
  const listActions = (
    <span className="flex items-center gap-[8px]">
      <button
        type="button"
        aria-label={text("Filter chats", "过滤会话")}
        data-tip={text("Filter chats", "过滤会话")}
        aria-pressed={quickFilterOpen}
        onClick={(e) => {
          e.stopPropagation();
          toggleQuickFilter();
        }}
        onMouseEnter={() => searchIconRef.current?.startAnimation?.()}
        onMouseLeave={() => searchIconRef.current?.stopAnimation?.()}
        className={
          HEADER_ACTION_BUTTON +
          (quickFilterOpen || quickSearchActive ? " bg-bg-hover text-text-secondary" : " text-text-muted")
        }
      >
        <SearchIcon ref={searchIconRef} size={20} aria-hidden="true" />
      </button>
      <ActivityBell />
      <RecentsFilter
        projects={projects}
        onCollapseAllProjects={projectMode ? collapseAllProjects : undefined}
        onExpandRecentProjects={projectMode ? expandRecentProjects : undefined}
        onArchiveOldChats={() => window.dispatchEvent(new Event("openprogram:archive-stale-dialog"))}
      />
    </span>
  );
  const projectLists = sectionOrder.map(section => ({ section, groups: groupedProjects.filter(group => projectSection(group.key) === section) }))
    .filter(({ section, groups }) => section !== "__pinned__" || groups.length > 0);
  const activityWord: Record<ActivityState, string> = {
    needs_input: text("Needs input", "等待输入"),
    failed: text("Failed", "运行失败"),
    working: text("Running", "运行中"),
    unread: "",
  };
  const activityList = useMemo(() => activityMode
    ? activitySections(convArr, {
        nowTs: Date.now() / 1000, locale, isRunning,
        labels: { today: t("sidebar.today"), yesterday: t("sidebar.yesterday") },
      })
    : [],
    // The clock is read inside; the minute keys it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [activityMode, convArr, nowMinute, locale, isRunning, t]);
  const activityRow = (conv: LegacyConv, state: ActivityState) => {
    const project = projects.find((p) => p.id === projectOf(conv.id));
    return renderConvRow(conv, {
      project: project?.name,
      status: activityWord[state] ? { label: activityWord[state], tone: state } : undefined,
      time: formatRelativeTime(conv.updated_at || conv.created_at || 0, locale === "zh" ? "zh" : "en", nowTs),
    });
  };
  // Past about a hundred rows only those near the view render (use-row-window.tsx).
  const rowCount = activityMode
    ? activityList.reduce((total, section) => total + section.items.length, 0) : visible.length;
  const rowWindow = useRowWindow(rowCount > WINDOW_MIN_ROWS, [currentId, ...selection.ids, draggingChat?.id]);
  const toMarkRead = activityMode ? unreadIds(convArr) : [];
  const body = activityMode ? (
    // The list in place: Activity's own header, then its days.
    <>
      <SectionHeader
        name={text("Activity", "动态")}
        collapsible={false}
        collapsed={false}
        onToggle={() => {}}
        actions={<span className="flex items-center gap-[8px]">
          <ActivityBell />
          <ActivityMenu unread={toMarkRead.length} onMarkAllRead={() => markAllRead(toMarkRead)} />
        </span>}
      />
      {activityList.length === 0 ? (
        <div className="px-[8px] py-[6px] text-fs-xs text-text-muted">
          {text("Nothing needs you", "没有要处理的对话")}
        </div>
      ) : activityList.map((sec) => {
        const key = "activity:" + sec.key;
        const folded = isSectionCollapsed(key);
        return (
          <div key={key} className="group/sec flex flex-col [&>*+*+*]:mt-px">
            <SectionHeader
              name={sec.label}
              collapsible
              collapsed={folded}
              onToggle={() => toggleGroupCollapse(key)}
            />
            {!folded && sec.items.map((item) => activityRow(item.conv, item.state))}
          </div>
        );
      })}
    </>
  ) : projectMode ? (
    <>
      {projectLists.map(({ section, groups }) => {
        const key = projectSectionKey(section);
        const folded = isSectionCollapsed(key);
        const name = section === "__pinned__" ? text("Pinned", "置顶") : section || text("Projects", "项目");
        return (
          // Rows sit 1px apart; the header keeps its own 6px to the first
          // row (section-header.tsx), so no 1px is added after it.
          <section key={key} aria-label={name} className="group/sec flex flex-col [&>*+*+*]:mt-px">
            <ProjectSectionHeading
              section={section}
              collapsed={folded}
              onToggle={() => toggleGroupCollapse(key)}
              actions={section === "" ? listActions : undefined}
            />
            {!folded && (projects.length === 0 && section === ""
              ? visible.map(renderRow)
              : groups.map(g => {
                const expanded = filtering ? true : !collapsedProjects.has(g.key);
                const project = projects.find(project => project.id === g.key)!;
                const cap = projectLimits[g.key] ?? PROJECT_PREVIEW;
                const isPriority = (c: LegacyConv) =>
                  c.id === currentId || !!c.pinned || isRunning(c.id) || c.status === "needs_input" || !!c.unread;
                const shownItems = filtering
                  ? g.items
                  : g.items.filter((c, index) => index < cap || isPriority(c));
                const loadedRemaining = Math.max(0, g.items.length - shownItems.length);
                const serverActive = typeof project.unarchived_session_count === "number"
                  ? project.unarchived_session_count
                  : g.items.length;
                const serverUnloaded = view.source === "all" && view.lastActivity === "all"
                  ? Math.max(0, serverActive - g.items.length)
                  : 0;
                const totalRemaining = loadedRemaining + serverUnloaded;
                return (
                  <motion.div layout="position" data-project-id={g.key}
                    key={g.key}
                    className={`${styles.projectGroup} flex flex-col gap-px`}
                    animate={{ y: projectOffset(g.key), scale: draggingProject?.id === g.key ? 1.02 : 1 }}
                    transition={reducedMotion || draggingProject?.id === g.key ? { duration: 0 } : { type: "spring", stiffness: 600, damping: 40 }}
                    style={{ zIndex: draggingProject?.id === g.key ? 5 : undefined,
                      // The drop frame (::after) reaches past the box to take in the gap the rows opened.
                      ...(dropProject === g.key ? { "--drop-grow-top": `${dropGrow.top}px`, "--drop-grow-bottom": `${dropGrow.bottom}px` } as React.CSSProperties : {}) }}
                    data-dragging={draggingProject?.id === g.key || undefined}
                    data-drop-target={dropProject === g.key || undefined}
                  >
                    <ProjectMenu project={project}
                      onOpen={()=>{router.push(`/projects?project=${encodeURIComponent(g.key)}`);}}
                      onNewSession={()=>newSessionInProject(g.key)}
                      onSaved={updated=>setProjects(items=>items.map(item=>item.id===updated.id?{...item,...updated}:item))}>
                    {menuTrigger=><ProjectGroupHeader
                      menuTrigger={menuTrigger}
                      icon={project.icon}
                      logoUrl={project.logo_url}
                      dragProps={shiftedBy(headerProps(g.key), chatHeaderOffset(g.key))}
                      onMove={(direction) => {
                        const target = visibleProjectGroups[visibleProjectGroups.findIndex(group => group.key === g.key) + direction];
                        if (target) {
                        reorderProject(g.key, target.key, direction < 0 ? "before" : "after");
                        // Crossing section parents remounts the header; retain keyboard focus.
                        requestAnimationFrame(() => document.querySelector<HTMLElement>(`[data-project-id="${CSS.escape(g.key)}"] [aria-keyshortcuts]`)?.focus());
                      }
                      }}
                      reorderHint={text("Drag to reorder; Alt+Up/Down to move", "拖动排序；Alt+上下方向键移动")}
                      name={g.name}
                      path={g.path}
                      machineId={project.is_default ? undefined : project.machine_id}
                      collapsed={!expanded}
                      onToggle={() => toggleProjectCollapse(g.key)}
                      onNewSession={() => newSessionInProject(g.key)}
                      newSessionTitle={text(
                        "New session in this project",
                        "在此项目新建会话",
                      )}
                    />}
                    </ProjectMenu>
                    <AnimatePresence initial={false}>
                      {expanded && shownItems.length > 0 ? (
                        // Level-2 block: dense rows joined by the 1px vertical
                        // guide (see .convMarker in the module CSS).
                        // Expands / collapses by height; clipped only while
                        // moving, since the guide pokes 4px above the block.
                        <motion.div
                          key="kids"
                          className={`${styles.projectKids} flex flex-col gap-px`}
                          initial={{ height: 0, opacity: 0, overflow: "hidden" }}
                          animate={{ height: "auto", opacity: 1, transitionEnd: { overflow: "visible" } }}
                          exit={{ height: 0, opacity: 0, overflow: "hidden" }}
                          transition={reducedMotion
                            ? { duration: 0 }
                            : { height: { duration: 0.24, ease: [0.2, 0.7, 0.2, 1] }, opacity: { duration: 0.16 } }}
                        >
                          {shownItems.map(renderRow)}
                          {!filtering && (totalRemaining > 0 || cap > PROJECT_PREVIEW) ? (
                            <div
                              data-project-more={g.key}
                              className="flex items-center justify-between pl-[36px] pr-[8px] py-[4px] text-fs-xs text-text-muted"
                            >
                              {totalRemaining > 0 ? (
                                <button
                                  type="button"
                                  onClick={() => {
                                    setProjectLimits((prev) => ({
                                      ...prev,
                                      [g.key]: (prev[g.key] ?? PROJECT_PREVIEW) + PROJECT_STEP,
                                    }));
                                    if (loadedRemaining === 0 && serverUnloaded > 0) {
                                      requestMoreSessions({ projectId: g.key, limit: 50 });
                                    }
                                  }}
                                  className="text-left hover:text-text-primary transition-colors cursor-pointer"
                                >
                                  {text(`Show ${totalRemaining} more…`, `显示其余 ${totalRemaining} 个…`)}
                                </button>
                              ) : <span />}
                              {cap > PROJECT_PREVIEW && g.items.length > PROJECT_PREVIEW ? (
                                <button
                                  type="button"
                                  onClick={() => setProjectLimits((prev) => {
                                    const next = { ...prev };
                                    delete next[g.key];
                                    return next;
                                  })}
                                  className="hover:text-text-primary transition-colors cursor-pointer"
                                >
                                  {text("Show less", "收起")}
                                </button>
                              ) : null}
                            </div>
                          ) : null}
                        </motion.div>
                      ) : null}
                    </AnimatePresence>
                  </motion.div>
                );
              }))}
            {!folded && section === "" && filtering && projects.length > 0 && groupedProjects.length === 0 ? (
              <div className="px-[16px] py-[10px] text-fs-xs text-text-muted">
                {text("No matches", "没有匹配的会话")}
              </div>
            ) : null}
          </section>
        );
      })}
    </>
  ) : (
    <>
      {isEmpty ? (
        // Empty list: render the "Recents" slot as a plain section header
        // that reads "No conversations yet" — identical font / size /
        // indent to the real Recents bucket headers, with the filter
        // button on its right just like a populated Recents header. Not
        // collapsible (nothing to collapse), so no chevron.
        <SectionHeader
          name={t("sidebar.no_conversations")}
          collapsible={false}
          collapsed={false}
          onToggle={() => {}}
          actions={listActions}
        />
      ) : !firstHasHeader ? (
        <div className="flex h-[24px] items-center justify-end px-[8px]">
          {listActions}
        </div>
      ) : null}
      {sections.map((sec, i) => {
        const folded = isSectionCollapsed(sec.key);
        const paginateFlat = (view.groupBy === "state" || view.groupBy === "flat") && !filtering;
        const shownSecItems = paginateFlat ? sec.items.slice(0, flatLimit) : sec.items;
        const flatRemaining = paginateFlat ? Math.max(0, sec.items.length - shownSecItems.length) : 0;
        const showCount = isOldBucketKey(sec.key) || (folded && i > 0);
        const headerName = showCount ? (
          <>
            {sec.label}
            <span className="ml-1.5 text-fs-xs text-text-muted tabular-nums">{sec.items.length}</span>
          </>
        ) : sec.label;
        return sec.label === "" ? (
          // Flat run (title sort, no grouping) — no header.
          <div key={sec.key} className="flex flex-col gap-px">{shownSecItems.map(renderRow)}</div>
        ) : (
          // group/sec → hovering anywhere in the section reveals its
          // collapse chevron (hidden otherwise). Rows sit 1px apart; the
          // header keeps its own 6px to the first row.
          <div key={sec.key} data-section-key={sec.key} className="group/sec flex flex-col [&>*+*+*]:mt-px">
            <SectionHeader
              name={headerName}
              collapsible={collapsible}
              collapsed={folded}
              onToggle={() => toggleGroupCollapse(sec.key)}
              actions={i === 0 ? listActions : undefined}
            />
            {(!collapsible || !folded) && shownSecItems.map(renderRow)}
            {(!collapsible || !folded) && flatRemaining > 0 ? (
              <button
                type="button"
                onClick={() => setFlatLimit((n) => n + FLAT_STEP)}
                className="px-[16px] py-[4px] text-left text-fs-xs text-text-muted hover:text-text-primary transition-colors cursor-pointer"
              >
                {text(`Show ${flatRemaining} more…`, `显示其余 ${flatRemaining} 个…`)}
              </button>
            ) : null}
          </div>
        );
      })}
    </>
  );

  const extraQuickHits = useMemo(() => {
    if (!quickSearchActive || !quickServerHits.length) return [];
    const shownIds = new Set(visible.map((c) => c.id));
    return quickServerHits.filter((h) => !shownIds.has(h.session_id)).slice(0, 10);
  }, [quickSearchActive, quickServerHits, visible]);

  return (
    <>
      {quickFilterOpen ? (
        <SearchInput
          ref={quickInputRef}
          value={quickQuery}
          onChange={setQuickQuery}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.preventDefault();
              setQuickQuery("");
              setQuickFilterOpen(false);
            }
          }}
          placeholder={text("Filter by title or project…", "按标题或项目过滤…")}
          aria-label={text("Filter chats", "过滤会话")}
          className="mt-[8px]"
        />
      ) : null}

      {!activityMode && !quickSearchActive && totalActive >= ARCHIVE_HINT_THRESHOLD && !archiveHintDismissed ? (
        <div
          data-archive-nudge="true"
          className="mb-[6px] flex items-center gap-[6px] rounded-[var(--ui-list-radius)] border border-border/70 bg-bg-tertiary/60 px-[8px] py-[4px] text-fs-xs text-text-secondary"
        >
          <span className="min-w-0 flex-1 truncate">
            {text(`${totalActive} active chats`, `当前 ${totalActive} 个活跃会话`)}
          </span>
          <button
            type="button"
            onClick={() => setArchiveStaleOpen(true)}
            className="shrink-0 font-medium text-accent-orange hover:underline cursor-pointer"
          >
            {text("Archive old…", "整理旧会话")}
          </button>
          <button
            type="button"
            aria-label={text("Dismiss", "关闭提示")}
            onClick={dismissArchiveHint}
            className="shrink-0 text-text-muted hover:text-text-bright cursor-pointer"
          >
            <X size={12} aria-hidden="true" />
          </button>
        </div>
      ) : null}

      {/* display: contents — the rows lay out in #convList as before; the
          window finds them under this element. */}
      <div ref={rowWindow.scopeRef} className="contents">{body}</div>

      {extraQuickHits.length > 0 ? (
        <div className="mt-[8px] flex flex-col gap-px border-t border-border/60 pt-[6px]">
          <div className="px-[8px] py-[4px] text-fs-xs text-text-muted">
            {text("History & archived matches", "历史与已归档匹配")}
          </div>
          {extraQuickHits.map((hit) => (
            <button
              key={`${hit.session_id}:${hit.message_id ?? "title"}`}
              type="button"
              onClick={() => openSessionAtMessage(hit.session_id, hit.message_id ?? undefined)}
              className="ui-list-item flex flex-col items-start gap-[1px] text-left hover:bg-bg-hover"
              style={{ height: "auto", paddingTop: "5px", paddingBottom: "5px" }}
            >
              <span className="flex w-full items-center gap-[6px] min-w-0">
                <span className="truncate flex-1 text-fs-sm text-text-primary">
                  {hit.session_title || hit.session_id}
                </span>
                {hit.archived ? (
                  <span className="shrink-0 rounded px-1 text-[10px] text-text-muted border border-border">
                    {text("Archived", "已归档")}
                  </span>
                ) : null}
              </span>
              {hit.preview ? (
                <span className="w-full truncate text-fs-xs text-text-muted">{hit.preview}</span>
              ) : null}
            </button>
          ))}
        </div>
      ) : null}

      {!activityMode && !quickSearchActive && hasMoreSessions ? (
        <div ref={loadMoreRef} className="px-[8px] py-[4px]">
          <button
            type="button"
            disabled={loadingMoreSessions}
            onClick={() => requestMoreSessions()}
            className="w-full py-[4px] text-center text-fs-xs text-text-muted hover:text-text-primary transition-colors cursor-pointer disabled:opacity-50"
          >
            {loadingMoreSessions
              ? text("Loading older chats…", "正在加载更早会话…")
              : text("Load older chats…", "加载更早会话…")}
          </button>
        </div>
      ) : null}

      <span className="sr-only" role="status" aria-live="polite">{orderNotice}</span>
      {/* Hide Clear all when every project list is folded. */}
      {!activityMode && !isEmpty && !(projectMode && projectLists.every(({ section }) => isSectionCollapsed(projectSectionKey(section)))) ? (
        <div className={styles.clearAll} onClick={clearAll}>
          {t("sidebar.clear_all")}
        </div>
      ) : null}
      {toast ? (
        <div
          className="pointer-events-none fixed bottom-[80px] left-1/2 z-[200] -translate-x-1/2
            rounded-full bg-bg-tertiary px-3 py-1.5 text-fs-xs
            text-text-bright shadow-[var(--shadow-popover)] border border-border"
        >
          {toast}
        </div>
      ) : null}
      {archiveStaleOpen ? (
        <ArchiveStaleDialog open={archiveStaleOpen} onClose={() => setArchiveStaleOpen(false)} />
      ) : null}
      {confirm ? (
        <ConfirmDialog
          title={confirm.title}
          description={confirm.message}
          confirmLabel={t("sidebar.delete")}
          destructive
          onCancel={() => setConfirm(null)}
          onConfirm={() => {
            confirm.run();
            setConfirm(null);
          }}
        />
      ) : null}
    </>
  );
});
