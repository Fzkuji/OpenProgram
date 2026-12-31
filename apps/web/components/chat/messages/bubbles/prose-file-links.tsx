"use client";

/**
 * Paths in a reply's prose become links to the files they name.
 *
 * Once a reply has settled, its inline code spans and markdown links are
 * read for path-shaped strings (lib/files/prose-file-paths.ts), and the
 * worker is asked in one batched request which of them are files the
 * chat can open (lib/files/file-path-lookup.ts). Only those become links:
 * the text is drawn first and never waits for the answer. A click opens
 * the file in the preview beside the chat, a right-click opens the file
 * menu (components/files/file-path-menu.tsx). A markdown link that can
 * only be a local path (`/…`, `~/…`, `./…`, a drive) and is not confirmed
 * yet is looked up on click, so it never reaches the app's router as if it
 * were one of its pages; a bare one (`docs.example.ai`) keeps its own
 * behaviour until the worker confirms it.
 */
import { useEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent, type ReactElement } from "react";

import { ContextMenu, ContextMenuTrigger } from "@/components/ui/context-menu";
import { FilePathMenuContent } from "@/components/files/file-path-menu";
import { chatFilesHere } from "@/lib/files/files-here";
import { absRawFileUrl, useCurrentProject } from "@/lib/files/files-shared";
import { lookupPathTargets } from "@/lib/files/file-path-lookup";
import { placeEnd } from "@/lib/files/file-place";
import { openLocalFile } from "@/lib/files/open-local-file";
import { codeSpanPath, fileName, imageSrcPath, linkHrefPath, localPathHref, locationLine, mediaKindForPath, type MediaKind } from "@/lib/files/prose-file-paths";
import { canRevealFiles, openFolderInFileManager } from "@/lib/files/reveal-file";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";

const LINK = "md-file-link";
const IMAGE = "md-file-image";
const MEDIA = "md-file-media";
const MEDIA_OPEN = "md-file-media-open";
const CHECKED = "fileChecked";
/** Path-shaped strings asked about per scan; a reply rarely names more. */
const MAX_CANDIDATES = 64;

interface Candidate { element: HTMLElement; path: string; line?: number; section?: string }

/** The place a link names in its file: `page=12`, or `L40` for an editor location. */
function placeOf(link: string): string | undefined {
  const line = locationLine(link);
  return placeEnd(link) ?? (line ? `L${line}` : undefined);
}

/** Code spans, links, and local images of the rendered prose not looked at yet. */
export function proseCandidates(root: ParentNode): Candidate[] {
  const found: Candidate[] = [];
  for (const element of root.querySelectorAll<HTMLElement>(".md-rendered code, .md-rendered a[href], .md-rendered img[data-local-src], .md-rendered img[src]")) {
    if (found.length >= MAX_CANDIDATES) break;
    if (element.dataset[CHECKED]) continue;
    element.dataset[CHECKED] = "1";
    if (element.tagName === "CODE") {
      if (element.closest("pre, a")) continue;
      const span = element.textContent ?? "";
      const path = codeSpanPath(span);
      if (path) found.push({ element, path, line: locationLine(span), section: placeOf(span) });
    } else if (element.tagName === "IMG") {
      const raw = element.getAttribute("data-local-src") ?? element.getAttribute("src") ?? "";
      const path = imageSrcPath(raw);
      if (path) found.push({ element, path });
    } else {
      const href = element.getAttribute("href") ?? "";
      const path = linkHrefPath(href);
      if (path) found.push({ element, path, line: locationLine(href), section: placeOf(href) });
    }
  }
  return found;
}

/** Turn a confirmed candidate into a file or folder link. A markdown link
 *  keeps its text and loses its address, so no path of it reaches the
 *  browser; a code span is wrapped, keeping its code look. `line` is where
 *  an editor opens the file, `section` what the viewer shows of it. */
export function markFileLink(
  element: HTMLElement,
  absolutePath: string,
  line?: number,
  section?: string,
  kind: "file" | "folder" = "file",
): void {
  const link = element.tagName === "A" ? element : element.ownerDocument.createElement("a");
  if (link !== element) {
    element.replaceWith(link);
    link.append(element);
  }
  link.removeAttribute("href");
  link.classList.add(LINK);
  link.dataset.filePath = absolutePath;
  if (kind === "folder") link.dataset.fileKind = "folder";
  else delete link.dataset.fileKind;
  if (line) link.dataset.fileLine = String(line);
  if (section) link.dataset.fileSection = section;
  link.setAttribute("role", "link");
  link.tabIndex = 0;
}

/** Turn a confirmed local image candidate into a live `/api/file-raw` image. */
export function markFileImage(img: HTMLImageElement, absolutePath: string, sessionId: string): void {
  img.src = absRawFileUrl(absolutePath, sessionId);
  img.removeAttribute("data-local-src");
  img.classList.remove("md-local-img-pending");
  img.classList.add(IMAGE);
  img.dataset.filePath = absolutePath;
  img.setAttribute("role", "button");
  img.tabIndex = 0;
}

/** Replace a confirmed local video/audio markdown `<img>` with a native
 *  `<video>` / `<audio>` player inside a `.md-file-media` figure, with a
 *  caption button that opens the file in the preview pane. */
export function markFileMedia(
  img: HTMLImageElement,
  absolutePath: string,
  sessionId: string,
  kind: MediaKind,
  openLabel?: string,
): HTMLElement {
  const doc = img.ownerDocument;
  const alt = (img.getAttribute("alt") ?? "").trim();
  const figure = doc.createElement("figure");
  figure.className = `${MEDIA} md-file-${kind}`;
  figure.dataset.filePath = absolutePath;

  const player = doc.createElement(kind);
  player.className = `md-file-${kind}-player`;
  player.setAttribute("controls", "");
  player.setAttribute("preload", "metadata");
  if (kind === "video") player.setAttribute("playsinline", "");
  player.setAttribute("src", absRawFileUrl(absolutePath, sessionId));
  if (alt) player.setAttribute("aria-label", alt);

  const caption = doc.createElement("figcaption");
  caption.className = "md-file-media-caption";
  const button = doc.createElement("button");
  button.type = "button";
  button.className = MEDIA_OPEN;
  button.dataset.filePath = absolutePath;
  const title = doc.createElement("span");
  title.className = "md-file-media-title";
  title.textContent = alt || fileName(absolutePath);
  button.append(title);
  if (openLabel) {
    const action = doc.createElement("span");
    action.className = "md-file-media-action";
    action.textContent = openLabel;
    button.append(action);
  }
  caption.append(button);
  figure.append(player, caption);
  img.replaceWith(figure);
  return figure;
}

function fileLinkAt(target: EventTarget | null): HTMLElement | null {
  return target instanceof Element
    ? target.closest<HTMLElement>(`.${LINK}[data-file-path], .${IMAGE}[data-file-path], .${MEDIA_OPEN}[data-file-path]`)
    : null;
}

function fileMenuTargetAt(target: EventTarget | null): HTMLElement | null {
  return target instanceof Element
    ? target.closest<HTMLElement>(`.${LINK}[data-file-path], .${IMAGE}[data-file-path], .${MEDIA_OPEN}[data-file-path], .${MEDIA}[data-file-path]`)
    : null;
}

export function ProseFileLinks({ sessionId, settled, children }: {
  sessionId?: string;
  /** Scanned only once the reply has stopped streaming. */
  settled: boolean;
  children: ReactElement;
}) {
  const { text } = useTranslation();
  const project = useCurrentProject({ sessionId: sessionId ?? null, chatKey: null });
  const ref = useRef<HTMLElement>(null);
  const [menuPath, setMenuPath] = useState<string | null>(null);
  const [menuKind, setMenuKind] = useState<"file" | "folder">("file");
  const [menuLine, setMenuLine] = useState<number | undefined>(undefined);
  const [menuSection, setMenuSection] = useState<string | undefined>(undefined);

  useEffect(() => {
    const root = ref.current;
    if (!settled || !sessionId || !root) return;
    let live = true;
    let frame = 0;
    const scan = () => {
      frame = 0;
      const found = proseCandidates(root);
      if (!found.length) return;
      void lookupPathTargets(sessionId, found.map(item => item.path)).then(answers => {
        if (!live) return;
        const canOpenFolders = chatFilesHere(sessionId) && canRevealFiles();
        for (const { element, path, line, section } of found) {
          const match = answers.get(path);
          if (!element.isConnected) continue;
          if (element.tagName === "IMG") {
            const img = element as HTMLImageElement;
            if (match?.kind === "file") {
              const kind = mediaKindForPath(match.path);
              if (kind) markFileMedia(img, match.path, sessionId, kind, text("Preview", "预览"));
              else markFileImage(img, match.path, sessionId);
            } else if (img.hasAttribute("data-local-src") || mediaKindForPath(path)) {
              const fallback = element.ownerDocument.createElement("span");
              fallback.className = "md-local-img-missing";
              const kind = mediaKindForPath(path);
              if (kind) fallback.dataset.mediaKind = kind;
              fallback.textContent = img.getAttribute("alt") || path;
              img.replaceWith(fallback);
            }
          } else if (match?.kind === "file") {
            markFileLink(element, match.path, line, section);
          } else if (match?.kind === "folder") {
            if (canOpenFolders || (element.tagName === "A" && localPathHref(element.getAttribute("href") ?? ""))) {
              markFileLink(element, match.path, undefined, undefined, "folder");
            }
          }
        }
      });
    };
    scan();
    // Prose drawn later (a block expanded, a reply re-rendered) is scanned
    // too; marking a link changes the tree only where it was scanned.
    const observer = new MutationObserver(() => { if (!frame) frame = requestAnimationFrame(scan); });
    observer.observe(root, { childList: true, subtree: true });
    return () => { live = false; observer.disconnect(); if (frame) cancelAnimationFrame(frame); };
  }, [settled, sessionId, text]);

  const open = (path: string, section?: string) => { if (sessionId) openLocalFile(path, sessionId, project, false, section); };

  const openFolder = async (path: string) => {
    if (!sessionId) return;
    if (!chatFilesHere(sessionId) || !canRevealFiles()) {
      showToast(text("Folders can only be opened in the desktop app on this computer.", "只能在本地电脑的桌面应用中打开文件夹。"), { tone: "error" });
      return;
    }
    if (!(await openFolderInFileManager(path, sessionId))) {
      showToast(text("Couldn't open this folder.", "无法打开该文件夹。"), { tone: "error" });
    }
  };

  const onClick = (event: MouseEvent) => {
    const link = fileLinkAt(event.target);
    if (link) {
      event.preventDefault();
      if (link.dataset.fileKind === "folder") void openFolder(link.dataset.filePath!);
      else open(link.dataset.filePath!, link.dataset.fileSection);
      return;
    }
    const anchor = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>(".md-rendered a[href]") : null;
    // Only a link that can name nothing but a local path is held back; a
    // bare one (`docs.example.ai`) not confirmed as a file or folder stays a link.
    const href = anchor?.getAttribute("href") ?? "";
    const path = anchor ? localPathHref(href) : null;
    if (!anchor || !path) return;
    event.preventDefault();
    if (!sessionId) return;
    void lookupPathTargets(sessionId, [path]).then(answers => {
      const match = answers.get(path);
      if (match?.kind === "file") open(match.path, placeOf(href));
      else if (match?.kind === "folder") void openFolder(match.path);
      else showToast(text("This file isn't available.", "该文件不可用。"), { tone: "error" });
    });
  };
  const onKeyDown = (event: KeyboardEvent) => {
    const link = event.key === "Enter" ? fileLinkAt(event.target) : null;
    if (!link) return;
    event.preventDefault();
    if (link.dataset.fileKind === "folder") void openFolder(link.dataset.filePath!);
    else open(link.dataset.filePath!, link.dataset.fileSection);
  };
  // The menu is enabled only for a right-click (or the menu key) on a
  // file or folder link, so everywhere else the reply keeps the browser's
  // own menu and a file card inside it keeps its own.
  const showMenuFor = (target: EventTarget | null) => {
    const link = fileMenuTargetAt(target);
    setMenuPath(link?.dataset.filePath ?? null);
    setMenuKind(link?.dataset.fileKind === "folder" ? "folder" : "file");
    setMenuLine(Number(link?.dataset.fileLine) || undefined);
    setMenuSection(link?.dataset.fileSection);
  };
  const onPointerDownCapture = (event: PointerEvent) => {
    if (event.button === 2 || event.ctrlKey) showMenuFor(event.target);
  };
  const onKeyDownCapture = (event: KeyboardEvent) => {
    if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
      showMenuFor(event.target);
    }
  };

  return (
    <ContextMenu modal={false}>
      <ContextMenuTrigger
        asChild
        ref={ref}
        disabled={!menuPath}
        onClick={onClick}
        onKeyDown={onKeyDown}
        onPointerDownCapture={onPointerDownCapture}
        onKeyDownCapture={onKeyDownCapture}
      >
        {children}
      </ContextMenuTrigger>
      {menuPath ? (
        <FilePathMenuContent
          path={menuPath}
          kind={menuKind}
          line={menuLine}
          sessionId={sessionId}
          project={project}
          onOpen={menuKind === "folder" ? () => void openFolder(menuPath) : () => open(menuPath, menuSection)}
        />
      ) : null}
    </ContextMenu>
  );
}
