"use client";

/**
 * The workbench as OpenProgram shows a `.canvas` file: the board itself is
 * the host-free <Workbench>; this file supplies what only OpenProgram has —
 * its file previews, its tabs, its project search and its uploads.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { FileViewer } from "@/components/files/file-viewer";
import { Markdown } from "@/lib/format-utils/markdown";
import { useTranslation } from "@/lib/i18n";
import { describeFileFormat, fileExtension } from "@/lib/documents/file-formats";
import { uploadFree } from "@/lib/files/upload-free";
import { rawFileUrl } from "@/lib/files/files-shared";
import { readProjectPaths } from "@/lib/files/project-path-drag";
import { useProjectFileSearch } from "@/lib/files/use-project-file-search";
import { searchProblemText } from "@/lib/files/search-problem";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { fittedSize, folderPath, isFileNode, isFolderPath, isLinkNode, parseCanvas, serializeCanvas, type CanvasDoc, type CanvasNode, type NewNode, type Point } from "@/lib/workbench/json-canvas";
import { readLocal, writeLocal } from "@/lib/storage/local-storage";
import { Workbench, type WorkbenchApi, type WorkbenchView } from "./workbench";
import { FilePlus2, Folder } from "lucide-react";
import { FolderCard } from "./folder-card";
import { LiveWebCard } from "./live-web-card";
import { LiveSessionCard } from "./live-session-card";
import { LiveTerminalCard } from "./live-terminal-card";
import { SessionCardPicker, TerminalCardButton } from "./live-card-pickers";
import { isLiveCapableNode, isSafeHttpUrl, isSessionNode, isTerminalNode, liveCardKindLabel, workbenchTerminalId, workbenchTerminalPrefix } from "@/lib/workbench/live-cards";
import { desktopBridge, workbenchTerminals } from "@/lib/desktop/desktop-bridge";
import { useTerminalResources } from "@/lib/desktop/terminal-resources";
import { canRevealFiles, revealAbsolutePath } from "@/lib/files/reveal-file";
import { projectAbsPath } from "@/components/files/tree/file-tree-query";
import { SolarIcon } from "@/components/solar-icons";
import { Input } from "@/components/ui/input";
import { itemCls, MENU_NOTE } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { cn } from "@/lib/utils";
import styles from "./workbench-preview.module.css";

/** Pictures a browser draws itself; a card shows them bare and keeps
 *  their shape when resized. */
export const PICTURE_EXTENSIONS = new Set(["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "svg", "ico"]);
export const isPicture = (path: string) => PICTURE_EXTENSIONS.has(fileExtension(path));

/** A picture's card takes the picture's shape, no side over 420. */
export async function pictureCardSize(url: string): Promise<{ width: number; height: number } | null> {
  const image = new Image();
  image.src = url;
  try { await image.decode(); } catch { return null; }
  return fittedSize({ width: image.naturalWidth, height: image.naturalHeight }, 420);
}

/** A card's first size, by what the file is. */
export function fileCardSize(path: string): { width: number; height: number } {
  if (isFolderPath(path)) return { width: 300, height: 360 };
  const format = describeFileFormat(path);
  if (format.ext === "canvas") return { width: 320, height: 160 };
  if (format.preview === "image") return { width: 380, height: 300 };
  if (format.preview === "pdf") return { width: 380, height: 500 };
  if (format.preview === "video") return { width: 440, height: 290 };
  if (format.preview === "audio") return { width: 380, height: 140 };
  if (format.preview === "model3d") return { width: 440, height: 360 };
  if (format.richFormat === "html") return { width: 520, height: 380 };
  if (format.richFormat === "markdown") return { width: 420, height: 460 };
  if (format.richFormat === "tabular") return { width: 520, height: 320 };
  return { width: 420, height: 320 };
}

export function WorkbenchPreview({ source, projectId, path, readOnly, onChange }: {
  source: string;
  projectId: string;
  /** The `.canvas` file shown; files it names are read from the project root. */
  path: string;
  readOnly?: boolean;
  onChange?: (source: string) => void;
}) {
  const { text } = useTranslation();
  const parsed = useMemo(() => parseCanvas(source), [source]);
  const editable = Boolean(onChange) && !readOnly;
  const folder = path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "";
  // The view (pan and zoom) is remembered per file on this device.
  const viewKey = `workbench-view:${projectId}:${path}`;
  const [initialView] = useState<WorkbenchView | null>(() => {
    try { return JSON.parse(readLocal(viewKey) ?? "null") as WorkbenchView | null; } catch { return null; }
  });
  const viewTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const rememberView = useCallback((view: WorkbenchView) => {
    clearTimeout(viewTimer.current);
    viewTimer.current = setTimeout(() => writeLocal(viewKey, JSON.stringify(view)), 400);
  }, [viewKey]);

  // A card that is removed takes its shell and its kept text with it.
  const terminalPrefix = workbenchTerminalPrefix(desktopBridge()?.windowId ?? "web", projectId, path);
  useEffect(() => {
    const api = desktopBridge()?.terminal;
    if (!api || !editable || !parsed.doc || !source.trim()) return;
    const cards = new Set(parsed.doc.nodes.map((node) => workbenchTerminalId(terminalPrefix, node.id)));
    for (const id of workbenchTerminals(terminalPrefix)) {
      if (cards.has(id)) continue;
      api.stop(id);
      api.forget?.(id);
    }
  }, [editable, parsed.doc, source, terminalPrefix]);

  const patchNode = useCallback((id: string, patch: Record<string, unknown>) => {
    if (!editable || !parsed.doc) return;
    const nextDoc: CanvasDoc = {
      ...parsed.doc,
      nodes: parsed.doc.nodes.map((node) => (node.id === id ? { ...node, ...patch } : node)),
    };
    onChange!(serializeCanvas(nextDoc));
  }, [editable, parsed.doc, onChange]);

  if (!parsed.doc) {
    return (
      <div className={styles.broken}>
        <strong>{text("This workbench file is not valid JSON Canvas.", "这个工作台文件不是有效的 JSON Canvas。")}</strong>
        <span>{parsed.error}</span>
        <span>{text("Switch to Edit to fix it; nothing is overwritten until then.", "切到“编辑”修好它；在那之前不会覆盖文件。")}</span>
      </div>
    );
  }

  const open = (node: CanvasNode) => {
    const tabs = useCenterTabs.getState();
    if (isFileNode(node) && isFolderPath(node.file)) {
      // A folder has no tab of its own: it is shown in Finder when the worker is this machine.
      if (canRevealFiles()) void projectAbsPath(projectId).then((root) => { if (root) void revealAbsolutePath(`${root.replace(/\/+$/, "")}/${node.file.replace(/\/+$/, "")}`); });
    } else if (isFileNode(node) && !readOnly) tabs.openFileTab(projectId, node.file, { beside: true });
    else if (isLinkNode(node) && isSafeHttpUrl(node.url)) tabs.openWebTab(node.url);
    else if (isSessionNode(node) && node.sessionId) tabs.openSessionTab(node.sessionId, node.title || "", { newTab: true });
    else if (isTerminalNode(node)) {
      const rows = useTerminalResources.getState().rows;
      const resource = (node.terminalId ? rows[node.terminalId] : undefined) ?? rows[workbenchTerminalId(terminalPrefix, node.id)];
      if (resource) tabs.openTerminalResourceTab(resource.terminal_id, node.label || resource.shell?.label || resource.terminal_id, resource.session_ids[0]);
      else tabs.openBuiltinTab("terminal");
    }
  };

  return (
    <Workbench
      doc={parsed.doc}
      onChange={editable ? (doc: CanvasDoc) => onChange!(serializeCanvas(doc)) : undefined}
      text={text}
      initialView={initialView}
      onViewChange={rememberView}
      onOpenNode={open}
      renderText={(markdown) => <Markdown source={markdown} escapeRawHtml />}
      renderContent={(node, { live }) => (
        <CardContent
          node={node}
          projectId={projectId}
          self={path}
          terminalPrefix={terminalPrefix}
          readOnly={readOnly}
          editable={editable}
          live={live}
          onUpdateNode={patchNode}
          onOpenNode={open}
        />
      )}
      tools={editable ? (api) => (
        <>
          <FilePicker projectId={projectId} api={api} />
          <SessionCardPicker projectId={projectId} api={api} />
          <TerminalCardButton api={api} />
        </>
      ) : undefined}
      onDropData={editable ? (data, at, api) => void placeDropped(data, at, api, projectId, folder) : undefined}
      keepsRatio={(node) => isFileNode(node) && isPicture(node.file)}
      supportsLive={isLiveCapableNode}
      nodeKindLabel={(node) => liveCardKindLabel(node, text) ?? undefined}
      icons={{ zoomIn: <SolarIcon name="magnifer-zoom-in" size={16} />, zoomOut: <SolarIcon name="magnifer-zoom-out" size={16} /> }}
    />
  );
}

function CardContent({
  node,
  projectId,
  self,
  terminalPrefix,
  readOnly,
  editable,
  live,
  onUpdateNode,
  onOpenNode,
}: {
  node: CanvasNode;
  projectId: string;
  self: string;
  terminalPrefix: string;
  readOnly?: boolean;
  editable?: boolean;
  live: boolean;
  onUpdateNode?: (id: string, patch: Record<string, unknown>) => void;
  onOpenNode?: (node: CanvasNode) => void;
}) {
  const { text } = useTranslation();
  if (isLinkNode(node)) {
    return (
      <LiveWebCard
        node={node}
        live={live}
        editable={editable}
        onUpdate={onUpdateNode ? (patch) => onUpdateNode(node.id, patch) : undefined}
        onOpenTab={onOpenNode ? () => onOpenNode(node) : undefined}
      />
    );
  }
  if (isSessionNode(node)) {
    return (
      <LiveSessionCard
        node={node}
        projectId={projectId}
        live={live}
        editable={editable}
        onUpdate={onUpdateNode ? (patch) => onUpdateNode(node.id, patch) : undefined}
        onOpenTab={(sessionId, title) => useCenterTabs.getState().openSessionTab(sessionId, title, { newTab: true })}
      />
    );
  }
  if (isTerminalNode(node)) {
    return (
      <LiveTerminalCard
        node={node}
        projectId={projectId}
        ptyId={workbenchTerminalId(terminalPrefix, node.id)}
        live={live}
        onOpenTab={onOpenNode ? () => onOpenNode(node) : undefined}
      />
    );
  }
  if (!isFileNode(node)) return <div className={styles.muted}>{text(`A "${node.type}" node`, `“${node.type}”类型的节点`)}</div>;
  if (readOnly) return <div className={styles.muted}>{node.file}</div>;
  // Put down, the card goes back to its own folder (a fresh card each time).
  if (isFolderPath(node.file)) return <FolderCard key={live ? "live" : "still"} projectId={projectId} folder={node.file} live={live} />;
  const ext = fileExtension(node.file);
  if (ext === "canvas") {
    return (
      <div className={styles.link}>
        <span>{node.file === self ? text("This workbench", "就是这个工作台") : text("Another workbench", "另一个工作台")}</span>
        <span className={styles.muted}>{text("Double-click to open it", "双击打开")}</span>
      </div>
    );
  }
  if (PICTURE_EXTENSIONS.has(ext)) {
    // A plain picture needs no viewer: no toolbar, no panel, just the image.
    return <img data-picture className={styles.picture} src={rawFileUrl(projectId, node.file)} alt={node.file} draggable={false} />;
  }
  if (ext === "html" || ext === "htm") {
    return (
      <iframe
        className={styles.frame}
        title={node.file}
        src={`/api/file-page?project_id=${encodeURIComponent(projectId)}&path=${encodeURIComponent(node.file)}`}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        style={live ? undefined : { pointerEvents: "none" }}
      />
    );
  }
  return (
    <div className={styles.viewer}>
      <FileViewer projectId={projectId} path={node.file} inDocumentWindow />
    </div>
  );
}

function FilePicker({ projectId, api }: { projectId: string; api: WorkbenchApi }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const { searching, empty, results, problem, offerPath } = useProjectFileSearch(projectId, query, open, { folders: true });

  const add = async (file: string) => {
    const size = isFolderPath(file) ? fileCardSize(file) : (isPicture(file) ? await pictureCardSize(rawFileUrl(projectId, file)) : null) ?? fileCardSize(file);
    api.add([{ type: "file", file, ...size }]);
    setOpen(false);
    setQuery("");
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="dag-tool-btn"
          aria-expanded={open}
          aria-pressed={open}
          aria-label={text("File or folder", "文件或文件夹")}
          data-tip={open ? undefined : text("Project file or folder\nOr drag one in from Files", "项目文件或文件夹\n也可以从文件树拖进来")}
          data-tip-side="right"
        >
          <FilePlus2 size={16} strokeWidth={2} aria-hidden="true" />
        </button>
      </PopoverTrigger>
      {/* Concentric radii: rounded-xl (12px) = p-1 (4px) + rounded-md (8px) Input/row. */}
      <PopoverContent
        side="right"
        align="start"
        sideOffset={12}
        collisionPadding={12}
        className="flex w-[min(340px,calc(100vw-128px))] min-w-[200px] flex-col gap-1 rounded-xl p-1"
      >
        <Input
          autoFocus
          value={query}
          aria-label={text("Search project files", "搜索项目文件")}
          placeholder={text("Find a file or folder, or type its path…", "搜文件或文件夹，或输入路径…")}
          className="h-(--ui-button-h-sm) bg-bg-input text-fs-sm"
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            const first = searching ? offerPath : results[0] ?? offerPath;
            if (event.key === "Enter" && first) void add(first);
          }}
        />
        <div className="flex max-h-80 flex-col gap-0.5 overflow-y-auto">
          {offerPath && (
            <button
              type="button"
              className={cn(itemCls(false), "h-auto flex-col items-start gap-0.5 py-1.5 text-left")}
              onClick={() => void add(offerPath)}
              data-tip={offerPath}
            >
              <span className="max-w-full truncate">{text("Place this path", "放入这个路径")}</span>
              <span className={cn(styles.muted, "max-w-full truncate")}>{offerPath}</span>
            </button>
          )}
          {problem && <span role="status" className={cn(MENU_NOTE, "whitespace-normal")}>{searchProblemText(text, problem)}</span>}
          {searching && !results.length && (
            <span className={MENU_NOTE}>{text("Searching…", "搜索中…")}</span>
          )}
          {empty && !offerPath && (
            <span className={MENU_NOTE}>{text("No files found", "没有找到文件")}</span>
          )}
          {results.map((file) => (
            <button
              key={file}
              type="button"
              className={cn(itemCls(false), "h-auto flex-col items-start gap-0.5 py-1.5 text-left")}
              onClick={() => void add(file)}
              data-tip={file}
            >
              <span className="inline-flex max-w-full items-center gap-1.5 truncate">
                {isFolderPath(file) && <Folder size={14} className="shrink-0" aria-hidden="true" />}
                <span className="truncate">{file.replace(/\/+$/, "").split("/").pop()}</span>
              </span>
              <span className={cn(styles.muted, "max-w-full truncate")}>{file}</span>
            </button>
          ))}
        </div>
      </PopoverContent>
    </Popover>
  );
}

/** What was dropped, placed where it fell, fanned out a little:
 *  - rows from this project's file tree are put on the board as they are;
 *  - rows from another project's tree, and files from the desktop, are
 *    copied next to the workbench file (a free name when one is taken);
 *  - a folder from this project's tree becomes a folder card. A folder from
 *    another project, or from the desktop, is left out: it is not copied. */
async function placeDropped(data: DataTransfer, at: Point, api: WorkbenchApi, projectId: string, folder: string): Promise<void> {
  // Everything is read from the drop before the first await: the browser
  // empties a DataTransfer once its event is over.
  const dragged = readProjectPaths(data);
  const files = [...data.files];
  const paths: string[] = [];
  if (dragged) {
    for (const item of dragged.items) {
      if (dragged.projectId === projectId) {
        if (item.type !== "dir") paths.push(item.path);
        else if (item.path.replace(/\/+$/, "")) paths.push(folderPath(item.path));
        continue;
      }
      if (item.type === "dir") continue;
      const copied = await fetch(rawFileUrl(dragged.projectId, item.path), { credentials: "same-origin" })
        .then((response) => { if (!response.ok) throw new Error(`HTTP ${response.status}`); return response.blob(); })
        .then((body) => uploadFree(projectId, folder, item.path.split("/").pop() || "file", body))
        .catch((failure: unknown) => { console.warn("workbench copy failed", { path: item.path, failure }); return null; });
      if (copied) paths.push(copied);
    }
  } else {
    for (const file of files) {
      const path = await uploadFree(projectId, folder, file.name, file).catch((failure: unknown) => {
        console.warn("workbench upload failed", { name: file.name, failure });
        return null;
      });
      if (path) paths.push(path);
    }
  }
  const placed: NewNode[] = await Promise.all(paths.map(async (path, index) => {
    const size = (!isFolderPath(path) && isPicture(path) ? await pictureCardSize(rawFileUrl(projectId, path)) : null) ?? fileCardSize(path);
    return { type: "file" as const, file: path, ...size, x: Math.round(at.x - size.width / 2 + index * 32), y: Math.round(at.y - size.height / 2 + index * 32) };
  }));
  if (placed.length) api.add(placed);
}
