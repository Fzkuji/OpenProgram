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
import { LayoutGroup } from "framer-motion";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { copyText } from "@/lib/clipboard";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { pushPath } from "@/lib/nav/shallow-nav";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { MINUTES, useNow } from "@/lib/clock/use-now";
import { useSessionStore } from "@/lib/session-store";
import type { ConvSummary } from "@/lib/session-store";
import { conversationTotals, needsAttention } from "@/lib/session-store/conversation-views";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { preloadSession } from "@/lib/tabs/navigation/preload-session";
import { deleteSessionAndRefocus, forgetSessionAndRefocus } from "@/lib/tabs/navigation/open-session";
import { useTranslation } from "@/lib/i18n";
import { pinnedProjectIds, useRecentsView, setRecentsView } from "@/lib/prefs/recents-view";
import { autoRenameSession } from "@/lib/chat/session-auto-rename";
import { wsFire, wsRequest } from "@/lib/net/ws/ws-request";
import { isProjectRegistryId, moveProject, orderProjects, type ProjectOrder } from "@/lib/projects/project-groups";
import { duplicateNamePrefixes } from "@/lib/projects/duplicate-names";
import { machineSections } from "@/lib/projects/machine-sections";
import { steadyRecency } from "@/lib/projects/steady-recency";
import { LOCAL_ID, machineOnline, useMachines } from "@/lib/machines/store";
import { EMPTY_SELECTION, pickChat, type ChatSelection } from "@/lib/sidebar/chat-selection";
import { runtimeState } from "@/lib/runtime-bridge/state";
import { markSessionReadLocally, requestMoreSessions } from "@/lib/runtime-bridge/session/chat-handlers";
import { onStartupReady } from "@/lib/net/startup-ready";
import { useRunningConversations } from "@/lib/chat/run/running-conversations";
import { useLatestFunctions } from "@/lib/use-latest-functions";
import { freshResults, machineAway } from "../use-machine-load";
import { useListColumns } from "../use-wide-list";
import { SQUARES_PREVIEW } from "./project-squares";
import { keepProjectColumns, projectColumns } from "./project-columns";
import { groupCounts, groupState } from "./state-dot";
import { useCurrentSessionId } from "../use-window-globals";
import { ProjectSectionHeading } from "../projects/project-menu";
import { MovesOn } from "../moves";
import styles from "../sidebar.module.css";
import { ActivityMenu } from "./activity-header";
import { ArchiveStaleDialog } from "./archive-stale-dialog";
import { wsSend, labelFor } from "./helpers";
import { ListContext, type ListState, type RowActions } from "./list-context";
import { ListSkeleton } from "./list-skeleton";
import { clearFilters, ListToolbar } from "./list-toolbar";
import { PinnedHeading } from "./group-heading";
import { MachineSectionHeader } from "./machine-heading";
import { useListWindow, WINDOW_MIN_ROWS } from "./list-window";
import { PROJECT_PREVIEW, PROJECT_STEP, ProjectRun, shownRows, type ProjectActions, type ProjectGroupProps, type SidebarProject } from "./project-group";
import { RecentsFilter } from "./recents-filter";
import { RowRun } from "./row-run";
import { SectionHeader } from "./section-header";
import {
  firstRows,
  isPinnedProjectKey,
  listSections,
  PINNED_CHATS,
  pinnedProjectKey,
  placedAt,
  projectIdFromGroupKey,
} from "./sections";
import { useChatDrag } from "./use-chat-drag";
import { useConversationList } from "./use-conversation-list";
import { useProjectDrag } from "./use-project-drag";
import { isOldBucketKey, useSectionFolds } from "./use-section-folds";
import { useSidebarProjects } from "./use-sidebar-projects";

const FLAT_STEP = 50;
/** Up to so many chats are all read once the app has started; of more, the older ones as the list's end is reached. */
const READ_ALL = 2000;
const placedRecency = steadyRecency();
/** Rows of a run whose order is watched: past them nothing is in view when it changes. */
const SHAPE_ROWS = 300;
/** Chats a project's card shows at first: five, so cards stay of a height. */
const PROJECT_CARD_PREVIEW = 5;
/** And while a filter is on, where every one of them is a match. */
const CARD_MATCHES = 30;
const NO_ROWS: readonly ConvSummary[] = [];

interface SectionMember {
  project: SidebarProject;
  /** Group key in `list.groups` (`project.id` or `pinnedProjectKey(project.id)`). */
  groupKey: string;
}

interface ProjectSection {
  section: string;
  key: string;
  members: SectionMember[];
  /** The section is this computer's. */
  machine?: string;
  /** There is nothing to tell apart: no heading, nothing to fold. */
  plain?: boolean;
  /** In the Pinned list, the pinned computers: whole sections of their own. */
  lanes?: ProjectSection[];
}

/** The sections top to bottom, the pinned computers where they stand. */
const inOrder = (sections: readonly ProjectSection[]): ProjectSection[] =>
  sections.flatMap((each) => [each, ...(each.lanes ?? [])]);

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
  const {
    projects, setProjects, projectsLoaded, refreshProjects, collapsed: collapsedProjects, collapse: collapseProjects,
  } = useSidebarProjects(view.groupBy === "project");
  const {
    list, view: rowsView, latest, projectMode, projectOf, owners, defaultId, today,
  } = useConversationList(view, projects);
  const running = useRunningConversations();
  const columns = useListColumns();
  const wide = columns > 0;
  // Until the server's list has come, an empty list is loading, not empty.
  const listed = useSessionStore((s) => s.sessionsListed);
  const totalConversations = useSessionStore((s) => conversationTotals(s.conversations).count);
  const archivedCount = useSessionStore((s) => s.archivedCount);
  const groupNames = useSessionStore((s) => conversationTotals(s.conversations).groups);
  const storeCurrentId = useCurrentSessionId();
  // The row a click picked is lit in the click's own frame. The conversation
  // becomes current a frame later when this client holds it, else once its
  // route commits. `over` is what may still be current until then: the chat
  // before it and any picked since, so quick clicks never light an earlier one again.
  const [pick, setPick] = useState<{ id: string; over: readonly (string | null)[] } | null>(null);
  const waiting = pick !== null && pick.id !== storeCurrentId && pick.over.includes(storeCurrentId);
  // Arrived, or gone elsewhere: going back to the chat before it must not light it again.
  if (pick && !waiting) setPick(null);
  const currentId = waiting ? pick.id : storeCurrentId;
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

  const { draggingProject, projectOffset, projectOffsetX, projectDropSide, headerProps } = useProjectDrag(projectMode, reorderProject);
  const { draggingChat, dropProject, dropGrow, offsets, rowProps, headerOffset } = useChatDrag(projectMode, view.sort === "recency",
    (sessionId, projectId, prevId, nextId) => void dropChat(sessionId, projectId, prevId, nextId));

  // Auto-expand the group that owns the ACTIVE session — once per
  // session switch (the ref guard), so the user can still collapse it
  // manually afterwards without a projects refetch re-expanding it.
  const autoExpandedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!projectMode || !currentId || autoExpandedFor.current === currentId) return;
    const owner = rowsView.groupOf(currentId) ?? owners.get(currentId);
    if (!owner) return; // registry not loaded yet — retry on next answer
    autoExpandedFor.current = currentId;
    if (!collapsedProjects.has(owner)) return;
    collapseProjects(new Set([...collapsedProjects].filter((id) => id !== owner)));
  }, [projectMode, currentId, rowsView, owners, collapsedProjects, collapseProjects]);

  const [archiveStaleOpen, setArchiveStaleOpen] = useState(false);
  useEffect(() => {
    const onOpen = () => setArchiveStaleOpen(true);
    window.addEventListener("openprogram:archive-stale-dialog", onOpen);
    return () => window.removeEventListener("openprogram:archive-stale-dialog", onOpen);
  }, []);
  // Ephemeral per-project row expansion (in-memory only so reload returns tidy).
  const [projectLimits, setProjectLimits] = useState<Record<string, number>>({});
  const [flatLimit, setFlatLimit] = useState(FLAT_STEP);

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
    if (id !== currentId) setPick({ id, over: [...(waiting ? [...pick.over, pick.id] : [storeCurrentId])].filter((over) => over !== id) });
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

  // By state the rows have a second line: project, computer and how long
  // ago ("3m ago"), which counts on while it is shown.
  const twoLines = view.groupBy === "state";
  const now = useNow(twoLines ? MINUTES : null);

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

  // The unread chats' "Mark all as read": the dots go at once, the server clears
  // the flags and tells every other window.
  function markAllRead() {
    const ids = freshResults();
    if (!ids.length) return;
    for (const id of ids) markSessionReadLocally(id);
    wsSend({ action: "mark_sessions_read", session_ids: ids });
  }

  /* ---- project-mode grouping (registry join) ---------------------- */

  // Any narrowing filter active → matched-only view: groups auto-expand
  // around their matches. (status "all" widens, so it doesn't count;
  // "archived" narrows.) Empty and archived-only projects are always hidden.
  const projectFilterMissing =
    projectsLoaded
    && projects.length > 0
    && view.project !== ""
    && view.project !== "all"
    && !projects.some((p) => p.id === view.project || p.name === view.project);
  useEffect(() => {
    if (!projectFilterMissing) return;
    const hasLegacyMatch = !isProjectRegistryId(view.project)
      && Object.values(useSessionStore.getState().conversations).some((c) => c.project === view.project);
    if (!hasLegacyMatch) {
      setRecentsView({ project: "all" });
    }
  }, [projectFilterMissing, view.project]);

  const narrowed =
    (!projectMode && view.status === "archived") ||
    view.source !== "all" ||
    view.lastActivity !== "all" ||
    (view.project !== "" && view.project !== "all" && !(projectFilterMissing && isProjectRegistryId(view.project)));
  const filtering = narrowed || view.show !== "all";
  /** What the list is asked for, as a name: each has cards of its own in its columns. */
  const filter = filtering ? [view.show, view.source, view.lastActivity, view.project].join() : "";

  const squares = wide && projectMode && view.density === "squares";
  /** Chats a project shows before "Show more". */
  const firstCap = squares ? SQUARES_PREVIEW : filtering ? (wide ? CARD_MATCHES : Infinity)
    : wide ? PROJECT_CARD_PREVIEW : PROJECT_PREVIEW;

  const pinnedIds = useMemo(() => pinnedProjectIds(view, defaultId ?? undefined), [view, defaultId]);
  const wholePinnedIds = useMemo(() => {
    const ids = new Set(pinnedIds);
    if (view.pinnedMachines.length) {
      const machines = new Set(view.pinnedMachines);
      for (const project of projects) {
        if (machines.has(project.machine_id ?? LOCAL_ID)) ids.add(project.id);
      }
    }
    return ids;
  }, [pinnedIds, view.pinnedMachines, projects]);
  const projectOrder: ProjectOrder = {
    order: view.projectOrder, sort: view.projectSort, pinned: pinnedIds,
    latest: (id) => { const row = latest.groups.get(id)?.rows[0]; return placedRecency(id, row ? row.updated_at || row.created_at || 0 : 0); },
  };
  // Just the ids, in Settings' order: a machine's connection changing does not rebuild the sections.
  const machineOrder = useMachines((s) => s.items.map((machine) => machine.id).join("\n"));
  /** The sections of project mode with the projects that have chats to show.
   *  The projects stand by computer, also while there is only this one; alone
   *  in the list its section has no heading. Pinned projects and the user's
   *  named sections stay as they are, and a project there names its own computer.
   *  What is pinned is one group at every width: chats, then projects, then
   *  computers, each whole and in no other place. */
  const projectSections = useMemo((): ProjectSection[] => {
    if (!projectMode) return [];
    const sectionOf = (id: string) => pinnedIds.includes(id) ? "__pinned__"
      : view.projectSectionNames.includes(view.projectSections[id]) ? view.projectSections[id] : "";
    const bySection = new Map<string, SidebarProject[]>(
      ["__pinned__", ...view.projectSectionNames, ""].map((section) => [section, []]));
    const pinnedMembers: SectionMember[] = [];
    for (const project of orderProjects(projects, projectOrder)) {
      const partialKey = pinnedProjectKey(project.id);
      if (list.groups.has(partialKey)) {
        pinnedMembers.push({ project, groupKey: partialKey });
      }
      if (list.groups.has(project.id)) {
        const sec = sectionOf(project.id);
        if (sec === "__pinned__") pinnedMembers.push({ project, groupKey: project.id });
        else bySection.get(sec)!.push(project);
      }
    }
    const sections = [...bySection].flatMap(([section, members]): ProjectSection[] => {
      if (section === "__pinned__") return [{ section, members: pinnedMembers, key: `project-section:${section}` }];
      const byMachine = section === "" ? machineSections(members, machineOrder.split("\n"),
        projects.filter((project) => !project.hidden && (project.unarchived_session_count ?? 0) > 0)) : null;
      if (byMachine?.length) {
        return byMachine.map(({ machine, members: run }) => ({
          section, members: run.map((project) => ({ project, groupKey: project.id })), machine, key: `project-machine:${machine}`,
        }));
      }
      const wrapped = members.map((project) => ({ project, groupKey: project.id }));
      // `byMachine`, and nobody in it: they are all pinned, or a filter leaves none.
      return [section ? { section, members: wrapped, key: `project-section:${section}` }
        : { section, members: wrapped, machine: LOCAL_ID, key: `project-machine:${LOCAL_ID}`, plain: true }];
    });
    const pinnedLane = ({ machine }: ProjectSection) => !!machine && view.pinnedMachines.includes(machine);
    const lanes = sections.filter(pinnedLane);
    const pinned = lanes.length > 0 || list.groups.has(PINNED_CHATS) || pinnedMembers.length > 0;
    const shown = sections.filter((each) => !pinnedLane(each))
      .map((each) => each.section === "__pinned__" ? { ...each, lanes } : each)
      // Nothing pinned, no such group; everything pinned, nothing under it.
      .filter(({ section, plain, members }) => section === "__pinned__" ? pinned : !(plain && pinned && !members.length && projects.length));
    return shown.length === 1 ? shown : shown.map((each) => ({ ...each, plain: false }));
    // projectOrder is made of view, pinnedIds and latest.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectMode, projects, view, pinnedIds, list, latest, machineOrder]);

  function reorderProject(sourceKey: string, targetKey: string, side: "before" | "after") {
    const source = projectIdFromGroupKey(sourceKey);
    const target = projectIdFromGroupKey(targetKey);
    const partialSource = isPinnedProjectKey(sourceKey);
    // Include hidden/empty projects so filtering cannot discard their position.
    const order = orderProjects(projects, { ...projectOrder, includeHidden: true }).map((project) => project.id);
    if (source === target || !order.includes(source) || !order.includes(target)) return;
    try {
      const targetPinned = pinnedIds.includes(target) || isPinnedProjectKey(targetKey);
      setRecentsView({ projectSort: "manual", projectOrder: moveProject(order, source, target, side),
        ...(partialSource ? {} : {
          pinnedProjects: targetPinned ? [...new Set([...view.pinnedProjects, source])] : view.pinnedProjects.filter(id => id !== source),
          // Dropped among the pinned or out of them, the default project is pinned or not like any other.
          defaultUnpinned: source === defaultId ? !targetPinned : view.defaultUnpinned,
          projectSections: targetPinned ? view.projectSections : { ...view.projectSections, [source]: view.projectSections[target] || "" },
        }),
      });
      projectColumns().stand(sourceKey, targetKey);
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
  // A dropped chat: into the other project first, then pin/unpin if moved across
  // a partially pinned project card boundary, then at the place it was let go.
  async function dropChat(sessionId: string, targetGroupKey: string, prevId: string | null, nextId: string | null) {
    const projectId = projectIdFromGroupKey(targetGroupKey);
    const intoPartialPinned = isPinnedProjectKey(targetGroupKey);
    if (projectId !== projectOf(sessionId) && !(await moveChat(sessionId, projectId))) return;
    const isPinned = !!conversationOf(sessionId)?.pinned;
    if (intoPartialPinned && !isPinned) setFlags(sessionId, { pinned: true });
    else if (!intoPartialPinned && isPinned && !wholePinnedIds.has(projectId)) setFlags(sessionId, { pinned: false });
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
    move(key, direction) {
      const shown = inOrder(projectSections).filter((each) => !folds.folded(each.key)).flatMap(({ members }) => members.map(({ groupKey }) => groupKey));
      const target = wide ? projectColumns().beside(key, direction) : shown[shown.indexOf(key) + direction];
      if (!target) return;
      reorderProject(key, target, direction < 0 ? "before" : "after");
      // Crossing section parents remounts the header; retain keyboard focus.
      requestAnimationFrame(() => document.querySelector<HTMLElement>(`[data-project-id="${CSS.escape(key)}"] [aria-keyshortcuts]`)?.focus());
    },
    showMore(key, load) {
      setProjectLimits((prev) => ({ ...prev, [key]: Math.max(prev[key] ?? 0, firstCap) + (squares ? SQUARES_PREVIEW : PROJECT_STEP) }));
      if (load && !isPinnedProjectKey(key)) requestMoreSessions({ projectId: projectIdFromGroupKey(key), limit: 50 });
    },
    showLess: (key) => setProjectLimits(({ [key]: _limit, ...others }) => others),
    headerProps,
  });

  // The date, state or single section of the other modes.
  const sections = useMemo(() => projectMode ? [] : listSections(list, {
    groupBy: view.groupBy, sortDirection: view.sortDirection, today, locale,
    labels: {
      pinned: t("sidebar.pinned"), recents: t("sidebar.recents"), today: t("sidebar.today"),
      past7: t("sidebar.activity_7d"), working: t("sidebar.working"), completed: t("sidebar.completed"),
      waiting: text("Waiting for you", "等你确认"), failed: t("sidebar.failed"),
    },
  }), [projectMode, list, view.groupBy, view.sortDirection, today, locale, t, text]);

  const byDate = !projectMode && view.groupBy === "none";
  const oldKey = (key: string | null | undefined) => byDate && key && isOldBucketKey(key) ? key : null;
  // A computer that cannot be reached starts folded. One that was reached
  // since the list opened stays as it is when its connection drops.
  const away = useMachines((s) => s.loaded ? s.items.filter(machineAway).map(({ id }) => id).join("\n") : "");
  const online = useMachines((s) => s.items.filter(machineOnline).map(({ id }) => id).join("\n"));
  const reached = useRef(new Set<string>());
  useEffect(() => { for (const id of online.split("\n")) reached.current.add(id); }, [online]);
  const folds = useSectionFolds(view, {
    startsFolded: (key) => {
      const id = key.startsWith("project-machine:") ? key.slice("project-machine:".length) : "";
      return !!id && !filtering && !reached.current.has(id) && away.split("\n").includes(id);
    },
    anchorId,
    newestOld: oldKey(sections.find((section) => section.key !== "pinned")?.key),
    activeOld: oldKey(anchorId ? rowsView.groupOf(anchorId) : null),
  });

  const loadMoreRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = loadMoreRef.current;
    if (!el || !hasMoreSessions || loadingMoreSessions) return;
    if (typeof IntersectionObserver === "undefined") return;
    const obs = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        requestMoreSessions();
      }
    }, { rootMargin: "200px" });
    obs.observe(el);
    return () => obs.disconnect();
  }, [hasMoreSessions, loadingMoreSessions]);

  // Read as the list's end was reached, the older chats changed the cards that
  // were being scrolled past: all of them are read ahead of that.
  // Once per connection: an answer that still has more is not asked for again.
  const readAhead = useRef(false);
  useEffect(() => {
    if (!socketOpen) { readAhead.current = false; return; }
    if (readAhead.current || !projectMode || !listed || !hasMoreSessions || loadingMoreSessions || totalActive > READ_ALL) return;
    return onStartupReady(() => { readAhead.current = requestMoreSessions({ limit: READ_ALL }) !== false; });
  }, [projectMode, listed, socketOpen, hasMoreSessions, loadingMoreSessions, totalActive]);
  useEffect(keepProjectColumns);

  const groupedProjects = inOrder(projectSections).flatMap(({ members }) => members);
  const collapseAllProjects = () => collapseProjects(new Set([...collapsedProjects, ...groupedProjects.map(({ groupKey }) => groupKey)]));
  const expandRecentProjects = () => {
    const cutoff = Date.now() / 1000 - 7 * 86400;
    const isRecent = (row: ConvSummary) => (row.updated_at || row.created_at || 0) >= cutoff;
    collapseProjects(new Set(groupedProjects.filter(({ groupKey }) => !list.groups.get(groupKey)!.rows.some(isRecent)).map(({ groupKey }) => groupKey)));
  };

  const isEmpty = list.size === 0;
  // Dragged wide, the list lays projects out in columns (project-group.tsx),
  // which the window cannot measure: it stands for undrawn rows by one stack's
  // height. A project shows only its first chats there, so the whole list is in the page.
  const windowed = list.size > WINDOW_MIN_ROWS && !(wide && projectMode);
  const rowWindow = useListWindow(windowed);
  // The rows as this render lays them out, for Shift-click runs.
  const laidOut: (readonly ConvSummary[])[] = [];
  const runs = useRef(laidOut);
  useEffect(() => { runs.current = laidOut; });
  let rowsAbove = 0;
  /** What stands where in the list, top to bottom, as this render lays it
   *  out: when it changes, what stays moves to its new place (moves.tsx). */
  const shape: string[] = [];
  /** Notes a run of rows under the ones before it; returns how many those are. */
  const layOut = (rows: readonly ConvSummary[]): number => {
    laidOut.push(rows);
    for (const row of rows.slice(0, SHAPE_ROWS)) shape.push(row.id);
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
    activityAt: twoLines ? now / 1000 : null, rowMachines: !projectMode, actions: rowActions,
  }), [rowsView, rowWindow, windowed, keep, currentId, selection, running, groupNames, moveTargets, projectNames, projectOf,
    dragProps, twoLines, projectMode, now, rowActions]);

  const pinnedChats = projectMode ? list.groups.get(PINNED_CHATS)?.rows ?? NO_ROWS : NO_ROWS;
  /** The chats the server counts in a project, without the ones shown in its partial pinned card (or fallback loose list). */
  const countedIn = (project: SidebarProject) => {
    const partial = list.groups.get(pinnedProjectKey(project.id))?.rows.length ?? 0;
    const looseCount = pinnedChats.filter(({ id }) => projectOf(id) === project.id).length;
    return Math.max(0, (project.unarchived_session_count ?? 0) - partial - looseCount);
  };
  const chatsOf = ({ project, groupKey }: SectionMember) => {
    const rows = list.groups.get(groupKey)?.rows.length ?? 0;
    if (isPinnedProjectKey(groupKey)) return rows;
    return filtering ? rows : Math.max(rows, countedIn(project));
  };
  /** Projects none of whose chats are loaded yet: not drawn, but counted with their computer. */
  const unlisted = projects.filter((project) => !list.groups.has(project.id) && !view.projectSections[project.id] && !pinnedIds.includes(project.id) && countedIn(project) > 0);

  /** By computer: under its own heading a name is unclear only beside its like there. */
  const sameNamed = new Map((machineSections(projects, machineOrder.split("\n")) ?? [{ members: projects }])
    .flatMap(({ members }) => [...duplicateNamePrefixes(members)]));
  const projectItem = (project: SidebarProject, underMachine: boolean, groupKey = project.id): ProjectGroupProps => {
    const { id } = project;
    const partialPinned = isPinnedProjectKey(groupKey);
    const group = list.groups.get(groupKey)!;
    const expanded = filtering || !collapsedProjects.has(groupKey);
    const cap = Math.max(projectLimits[groupKey] ?? 0, firstCap);
    const rows = filtering || squares ? firstRows(group.rows, cap) : shownRows(rowsView, group, cap, currentId);
    const unloaded = !filtering && !partialPinned
      ? Math.max(0, countedIn(project) - group.rows.length) : 0;
    const hidden = group.rows.length - rows.length;
    const canFold = cap > firstCap && group.rows.length > firstCap;
    const pending = squares && hasMoreSessions && !partialPinned ? Math.min(unloaded, cap - rows.length) : 0;
    const footer = hidden + unloaded - pending > 0 || canFold;
    shape.push(`${groupKey}:${expanded}:${footer}:${pending}`);
    const start = expanded ? layOut(rows) : rowsAbove;
    const { running: runningCount, attention } = groupCounts(group.marked, running);
    return {
      project, groupKey, parent: sameNamed.get(id), rows, start, expanded, hidden, unloaded, pending, canFold, footer, underMachine, actions: projectActions,
      state: groupState(group.marked, running), running: runningCount, attention, squares,
      wide, skip: wide && !squares && !draggingProject && !draggingChat,
      offset: projectOffset(groupKey), offsetX: projectOffsetX(groupKey), dropSide: projectDropSide(groupKey), headerOffset: headerOffset(groupKey), dragging: draggingProject?.id === groupKey,
      dropGrow: dropProject === groupKey ? dropGrow : null,
    };
  };

  /** What stands in for the rows when there are none: why, and the way out. */
  const nothing = (why: string) => (
    <div className="flex flex-wrap items-center gap-x-[8px] px-[8px] py-[10px] text-fs-sm text-text-muted" data-list-empty="" data-flip="empty">
      <span>{why}</span>
      {filtering ? (
        <button type="button" onClick={clearFilters} className="cursor-pointer text-text-secondary underline-offset-2 hover:text-text-primary hover:underline">
          {text("Show all", "显示全部")}
        </button>
      ) : null}
    </div>
  );
  /** The chats of a section, loaded or not. */
  const countOf = ({ machine, members }: ProjectSection) => members.reduce((sum, member) => sum + chatsOf(member), 0)
    + (filtering || !machine ? 0 : unlisted.filter((project) => (project.machine_id ?? LOCAL_ID) === machine)
      .reduce((sum, project) => sum + chatsOf({ project, groupKey: project.id }), 0));
  /** What goes on among the pinned things, as a computer's heading tells it of its own (use-machine-load.ts). */
  const pinnedLoad = (section: ProjectSection) => {
    const marked = [list.groups.get(PINNED_CHATS), ...inOrder([section]).flatMap(({ members }) => members.map(({ groupKey }) => list.groups.get(groupKey)))]
      .flatMap((group) => group?.marked ?? []);
    return {
      attention: marked.filter(needsAttention).length,
      running: marked.filter((row) => running.has(row.id) && row.status !== "needs_input").length,
    };
  };

  /** One section of project mode: the pinned things, a computer, one of the user's.
   *  The first two are one kind of group, `lane`. A pinned computer stands `inside` the pinned things' frame. */
  const sectionBody = (each: ProjectSection, inside: boolean): React.ReactNode => {
    const { section, key, members, machine, lanes, plain } = each;
    const folded = !plain && folds.folded(key);
    const lane = machine && !plain ? machine : lanes ? "pinned" : null;
    const flip = machine ? `machine:${machine}` : lanes ? "section:pinned" : `section:${key}`;
    const name = machine === LOCAL_ID ? text("This computer", "这台电脑") : machine ?? (lanes ? text("Pinned", "置顶") : section);
    const unsorted = projectsLoaded && projects.length === 0 && section === "";
    const loose = unsorted ? list.groups.get("")?.rows ?? NO_ROWS : NO_ROWS;
    shape.push(`${key}:${folded}:${inside}`);
    return (
      // Rows sit 1px apart; the header keeps its own 6px to the first
      // row (section-header.tsx), so no 1px is added after it.
      // A group is a lane of its own, wide a framed one, with the same room
      // on every side folded and open (sidebar.module.css .lane).
      <section key={key} aria-label={name} data-machine-lane={machine} data-open={lane && !folded ? "" : undefined}
        data-cards={wide && !lane && !folded && members.length ? "" : undefined}
        data-flip={flip}
        className={"group/sec relative flex flex-col [&>*+*+*]:mt-px"
          + (lane ? " " + styles.lane + " mt-px" : "")}>
        {plain ? null : machine ? <MachineSectionHeader machineId={machine} count={countOf(each)} collapsed={folded} onToggle={() => folds.toggle(key)} />
          : lanes ? <PinnedHeading {...pinnedLoad(each)} count={pinnedChats.length + inOrder([each]).reduce((sum, one) => sum + countOf(one), 0)}
              collapsed={folded} onToggle={() => folds.toggle(key)} />
            : <ProjectSectionHeading section={section} collapsed={folded} onToggle={() => folds.toggle(key)} />}
        {wide && lane && !inside ? <span aria-hidden="true" className={styles.frameBox + " !mt-0"}><i data-flip={`frame:${lane}`} data-flip-size="" className={styles.frame} /></span> : null}
        {folded || (!unsorted && !members.length && !lanes) ? null : (
          <div data-flip={`in:${key}`} data-flip-wipe="">
            {unsorted ? <RowRun rows={loose} start={layOut(loose)} />
              : members.length || (lanes && pinnedChats.length) ? (
                <ProjectRun name={key} filter={filter} chats={lanes && pinnedChats.length ? { rows: pinnedChats, start: layOut(pinnedChats) } : undefined}
                  items={members.map(({ project, groupKey }) => (
                    isPinnedProjectKey(groupKey) ? projectItem(project, !!machine, groupKey) : projectItem(project, !!machine)
                  ))} />
              ) : null}
            {lanes?.map((one) => sectionBody(one, true))}
          </div>
        )}
        {!folded && section === "" && !pinnedChats.length && (projects.length > 0 || isEmpty) && groupedProjects.length === 0
          ? (filtering ? nothing(text("No matches", "没有匹配的会话")) : listed ? nothing(t("sidebar.no_conversations")) : <ListSkeleton />)
          : null}
      </section>
    );
  };

  const body = projectMode ? (
    <>
      {projectSections.map((each) => sectionBody(each, false))}
    </>
  ) : isEmpty && (!listed || (view.status === "archived" && (loadingMoreSessions || (!archivedLoaded && socketOpen)))) ? <ListSkeleton />
    : isEmpty ? nothing(filtering || totalConversations > 0 || totalActive > 0 || archivedCount > 0
      ? text("No matches", "没有匹配的会话")
      : t("sidebar.no_conversations"))
    : sections.map((section) => {
    const folded = folds.folded(section.key);
    shape.push(`${section.key}:${folded}`);
    const rows = byDate || filtering ? section.rows : firstRows(section.rows, flatLimit);
    const remaining = section.rows.length - rows.length;
    return (
      // group/sec → hovering anywhere in the section reveals its
      // collapse chevron (hidden otherwise). Rows sit 1px apart; the
      // header keeps its own 6px to the first row.
      <div key={section.key} data-section-key={section.key} data-flip={`section:${section.key}`} className="group/sec flex flex-col [&>*+*+*]:mt-px">
        <SectionHeader
          name={isOldBucketKey(section.key) || folded ? (
            <>
              {section.label}
              <span className="ml-1.5 text-fs-xs text-text-muted">{section.rows.length}</span>
            </>
          ) : section.label}
          collapsible
          collapsed={folded}
          onToggle={() => folds.toggle(section.key)}
        />
        {folded ? null : (
          <div data-flip={`in:${section.key}`} data-flip-wipe=""><RowRun rows={rows} start={layOut(rows)} /></div>
        )}
        {!folded && remaining > 0 ? (
          <div data-flip={`more:${section.key}`} data-flip-wipe="" className={styles.more + " py-[4px] pl-[35px] pr-[8px] text-fs-xs text-text-muted"}>
            <button
              type="button"
              onClick={() => setFlatLimit((n) => n + FLAT_STEP)}
              className="text-left hover:text-text-primary transition-colors cursor-pointer"
            >
              {text(`Show ${remaining} more…`, `显示其余 ${remaining} 个…`)}
            </button>
          </div>
        ) : null}
      </div>
    );
  });

  const carrying = !!draggingProject || !!draggingChat;
  return (
    <>
      <MovesOn form={[listed, view.groupBy, squares, columns, carrying, isEmpty, ...shape].join()} />
      {squares ? <MovesOn form={currentId ?? ""} only="[data-flip='current']" /> : null}
      <ListToolbar
        total={totalActive} found={list.size} narrowed={narrowed}
        unreadMenu={<ActivityMenu unread={list.size} onMarkAllRead={markAllRead} />}
        filter={<RecentsFilter
          projects={projects}
          onCollapseAllProjects={projectMode ? collapseAllProjects : undefined}
          onExpandRecentProjects={projectMode ? expandRecentProjects : undefined}
          onArchiveOldChats={() => window.dispatchEvent(new Event("openprogram:archive-stale-dialog"))}
        />}
      />
      {/* display: contents — the rows lay out in #convList as before; the
          window finds them under this element. */}
      <div ref={rowWindow.scopeRef} className="contents" data-carrying={carrying || undefined}>
        <ListContext.Provider value={listState}>
          <LayoutGroup id="sidebar-sessions">
            {body}
          </LayoutGroup>
        </ListContext.Provider>
      </div>

      {/* Reaching it loads the older ones; a few placeholder rows stand there meanwhile. */}
      {!(projectMode && !projectsLoaded) && hasMoreSessions ? (
        <div ref={loadMoreRef} className="min-h-px" data-load-more="" data-flip="older"><ListSkeleton rows={3} /></div>
      ) : null}

      <span className="sr-only" role="status" aria-live="polite">{orderNotice}</span>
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
