"use client";
import { memo, useEffect, useMemo, useState, type CSSProperties } from "react";
import { FileTextIcon } from "@/components/animated-icons";
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { FileTabPane } from "./file-tab-pane";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useHeldFilePanes } from "@/lib/tabs/panes/held-file-panes";
import styles from "./persistent-file-panes.module.css";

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

export const PersistentFilePanes = memo(function PersistentFilePanes({ tabs: openTabs, activeFileIds, layouts }: { tabs: FilePaneTab[]; activeFileIds: Set<string>; layouts: Map<string, { className: string; style?: CSSProperties }> }) {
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
  const [visited, setVisited] = useState<string[]>([]);
  const [preferred, setPreferred] = useState<Record<string, string>>({});
  const { text } = useTranslation();
  useEffect(() => {
    setVisited(current => {
      const alive = new Set(tabs.map(documentKey));
      const next = current.filter(key => alive.has(key));
      for (const tab of tabs) {
        const key = documentKey(tab);
        if (key && activeFileIds.has(tab.id) && !next.includes(key)) next.push(key);
      }
      return next.length === current.length && next.every((key, index) => current[index] === key) ? current : next;
    });
  }, [tabs, activeFileIds]);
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
  return <>{visited.map(key => {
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
    return <div key={key} style={{ display: "contents" }}>
      <div {...marker} data-page-surface="" className={isLeaving ? "center-canvas-content" : layouts.get(tab.id)?.className}
        style={isLeaving ? { position: "absolute", ...leaving.get(tab.id), minWidth: 0, minHeight: 0, overflow: "hidden", borderRadius: "var(--radius-2xl)", display: "flex", flexDirection: "column", pointerEvents: "none" } : isVisible ? visibleStyle(tab.id) : HIDDEN_FILE_PANE}>
        <FileTabPane projectId={tab.projectId || ""} path={tab.path} sessionId={tab.fileSessionId} readOnly={tab.readOnly} paneVisible={isVisible} previewSessionId={tab.previewOwnerSessionId} line={tab.scrollToLine} lineSequence={tab.scrollSequence} sectionNavigation={requests[tab.id] ? { request: requests[tab.id], consume: sequence => consume(tab.id, sequence) } : undefined} />
      </div>
      {active.filter(alias => alias.id !== tab.id).map(alias => <div key={alias.id} data-file-pane-id={alias.id} data-page-surface="" className={layouts.get(alias.id)?.className} style={visibleStyle(alias.id)}>
        <div className={styles.duplicate}><FileTextIcon size={24} aria-hidden /><span>{text("This file is open in another pane.", "此文件已在另一栏打开。")}</span>
          <Button type="button" variant="elevated" onClick={() => setPreferred(current => ({ ...current, [key]: alias.id }))}>{text("Show here", "在此显示")}</Button>
        </div>
      </div>)}
    </div>;
  })}</>;
});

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
  return <PersistentFilePanes tabs={tabs} layouts={layouts} activeFileIds={activeFileIds} />;
});
