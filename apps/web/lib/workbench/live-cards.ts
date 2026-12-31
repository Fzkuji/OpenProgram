/**
 * Pure helpers, types, sizing defaults, and URL/ID validation for Workbench
 * V2 live cards (`link` live web preview, `session` live conversation card,
 * and `terminal` live terminal card).
 *
 * Kept free of React/Next imports so unit tests can import it directly under
 * `node --experimental-strip-types --test`.
 */

import { isFileNode, isLinkNode, type CanvasNode, type CanvasNodeBase, type NewNode } from "./json-canvas.ts";

export interface CanvasSessionNode extends CanvasNodeBase {
  type: "session";
  sessionId: string;
  title?: string;
}

export interface CanvasTerminalNode extends CanvasNodeBase {
  type: "terminal";
  cwd?: string;
  label?: string;
  terminalId?: string;
}

/** Optional persisted preview toggle stored on a JSON Canvas 1.0 `link` node. */
export interface CanvasLinkPreviewFields {
  livePreview?: boolean;
}

export const SESSION_CARD_DEFAULT_SIZE = { width: 460, height: 560 } as const;
export const TERMINAL_CARD_DEFAULT_SIZE = { width: 560, height: 360 } as const;
export const LINK_CARD_PREVIEW_SIZE = { width: 560, height: 420 } as const;

export function isSessionNode(node: CanvasNode): node is CanvasSessionNode {
  return node.type === "session" && typeof node.sessionId === "string";
}

export function isTerminalNode(node: CanvasNode): node is CanvasTerminalNode {
  return node.type === "terminal";
}

/** Nodes whose card body supports entering interactive "live" mode. */
export function isLiveCapableNode(node: CanvasNode): boolean {
  return isFileNode(node) || isLinkNode(node) || isSessionNode(node) || isTerminalNode(node);
}

/** Custom kind badge labels for live node types; returns null for built-in types. */
export function liveCardKindLabel(
  node: CanvasNode,
  text: (en: string, zh: string) => string,
): string | null {
  if (isSessionNode(node)) return text("SESSION", "对话");
  if (isTerminalNode(node)) return text("TERMINAL", "终端");
  return null;
}

/** Allow iframe embedding ONLY for valid `http:` or `https:` URLs with a host.
 *  Explicitly blocks `javascript:`, `file:`, `data:`, `vbscript:`, etc. */
export function isSafeHttpUrl(raw: unknown): raw is string {
  if (typeof raw !== "string") return false;
  const trimmed = raw.trim();
  if (!trimmed) return false;
  try {
    const parsed = new URL(trimmed);
    return (parsed.protocol === "http:" || parsed.protocol === "https:") && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

/** Display hostname for a link card header, falling back to the raw string. */
export function linkHostname(url: string): string {
  try {
    const parsed = new URL(url);
    return parsed.host || url;
  } catch {
    return url;
  }
}

/** 53 bits of a string, in the letters a terminal's name may have (cyrb53). */
function shortHash(value: string): string {
  let a = 0xdeadbeef, b = 0x41c6ce57;
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    a = Math.imul(a ^ code, 2654435761);
    b = Math.imul(b ^ code, 1597334677);
  }
  a = Math.imul(a ^ (a >>> 16), 2246822507) ^ Math.imul(b ^ (b >>> 13), 3266489909);
  b = Math.imul(b ^ (b >>> 16), 2246822507) ^ Math.imul(a ^ (a >>> 13), 3266489909);
  return (4294967296 * (2097151 & b) + (a >>> 0)).toString(36);
}

/** What the ids of one board's terminals begin with. The desktop app accepts
 *  only ids of this form (ownTerminal in terminal-resource-ipc.js). */
export function workbenchTerminalPrefix(windowId: string, projectId: string, path: string): string {
  return `terminal:${windowId}:shell:wb-${shortHash(`${projectId}:${path}`)}-`;
}

/** The id of the shell one card runs: the same each time the card is drawn,
 *  so a card that comes back into view attaches to the shell it started. */
export function workbenchTerminalId(prefix: string, nodeId: string): string {
  return `${prefix}${shortHash(nodeId)}`;
}

/** Normalized display label for a terminal card's working directory. */
export function formatCardCwd(cwd?: string | null, projectPath?: string | null): string {
  const explicit = typeof cwd === "string" ? cwd.trim() : "";
  if (explicit) return explicit;
  const fallback = typeof projectPath === "string" ? projectPath.trim() : "";
  return fallback || "~";
}

/** Display title for a session card, preferring live store title over persisted label. */
export function sessionCardTitle(
  liveTitle: string | undefined,
  nodeTitle: string | undefined,
  fallback: string,
): string {
  const live = typeof liveTitle === "string" ? liveTitle.trim() : "";
  if (live) return live;
  const saved = typeof nodeTitle === "string" ? nodeTitle.trim() : "";
  if (saved) return saved;
  return fallback;
}

/** Build a new `session` node object with default dimensions. */
export function makeSessionNode(sessionId: string, title?: string): NewNode {
  const cleanTitle = typeof title === "string" ? title.trim() : "";
  return {
    type: "session",
    sessionId,
    ...(cleanTitle ? { title: cleanTitle } : {}),
    ...SESSION_CARD_DEFAULT_SIZE,
  };
}

/** Build a new `terminal` node object with default dimensions. */
export function makeTerminalNode(options?: {
  cwd?: string;
  label?: string;
  terminalId?: string;
}): NewNode {
  const cwd = options?.cwd?.trim();
  const label = options?.label?.trim();
  const terminalId = options?.terminalId?.trim();
  return {
    type: "terminal",
    ...(cwd ? { cwd } : {}),
    ...(label ? { label } : {}),
    ...(terminalId ? { terminalId } : {}),
    ...TERMINAL_CARD_DEFAULT_SIZE,
  };
}
