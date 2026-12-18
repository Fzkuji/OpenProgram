"use client";

/**
 * Sessions list (the "Recents" panel in the sidebar).
 *
 * The list is a live view of the conversation table
 * (use-conversation-list.ts): one changed conversation changes one group of
 * it, and only the part that draws that group renders. Projects and rows
 * are runs, of which only what is near the scroller's view is drawn
 * (list-window.ts). This component holds what the list is about as a whole:
 * the projects, the view settings, the selection, drags and dialogs.
 *
 * Layers Claude.ai-style management on top:
 *   - per-row right-click / ⋯ context menu (rename, pin, move to group,
 *     copy link, archive, delete) — see `conv-menu.tsx`
 *   - Recents-header filter (status / group-by / sort) — see
 *     `recents-filter.tsx`, read here via `useRecentsView`
 *
 * Group-by modes: Date (default), State and Flat render classic labelled
 * sections (sections.ts). Group-by → Project instead renders the
 * registry-backed folder tree (project-group.tsx): sessions are joined
 * against `list_projects` → `projects_list` `session_ids` (alive-filtered
 * server-side); unclaimed sessions belong to the DEFAULT project group —
 * the same fallback the backend's project_for_session applies.
 *
 * Flags (pinned / archived / group) and renames are persisted server-
 * side (meta.json) through WS actions; we optimistically patch the store
 * (and the `runtimeState.conversations` heavy map the top-bar still
 * reads) for instant feedback before the server's echo lands.
 */
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { X } from "lucide-react";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { copyText } from "@/lib/clipboard";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { pushPath } from "@/lib/nav/shallow-nav";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { MINUTES, useNow } from "@/lib/clock/use-now";
import { writeLocal } from "@/lib/storage/local-storage";
import { useSessionStore } from "@/lib/session-store";
import type { ConvSummary } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { preloadSession } from "@/lib/tabs/navigation/preload-session";
import { deleteSessionAndRefocus, forgetSessionAndRefocus } from "@/lib/tabs/navigation/open-session";
import { useTranslation } from "@/lib/i18n";
import { pinnedProjectIds, useRecentsView, setRecentsView } from "@/lib/prefs/recents-view";
import { autoRenameSession } from "@/lib/chat/session-auto-rename";
import { wsFire, wsRequest } from "@/lib/net/ws/ws-request";
import { moveProject, orderProjects, type ProjectOrder } from "@/lib/projects/project-groups";
import { EMPTY_SELECTION, pickChat, type ChatSelection } from "@/lib/sidebar/chat-selection";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { markSessionReadLocally, requestMoreSessions } from "@/lib/runtime-bridge/session/chat-handlers";
import { useRunningConversations } from "@/lib/chat/run/running-conversations";
import { useLatestFunctions } from "@/lib/use-latest-functions";
import { useCurrentSessionId } from "../use-window-globals";
import { ProjectSectionHeading } from "../projects/project-menu";
import styles from "../sidebar.module.css";
import { activitySections } from "./activity";
import { ActivityBell, ActivityMenu } from "./activity-header";
import { ArchiveStaleDialog } from "./archive-stale-dialog";
import { wsSend, labelFor } from "./helpers";
import { ListContext, type ListState, type RowActions } from "./list-context";
import { ListSkeleton } from "./list-skeleton";
import { useListWindow, WINDOW_MIN_ROWS } from "./list-window";
import { PROJECT_PREVIEW, PROJECT_STEP, ProjectRun, shownRows, type ProjectActions, type ProjectGroupProps, type SidebarProject } from "./project-group";
import { RecentsFilter } from "./recents-filter";
import { RowRun } from "./row-run";
import { SectionHeader } from "./section-header";
import { firstRows, listSections, placedAt } from "./sections";
import { useChatDrag } from "./use-chat-drag";
import { useConversationList } from "./use-conversation-list";
import { useProjectDrag } from "./use-project-drag";
import { isOldBucketKey, useSectionFolds } from "./use-section-folds";
import { useSidebarProjects } from "./use-sidebar-projects";

const FLAT_STEP = 50;
const NO_ROWS: readonly ConvSummary[] = [];

const ARCHIVE_HINT_DISMISS_KEY = "openprogram_archive_hint_dismissed_at";
const ARCHIVE_HINT_COOLDOWN_MS = 30 * 86400 * 1000;
const ARCHIVE_HINT_THRESHOLD = 250;

const conversationOf = (id: string): ConvSummary | undefined => useSessionStore.getState().conversations[id];

// Optimistically patch BOTH the store (drives this sidebar) and the
// runtimeState.conversations heavy map (still read by the top-bar
// title / status-source badge machinery) so a rename / pin shows
// instantly everywhere before the server's session_updated echo lands.
function patchConv(id: string, fields: Partial<ConvSummary>) {
  const conv = runtimeState.conversations[id];
  if (conv) Object.assign(conv, fields);
  const prev = conversationOf(id);
  if (prev) useSessionStore.getState().upsertConversation({ ...prev, ...fields, id });
}

function setFlags(id: string, fields: { pinned?: boolean; archived?: boolean; group?: string }) {
  patchConv(id, fields);
  wsSend({ action: "update_session_flags", session_id: id, ...fields });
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

// The chat takes a time between its new neighbours' (now, at the top),
// so the list stays in time order: later activity elsewhere passes it,
// and its own next activity ends the placement. Pinned rows come first
// regardless, so a neighbour of the other kind is no neighbour.
function placeChat(id: string, prevId: string | null, nextId: string | null) {
  const me = conversationOf(id);
  if (!me) return;
  const neighbour = (other: string | null) => {
    const row = other ? conversationOf(other) : undefined;
    return row && !!row.pinned === !!me.pinned ? row : undefined;
  };
  const prev = neighbour(prevId);
  const next = neighbour(nextId);
  const now = Date.now() / 1000;
  const sortAt = prev && next ? (placedAt(prev) + placedAt(next)) / 2
    : prev ? placedAt(prev) - 1 : next ? Math.max(now, placedAt(next) + 1) : now;
  patchConv(id, { sort_at: sortAt, sort_since: me.updated_at || 0 });
  wsSend({ action: "update_session_flags", session_id: id, sort_at: sortAt });
}

export const SessionsList = memo(function SessionsList({ onNewChat }: { onNewChat: (options?: { fresh?: boolean }) => string }) {
  const router = useAppRouter();
  const { t, text, locale } = useTranslation();
  const view = useRecentsView();
  // Activity (the bell) takes the list's place; its rows are not dragged
  // between projects.
  const activityMode = view.activity;
  const {
    projects, setProjects, projectsLoaded, refreshProjects, collapsed: collapsedProjects, collapse: collapseProjects,
  } = useSidebarProjects(view.groupBy === "project" && !activityMode);
  const {
    list, view: rowsView, latest, projectMode, projectOf, owners, defaultId, today,
  } = useConversationList(view, projects);
  const running = useRunningConversations();
  // Until the server's list has come, an empty list is loading, not empty.
  const listed = useSessionStore((s) => s.sessionsListed);
  const groupNames = useSessionStore((s) => conversationTotals(s.conversations).groups);
  const unread = useSessionStore((s) => conversationTotals(s.conversations).unread);
  const storeCurrentId = useCurrentSessionId();
  // The row a click picked is lit in the click's own frame. The conversation
  // becomes current a frame later when this client holds it, else once its
  // route commits; the pick stands only until the current one changes.
  const [pick, setPick] = useState<{ id: string; over: string | null } | null>(null);
  const currentId = pick && pick.over === storeCurrentId ? pick.id : storeCurrentId;
  const lastId = useSessionStore((s) => s.lastSessionId);
  const anchorId = currentId || lastId || null;

  const [orderNotice, setOrderNotice] = useState("");
  const [selection, setSelection] = useState<ChatSelection>(EMPTY_SELECTION);
  useEffect(() => {
    if (!selection.ids.length) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") setSelection(EMPTY_SELECTION); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selection.ids.length]);

  const { draggingProject, projectOffset, headerProps } = useProjectDrag(projectMode, reorderProject);
  const { draggingChat, dropProject, dropGrow, offsets, rowProps, headerOffset } = useChatDrag(projectMode, view.sort === "recency",
    (sessionId, projectId, prevId, nextId) => void dropChat(sessionId, projectId, prevId, nextId));

  // Auto-expand the group that owns the ACTIVE session — once per
  // session switch (the ref guard), so the user can still collapse it
  // manually afterwards without a projects refetch re-expanding it.
  const autoExpandedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!projectMode || !currentId || autoExpandedFor.current === currentId) return;
    const owner = owners.get(currentId);
    if (!owner) return; // registry not loaded yet — retry on next answer
    autoExpandedFor.current = currentId;
    if (!collapsedProjects.has(owner)) return;
    collapseProjects(new Set([...collapsedProjects].filter((id) => id !== owner)));
  }, [projectMode, currentId, owners, collapsedProjects, collapseProjects]);

  const [archiveStaleOpen, setArchiveStaleOpen] = useState(false);
  useEffect(() => {
    const onOpen = () => setArchiveStaleOpen(true);
    window.addEventListener("openprogram:archive-stale-dialog", onOpen);
    return () => window.removeEventListener("openprogram:archive-stale-dialog", onOpen);
  }, []);
  // Ephemeral per-project row expansion (in-memory only so reload returns tidy).
  const [projectLimits, setProjectLimits] = useState<Record<string, number>>({});
  const [flatLimit, setFlatLimit] = useState(FLAT_STEP);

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

  const socketOpen = useSessionStore((s) => s.wsStatus === "open");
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

  // Transient "Link copied" toast.
  const [toast, setToast] = useState<string | null>(null);
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  function showToast(msg: string) {
    setToast(msg);
    if (toastTimer.current) clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(null), 1500);
  }
  useEffect(() => () => { if (toastTimer.current) clearTimeout(toastTimer.current); }, []);

  /** The opening a click waits on: at most one, the newest click's. */
  const pendingOpen = useRef<(() => void) | null>(null);
  useEffect(() => () => pendingOpen.current?.(), []);

  /** Light the row at once and open its conversation once that is on
   *  screen: opening draws the conversation, and in the click's render the
   *  row lit only after all of it was drawn (lib/nav/after-paint.ts). */
  function switchTo(id: string, title: string, newTab = false) {
    if (id !== storeCurrentId) setPick({ id, over: storeCurrentId });
    pendingOpen.current?.();
    pendingOpen.current = afterNextPaint(() => {
      pendingOpen.current = null;
      openFromList(id, title, newTab);
    });
  }

  function openFromList(id: string, title: string, newTab: boolean) {
    // Navigate the active session tab before the route guard. From a web
    // or file tab this creates a session tab even if the route is unchanged.
    // A chat whose turn is still running keeps its tab: the clicked chat
    // opens beside it instead of replacing what the user is watching.
    const tabs = useCenterTabs.getState();
    const active = tabs.tabs.find((tab) => tab.id === tabs.activeId);
    const activeRunning = active?.kind === "session" && !!active.sessionId
      && !active.navigationRoute && !!useSessionStore.getState().runningTasks[active.sessionId];
    // A conversation this client holds draws now; any other is asked for
    // now, not once the route has committed.
    preloadSession(id);
    tabs.openSessionTab(id, title, { newTab: newTab || activeRunning });
    // Read at the click, not subscribed to: the list draws nothing from the
    // route, so a navigation elsewhere (Settings, another page) must not
    // render it again.
    if (id === useSessionStore.getState().currentSessionId && window.location.pathname === "/s/" + id) return;
    pushPath("/s/" + id);
  }

  const [confirm, setConfirm] = useState<{
    title: string;
    message: string;
    run: () => void;
  } | null>(null);

  // Activity's times are relative ("3m ago"): count on while it is shown.
  const now = useNow(activityMode ? MINUTES : null);

  /* ---- action senders (optimistic patch + WS) ------------------- */

  function askToDelete(message: string, run: () => void) {
    setConfirm({ title: t("sidebar.delete_chat"), message, run });
  }
  /** The selection, which ends as an action takes it. */
  function takeSelection(): string[] {
    setSelection(EMPTY_SELECTION);
    return selection.ids;
  }
  function patchSelection(fields: { archived?: boolean; group?: string }) {
    const ids = takeSelection();
    for (const id of ids) patchConv(id, fields);
    wsFire("batch_update_sessions", { session_ids: ids, ...fields });
  }
  const label = (id: string) => labelFor(conversationOf(id) ?? {}, t("sidebar.untitled"));

  const rowActions = useLatestFunctions<RowActions>({
    click(id, event) {
      if (event && (event.metaKey || event.ctrlKey || event.shiftKey)) {
        const order = runs.current.flatMap((rows) => rows.map((row) => row.id));
        setSelection(pickChat(order, selection, currentId, id, event.shiftKey ? "range" : "toggle"));
        return;
      }
      if (selection.ids.length) setSelection(EMPTY_SELECTION);
      switchTo(id, label(id));
    },
    openInNewTab: (id) => switchTo(id, label(id), true),
    rename(id, title) {
      const clean = title.trim();
      if (!clean) return;
      patchConv(id, { title: clean });
      wsSend({ action: "rename_session", session_id: id, title: clean });
    },
    autoRename: (id) => void autoRenameSession(id),
    togglePin: (id) => setFlags(id, { pinned: !conversationOf(id)?.pinned }),
    toggleArchive: (id) => setFlags(id, { archived: !conversationOf(id)?.archived }),
    moveToGroup: (id, group) => setFlags(id, { group }),
    moveToProject: (id, projectId) => void moveChat(id, projectId),
    copyLink(id) {
      const url = `${location.origin}/s/${encodeURIComponent(id)}`;
      void copyText(url).then(success => showToast(
        success ? t("sidebar.link_copied") : `${t("sidebar.link_copy_failed")} ${url}`,
      ));
    },
    exportAs: exportSession,
    remove(id) {
      const title = conversationOf(id)?.title || t("sidebar.untitled");
      askToDelete(
        locale === "zh" ? `确定要删除「${title}」吗？` : `Are you sure you want to delete "${title}"?`,
        () => deleteSessionAndRefocus(id));
    },
    moveSelectionToProject: (projectId) => void moveChats(takeSelection(), projectId),
    moveSelectionToGroup: (group) => patchSelection({ group }),
    archiveSelection: () => patchSelection({ archived: true }),
    removeSelection() {
      const { ids } = selection;
      askToDelete(
        locale === "zh" ? `确定要删除选中的 ${ids.length} 个会话吗？`
          : `Are you sure you want to delete ${ids.length} selected chats?`,
        () => {
          setSelection(EMPTY_SELECTION);
          wsFire("batch_delete_sessions", { session_ids: ids });
          for (const id of ids) forgetSessionAndRefocus(id);
        });
    },
    clearSelection: () => setSelection(EMPTY_SELECTION),
  });

  // Activity's "Mark all as read": the dots go at once, the server clears
  // the flags and tells every other window.
  function markAllRead() {
    const ids = [...unread];
    if (!ids.length) return;
    for (const id of ids) markSessionReadLocally(id);
    wsSend({ action: "mark_sessions_read", session_ids: ids });
  }

  function clearAll() {
    const { count } = conversationTotals(useSessionStore.getState().conversations);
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
        useSessionStore.getState().clearConversations();
        newSession();
      },
    });
  }

  /* ---- project-mode grouping (registry join) ---------------------- */

  // Any narrowing filter active → matched-only view: groups auto-expand
  // around their matches. (status "all" widens, so it doesn't count;
  // "archived" narrows.) Empty and archived-only projects are always hidden.
  const filtering =
    (!projectMode && view.status === "archived") ||
    view.source !== "all" ||
    view.lastActivity !== "all" ||
    (view.project !== "" && view.project !== "all");

  const pinnedIds = useMemo(() => pinnedProjectIds(view, defaultId ?? undefined), [view, defaultId]);
  const projectOrder: ProjectOrder = {
    order: view.projectOrder, sort: view.projectSort, pinned: pinnedIds,
    latest: (id) => { const row = latest.groups.get(id)?.rows[0]; return row ? row.updated_at || row.created_at || 0 : 0; },
  };
  /** The sections of project mode with the projects that have chats to show. */
  const projectSections = useMemo(() => {
    if (!projectMode) return [];
    const sectionOf = (id: string) => pinnedIds.includes(id) ? "__pinned__"
      : view.projectSectionNames.includes(view.projectSections[id]) ? view.projectSections[id] : "";
    const bySection = new Map<string, SidebarProject[]>(
      ["__pinned__", ...view.projectSectionNames, ""].map((section) => [section, []]));
    for (const project of orderProjects(projects, projectOrder)) {
      if (list.groups.has(project.id)) bySection.get(sectionOf(project.id))!.push(project);
    }
    return [...bySection].map(([section, members]) => ({
      section, members, key: section ? `project-section:${section}` : "__projects__",
    })).filter(({ section, members }) => section !== "__pinned__" || members.length > 0);
    // projectOrder is made of view, pinnedIds and latest.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectMode, projects, view, pinnedIds, list, latest]);

  function reorderProject(source: string, target: string, side: "before" | "after") {
    // Include hidden/empty projects so filtering cannot discard their position.
    const order = orderProjects(projects, { ...projectOrder, includeHidden: true }).map((project) => project.id);
    if (source === target || !order.includes(source) || !order.includes(target)) return;
    try {
      setRecentsView({ projectSort: "manual", projectOrder: moveProject(order, source, target, side),
        pinnedProjects: pinnedIds.includes(target) ? [...new Set([...view.pinnedProjects,source])] : view.pinnedProjects.filter(id=>id!==source),
        // Dropped among the pinned or out of them, the default project is pinned or not like any other.
        defaultUnpinned: source === defaultId ? !pinnedIds.includes(target) : view.defaultUnpinned,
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
  // What each row's menus list: no targets with a single project.
  const moveTargets = useMemo(() => projects.length > 1
    ? projects.filter((project) => !project.hidden).map(({ id, name }) => ({ id, name })) : undefined, [projects]);

  const projectActions = useLatestFunctions<ProjectActions>({
    toggle(id) {
      collapseProjects(new Set(collapsedProjects.has(id)
        ? [...collapsedProjects].filter((other) => other !== id) : [...collapsedProjects, id]));
    },
    open: (id) => router.push(`/projects?project=${encodeURIComponent(id)}`),
    // ＋ on a group header creates a distinct provisional chat and records
    // this project against that chat key until its chat_ack arrives. Never a
    // reused draft: that one may already belong to another project.
    newSession(id) {
      const draftId = onNewChat({ fresh: true });
      useSessionStore.getState().setPendingProject(draftId, id);
      // Same event the project picker fires — the topbar chip re-reads
      // the pending choice.
      window.dispatchEvent(new Event("project-changed"));
    },
    saved: (updated) => setProjects((items) => items.map((item) => item.id === updated.id ? { ...item, ...updated } : item)),
    move(id, direction) {
      const shown = projectSections.filter(({ key }) => !folds.folded(key)).flatMap(({ members }) => members);
      const target = shown[shown.findIndex((project) => project.id === id) + direction];
      if (!target) return;
      reorderProject(id, target.id, direction < 0 ? "before" : "after");
      // Crossing section parents remounts the header; retain keyboard focus.
      requestAnimationFrame(() => document.querySelector<HTMLElement>(`[data-project-id="${CSS.escape(id)}"] [aria-keyshortcuts]`)?.focus());
    },
    showMore(id, load) {
      setProjectLimits((prev) => ({ ...prev, [id]: (prev[id] ?? PROJECT_PREVIEW) + PROJECT_STEP }));
      if (load) requestMoreSessions({ projectId: id, limit: 50 });
    },
    showLess: (id) => setProjectLimits(({ [id]: _limit, ...others }) => others),
    headerProps,
  });

  // The date, state or single section of the other modes.
  const sections = useMemo(() => projectMode || activityMode ? [] : listSections(list, {
    groupBy: view.groupBy, sortDirection: view.sortDirection, today, locale,
    labels: {
      pinned: t("sidebar.pinned"), recents: t("sidebar.recents"), today: t("sidebar.today"),
      past7: t("sidebar.activity_7d"), working: t("sidebar.working"), completed: t("sidebar.completed"),
    },
  }), [projectMode, activityMode, list, view.groupBy, view.sortDirection, today, locale, t]);
  const days = useMemo(() => activityMode ? activitySections(list, {
    today, locale, labels: { today: t("sidebar.today"), yesterday: t("sidebar.yesterday") },
  }) : [], [activityMode, list, today, locale, t]);

  const byDate = !projectMode && !activityMode && view.groupBy === "none";
  const oldKey = (key: string | null | undefined) => byDate && key && isOldBucketKey(key) ? key : null;
  const folds = useSectionFolds(view, {
    anchorId,
    newestOld: oldKey(sections.find((section) => section.key !== "pinned")?.key),
    activeOld: oldKey(anchorId ? rowsView.groupOf(anchorId) : null),
  });

  const loadMoreRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = loadMoreRef.current;
    if (!el || !hasMoreSessions || loadingMoreSessions || activityMode) return;
    if (typeof IntersectionObserver === "undefined") return;
    const obs = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        requestMoreSessions();
      }
    }, { rootMargin: "200px" });
    obs.observe(el);
    return () => obs.disconnect();
  }, [hasMoreSessions, loadingMoreSessions, activityMode]);

  const groupedProjects = projectSections.flatMap(({ members }) => members);
  const collapseAllProjects = () => collapseProjects(new Set([...collapsedProjects, ...groupedProjects.map(({ id }) => id)]));
  const expandRecentProjects = () => {
    const cutoff = Date.now() / 1000 - 7 * 86400;
    const isRecent = (row: ConvSummary) => (row.updated_at || row.created_at || 0) >= cutoff;
    collapseProjects(new Set(groupedProjects.filter(({ id }) => !list.groups.get(id)!.rows.some(isRecent)).map(({ id }) => id)));
  };

  const isEmpty = list.size === 0;
  const windowed = list.size > WINDOW_MIN_ROWS;
  const rowWindow = useListWindow(windowed);
  // The rows as this render lays them out, for Shift-click runs.
  const laidOut: (readonly ConvSummary[])[] = [];
  const runs = useRef(laidOut);
  useEffect(() => { runs.current = laidOut; });
  let rowsAbove = 0;
  /** Notes a run of rows under the ones before it; returns how many those are. */
  const layOut = (rows: readonly ConvSummary[]): number => {
    laidOut.push(rows);
    rowsAbove += rows.length;
    return rowsAbove - rows.length;
  };

  const draggingId = draggingChat?.id;
  const keep = useMemo(() => [currentId, draggingId].filter((id): id is string => !!id), [currentId, draggingId]);
  const projectNames = useMemo(() => new Map(projects.map((project) => [project.id, project])), [projects]);
  // A row's drag props follow the chat being carried.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const dragProps = useMemo(() => projectMode ? rowProps : undefined, [projectMode, draggingChat, offsets]);
  const listState = useMemo<ListState>(() => ({
    view: rowsView, window: rowWindow, windowed, keep, currentId, selection, running, groups: groupNames, projects: moveTargets,
    projectOf: (id) => projectNames.get(projectOf(id) ?? ""), dragProps,
    activityAt: activityMode ? now / 1000 : null, actions: rowActions,
  }), [rowsView, rowWindow, windowed, keep, currentId, selection, running, groupNames, moveTargets, projectNames, projectOf,
    dragProps, activityMode, now, rowActions]);

  // The bell and filter ride together on the first header.
  const listActions = (
    <span className="flex items-center gap-[8px]">
      <ActivityBell />
      <RecentsFilter
        projects={projects}
        onCollapseAllProjects={projectMode ? collapseAllProjects : undefined}
        onExpandRecentProjects={projectMode ? expandRecentProjects : undefined}
        onArchiveOldChats={() => window.dispatchEvent(new Event("openprogram:archive-stale-dialog"))}
      />
    </span>
  );

  /** `above` is what is laid out over the project: its place in the list. */
  const above = { projects: 0, footers: 0, sections: 0 };
  const projectItem = (project: SidebarProject): ProjectGroupProps => {
    const { id } = project;
    const group = list.groups.get(id)!;
    const expanded = filtering || !collapsedProjects.has(id);
    const cap = projectLimits[id] ?? PROJECT_PREVIEW;
    const rows = filtering ? group.rows : shownRows(rowsView, group, cap, currentId);
    const unloaded = view.source === "all" && view.lastActivity === "all"
      ? Math.max(0, (project.unarchived_session_count ?? 0) - group.rows.length) : 0;
    const hidden = group.rows.length - rows.length;
    const canFold = cap > PROJECT_PREVIEW;
    const footer = !filtering && (hidden + unloaded > 0 || canFold);
    const place = `${above.sections}.${above.projects}.${above.footers}.${rowsAbove}`;
    const start = expanded ? layOut(rows) : rowsAbove;
    above.projects += 1;
    if (expanded && footer) above.footers += 1;
    return {
      project, rows, start, place, expanded, hidden, unloaded, canFold, footer, actions: projectActions,
      offset: projectOffset(id), headerOffset: headerOffset(id), dragging: draggingProject?.id === id,
      dropGrow: dropProject === id ? dropGrow : null,
    };
  };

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
          <ActivityMenu unread={unread.size} onMarkAllRead={markAllRead} />
        </span>}
      />
      {isEmpty && !listed ? <ListSkeleton /> : isEmpty ? (
        <div className="px-[8px] py-[6px] text-fs-xs text-text-muted">
          {text("Nothing needs you", "没有要处理的对话")}
        </div>
      ) : days.map((day) => {
        const key = "activity:" + day.key;
        const folded = folds.folded(key);
        return (
          <div key={key} className="group/sec flex flex-col [&>*+*+*]:mt-px">
            <SectionHeader
              name={day.label}
              collapsible
              collapsed={folded}
              onToggle={() => folds.toggle(key)}
            />
            <MotionDrawer open={!folded} slidePx={6} scaleFrom={0.99}>
              <RowRun rows={day.rows} start={layOut(day.rows)} />
            </MotionDrawer>
          </div>
        );
      })}
    </>
  ) : projectMode ? (
    <>
      {projectSections.map(({ section, key, members }) => {
        const folded = folds.folded(key);
        const name = section === "__pinned__" ? text("Pinned", "置顶") : section || text("Projects", "项目");
        const unsorted = projectsLoaded && projects.length === 0 && section === "";
        const loose = unsorted ? list.groups.get("")?.rows ?? NO_ROWS : NO_ROWS;
        above.sections += 1;
        return (
          // Rows sit 1px apart; the header keeps its own 6px to the first
          // row (section-header.tsx), so no 1px is added after it.
          <section key={key} aria-label={name} className="group/sec flex flex-col [&>*+*+*]:mt-px">
            <ProjectSectionHeading
              section={section}
              collapsed={folded}
              onToggle={() => folds.toggle(key)}
              actions={section === "" ? listActions : undefined}
            />
            {folded ? null : unsorted ? <RowRun rows={loose} start={layOut(loose)} />
              : members.length ? <ProjectRun items={members.map(projectItem)} /> : null}
            {!folded && section === "" && filtering && projects.length > 0 && groupedProjects.length === 0 ? (
              <div className="px-[16px] py-[10px] text-fs-xs text-text-muted">
                {text("No matches", "没有匹配的会话")}
              </div>
            ) : null}
          </section>
        );
      })}
    </>
  ) : isEmpty && !listed ? (
    // Still loading: the actions where they will be, placeholder rows
    // where the conversations will be.
    <>
      <div className="flex h-[24px] items-center justify-end px-[8px]">
        {listActions}
      </div>
      <ListSkeleton />
    </>
  ) : isEmpty ? (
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
  ) : sections.map((section, i) => {
    const folded = folds.folded(section.key);
    const rows = byDate || filtering ? section.rows : firstRows(section.rows, flatLimit);
    const remaining = section.rows.length - rows.length;
    return (
      // group/sec → hovering anywhere in the section reveals its
      // collapse chevron (hidden otherwise). Rows sit 1px apart; the
      // header keeps its own 6px to the first row.
      <div key={section.key} data-section-key={section.key} className="group/sec flex flex-col [&>*+*+*]:mt-px">
        <SectionHeader
          name={isOldBucketKey(section.key) || (folded && i > 0) ? (
            <>
              {section.label}
              <span className="ml-1.5 text-fs-xs text-text-muted">{section.rows.length}</span>
            </>
          ) : section.label}
          collapsible
          collapsed={folded}
          onToggle={() => folds.toggle(section.key)}
          // The list's actions ride on the FIRST section header's right
          // (Claude layout — no separate "Recents" bar).
          actions={i === 0 ? listActions : undefined}
        />
        <MotionDrawer open={!folded} slidePx={6} scaleFrom={0.99}>
          <RowRun rows={rows} start={layOut(rows)}>
            {remaining > 0 ? (
              <button
                type="button"
                onClick={() => setFlatLimit((n) => n + FLAT_STEP)}
                className="px-[16px] py-[4px] text-left text-fs-xs text-text-muted hover:text-text-primary transition-colors cursor-pointer"
              >
                {text(`Show ${remaining} more…`, `显示其余 ${remaining} 个…`)}
              </button>
            ) : null}
          </RowRun>
        </MotionDrawer>
      </div>
    );
  });

  return (
    <>
      {!activityMode && totalActive >= ARCHIVE_HINT_THRESHOLD && !archiveHintDismissed ? (
        <div
          data-archive-nudge="true"
          className="mb-[6px] flex items-center gap-[6px] rounded-lg border border-border/70 bg-bg-tertiary/60 px-[8px] py-[4px] text-fs-xs text-text-secondary"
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
      <div ref={rowWindow.scopeRef} className="contents">
        <ListContext.Provider value={listState}>{body}</ListContext.Provider>
      </div>

      {!activityMode && !(projectMode && !projectsLoaded) && hasMoreSessions ? (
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
      {/* Hide Clear all when every project list is folded or projects are still loading. */}
      {!activityMode && !(projectMode && !projectsLoaded) && !isEmpty && !(projectMode && projectSections.every(({ key }) => folds.folded(key))) ? (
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
