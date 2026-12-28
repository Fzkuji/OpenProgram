"use client";

/**
 * History, organised by project. Left rail: the projects, grouped like the
 * sidebar (Pinned → Active → Collapsible Hidden). Right: the selected
 * project's Chats, Board, Workbenches, Memory, Settings and Info. Same-page
 * switching, synced to `?project=&tab=` URL parameters.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { ChevronRight, FolderSearch, Sparkles, Table2 } from "lucide-react";

import shell from "./projects-shell.module.css";
import { SearchInput } from "@/components/ui/search-input";
import { CopyButton } from "@/components/ui/copy-button";
import { HoverTip } from "@/components/ui/tooltip";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { MachineChoiceRows, useOpenFolderOn } from "@/components/machines/open-folder-on";
import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { LOCAL_ID, ensureMachines, environmentMachines, findMachine, projectMachineId, useMachines, type MachineInfo } from "@/lib/machines/store";
import styles from "./projects-page.module.css";
import { ManageEmptyState, managePageStyles as shared } from "@/components/ui/manage-page";
import { isAbort, keep, lastKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { HISTORY_PROJECTS_KEY, readHistoryProjects } from "@/lib/projects/history-projects";
import { forgetProjectLists } from "@/lib/projects/list-projects";
import { machineNamePrefixes, projectMachineName, projectTitles } from "@/lib/projects/duplicate-names";
import { projectKeeper } from "@/lib/projects/machine-sections";
import { orderProjects, projectFinder } from "@/lib/projects/project-groups";
import { pinnedProjectIds, useRecentsView } from "@/lib/prefs/recents-view";
import {
  RailBadge,
  RailCount,
  RailGroupLabel,
  RailItem,
  RailSearch,
  RailSeparator,
  RailSplit,
  SecondaryRail,
  useRailOpen,
} from "@/components/ui/secondary-rail";
import { useTranslation } from "@/lib/i18n";
import { isPhoneViewport } from "@/lib/layout/phone";
import { SolarIcon } from "@/components/solar-icons";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { onReconnected } from "@/lib/net/ws/changes";
import { canConfirmInPlace, confirmProjectFolder, locationMessage, locationProblem, notifyProjectLocationChanged, relocateProject, type RelocateReply } from "@/lib/projects/project-location";
import { generateAllProjectLogos, generateProjectLogo, useProjectLogoCapabilities } from "@/lib/projects/project-logo";
import { ProjectEditor, type EditableProject } from "@/components/sidebar/projects/project-editor";
import { ProjectIcon } from "./project-icon";
import { shellPart } from "@/components/shell-part";
import { Button } from "@/components/ui/button";
import { ProjectWorkbenches } from "@/components/workbench/project-workbenches";
import { CHOSEN_OPTION, SECTION_BAR, SECTION_GROOVE, SECTION_OPTION } from "@/components/ui/capsule";
import { SectionSlide } from "@/components/ui/section-slide";
import { SlidingThumb } from "@/components/ui/sliding-thumb";
import { ChatsPage } from "@/components/chats/chats-page";
import { MemoryPage } from "@/components/memory";
import { useSessionStore, type ConvSummary } from "@/lib/session-store";
import { conversationRows } from "@/lib/session-store/conversation-table";
import { activityTs } from "@/lib/session-store/conversation-views";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import {
  buildHistoryUrl,
  parseProjectTab,
  type ProjectTab,
} from "@/components/history/history-url";
import { cn } from "@/lib/utils";

// Read when their tab is opened, not with the list of projects and chats.
const ProjectBoard = shellPart(() => import("./board/project-board").then((m) => m.ProjectBoard));
const ProjectSettingsTab = shellPart(() => import("./project-settings-tab").then((m) => m.ProjectSettingsTab));
const ProjectListTable = shellPart(() => import("./project-list-table").then((m) => m.ProjectListTable));

export type { ProjectTab };

interface Project extends EditableProject {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  /** Backend-computed: the folder no longer exists on disk. */
  path_missing?: boolean;
  path_replaced?: boolean;
  location_state?: string;
  location_revision?: number;
  custom_name?: boolean;
  status: string;
  updated_at?: number;
}

/** The History page's project rail; its header shows the toggle. */
export const PROJECTS_RAIL = "projects";

const PROJECT_TABS: ProjectTab[] = ["chats", "board", "workbenches", "memory", "settings", "info"];

/** Settings and Info scroll inside the panel, under fixed head and tabs, on
    the Settings page's blocks and the Chats tab's 24px edge. */
const TAB_SCROLL = "flex min-h-0 flex-1 flex-col gap-8 overflow-y-auto px-6 pt-5 pb-8 max-[760px]:px-4";

function cls(...xs: (string | false | undefined)[]) {
  return xs.filter(Boolean).join(" ");
}

/** The project picked last, so a return visit opens on it. */
let lastSelectedProject: string | null = null;

export function ProjectsPage({
  embedded,
  query: queryProp,
  projectQuery: projectQueryProp,
  initialTab = "chats",
  onTabChange,
  onProjectChange,
}: {
  embedded?: boolean;
  query?: string;
  /** External project-rail search string (used on phone list mode). */
  projectQuery?: string;
  initialTab?: ProjectTab;
  onTabChange?: (tab: ProjectTab) => void;
  onProjectChange?: (projectId: string | null) => void;
} = {}) {
  const { text } = useTranslation();
  const params = useSearchParams();
  const requestedProject = params?.get("project");
  const requestedTab = parseProjectTab(params?.get("tab"));
  const recentsView = useRecentsView();
  const [railOpen, toggleRail] = useRailOpen(PROJECTS_RAIL);
  // The kept list draws at once and is read again behind it.
  const [projects, setProjects] = useState<Project[]>(() => lastKept<Project[]>(HISTORY_PROJECTS_KEY) ?? []);
  const [selectedId, setSelectedId] = useState<string | null>(() => {
    const kept = lastKept<Project[]>(HISTORY_PROJECTS_KEY);
    if (!kept) return null;
    if (requestedProject && kept.some((p) => p.id === requestedProject)) return requestedProject;
    return kept.find((p) => p.id === lastSelectedProject)?.id ?? kept[0]?.id ?? null;
  });
  const [tab, setTab] = useState<ProjectTab>(requestedTab ?? initialTab);
  const conversations = useSessionStore((s) => conversationRows(s.conversations));
  const chatCounts = useSessionStore((s) => s.counts?.projects);
  const [editing, setEditing] = useState(false);
  // Only the outcome of the person's own change; reads fail quietly.
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(() => lastKept(HISTORY_PROJECTS_KEY) !== undefined);
  const [localQuery, setLocalQuery] = useState("");
  const [railSearch, setRailSearch] = useState("");
  const [hiddenOpen, setHiddenOpen] = useState(false);
  const [viewMode, setViewMode] = useState<"detail" | "table">("detail");
  const { pickFolder, openOn, dialogs } = useOpenFolderOn();
  const machines = useMachines((s) => s.items);
  const { capabilities: logoCaps } = useProjectLogoCapabilities();
  const [generatingId, setGeneratingId] = useState<string | null>(null);
  const [generatingAll, setGeneratingAll] = useState(false);
  const [logoNotice, setLogoNotice] = useState<string | null>(null);
  // A new project picks its machine first when there is more than this computer.
  const [choosingMachine, setChoosingMachine] = useState(false);
  const autoCollapsedForMemoryRef = useRef(false);
  const railOpenRef = useRef(railOpen);
  const toggleRailRef = useRef(toggleRail);
  const sectionBarRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    railOpenRef.current = railOpen;
    toggleRailRef.current = toggleRail;
  }, [railOpen, toggleRail]);

  useEffect(() => { void ensureMachines(); }, []);
  const query = queryProp !== undefined ? queryProp : localQuery;
  const setQuery = setLocalQuery;
  const activeProjectQuery = (projectQueryProp !== undefined ? projectQueryProp : railSearch).trim().toLowerCase();

  const show = useCallback((list: Project[]) => {
    keep(HISTORY_PROJECTS_KEY, list);
    setProjects((prev) =>
      prev.length === list.length && JSON.stringify(prev) === JSON.stringify(list)
        ? prev
        : list,
    );
    setSelectedId((cur) => cur ?? (list[0]?.id ?? null));
    setLoaded(true);
  }, []);

  // After a change: a fresh read. No answer (the socket is down) or
  // `projects: null` (the registry could not be read, not "no projects")
  // keeps the last list and only warns; the socket opening again or the
  // next change reads again.
  const refresh = useCallback(async () => {
    forgetProjectLists();
    try {
      const list = await readHistoryProjects<Project>();
      show(list);
    } catch {
      console.warn("[projects] list read failed");
    }
  }, [show]);

  // Opening: the sidebar's list (usually already here), tried again
  // quietly until it comes.
  useEffect(() => {
    const controller = new AbortController();
    readUntilAnswered(HISTORY_PROJECTS_KEY, () => readHistoryProjects<Project>(), controller.signal)
      .then(show)
      .catch((cause) => { if (!isAbort(cause)) console.warn("[projects] list read failed", cause); });
    function onChanged() { void refresh(); }
    window.addEventListener("project-changed", onChanged);
    const offOpen = onReconnected(onChanged);
    return () => { controller.abort(); offOpen(); window.removeEventListener("project-changed", onChanged); };
  }, [refresh, show]);
  useEffect(() => { if (selectedId) lastSelectedProject = selectedId; }, [selectedId]);

  useEffect(() => { if (requestedProject) setSelectedId(requestedProject); }, [requestedProject]);
  useEffect(() => { setTab(requestedTab ?? initialTab); }, [requestedTab, initialTab]);

  // Notify HistoryPage header of current tab and selected project.
  useEffect(() => { onTabChange?.(tab); }, [tab, onTabChange]);
  useEffect(() => { onProjectChange?.(selectedId); }, [selectedId, onProjectChange]);

  // Sync `?project=&tab=` into the address bar so reloads & links preserve context.
  useEffect(() => {
    if (typeof window === "undefined") return;
    if (!loaded && !selectedId) return;
    const nextUrl = buildHistoryUrl(window.location.pathname, window.location.search, {
      projectId: selectedId ?? undefined,
      tab,
    });
    const currentUrl = window.location.pathname + window.location.search;
    if (nextUrl !== currentUrl) {
      window.history.replaceState(window.history.state, "", nextUrl);
    }
  }, [loaded, selectedId, tab]);

  // Auto-collapse `#projects-rail` below 1280px when Memory is open so
  // Memory's tree + document never get squeezed into a sliver (HIST-01),
  // including when the user resizes across the 1280px breakpoint live.
  useEffect(() => {
    if (typeof window === "undefined") return;
    const mq = window.matchMedia?.("(max-width: 1279px) and (min-width: 761px)");
    const sync = () => {
      if (isPhoneViewport()) return;
      const tightDesktop = Boolean(mq?.matches);
      if (tab === "memory" && tightDesktop) {
        if (railOpenRef.current) {
          autoCollapsedForMemoryRef.current = true;
          toggleRailRef.current();
        }
      } else if (autoCollapsedForMemoryRef.current) {
        autoCollapsedForMemoryRef.current = false;
        if (!railOpenRef.current) toggleRailRef.current();
      }
    };
    sync();
    mq?.addEventListener?.("change", sync);
    return () => {
      mq?.removeEventListener?.("change", sync);
    };
  }, [tab]);

  // Keep section tab bar overflow fade in sync and center the active tab on
  // narrow viewports without scrolling the page vertically.
  useEffect(() => {
    const el = sectionBarRef.current;
    if (!el) return;
    const syncFade = () => {
      const overflow = el.scrollWidth - el.clientWidth;
      if (overflow <= 1) {
        delete el.dataset.fade;
        return;
      }
      const left = el.scrollLeft > 1;
      const right = el.scrollLeft < overflow - 1;
      if (left && right) el.dataset.fade = "both";
      else if (left) el.dataset.fade = "left";
      else if (right) el.dataset.fade = "right";
      else delete el.dataset.fade;
    };
    const centerActive = () => {
      if (el.scrollWidth <= el.clientWidth) return;
      const activeBtn = el.querySelector<HTMLElement>('button[role="tab"][aria-selected="true"]');
      if (!activeBtn) return;
      const b = activeBtn.getBoundingClientRect();
      const s = el.getBoundingClientRect();
      const maxScroll = el.scrollWidth - el.clientWidth;
      const target = el.scrollLeft + (b.left - s.left) - (s.width - b.width) / 2;
      el.scrollLeft = Math.max(0, Math.min(maxScroll, target));
    };
    centerActive();
    syncFade();
    el.addEventListener("scroll", syncFade, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => {
      centerActive();
      syncFade();
    });
    observer?.observe(el);
    if (el.firstElementChild) observer?.observe(el.firstElementChild);
    return () => {
      el.removeEventListener("scroll", syncFade);
      observer?.disconnect();
    };
  }, [tab, selectedId]);

  const selected = useMemo(
    () => projects.find((p) => p.id === selectedId) || null,
    [projects, selectedId],
  );
  // If a hidden project is selected (e.g. via URL), reveal the hidden drawer.
  const selectedHidden = Boolean(selected?.hidden);
  const [prevSelectedHidden, setPrevSelectedHidden] = useState(selectedHidden);
  if (selectedHidden !== prevSelectedHidden) {
    setPrevSelectedHidden(selectedHidden);
    if (selectedHidden) setHiddenOpen(true);
  }

  const selectedProblem = locationProblem(selected);
  const selectedIsRemote = Boolean(selected?.machine_id && selected.machine_id !== LOCAL_ID);
  const localNamedProjects = useMemo(
    () => projects.filter((p) => !p.is_default && !p.hidden && (!p.machine_id || p.machine_id === LOCAL_ID)),
    [projects],
  );
  const missingLogoCount = useMemo(
    () => localNamedProjects.filter((p) => !p.logo_url).length,
    [localNamedProjects],
  );

  const generateSingleLogo = useCallback(async (project: Project) => {
    setError(null);
    setLogoNotice(null);
    setGeneratingId(project.id);
    try {
      const reply = await generateProjectLogo(project.id);
      if (reply.project) {
        setProjects((items) => items.map((item) => (item.id === project.id ? { ...item, ...reply.project } : item)));
      }
      window.dispatchEvent(new Event("project-changed"));
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setGeneratingId(null);
    }
  }, [refresh]);

  const generateAllLogos = useCallback(async (overwrite: boolean) => {
    setError(null);
    setLogoNotice(null);
    setGeneratingAll(true);
    try {
      const summary = await generateAllProjectLogos({ overwrite });
      const count = summary.generated?.length ?? 0;
      const failCount = summary.failed?.length ?? 0;
      window.dispatchEvent(new Event("project-changed"));
      await refresh();
      if (failCount > 0) {
        setError(text(
          `Generated ${count} logo(s); ${failCount} failed.`,
          `已生成 ${count} 个 Logo，${failCount} 个失败。`,
        ));
      } else {
        setLogoNotice(text(
          `Generated ${count} unified flat logo(s).`,
          `已生成 ${count} 个统一扁平化 Logo。`,
        ));
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setGeneratingAll(false);
    }
  }, [refresh, text]);

  const systemId = useMemo(() => projects.find((p) => p.is_default)?.id ?? null, [projects]);
  const projectOf = useMemo(() => projectFinder(projects), [projects]);
  const includeSelected = useCallback(
    (conv: ConvSummary) => projectOf(conv) === selectedId, [projectOf, selectedId],
  );
  const latestByProject = useMemo(() => {
    const latest = new Map<string, number>();
    for (const conv of conversations) {
      const projectId = projectOf(conv);
      if (!projectId) continue;
      const ts = activityTs(conv);
      if (ts > (latest.get(projectId) ?? 0)) latest.set(projectId, ts);
    }
    return latest;
  }, [conversations, projectOf]);

  // Match the primary sidebar's mental model: Pinned → Active (by recency /
  // shared projectOrder) → Collapsible Hidden projects drawer.
  const { pinnedProjects, activeProjects, hiddenProjects } = useMemo(() => {
    const pinnedIds = pinnedProjectIds(recentsView, systemId);
    const pinnedSet = new Set(pinnedIds);
    const matches = (p: Project) =>
      !activeProjectQuery
      || p.name.toLowerCase().includes(activeProjectQuery)
      || p.path.toLowerCase().includes(activeProjectQuery);

    const visible = projects.filter((p) => !p.hidden && matches(p));
    const orderedVisible = orderProjects(visible, {
      order: recentsView.projectOrder,
      sort: recentsView.projectSort,
      pinned: pinnedIds,
      latest: (id) => latestByProject.get(id) ?? 0,
    });
    const pinned = orderedVisible.filter((p) => pinnedSet.has(p.id));
    const active = orderedVisible.filter((p) => !pinnedSet.has(p.id));
    const hidden = projects
      .filter((p) => p.hidden && matches(p))
      .sort((a, b) => (latestByProject.get(b.id) ?? 0) - (latestByProject.get(a.id) ?? 0) || a.name.localeCompare(b.name));

    return { pinnedProjects: pinned, activeProjects: active, hiddenProjects: hidden };
  }, [projects, recentsView, systemId, activeProjectQuery, latestByProject]);

  const label = useCallback((project: Project) => project.name, []);

  // Where the selected project's chats can go: the projects the same OpenProgram keeps.
  const moveTargets = useMemo(() => {
    const titles = projectTitles(projects, machines);
    return projects.filter((p) => !p.hidden && projectKeeper(p.id) === projectKeeper(selectedId ?? ""))
      .map((p) => ({ id: p.id, name: titles.get(p.id) ?? p.name }));
  }, [projects, machines, selectedId]);

  // Projects of one name are told apart by the computer they are on, and on
  // the same computer by their parent folder.
  const duplicateDisambiguators = useMemo(() => {
    const folderPrefixes = machineNamePrefixes(projects);
    const groups = new Map<string, Project[]>();
    for (const p of projects) {
      const key = p.name.trim().toLocaleLowerCase();
      groups.set(key, [...(groups.get(key) ?? []), p]);
    }
    const result = new Map<string, string>();
    for (const group of groups.values()) {
      if (group.length < 2) continue;
      const distinctMachines = new Set(group.map(projectMachineId)).size > 1;
      for (const p of group) {
        const prefix = folderPrefixes.get(p.id);
        const machineName = distinctMachines
          ? projectMachineName(p, machines) ?? text("This computer", "这台电脑") : undefined;
        result.set(p.id, [machineName, prefix].filter(Boolean).join(" · ") || p.id.slice(0, 6));
      }
    }
    return result;
  }, [projects, machines, text]);

  // 定位缺失项目的新目录：改项目 path、保留 id（relocate_project）。
  const repairProject = useCallback(async (run: () => Promise<RelocateReply>) => {
    setError(null);
    try {
      const reply = await run();
      if (!reply.ok) setError(reply.error || text("Could not relocate the project.", "重新定位项目失败。"));
      else notifyProjectLocationChanged();
      refresh();
    } catch (e) {
      setError(String(e));
    }
  }, [refresh, text]);
  const locateProject = useCallback(async (project: Project) => {
    try {
      const remoteMachineId = project.machine_id && project.machine_id !== LOCAL_ID ? project.machine_id : null;
      if (remoteMachineId) {
        const machine = findMachine(machines, remoteMachineId);
        if (!machine) {
          setError(text("This project's remote machine is no longer configured.", "该项目的远程机器已不在配置中。"));
          return;
        }
        const chosen = await openOn(machine);
        if (chosen?.path) await repairProject(() => relocateProject(project, chosen.path));
        return;
      }
      const path = await pickFolder(project.path);
      if (path) await repairProject(() => relocateProject(project, path));
    } catch (e) {
      setError(String(e));
    }
  }, [machines, openOn, pickFolder, repairProject, text]);

  const addProjectOn = useCallback(async (machine: MachineInfo) => {
    setChoosingMachine(false);
    setError(null);
    try {
      const chosen = await openOn(machine);
      if (!chosen) return;
      const d = await wsRequest<{ ok: boolean; project?: Project; error?: string }>(
        "create_project", { path: chosen.path, machine_id: chosen.machineId }, "project_created", undefined, 30_000,
      );
      if (d?.error) setError(d.error);
      if (d?.project) setSelectedId(d.project.id);
      refresh();
    } catch (e) {
      setError(String(e));
    }
  }, [openOn, refresh]);

  const addProject = useCallback(() => {
    if (environmentMachines(machines).length > 1 || useMachines.getState().wsl.length) setChoosingMachine(true);
    else void addProjectOn(findMachine(machines, LOCAL_ID) ?? machines[0]);
  }, [addProjectOn, machines]);

  // Arrow/Home/End keyboard model shared with ManageSubnav.
  function moveProjectTab(event: React.KeyboardEvent<HTMLButtonElement>, index: number) {
    let next = index;
    if (event.key === "ArrowRight") next = (index + 1) % PROJECT_TABS.length;
    else if (event.key === "ArrowLeft") next = (index - 1 + PROJECT_TABS.length) % PROJECT_TABS.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = PROJECT_TABS.length - 1;
    else return;
    event.preventDefault();
    setTab(PROJECT_TABS[next]);
    event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>("button[role=tab]")[next]?.focus();
  }

  function renderProjectRow(p: Project) {
    const unavailable = locationProblem(p) !== null;
    const count = chatCounts?.[p.id] ?? 0;
    const disambiguator = duplicateDisambiguators.get(p.id);
    const badge = p.hidden || disambiguator ? (
      <>
        {disambiguator && <RailBadge>{disambiguator}</RailBadge>}
        {p.hidden && <RailBadge>{text("Hidden", "已隐藏")}</RailBadge>}
      </>
    ) : undefined;
    return (
      <RailItem
        key={p.id}
        icon={
          <ProjectIcon
            logoUrl={p.logo_url}
            icon={p.icon}
            size={16}
            open={p.id === selectedId}
            fallback={<ProjectGlyph size={16} open={p.id === selectedId} />}
          />
        }
        label={label(p)}
        badge={badge}
        trailing={unavailable || count > 0 ? (
          <>
            {unavailable && (
              <SolarIcon
                name="danger-triangle"
                size={14}
                motionPreset="none"
                className={styles.statusSlot}
                role="img"
                aria-label={text("Folder missing", "目录缺失")}
              />
            )}
            {count > 0 && <RailCount>{count}</RailCount>}
          </>
        ) : undefined}
        active={viewMode === "detail" && p.id === selectedId}
        onClick={() => {
          setViewMode("detail");
          setSelectedId(p.id);
        }}
      />
    );
  }

  const handleNewSessionForProject = useCallback((projectId: string) => {
    const draftId = openNewChat({ fresh: true });
    useSessionStore.getState().setPendingProject(draftId, projectId);
    window.dispatchEvent(new Event("project-changed"));
  }, []);

  const handleOpenProjectFromTable = useCallback((projectId: string, nextTab: ProjectTab = "chats") => {
    setSelectedId(projectId);
    setTab(nextTab);
    setViewMode("detail");
  }, []);

  const hiddenDrawerOpen = Boolean(activeProjectQuery) || hiddenOpen;
  const railHasMatches = pinnedProjects.length > 0 || activeProjects.length > 0 || hiddenProjects.length > 0;
  const storedLocation = selected
    ? selectedIsRemote
      ? `${projectMachineName(selected, machines)}: ${selected.path}`
      : text(`OpenProgram data folder / projects / ${selected.id}`, `OpenProgram 数据目录 / projects / ${selected.id}`)
    : "";

  const view = (
      <div className={cn("h-full flex flex-col overflow-visible", embedded && "flex-1 min-h-0 h-auto")}>
        {dialogs}
        {editing && selected && <ProjectEditor key={selected.id} project={selected} onClose={()=>setEditing(false)} onSaved={updated=>setProjects(items=>items.map(item=>item.id===updated.id?{...item,...updated}:item))}/>}
        {(!embedded || queryProp === undefined) && (
          <div className={shell.topbar}>
            {!embedded && <span className={shell.title}>{text("Projects", "项目")}</span>}
            {queryProp === undefined && (
              <div className="flex items-center gap-[10px] ml-[auto] pb-[2px]">
                {logoCaps.available && localNamedProjects.length > 0 && (
                  <Button
                    variant="elevated"
                    size="sm"
                    disabled={generatingAll || generatingId !== null}
                    onClick={() => void generateAllLogos(missingLogoCount === 0)}
                  >
                    <Sparkles size={14} aria-hidden="true" />
                    {generatingAll
                      ? text("Generating logos…", "批量生成中…")
                      : missingLogoCount > 0
                        ? text(`Generate logos (${missingLogoCount})`, `一键生成 Logo (${missingLogoCount})`)
                        : text("Regenerate all logos", "重新生成全部 Logo")}
                  </Button>
                )}
                <SearchInput
                  className="flex-1 max-w-[320px]"
                  placeholder={text("Search this project...", "搜索这个项目...")}
                  value={query}
                  onChange={setQuery}
                />
              </div>
            )}
          </div>
        )}

        {error && <div className={shared.errorBar} role="alert">{error}</div>}
        {logoNotice && <div className="px-6 py-1.5 text-fs-xs text-accent-green" role="status">{logoNotice}</div>}

        <RailSplit railKey={PROJECTS_RAIL}>
          <SecondaryRail railKey={PROJECTS_RAIL} id="projects-rail" label={text("Projects", "项目")}>
            {projectQueryProp === undefined && (
              <RailSearch
                value={railSearch}
                onChange={setRailSearch}
                placeholder={text("Filter projects...", "筛选项目...")}
                aria-label={text("Filter projects", "筛选项目")}
              />
            )}
            {!loaded ? (
              <DelayedLoading loading rows={6} compact className="px-2 py-1" />
            ) : (
              <>
                <RailItem
                  quiet
                  icon={<Table2 size={16} aria-hidden="true" className="text-text-muted" />}
                  label={text("All projects (table)", "全部项目（表格）")}
                  trailing={<RailCount>{projects.filter((p) => !p.hidden).length}</RailCount>}
                  active={viewMode === "table"}
                  onClick={() => setViewMode((mode) => (mode === "table" ? "detail" : "table"))}
                />
                <RailSeparator />
                {pinnedProjects.length > 0 && (
                  <>
                    <RailGroupLabel>{text("Pinned", "置顶")}</RailGroupLabel>
                    {pinnedProjects.map(renderProjectRow)}
                  </>
                )}
                {activeProjects.length > 0 && (
                  <>
                    {pinnedProjects.length > 0 && <RailGroupLabel>{text("Projects", "项目")}</RailGroupLabel>}
                    {activeProjects.map(renderProjectRow)}
                  </>
                )}
                {hiddenProjects.length > 0 && (
                  <>
                    <RailItem
                      quiet
                      icon={(
                        <ChevronRight
                          size={14}
                          aria-hidden="true"
                          className={cn("text-text-muted op-disclosure-chev", hiddenDrawerOpen && "rotate-90")}
                        />
                      )}
                      label={text("Hidden projects", "已隐藏项目")}
                      trailing={<RailCount>{hiddenProjects.length}</RailCount>}
                      aria-expanded={hiddenDrawerOpen}
                      onClick={() => setHiddenOpen((v) => !v)}
                    />
                    <MotionDrawer open={hiddenDrawerOpen}>
                      <div className="flex flex-col gap-px">
                        {hiddenProjects.map(renderProjectRow)}
                      </div>
                    </MotionDrawer>
                  </>
                )}
                {activeProjectQuery && !railHasMatches && (
                  <ManageEmptyState
                    compact
                    dense
                    title={text("No matching projects", "没有匹配的项目")}
                    description={text("Try another project name or path.", "换一个项目名称或路径试试。")}
                  />
                )}
                <RailSeparator />
                <Popover open={choosingMachine} onOpenChange={setChoosingMachine}>
                  <PopoverAnchor asChild>
                    <div>
                      <RailItem
                        quiet
                        icon={<SolarIcon name="add-folder" size={16} motionPreset="none" aria-hidden="true" />}
                        label={text("Add project folder…", "添加项目文件夹…")}
                        onClick={addProject}
                      />
                    </div>
                  </PopoverAnchor>
                  <PopoverContent side="right" align="start" sideOffset={8}
                    className="w-auto border-0 bg-transparent p-0 shadow-none">
                    <div className={MENU_PANEL}>
                      <MachineChoiceRows onPick={(machine) => void addProjectOn(machine)}
                        onAddMachine={() => setChoosingMachine(false)} />
                    </div>
                  </PopoverContent>
                </Popover>
                {embedded && queryProp !== undefined && logoCaps.available && localNamedProjects.length > 0 && (
                  <RailItem
                    quiet
                    icon={<Sparkles size={16} aria-hidden="true" />}
                    label={generatingAll
                      ? text("Generating logos…", "批量生成中…")
                      : missingLogoCount > 0
                        ? text(`Generate logos (${missingLogoCount})`, `一键生成 Logo (${missingLogoCount})`)
                        : text("Regenerate all logos", "重新生成全部 Logo")}
                    className={generatingAll || generatingId !== null ? "opacity-50 pointer-events-none" : undefined}
                    onClick={() => {
                      if (generatingAll || generatingId !== null) return;
                      void generateAllLogos(missingLogoCount === 0);
                    }}
                  />
                )}
              </>
            )}
          </SecondaryRail>

          {/* 右栏：选中项目的内容或全部项目表格 */}
          <div className={cls(shell.content, styles.content, (selected || viewMode === "table") ? styles.contentFill : undefined)}>
            {viewMode === "table" ? (
              <ProjectListTable
                projects={projects}
                chatCounts={chatCounts}
                latestByProject={latestByProject}
                query={activeProjectQuery || query}
                onOpenProject={(id) => handleOpenProjectFromTable(id, "chats")}
                onOpenSettings={(id) => handleOpenProjectFromTable(id, "settings")}
                onNewSession={handleNewSessionForProject}
                onAddProject={addProject}
                onProjectChanged={(updated) => {
                  if (updated) {
                    setProjects((items) => items.map((item) => (item.id === updated.id ? { ...item, ...updated } : item)));
                  }
                  void refresh();
                }}
              />
            ) : !selected && !loaded ? (
              <DelayedLoading loading rows={5} className="max-w-2xl py-6" />
            ) : !selected ? (
              <ManageEmptyState
                compact
                icon={<ProjectGlyph size={20} />}
                title={projects.length ? text("Select a project", "选择一个项目") : text("No projects yet", "还没有项目")}
                description={text("A project is a folder on a device, and its chats run there. Its chats, default settings and permission rules travel with it.", "项目对应某台设备上的一个文件夹，其对话在那里运行。对话、默认设置和权限规则随项目保存。")}
                action={projects.length ? undefined : <Button onClick={addProject}><SolarIcon name="add-folder" size={16} motionPreset="none" aria-hidden="true" />{text("Add project folder…", "添加项目文件夹…")}</Button>}
              />
            ) : (
              <>
                <div className="my-0.5 mb-2 flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
                  <div className="flex min-w-[200px] flex-1 items-center gap-3">
                    <span className={styles.detailIcon} aria-hidden="true">
                      <ProjectIcon logoUrl={selected.logo_url} icon={selected.icon} size={36} radius="md" fallback={<ProjectGlyph size={20} />} />
                    </span>
                    <div className="min-w-0 flex-1">
                      <HoverTip label={label(selected)}>
                        <h2 className={styles.detailTitle}>{label(selected)}</h2>
                      </HoverTip>
                      {selected.is_default ? (
                        <span className={styles.detailNote}>
                          {text("Chats outside any project, and the personal memory every project reads.", "不属于任何项目的对话，以及每个项目都会读的个人记忆。")}
                        </span>
                      ) : (
                        <HoverTip label={selected.path}>
                          <span className={styles.detailPath}>{selected.path}</span>
                        </HoverTip>
                      )}
                    </div>
                  </div>
                  {(selected.hidden || (logoCaps.available && !selected.is_default && !selectedIsRemote) || !selected.is_default) && (
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      {selected.hidden && (
                        <Button variant="elevated" size="sm" onClick={async()=>{try{const result=await wsRequest<{ok:boolean;error?:string}>("restore_project",{project_id:selected.id},"restore_project_result");if(!result?.ok)throw new Error(result?.error||text("Could not restore project", "无法恢复项目"));await refresh();window.dispatchEvent(new Event("project-changed"));}catch(err){setError(err instanceof Error?err.message:String(err));}}}>
                          {text("Restore to sidebar", "恢复到侧边栏")}
                        </Button>
                      )}
                      {logoCaps.available && !selected.is_default && !selectedIsRemote && (
                        <Button
                          variant="elevated"
                          size="sm"
                          disabled={generatingAll || generatingId === selected.id}
                          onClick={() => void generateSingleLogo(selected)}
                        >
                          <Sparkles size={14} aria-hidden="true" />
                          {generatingId === selected.id
                            ? text("Generating…", "生成中…")
                            : selected.logo_url
                              ? text("Regenerate logo", "重新生成 Logo")
                              : text("Generate logo", "AI 生成 Logo")}
                        </Button>
                      )}
                      {!selected.is_default && (
                        <Button variant="elevated" size="sm" onClick={()=>setEditing(true)}>
                          {text("Edit project", "编辑项目")}
                        </Button>
                      )}
                    </div>
                  )}
                </div>
                {selectedProblem && (
                  <div role="alert" className="my-2 flex flex-wrap items-center justify-between gap-2 text-fs-xs text-accent-orange">
                    <div className="flex min-w-[180px] flex-1 items-start gap-2">
                      <SolarIcon name="danger-triangle" size={14} motionPreset="none" className="mt-0.5 shrink-0" aria-hidden="true" />
                      <span className="min-w-0 flex-1">{locationMessage(selectedProblem, selected, text)}</span>
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      {canConfirmInPlace(selectedProblem) && (
                        <Button variant="elevated" size="sm" onClick={() => repairProject(() => confirmProjectFolder(selected))}>
                          {text("Use the folder at this location", "就是这个位置的文件夹")}
                        </Button>
                      )}
                      <Button variant="elevated" size="sm" onClick={() => locateProject(selected)}>
                        <FolderSearch size={14} aria-hidden="true" />
                        {text("Locate folder…", "定位文件夹…")}
                      </Button>
                    </div>
                  </div>
                )}

                <div ref={sectionBarRef} data-section-bar="" className={cls(SECTION_BAR, "-mx-6 mt-2 max-[760px]:-mx-4 max-[760px]:px-4")}>
                <div className={SECTION_GROOVE} role="tablist" aria-label={text("Project sections", "项目分区")}>
                  {PROJECT_TABS.map((tk, index) => (
                    <button
                      key={tk}
                      type="button"
                      role="tab"
                      id={`project-tab-${tk}`}
                      aria-selected={tab === tk}
                      aria-controls="project-tabpanel"
                      tabIndex={tab === tk ? 0 : -1}
                      onClick={() => setTab(tk)}
                      onKeyDown={(event) => moveProjectTab(event, index)}
                      className={SECTION_OPTION}
                    >
                      {tk === "chats"
                        ? <>{text("Chats", "对话")} <span className={shared.tabCountQuiet}>{chatCounts?.[selected.id]}</span></>
                        : tk === "board"
                        ? text("Board", "看板")
                        : tk === "workbenches"
                          ? text("Workbenches", "工作台")
                          : tk === "memory"
                          ? text("Memory", "记忆")
                          : tk === "settings"
                            ? text("Settings", "设置")
                            : text("Info", "信息")}
                    </button>
                  ))}
                  <SlidingThumb selector={CHOSEN_OPTION} />
                </div>
                </div>

                <SectionSlide
                  index={PROJECT_TABS.indexOf(tab)}
                  memory="project-sections"
                  id="project-tabpanel"
                  role="tabpanel"
                  aria-labelledby={`project-tab-${tab}`}
                  className={styles.panelFill}
                >
                {tab === "chats" && (
                  <ChatsPage
                    key={selected.id}
                    embedded
                    rail={false}
                    query={query}
                    include={includeSelected}
                    projectId={selected.id}
                    projects={moveTargets}
                  />
                )}

                {tab === "board" && <ProjectBoard key={selected.id} projectId={selected.id} query={query} />}

                {tab === "workbenches" && (
                  selectedProblem === "missing" ? (
                    <ManageEmptyState
                      icon={<SolarIcon name="danger-triangle" size={20} motionPreset="none" className="text-accent-orange" />}
                      title={text("Project folder is missing", "项目文件夹已缺失")}
                      description={locationMessage(selectedProblem, selected, text)}
                      action={(
                        <Button variant="elevated" size="sm" onClick={() => void locateProject(selected)}>
                          <FolderSearch size={14} aria-hidden="true" />
                          {text("Locate folder…", "定位文件夹…")}
                        </Button>
                      )}
                    />
                  ) : (
                    <ProjectWorkbenches key={selected.id} projectId={selected.id} query={query} />
                  )
                )}

                {tab === "memory" && (
                  <MemoryPage
                    key={selected.id}
                    embedded
                    query={query}
                    projectId={selected.is_default ? null : selected.id}
                  />
                )}

                {tab === "settings" && (
                  <div className={TAB_SCROLL}>
                    <ProjectSettingsTab projectId={selected.id} isDefault={Boolean(selected.is_default)} />
                  </div>
                )}

                {tab === "info" && (
                  <div className={TAB_SCROLL}>
                    <SettingsSection>
                      <SettingsRow label={text("Type", "类型")}>
                        <span className="text-fs-base text-text-muted">
                          {selected.is_default ? text("System (global)", "系统（全局）") : text("Project folder", "项目文件夹")}
                        </span>
                      </SettingsRow>
                      <SettingsRow label={selected.is_default ? text("Working folder", "工作目录") : text("Path", "路径")}>
                        <InfoCode value={selected.path} copyLabel={text("Copy path", "复制路径")} />
                      </SettingsRow>
                      <SettingsRow label={text("Stored in", "存放位置")}>
                        <InfoCode value={storedLocation} copyLabel={text("Copy storage location", "复制存放位置")} />
                      </SettingsRow>
                      <SettingsRow label={text("Status", "状态")}>
                        <span className="text-fs-base text-text-muted">
                          {({ active: text("Active", "进行中"), paused: text("Paused", "已暂停"), done: text("Done", "已完成") } as Record<string, string>)[selected.status] ?? selected.status}
                        </span>
                      </SettingsRow>
                      <SettingsRow label={text("Chats", "对话数")}>
                        <span className="text-fs-base text-text-muted">{chatCounts?.[selected.id]}</span>
                      </SettingsRow>
                      <SettingsRow label="ID">
                        <InfoCode value={selected.id} copyLabel={text("Copy ID", "复制 ID")} />
                      </SettingsRow>
                    </SettingsSection>
                  </div>
                )}
                </SectionSlide>
              </>
            )}
          </div>
        </RailSplit>
      </div>
  );

  if (embedded) return view;
  return <div className="main">{view}</div>;
}

/** A project without its own icon shows the main sidebar's Solar folder,
    so the sidebar, this rail and the Memory tree draw one folder; the
    selected project's folder is open, like an expanded sidebar group. */
function ProjectGlyph({ size, open = false }: { size: number; open?: boolean }) {
  return <SolarIcon name={open ? "folder-open" : "folder"} size={size} motionPreset="none" className="text-[var(--folder-color)]" aria-hidden="true" />;
}

/** A read-only path or id on the Info tab, with tooltip and one-click copy. */
function InfoCode({ value, copyLabel }: { value: string; copyLabel: string }) {
  return (
    <span className="flex min-w-0 items-center gap-1.5">
      <HoverTip label={value}>
        <code className="min-w-0 truncate font-mono text-fs-xs text-text-muted">{value}</code>
      </HoverTip>
      <CopyButton value={value} label={copyLabel} className="shrink-0" />
    </span>
  );
}
