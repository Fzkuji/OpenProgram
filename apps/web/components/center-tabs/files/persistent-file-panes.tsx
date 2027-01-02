"use client";
import { memo, useEffect, useMemo, useState, type ComponentType, type CSSProperties } from "react";
import { FileTextIcon } from "@/components/animated-icons";
import { Button } from "@/components/ui/button";
import type { FileSectionNavigation } from "@/lib/tabs/panes/file-section-requests";
import { useTranslation } from "@/lib/i18n";
import { FileTabPane } from "./file-tab-pane";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useHeldFilePanes } from "@/lib/tabs/panes/held-file-panes";
import styles from "./persistent-file-panes.module.css";

type LoadedDocumentWindow = ComponentType<{
  projectId: string;
  path: string;
  sessionId?: string;
  readOnly?: boolean;
  paneVisible?: boolean;
  sectionNavigation?: FileSectionNavigation;
  previewSessionId?: string;
  line?: number;
  lineSequence?: number;
}>;

type FilePaneTab = { id: string; kind: string; projectId?: string; path?: string; readOnly?: boolean; fileSessionId?: string; previewOwnerSessionId?: string; scrollToLine?: number; scrollSequence?: number };
function documentKey(tab: FilePaneTab): string | null {
  if (tab.kind !== "file" || !tab.path) return null;
  return tab.readOnly && tab.fileSessionId ? `attachment:${tab.fileSessionId}:${tab.path}`
    : tab.projectId ? `project:${tab.projectId}:${tab.path}` : null;
}

const HIDDEN_FILE_PANE: CSSProperties = {
  position: "absolute",
  inset: 0,
  display: "flex",
  flexDirection: "column",
  minWidth: 0,
  minHeight: 0,
  overflow: "hidden",
  contentVisibility: "hidden",
  opacity: 0,
  zIndex: -1,
};

export const PersistentFilePanes = memo(function PersistentFilePanes({ tabs: openTabs, activeFileIds, layouts, directDocumentWindow }: { tabs: FilePaneTab[]; activeFileIds: Set<string>; layouts: Map<string, { className: string; style?: CSSProperties }>; directDocumentWindow?: LoadedDocumentWindow | null }) {
  // A closed tab's pane stays mounted until its document is saved, unless
  // the document is open again in a tab of its own.
  const heldPanes = useHeldFilePanes();
  const tabs = useMemo(() => {
    const open = new Set(openTabs.map(documentKey));
    const kept = heldPanes.filter(entry => !open.has(documentKey(entry.tab)));
    return kept.length ? [...openTabs, ...kept.map(entry => entry.tab)] : openTabs;
  }, [openTabs, heldPanes]);
  const leaving = useMemo(
    () => new Map(heldPanes.flatMap(entry => entry.frame && !openTabs.some(tab => tab.id === entry.tab.id) ? [[entry.tab.id, entry.frame] as const] : [])),
    [heldPanes, openTabs],
  );
  const requests = useCenterTabs(state => state.fileSectionRequests);
  const consume = useCenterTabs(state => state.consumeFileSection);
  const [visited, setVisited] = useState<{ key: string; direct: LoadedDocumentWindow | null }[]>([]);
  const [preferred, setPreferred] = useState<Record<string, string>>({});
  const { text } = useTranslation();
  useEffect(() => {
    setVisited(current => {
      const alive = new Set(tabs.map(documentKey));
      const next = current.filter(entry => alive.has(entry.key));
      for (const tab of tabs) {
        const key = documentKey(tab);
        if (key && activeFileIds.has(tab.id) && !next.some(entry => entry.key === key)) {
          // Lock each pane's renderer mode on first mount so an idle preload
          // resolving later never swaps `<FileTabPane>` -> `<DirectWindow>`.
          next.push({ key, direct: directDocumentWindow ?? null });
        }
      }
      return next.length === current.length && next.every((entry, index) => current[index]?.key === entry.key) ? current : next;
    });
  }, [tabs, activeFileIds, directDocumentWindow]);
  useEffect(() => {
    setPreferred(current => {
      let next: Record<string, string> | null = null;
      for (const tab of tabs) {
        const key = documentKey(tab);
        if (key && activeFileIds.has(tab.id) && requests[tab.id] && current[key] !== tab.id) {
          if (!next) next = { ...current };
          next[key] = tab.id;
        }
      }
      return next ?? current;
    });
  }, [requests, tabs, activeFileIds]);
  return <>{visited.map(({ key, direct: DirectWindow }) => {
    const aliases = tabs.filter(tab => documentKey(tab) === key);
    const active = aliases.filter(tab => activeFileIds.has(tab.id));
    const requested = active.filter(tab => requests[tab.id]).sort((a, b) => requests[b.id].sequence - requests[a.id].sequence)[0];
    const tab = requested ?? active.find(tab => tab.id === preferred[key]) ?? active[0] ?? aliases[0];
    if (!tab?.path) return null;
    const isLeaving = leaving.has(tab.id);
    const isVisible = active.length > 0;
    const visibleStyle = (id: string): CSSProperties => ({ ...layouts.get(id)?.style, minWidth: 0, minHeight: 0 });
    // One physical editor per document identity, retained when its tab alias
    // changes. A second native engine cannot acquire the same revision lease.
    // Inactive panes stay alive via `content-visibility: hidden` (non-inherited,
    // zero subtree restyle) and omit `data-file-pane-id` so transitions and
    // recorders only see visible panes.
    const marker = isLeaving
      ? { "data-file-pane-leaving": tab.id }
      : isVisible
        ? { "data-file-pane-id": tab.id }
        : { "data-file-pane-hidden": tab.id, "aria-hidden": true as const };
    const paneProps = {
      projectId: tab.projectId || "",
      path: tab.path,
      sessionId: tab.fileSessionId,
      readOnly: tab.readOnly,
      paneVisible: isVisible,
      previewSessionId: tab.previewOwnerSessionId,
      line: tab.scrollToLine,
      lineSequence: tab.scrollSequence,
      sectionNavigation: requests[tab.id] ? { request: requests[tab.id], consume: (sequence: number) => consume(tab.id, sequence) } : undefined,
    };
    return <div key={key} style={{ display: "contents" }}>
      <div {...marker} data-page-surface="" className={isLeaving ? "center-canvas-content" : layouts.get(tab.id)?.className}
        style={isLeaving ? { position: "absolute", ...leaving.get(tab.id), minWidth: 0, minHeight: 0, overflow: "hidden", borderRadius: "var(--radius-2xl)", display: "flex", flexDirection: "column", pointerEvents: "none" } : isVisible ? visibleStyle(tab.id) : HIDDEN_FILE_PANE}>
        {DirectWindow ? <DirectWindow {...paneProps} /> : <FileTabPane {...paneProps} />}
      </div>
      {active.filter(alias => alias.id !== tab.id).map(alias => <div key={alias.id} data-file-pane-id={alias.id} data-page-surface="" className={layouts.get(alias.id)?.className} style={visibleStyle(alias.id)}>
        <div className={styles.duplicate}><FileTextIcon size={24} aria-hidden /><span>{text("This file is open in another pane.", "此文件已在另一栏打开。")}</span>
          <Button type="button" variant="elevated" onClick={() => setPreferred(current => ({ ...current, [key]: alias.id }))}>{text("Show here", "在此显示")}</Button>
        </div>
      </div>)}
    </div>;
  })}</>;
});

const IDLE_OFFICE_PREWARM_DELAY_MS = 2_500;
const OFFICE_INTENT_PATH_RE = /\.(docx|pptx|xlsx|odt|odp|ods|doc|ppt|xls|docm|dotx|dotm|xlsm|xltx|xltm|xlsb|pptm|potx|potm|ppsx|ppsm|pps|ott|ots|otp|rtf|wps|et|dps)$/i;
const ABSOLUTE_PATH_RE = /^(?:\/|[a-zA-Z]:[\\/])/;

let documentWindowPreload: Promise<LoadedDocumentWindow | null> | null = null;
let resolvedDocumentWindow: LoadedDocumentWindow | null = null;
function preloadDocumentWindowChunk(): Promise<LoadedDocumentWindow | null> {
  if (resolvedDocumentWindow) return Promise.resolve(resolvedDocumentWindow);
  return (documentWindowPreload ??= import("@/components/files/surfaces/document-window")
    .then((mod) => {
      resolvedDocumentWindow = mod.DocumentWindow;
      return mod.DocumentWindow;
    })
    .catch(() => {
      documentWindowPreload = null;
      return null;
    }));
}

let projectContextLoader: Promise<{
  resolveProjectId: () => string | null;
  resolveSessionId: () => string | null;
}> | null = null;

function loadProjectContext() {
  return (projectContextLoader ??= Promise.all([
    import("@/lib/session-store"),
    import("@/lib/projects/list-projects"),
  ]).then(([sessionMod, projectsMod]) => ({
    resolveSessionId: () => sessionMod.useSessionStore.getState().currentSessionId ?? null,
    resolveProjectId: () => {
      const state = sessionMod.useSessionStore.getState();
      const sessionId = state.currentSessionId ?? null;
      const pending = state.activeChatKey ? state.pendingProjectsByChat[state.activeChatKey] ?? null : null;
      const data = projectsMod.peekSessionProjects<{
        session_id?: string | null;
        projects?: { id: string; path?: string | null; is_default?: boolean }[] | null;
        current_project_id?: string | null;
        status?: string;
      }>(sessionId, "fresh");
      if (!data || data.status === "error" || !Array.isArray(data.projects)) return null;
      const wantId = (!sessionId ? pending : null) ?? data.current_project_id;
      const cur = data.projects.find((p) => p.id === wantId) ?? data.projects.find((p) => p.is_default);
      return cur?.path ? cur.id : null;
    },
  })).catch(() => {
    projectContextLoader = null;
    return { resolveProjectId: () => null, resolveSessionId: () => null };
  }));
}

/** Extract an Office file path from a pointer event (including Shadow DOM file-tree rows). */
export function extractOfficeIntentTarget(event: Event): { path: string; absolute: boolean } | null {
  const nodes = typeof event.composedPath === "function"
    ? event.composedPath()
    : event.target ? [event.target] : [];
  for (const node of nodes) {
    if (!node || typeof node !== "object" || !("getAttribute" in node)) continue;
    const el = node as Element;
    const itemPath = el.getAttribute("data-item-path");
    if (itemPath) {
      if (el.getAttribute("data-item-type") === "folder" || itemPath.endsWith("/")) return null;
      const normalized = itemPath.replace(/\/$/, "");
      return OFFICE_INTENT_PATH_RE.test(normalized)
        ? { path: normalized, absolute: ABSOLUTE_PATH_RE.test(normalized) }
        : null;
    }
    const filePath = el.getAttribute("data-file-path") || el.getAttribute("data-path");
    if (filePath && !filePath.endsWith("/") && OFFICE_INTENT_PATH_RE.test(filePath)) {
      return { path: filePath, absolute: ABSOLUTE_PATH_RE.test(filePath) };
    }
  }
  return null;
}

function activeProjectIdFromTabs(): string | null {
  const { tabs, activeId } = useCenterTabs.getState();
  const active = tabs.find((tab) => tab.id === activeId);
  if (active?.kind === "file" && active.projectId) return active.projectId;
  for (const tab of tabs) {
    if (tab.kind === "file" && tab.projectId) return tab.projectId;
  }
  return null;
}

/** Memoized adapter keyed on primitive layout signatures so AppShell never
 *  allocates fresh Set/Map props or pulls JSON/Map plumbing into the initial shell chunk. */
export const CenterFilePanes = memo(function CenterFilePanes({
  tabs,
  activeFileIdsKey,
  fileLayoutsJson,
}: {
  tabs: FilePaneTab[];
  activeFileIdsKey: string;
  fileLayoutsJson: string;
}) {
  useEffect(() => {
    if (typeof window === "undefined" || typeof document === "undefined") return;
    let cancelled = false;
    let idleHandle: number | null = null;
    const warmOnIdle = () => {
      idleHandle = null;
      if (cancelled || document.visibilityState === "hidden") return;
      preloadDocumentWindowChunk();
      void import("@/lib/documents/office-editor")
        .then((mod) => mod.prewarmOfficeRuntimeOnIdle?.())
        .catch(() => undefined);
    };
    const timer = setTimeout(() => {
      if (cancelled) return;
      if (typeof requestIdleCallback === "function") {
        idleHandle = requestIdleCallback(() => warmOnIdle(), { timeout: 2_000 });
      } else {
        warmOnIdle();
      }
    }, IDLE_OFFICE_PREWARM_DELAY_MS);

    let lastHoveredPath = "";
    const handlePointerIntent = (event: Event, warmPreview: boolean) => {
      const target = extractOfficeIntentTarget(event);
      if (!target) {
        if (!warmPreview) lastHoveredPath = "";
        return;
      }
      if (!warmPreview && target.path === lastHoveredPath) return;
      if (!warmPreview) lastHoveredPath = target.path;
      preloadDocumentWindowChunk();
      void import("@/lib/documents/office-editor").then(async (mod) => {
        if (cancelled) return;
        let projectId: string | null = null;
        let sessionId: string | null = null;
        if (warmPreview) {
          if (target.absolute) {
            sessionId = (await loadProjectContext()).resolveSessionId();
          } else {
            projectId = activeProjectIdFromTabs() ?? (await loadProjectContext()).resolveProjectId();
          }
        }
        mod.prefetchOfficeDocumentIntent?.({
          path: target.path,
          projectId,
          sessionId,
          warmPreview,
        });
      }).catch(() => undefined);
    };

    const onPointerOver = (event: Event) => handlePointerIntent(event, false);
    const onPointerDown = (event: Event) => handlePointerIntent(event, true);
    document.addEventListener("pointerover", onPointerOver, { passive: true });
    document.addEventListener("pointerdown", onPointerDown, { passive: true });
    return () => {
      cancelled = true;
      clearTimeout(timer);
      if (idleHandle !== null && typeof cancelIdleCallback === "function") {
        cancelIdleCallback(idleHandle);
      }
      document.removeEventListener("pointerover", onPointerOver);
      document.removeEventListener("pointerdown", onPointerDown);
    };
  }, []);

  const activeFileIds = useMemo(
    () => new Set(activeFileIdsKey ? activeFileIdsKey.split("\0") : []),
    [activeFileIdsKey],
  );
  const layouts = useMemo(
    () => new Map<string, { className: string; style?: CSSProperties }>(
      fileLayoutsJson
        ? (JSON.parse(fileLayoutsJson) as [string, { className: string; style: CSSProperties }][])
        : [],
    ),
    [fileLayoutsJson],
  );
  return <PersistentFilePanes tabs={tabs} layouts={layouts} activeFileIds={activeFileIds} directDocumentWindow={resolvedDocumentWindow} />;
});
