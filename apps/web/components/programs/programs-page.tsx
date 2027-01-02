"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useRouter } from "next/navigation";
import {
  Boxes,
  ChevronDown,
  ChevronRight,
  FileCode,
  GitBranch,
  Network,
  Pin,
  RefreshCw,
  Wrench,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { HoverTip } from "@/components/ui/tooltip";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { ManageEmptyState, ManagePageHeader, managePageStyles } from "@/components/ui/manage-page";
import { RailSplit, RailToggle, SecondaryRail, showRailContent } from "@/components/ui/secondary-rail";
import { isPhoneViewport } from "@/lib/layout/phone";
import { cn } from "@/lib/utils";
import {
  ExplorerHeader,
  type ExplorerSearchMode,
} from "@/components/files/explorer/explorer-header";
import { matchingIndexes } from "@/components/files/explorer/explorer-search";
import {
  PierreFileTree,
  PierreSearchTree,
  type PierreTreeEntry,
  type PierreTreeHandle,
} from "@/components/files/explorer/pierre-file-tree";
import { useTranslation } from "@/lib/i18n";
import { catalogCache, keptProgramsView, parentPaths, type ExplorerResponse } from "./programs-reads";
import { retryDelay } from "@/lib/abilities/kept-read";
import { jsonFetch } from "@/lib/net/fetch-client";
import { sharedRead } from "@/lib/net/shared-get";
import { useChanged } from "@/lib/net/ws/changes";
import { useFunctions } from "@/lib/abilities/functions-store";
import { appPinKey, setProgramsMetaCache, togglePinnedKey } from "@/lib/abilities/pinned-items";
import type { FunctionsMeta } from "@/lib/types";

import {
  buildGraphLayout,
  buildCallTreeRows,
  GRAPH_NODE_HEIGHT,
  GRAPH_NODE_WIDTH,
  type LogicResponse,
  type ProgramKind,
} from "./programs-logic";
import {
  applicationNoteLabel,
  applicationPermissions,
  callLogicSummary,
  type ApplicationNote,
  type ProgramExplorerEntry,
} from "./programs-catalog";
import { ProgramDetail, type ProgramWindow } from "./program-detail";
import { resolveProgramSelection, takeProgramSelection } from "./programs-selection";
import { applicationRequest } from "@/lib/net/applications";
import { refreshApplications, useApplicationList } from "@/lib/net/application-list";
import { useApplicationLauncher } from "@/components/applications/use-application-launcher";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";

type ProgramSourceEntry = {
  name?: string | null;
  path?: string | null;
  callable_name?: string | null;
  entity_kind?: "harness";
  program_kind?: string | null;
  origin?: "builtin" | "installed";
  enabled?: boolean;
  note?: ApplicationNote;
};

import { ProgramLoadState } from "./program-load-state";
import styles from "./programs-page.module.css";
import fileStyles from "@/components/files/files-panel.module.css";

type ExplorerEntry = ProgramExplorerEntry;


export const PROGRAMS_RAIL = "programs";

const ROOT_LABEL = "openprogram/programs";
const PROGRAM_TOPICS = ["programs", "applications"] as const;
// Preserve the file-explorer view while navigating away and back.
let savedView: {
  directories: Record<string, ExplorerEntry[]>;
  selected: string | null;
  expanded: Set<string>;
  view: "tree" | "graph";
} = { directories: {}, selected: null, expanded: new Set(), view: "tree" };


function catalogLabel(
  entry: Pick<ExplorerEntry, "name" | "path" | "title" | "title_zh">,
  text: (en: string, zh: string) => string,
) {
  if (entry.path === "tools") return text("Tools", "工具");
  if (entry.path === "applications") return text("Applications", "应用");
  if (entry.title || entry.title_zh) {
    return text(entry.title || entry.name, entry.title_zh || entry.title || entry.name);
  }
  return entry.name;
}

/** Sanitize a display title so Pierre never splits a segment on `/`. */
function treeSegmentLabel(
  entry: ExplorerEntry,
  text: (en: string, zh: string) => string,
): string {
  const raw = catalogLabel(entry, text).replace(/\/+/g, " - ").trim();
  return raw || entry.name;
}

/** Build a bijective mapping between real backend paths and localized display paths
 *  so the Pierre tree shows readable titles (Tools/工具, Applications/应用, app titles)
 *  while preserving real backend paths for API requests and selection state. */
function buildDisplayTree(
  directories: Record<string, ExplorerEntry[]>,
  text: (en: string, zh: string) => string,
) {
  const rows: PierreTreeEntry[] = [];
  const realToDisplay = new Map<string, string>();
  const displayToReal = new Map<string, string>();
  const visit = (dirPath: string, displayPrefix: string) => {
    const used = new Set<string>();
    for (const entry of directories[dirPath] || []) {
      let segment = treeSegmentLabel(entry, text);
      if (used.has(segment)) segment = `${segment} (${entry.name})`;
      used.add(segment);
      const displayPath = displayPrefix ? `${displayPrefix}/${segment}` : segment;
      realToDisplay.set(entry.path, displayPath);
      displayToReal.set(displayPath, entry.path);
      rows.push({ path: displayPath, type: entry.kind === "folder" ? "dir" : "file", size: 0 });
      if (entry.kind === "folder" && entry.path !== dirPath) visit(entry.path, displayPath);
    }
  };
  visit("", "");
  return { rows, realToDisplay, displayToReal };
}

/** Relative subpath for Graph nodes so sibling nodes show distinguishable segments
 *  instead of all truncating to the same root prefix. */
function graphNodeSubpath(nodePath: string, rootPath: string): string {
  if (!nodePath || nodePath === rootPath) return nodePath;
  if (rootPath && nodePath.startsWith(`${rootPath}/`)) {
    return nodePath.slice(rootPath.length + 1);
  }
  const slash = rootPath.lastIndexOf("/");
  if (slash > 0) {
    const rootDir = rootPath.slice(0, slash);
    if (nodePath.startsWith(`${rootDir}/`)) {
      return nodePath.slice(rootDir.length + 1);
    }
  }
  return nodePath;
}

function kindLabel(
  kind: ProgramKind | null,
  text: (en: string, zh: string) => string,
  entry?: ProgramSourceEntry | null,
) {
  if (kind === "application") {
    const label = entry?.origin === "builtin"
      ? text("Built-in application", "内置应用")
      : entry?.origin === "installed"
        ? text("Installed application", "已安装应用")
        : text("Application", "应用");
    const details = [
      label,
      applicationNoteLabel(entry?.note, text),
      entry?.enabled === false ? text("Disabled", "已停用") : "",
    ].filter(Boolean);
    return details.join(" · ");
  }
  if (kind === "runtime_primitive") return text("Agentic Programming primitive", "Agentic Programming 原语");
  if (kind === "tool") return text("Tool", "工具");
  if (!kind && entry && !entry.callable_name) return text("Source module", "源码模块");
  return text("Tool", "工具");
}

function usesApplicationIcon(entry: ProgramSourceEntry) {
  return entry.program_kind === "application" || entry.entity_kind === "harness";
}

/** A row the detail pane opens: a file, or a folder that is a Program. */
function selectable(entry: ExplorerEntry) {
  return entry.kind === "file" || Boolean(entry.program_kind || entry.callable_name);
}

export function ProgramsPage({
  embedded,
  query,
  reloadNonce,
}: {
  embedded?: boolean;
  query?: string;
  reloadNonce?: number;
} = {}) {
  const { t, text } = useTranslation();
  const router = useRouter();
  // A first visit opens on what a prefetch already read (the sidebar starts
  // it on hover and at idle); later visits on the view left last time.
  const [initialView] = useState(() => savedView.directories[""] ? savedView : { ...savedView, ...keptProgramsView() });
  const [directories, setDirectories] = useState<Record<string, ExplorerEntry[]>>(() => initialView.directories);
  const [selected, setSelected] = useState<string | null>(() => initialView.selected);
  const [logic, setLogic] = useState<LogicResponse | null>(() => catalogCache.peek<LogicResponse>("logic", initialView.selected || "") || null);
  // Until the first tree and call logic arrive their places stay empty.
  const [loadingTree, setLoadingTree] = useState(() => !initialView.directories[""]);
  const [loadingLogic, setLoadingLogic] = useState(false);
  // Only the outcome of the person's own change; reads fail quietly.
  const [error, setError] = useState("");
  const [search, setSearch] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchMode, setSearchMode] = useState<ExplorerSearchMode>("filter");
  const [fuzzySearch, setFuzzySearch] = useState(true);
  const [searchMatchIndex, setSearchMatchIndex] = useState(0);
  const [expanded, setExpanded] = useState<Set<string>>(() => initialView.expanded);
  const [view, setView] = useState<"tree" | "graph">(() => savedView.view);
  const [callExpansion, setCallExpansion] = useState<Map<string, boolean>>(new Map());
  // Another Program's call logic opens as it comes.
  const [expansionOf, setExpansionOf] = useState(selected);
  if (expansionOf !== selected) {
    setExpansionOf(selected);
    setCallExpansion(new Map());
  }
  const [reloadToken, setReloadToken] = useState(0);
  const meta = useFunctions((state) => state.meta);
  const treeRef = useRef<PierreTreeHandle>(null);
  // The row last clicked, and the Program it opened: a folder click moves
  // the tree's highlight without changing the detail, and a callable row
  // shares its logic path with its package.
  const [treeClick, setTreeClick] = useState<{ path: string; selected: string | null } | null>(null);
  // A "Show in Abilities" target, scrolled to once its row is in the tree.
  const pendingReveal = useRef<string | null>(null);
  const currentView = useRef({ directories, selected, expanded, view });
  useEffect(() => { savedView = currentView.current = { directories, selected, expanded, view }; }, [directories, selected, expanded, view]);

  const loadDirectory = useCallback(async (path: string, signal?: AbortSignal) => {
    const response = await catalogCache.read<ExplorerResponse>("explorer", path, signal);
    setDirectories(current => {
      if (current[path] === response.entries) return current;
      const next = { ...current, [path]: response.entries };
      const present = new Set(response.entries.map(entry => entry.path));
      for (const removed of current[path] || []) {
        if (present.has(removed.path)) continue;
        for (const key of Object.keys(next)) {
          if (key === removed.path || key.startsWith(`${removed.path}/`)) delete next[key];
        }
      }
      return next;
    });
    return response;
  }, []);

  // The tree and the call logic are read again when the Worker says the
  // registered Programs or the applications changed (a package loaded or
  // edited, an application installed or switched), not on a timer.
  const treeRefresh = useRef<(() => unknown) | null>(null);
  const logicRefresh = useRef<(() => unknown) | null>(null);
  useChanged(PROGRAM_TOPICS, () => Promise.all([treeRefresh.current?.(), logicRefresh.current?.()]));

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    let inFlight = false;
    let failures = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    async function revalidate() {
      if (inFlight || document.visibilityState === "hidden") return;
      clearTimeout(retry);
      inFlight = true;
      if (!currentView.current.directories[""]) setLoadingTree(true);
      try {
        const root = await loadDirectory("", controller.signal);
        if (cancelled) return;
        // "Show in Abilities" from the Applications page names an application.
        const request = takeProgramSelection();
        const requested = request
          ? resolveProgramSelection((await loadDirectory("applications", controller.signal)).entries, request)
          : null;
        if (cancelled) return;
        const initial = requested || currentView.current.selected || root.default_selection || null;
        const parents = initial ? parentPaths(initial) : [];
        const opened = [...new Set([...currentView.current.expanded, ...parents])];
        await Promise.all(opened.map(async path => {
          try { await loadDirectory(path, controller.signal); }
          catch (cause) {
            if ((cause as { status?: number }).status !== 404) throw cause;
            if (!cancelled) setDirectories(previous => {
              const next = { ...previous }; delete next[path]; return next;
            });
          }
        }));
        if (cancelled) return;
        if (requested || !currentView.current.selected) {
          setExpanded(previous => new Set([...previous, ...parents]));
          setSelected(initial);
          if (requested) pendingReveal.current = requested;
        }
        failures = 0;
        if (!cancelled) setLoadingTree(false);
      } catch (cause) {
        // The last tree stays on screen; the read is tried again quietly.
        if (!cancelled && (cause as Error).name !== "AbortError") {
          console.warn("[programs] tree read failed; trying again", cause);
          retry = setTimeout(() => { void revalidate(); }, retryDelay(failures++));
        }
      } finally {
        inFlight = false;
      }
    }
    void revalidate();
    treeRefresh.current = revalidate;
    window.addEventListener("focus", revalidate);
    document.addEventListener("visibilitychange", revalidate);
    return () => {
      cancelled = true;
      clearTimeout(retry);
      if (treeRefresh.current === revalidate) treeRefresh.current = null;
      window.removeEventListener("focus", revalidate);
      document.removeEventListener("visibilitychange", revalidate);
      controller.abort();
    };
  }, [loadDirectory, reloadToken]);

  useEffect(() => {
    let stopped = false;
    const before = useFunctions.getState().meta;
    void sharedRead("/api/programs/meta", () => jsonFetch<FunctionsMeta>("/api/programs/meta"))
      .then((next) => {
        if (stopped || useFunctions.getState().meta !== before) return;
        setProgramsMetaCache(next);
      })
      .catch((cause) => { console.warn("[programs] favorites read failed", cause); });
    return () => { stopped = true; };
  }, []);

  const treeEntriesByPath = useMemo(() => {
    const entries = new Map<string, ExplorerEntry>();
    for (const directoryEntries of Object.values(directories)) {
      for (const entry of directoryEntries) entries.set(entry.path, entry);
    }
    return entries;
  }, [directories]);
  const selectedEntry = selected ? treeEntriesByPath.get(selected) : undefined;
  const displayTree = useMemo(() => buildDisplayTree(directories, text), [directories, text]);
  const pierreEntries = displayTree.rows;
  const treeSelection = treeClick && treeClick.selected === selected && treeEntriesByPath.has(treeClick.path)
    ? treeClick.path
    : selected && !treeEntriesByPath.has(selected)
      ? [...treeEntriesByPath.values()].find(entry => entry.logic_path === selected)?.path ?? null
      : selected;
  const displayExpanded = useMemo(() => {
    const next = new Set<string>();
    for (const path of expanded) next.add(displayTree.realToDisplay.get(path) ?? path);
    return next;
  }, [expanded, displayTree.realToDisplay]);
  const displaySelection = treeSelection ? (displayTree.realToDisplay.get(treeSelection) ?? treeSelection) : null;

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    if (!selected) {
      setLogic(null);
      return () => controller.abort();
    }
    const logicPath = selectedEntry?.logic_path || selected;
    const cached = catalogCache.peek<LogicResponse>("logic", logicPath);
    setLogic(cached || null);
    setLoadingLogic(!cached);
    let inFlight = false;
    let failures = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let appliedResult: LogicResponse | undefined;
    const refreshLogic = () => {
      if (inFlight || document.visibilityState === "hidden") return;
      clearTimeout(retry);
      inFlight = true;
      void catalogCache.read<LogicResponse>("logic", logicPath, controller.signal)
      .then((result) => {
        failures = 0;
        if (!cancelled) setLoadingLogic(false);
        if (!cancelled && appliedResult !== result) {
          appliedResult = result;
          setLogic(selectedEntry ? {
            ...result,
            nodes: result.nodes.map((node) => node.id === result.root
              ? { ...node, name: selectedEntry.name, path: selectedEntry.path }
              : node),
          } : result);
        }
      })
      .catch((cause) => {
        if (!cancelled && (cause as Error).name !== "AbortError") {
          if ((cause as { status?: number }).status === 404) {
            setLogic(null);
            setSelected(null);
            setLoadingLogic(false);
            return;
          }
          // What is shown stays; the read is tried again quietly.
          console.warn("[programs] call logic read failed; trying again", cause);
          retry = setTimeout(refreshLogic, retryDelay(failures++));
        }
      })
      .finally(() => {
        inFlight = false;
      });
    };
    refreshLogic();
    logicRefresh.current = refreshLogic;
    window.addEventListener("focus", refreshLogic);
    document.addEventListener("visibilitychange", refreshLogic);
    return () => {
      cancelled = true;
      clearTimeout(retry);
      if (logicRefresh.current === refreshLogic) logicRefresh.current = null;
      window.removeEventListener("focus", refreshLogic);
      document.removeEventListener("visibilitychange", refreshLogic);
      controller.abort();
    };
  }, [selected, selectedEntry, reloadToken]);

  const selectedNode = logic?.nodes.find((node) => node.id === logic.root) ?? null;
  const invocationName = selectedEntry?.callable_name || "";
  // An application row or a tool gets the full detail; a file inside a
  // package keeps the file header over its call logic.
  const detailEntry = selectedEntry && (
    selectedEntry.program_kind === "tool"
    || (selectedEntry.program_kind === "application" && selectedEntry.path.split("/").length === 2)
  ) ? selectedEntry : undefined;
  const launcher = useApplicationLauncher(() => router.push("/chat"));
  const { applications: applicationDefinitions } = useApplicationList();
  useEffect(() => { void refreshApplications().catch(() => undefined); }, []);
  const [changing, setChanging] = useState(false);
  const definition = detailEntry?.program_kind === "application"
    ? applicationDefinitions.find((item) => detailEntry.application_id
      ? item.id === detailEntry.application_id
      : detailEntry.origin === "builtin" && item.builtin && item.id === detailEntry.name)
    : undefined;
  const programWindow: ProgramWindow | null = definition ? {
    label: definition.scope === "project"
      ? text("Opens in a tab, uses the bound project's files", "在标签页中打开，使用绑定项目的文件")
      : text("Opens in a tab", "在标签页中打开"),
    permissions: applicationPermissions(definition.capabilities, text),
    open: () => void launcher.launch(definition),
  } : detailEntry?.origin === "builtin" && detailEntry.name === "browser" ? {
    label: text("Opens as a browser tab", "作为浏览器标签页打开"),
    permissions: "",
    open: () => { useCenterTabs.getState().openBuiltinTab("browser"); router.push("/chat"); },
  } : null;
  const resolvedAppEnabled = detailEntry?.program_kind === "application"
    ? (detailEntry.enabled !== undefined ? detailEntry.enabled : definition?.enabled)
    : undefined;
  const detailPinKey = invocationName || (
    detailEntry?.program_kind === "application" && (definition || detailEntry.application_id || programWindow)
      ? appPinKey(definition?.id || detailEntry.application_id || detailEntry.name)
      : ""
  );
  const isPinned = Boolean(detailPinKey) && (meta?.favorites || []).includes(detailPinKey);
  const callTree = useMemo(() => logic ? buildCallTreeRows(logic, 256, callExpansion) : { rows: [], truncated: false }, [logic, callExpansion]);
  const graphLayout = useMemo(() => logic ? buildGraphLayout(logic) : null, [logic]);
  const searchMatches = useMemo(() => {
    if (!search.trim()) return [];
    return [...treeEntriesByPath.values()]
      .filter((entry) =>
        matchingIndexes(entry.name, search, fuzzySearch)
        || matchingIndexes(catalogLabel(entry, text), search, fuzzySearch)
        || Boolean(entry.title && matchingIndexes(entry.title, search, fuzzySearch))
        || Boolean(entry.title_zh && matchingIndexes(entry.title_zh, search, fuzzySearch))
      )
      .sort((left, right) => left.path.localeCompare(right.path));
  }, [fuzzySearch, search, text, treeEntriesByPath]);
  const searchEntries = useMemo(
    () => searchMatches.map((entry): PierreTreeEntry => ({
      path: displayTree.realToDisplay.get(entry.path) ?? entry.path,
      type: entry.kind === "folder" ? "dir" : "file",
      size: 0,
    })),
    [searchMatches, displayTree.realToDisplay],
  );
  const currentSearchPath = searchMatches.length
    ? searchMatches[searchMatchIndex % searchMatches.length].path
    : null;
  const currentSearchDisplayPath = currentSearchPath
    ? (displayTree.realToDisplay.get(currentSearchPath) ?? currentSearchPath)
    : null;

  useEffect(() => {
    setSearchMatchIndex(0);
  }, [search, fuzzySearch, searchMode]);

  useEffect(() => {
    if (!search.trim()) return;
    const selectableMatches = searchMatches.filter(selectable);
    if (selectableMatches.length === 1) {
      const only = selectableMatches[0];
      const next = only.logic_path || only.path;
      setSelected((current) => (current === next ? current : next));
    } else if (!selected && selectableMatches.length > 0) {
      const first = selectableMatches[0];
      setSelected(first.logic_path || first.path);
    }
  }, [search, searchMatches, selected]);

  useEffect(() => {
    if (!currentSearchPath) return;
    const parents = parentPaths(currentSearchPath);
    setExpanded((previous) => new Set([...previous, ...parents]));
    const revealTarget = displayTree.realToDisplay.get(currentSearchPath) ?? currentSearchPath;
    const timer = setTimeout(() => treeRef.current?.reveal(revealTarget));
    return () => clearTimeout(timer);
  }, [currentSearchPath, displayTree.realToDisplay]);

  useEffect(() => {
    const path = pendingReveal.current;
    if (!path) return;
    const revealTarget = displayTree.realToDisplay.get(path) ?? path;
    if (!pierreEntries.some(entry => entry.path === revealTarget)) return;
    const timer = setTimeout(() => { if (treeRef.current?.reveal(revealTarget)) pendingReveal.current = null; });
    return () => clearTimeout(timer);
  }, [pierreEntries, displayTree.realToDisplay]);

  useEffect(() => {
    if (query === undefined) return;
    setSearch(query);
    setSearchOpen(Boolean(query.trim()));
    if (query.trim()) setSearchMode("filter");
  }, [query]);

  useEffect(() => {
    if (!reloadNonce) return;
    void (async () => {
      await fetch("/api/programs/refresh", { method: "POST" }).catch(() => undefined);
      setReloadToken((value) => value + 1);
    })();
  }, [reloadNonce]);

  async function loadOpenedDirectory(path: string) {
    const entry = treeEntriesByPath.get(path);
    if (!entry || entry.kind !== "folder" || !entry.has_children) return;
    // The person opened this folder: a folder that cannot be read says so.
    try {
      await loadDirectory(path);
    } catch (cause) {
      console.warn(`[programs] folder read failed: ${path}`, cause);
      setError(text("Folder could not be loaded.", "无法加载文件夹。"));
    }
  }

  function changeExpanded(nextDisplay: Set<string>) {
    const next = new Set<string>();
    for (const path of nextDisplay) next.add(displayTree.displayToReal.get(path) ?? path);
    setExpanded(next);
    for (const path of next) if (!directories[path]) void loadOpenedDirectory(path);
  }

  function selectRow(displayOrRealPath: string) {
    const path = displayTree.displayToReal.get(displayOrRealPath) ?? displayOrRealPath;
    const entry = treeEntriesByPath.get(path);
    if (!entry) return;
    const canSelect = selectable(entry);
    const next = canSelect ? entry.logic_path || entry.path : selected;
    setTreeClick({ path, selected: next });
    if (next !== selected) setSelected(next);
    if (canSelect && isPhoneViewport()) showRailContent(PROGRAMS_RAIL);
  }

  async function navigateToGraphNode(node: { id: string; path: string }) {
    const targetPath = node.path || node.id;
    if (!targetPath || targetPath === selected) return;
    const parents = parentPaths(targetPath);
    if (parents.length > 0) {
      setExpanded((previous) => new Set([...previous, ...parents]));
      await Promise.all(parents.map(async (dir) => {
        if (!directories[dir]) {
          try { await loadDirectory(dir); } catch { /* ignore unloaded parent */ }
        }
      }));
    }
    setTreeClick({ path: targetPath, selected: targetPath });
    setSelected(targetPath);
    pendingReveal.current = targetPath;
  }

  function moveSearchResult(delta: number) {
    if (!searchMatches.length) return;
    setSearchMatchIndex((index) => (index + delta + searchMatches.length) % searchMatches.length);
  }

  function renderTree() {
    if (loadingTree) return <DelayedLoading loading className="p-3" rows={6} compact />;
    // Filtering shows the matches under their folders, as Files does.
    if (search.trim() && searchMode === "filter") {
      if (!searchMatches.length) return <div className={fileStyles.treeHint}>{text("No matches", "无匹配")}</div>;
      return <PierreSearchTree ref={treeRef} columns={false} readOnly matches={searchEntries} currentPath={currentSearchDisplayPath}
        query={!fuzzySearch ? search : undefined} onSelect={selectRow} />;
    }
    return <PierreFileTree ref={treeRef} columns={false} readOnly entries={pierreEntries} expanded={displayExpanded} selected={displaySelection}
      query={search.trim() && !fuzzySearch ? search : undefined}
      onExpandedChange={changeExpanded} onSelect={selectRow} />;
  }

  async function refreshPrograms() {
    await fetch("/api/programs/refresh", { method: "POST" }).catch(() => undefined);
    setReloadToken((value) => value + 1);
  }

  async function togglePin() {
    if (!detailPinKey) return;
    await togglePinnedKey(detailPinKey);
  }

  async function setEnabled(entry: ExplorerEntry, enabled: boolean) {
    const id = entry.application_id || entry.name;
    setChanging(true);
    setError("");
    try {
      await applicationRequest(`/api/applications/${encodeURIComponent(id)}`, "PATCH", { enabled });
      await refreshApplications({ fresh: true }).catch(() => undefined);
      await refreshPrograms();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setChanging(false);
    }
  }

  const useInChat = () => router.push(`/chat?${new URLSearchParams({ run: invocationName, cat: selectedNode?.program_kind || "" })}`);
  const loadStateLine = selectedEntry?.load_state && (selectedEntry.load_state !== "loaded" || selectedEntry.load_note) ? (
    <ProgramLoadState key={selectedEntry.path} entry={selectedEntry} />
  ) : null;

  const renderCallLogic = (logic: LogicResponse, { hideHeading = false }: { hideHeading?: boolean } = {}) => <>
                {logic.analysis_kind === "function_calls" ? <div className={styles.logicDisclaimer}>{text("Current source · possible function calls, not execution order · refreshes automatically. External libraries and object methods are not expanded.", "当前源码 · 展示可能的函数调用，不代表执行顺序 · 自动刷新。外部库与对象方法不展开。")}</div> : null}
                {logic.analysis_complete === false ? <div className={styles.analysisWarning} role="status">{text(`Incomplete analysis: ${logic.analysis_warnings?.join(", ")}`, `分析不完整：${logic.analysis_warnings?.join("、")}`)}</div> : null}
                <div className={styles.logicToolbar}>
                  <div>
                    {!hideHeading && <strong>{text("Call logic", "调用逻辑")}</strong>}
                    <small>{logic.analysis_kind === "function_calls" ? text("Source-derived function calls", "从当前源码识别的函数调用") : text("Static Program imports and Agentic Programming calls", "静态 Program import 与 Agentic Programming 调用")}</small>
                  </div>
                  <ToggleGroup type="single" variant="segmented" value={view} onValueChange={(value: string) => { if (value) setView(value as typeof view); }} aria-label={text("Call logic view", "调用逻辑视图")}>
                    <ToggleGroupItem value="tree"><GitBranch size={14} />{text("Call tree", "调用树")}</ToggleGroupItem>
                    <ToggleGroupItem value="graph"><Network size={14} />{text("Graph", "调用图")}</ToggleGroupItem>
                  </ToggleGroup>
                </div>
                {view === "tree" ? (
                  <div className={styles.callTree} data-testid="programs-call-tree">
                    {callTree.rows.map(({ key, node, depth, cycle, reference, ancestorContinuations, isLast, conditional, expandable, isExpanded }) => {
                      const Row = expandable ? "button" : "div";
                      const relationLabel = conditional
                        ? text("conditional", "条件调用")
                        : cycle
                          ? text("cycle", "循环调用")
                          : reference
                            ? text("reference", "重复引用")
                            : depth === 0
                              ? text("root", "入口")
                              : depth === 1
                                ? text("direct", "直接调用")
                                : text("transitive", "间接调用");
                      return <Row key={key} type={expandable ? "button" : undefined} aria-expanded={expandable ? isExpanded : undefined} onClick={expandable ? () => setCallExpansion(current => new Map(current).set(node.id, !isExpanded)) : undefined} className={`${styles.callRow} ${expandable ? styles.callToggle : ""} ${depth === 0 ? styles.callRoot : ""} ${reference ? styles.callReference : ""}`} style={{ "--call-depth": depth } as CSSProperties} data-edge-target={depth ? node.id : undefined}>
                      {depth > 0 ? <span className={styles.callGuides} aria-hidden="true">
                        {ancestorContinuations.map((continues, index) => <i key={index} className={continues ? styles.callGuideActive : ""} />)}
                        <i className={isLast ? styles.callGuideLast : styles.callGuideBranch} />
                      </span> : null}
                      <span className={styles.callIcon}>{expandable ? (isExpanded ? <ChevronDown size={16} aria-hidden="true" /> : <ChevronRight size={16} aria-hidden="true" />) : usesApplicationIcon(node) ? <Boxes size={16} /> : node.program_kind ? <Wrench size={16} /> : <FileCode size={16} />}</span><span className={styles.callLabel}><strong>{node.name}</strong><small>{node.path}</small></span><em>{relationLabel}</em>
                    </Row>;})}
                    {callTree.truncated ? <div className={styles.noCalls}>{text("Additional references are hidden.", "其余引用已隐藏。")}</div> : null}
                    {logic.nodes.length === 1 && logic.analysis_complete !== false ? <div className={styles.noCalls}>{text("This Program has no detected Program or Agentic Programming calls.", "未检测到这个 Program 对其他 Program 或 Agentic Programming 原语的调用。")}</div> : null}
                  </div>
                ) : (
                  <div className={styles.callGraph} data-testid="programs-call-graph">
                    {graphLayout ? <div className="min-w-[100%] relative" style={{ width: graphLayout.width, height: graphLayout.height }} aria-label={text("Program dependency graph", "Program 依赖图") }>
                      <svg className={`${styles.graphLines} absolute inset-[0] overflow-visible`} width={graphLayout.width} height={graphLayout.height} aria-hidden="true">
                        <defs><marker id="program-graph-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0 L8 4 L0 8 Z" /></marker></defs>
                        {graphLayout.edges.map(({ source, target }) => {
                          const x1 = source.x + GRAPH_NODE_WIDTH;
                          const y1 = source.y + GRAPH_NODE_HEIGHT / 2;
                          const x2 = target.x;
                          const y2 = target.y + GRAPH_NODE_HEIGHT / 2;
                          const sameColumn = source.x === target.x;
                          const skip = x2 - x1 > GRAPH_NODE_WIDTH + 24;
                          const bend = Math.max(16, (x2 - x1) / 2);
                          const d = sameColumn
                            ? `M ${x1} ${y1} C ${x1 + 22} ${y1}, ${x1 + 22} ${y2}, ${x1} ${y2}`
                            : `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
                          return <path key={`${source.id}->${target.id}`} className={skip ? styles.graphSkipEdge : undefined} data-edge={`${source.id}->${target.id}`} d={d} strokeDasharray={logic.edges.some((edge) => edge.source === source.id && edge.target === target.id && edge.kind === "conditional") ? "5 4" : undefined} markerEnd="url(#program-graph-arrow)" />;
                        })}
                      </svg>
                      {graphLayout.nodes.map((node) => {
                        const isRoot = node.id === logic.root;
                        const subpath = graphNodeSubpath(node.path, logic.root);
                        return (
                          <button
                            key={node.id}
                            type="button"
                            className={cn(styles.graphNode, isRoot && styles.graphRoot, !isRoot && styles.graphNodeClickable)}
                            style={{ left: node.x, top: node.y }}
                            data-graph-node={node.id}
                            data-tip={node.path}
                            onClick={() => { void navigateToGraphNode(node); }}
                          >
                            <span className={styles.graphNodeIcon}>{usesApplicationIcon(node) ? <Boxes size={16} /> : node.program_kind ? <Wrench size={16} /> : <FileCode size={16} />}</span>
                            <span><strong>{node.name}</strong><small>{subpath}</small></span>
                          </button>
                        );
                      })}
                    </div> : null}
                  </div>
                )}
  </>;

  const workspace = (
        <RailSplit railKey={PROGRAMS_RAIL} className={styles.workspace}>
          <SecondaryRail railKey={PROGRAMS_RAIL} id="programs-rail" as="aside" label={text("Programs catalog", "Programs 目录")} className={styles.catalog} data-testid="programs-explorer">
            {/* Embedded: the hub header owns search + refresh, so the
                48px explorer header would only repeat the refresh button. */}
            {!embedded && <ExplorerHeader
              rootName="Programs"
              rootPath={ROOT_LABEL}
              showRootPath={false}
              hideSearch={false}
              searchOpen={searchOpen}
              onSearchOpenChange={setSearchOpen}
              query={search}
              onQueryChange={setSearch}
              mode={searchMode}
              onModeChange={setSearchMode}
              fuzzy={fuzzySearch}
              onFuzzyChange={setFuzzySearch}
              resultCount={searchMatches.length}
              resultIndex={searchMatches.length ? searchMatchIndex % searchMatches.length : 0}
              onMoveResult={moveSearchResult}
              actions={
                <HoverTip label={text("Refresh", "刷新")}>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    aria-label={text("Refresh", "刷新")}
                    onClick={() => { void refreshPrograms(); }}
                  >
                    <RefreshCw aria-hidden />
                  </Button>
                </HoverTip>
              }
            />}
            <div className={styles.tree}>{renderTree()}</div>
          </SecondaryRail>
          <section className="min-w-0 min-h-0 relative overflow-auto">
            {error ? <div className={styles.loadState} role="alert">{error}</div> : null}
            {loadingTree && !selected ? (
              <DelayedLoading loading className="mx-auto w-[min(100%,_1040px)] px-[30px] py-[24px]" rows={5} />
            ) : !selected ? (
              <ManageEmptyState
                compact
                icon={<Network />}
                title={text("No Programs found", "没有找到 Program")}
                description={text("Install an application or add a Tool.", "安装一个应用，或添加 Tool。")}
              />
            ) : loadingLogic || !logic || !selectedNode ? (
              <DelayedLoading loading={loadingLogic} className="mx-auto w-[min(100%,_1040px)] px-[30px] py-[24px]" rows={4} />
            ) : (
              <div className={`${styles.logicContent} w-[min(100%,_1040px)] m-[0_auto] p-[24px_30px_60px]`}>
                <div className={styles.breadcrumb}>{selectedNode.path}</div>
                {selectedNode.entity_kind === "harness" && <div className={styles.harnessNote}>
                  <p>{text(`Source: ${selectedNode.source_path}`, `来源：${selectedNode.source_path}`)}</p>
                  <p>{text("Manage this application from the CLI environment that owns its dependencies. Packaged Desktop dependencies are read-only.", "在拥有此应用依赖的 CLI 环境中管理。打包桌面版的依赖环境只读。")}</p>
                  {selectedNode.management_commands && selectedNode.management_commands.length > 0 && (
                    <div className="mt-2 overflow-hidden rounded-md border border-border bg-bg-secondary">
                      <div className="flex items-center justify-between border-b border-border px-2.5 py-1">
                        <span className="text-fs-2xs font-medium text-text-muted">{text("Commands", "命令")}</span>
                        <CopyButton
                          value={selectedNode.management_commands.join("\n")}
                          label={text("Copy commands", "复制命令")}
                        />
                      </div>
                      <pre className="m-0 overflow-x-auto px-2.5 py-2 font-mono text-fs-xs text-text-primary">
                        {selectedNode.management_commands.join("\n")}
                      </pre>
                    </div>
                  )}
                </div>}
                {launcher.dialog}
                {detailEntry ? (
                  <ProgramDetail
                    entry={detailEntry}
                    path={selectedNode.path}
                    window={programWindow}
                    invocationName={invocationName}
                    canPin={Boolean(detailPinKey)}
                    isPinned={isPinned}
                    onPin={() => void togglePin()}
                    onUse={useInChat}
                    enabled={resolvedAppEnabled}
                    onEnabled={detailEntry.program_kind === "application" && resolvedAppEnabled !== undefined
                      ? (enabled) => void setEnabled(detailEntry, enabled)
                      : null}
                    busy={changing}
                    status={loadStateLine}
                    callLogicCount={callLogicSummary(logic, text)}
                    callLogic={renderCallLogic(logic, { hideHeading: true })}
                  />
                ) : <>
                  <div className={styles.entityHeader}>
                    <span className={styles.entityIcon}>{usesApplicationIcon(selectedEntry || selectedNode) ? <Boxes size={20} /> : invocationName ? <Wrench size={20} /> : <FileCode size={20} />}</span>
                    <div><h2>{selectedNode.name}</h2><p>{kindLabel(selectedNode.program_kind, text, selectedEntry || selectedNode)}</p></div>
                    {invocationName ? (
                      <div className="flex items-center gap-[6px]">
                        <Button
                          variant="ghost"
                          size="icon"
                          aria-label={isPinned ? text("Unpin from sidebar", "从侧栏取消固定") : text("Pin to sidebar", "固定到侧栏")}
                          data-tip={isPinned ? text("Unpin from sidebar", "从侧栏取消固定") : text("Pin to sidebar", "固定到侧栏")}
                          aria-pressed={isPinned}
                          onClick={() => void togglePin()}
                        >
                          <Pin size={16} className={isPinned ? "text-primary" : "text-text-muted"} fill={isPinned ? "currentColor" : "none"} aria-hidden />
                        </Button>
                        <Button onClick={useInChat}>{text("Use", "使用")}</Button>
                      </div>
                    ) : null}
                  </div>
                  {loadStateLine}
                  <div className="mt-[20px]">{renderCallLogic(logic)}</div>
                </>}
              </div>
            )}
          </section>
        </RailSplit>
  );

  if (embedded) return workspace;

  return (
    <div className="main">
      <div className={managePageStyles.view}>
        <ManagePageHeader
          title={t("nav.programs")}
          railToggle={(
            <RailToggle
              railKey={PROGRAMS_RAIL}
              controls="programs-rail"
              label={{
                collapse: text("Collapse Programs", "收起程序目录"),
                expand: text("Expand Programs", "展开程序目录"),
              }}
            />
          )}
        />
        {workspace}
      </div>
    </div>
  );
}
