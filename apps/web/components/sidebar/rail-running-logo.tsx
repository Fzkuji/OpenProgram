"use client";

import { useEffect, useLayoutEffect, useRef } from "react";
import {
  FL_CLIP as FL_CLIP_POINTS,
  FL_CUT as FL_CUT_POINTS,
  FR_CLIP as FR_CLIP_POINTS,
  FR_CUT as FR_CUT_POINTS,
  LINUX_FOOT_L,
  LINUX_FOOT_R,
  LINUX_HIP_BASE,
  LINUX_TUX,
  MAC_BODY,
  MAC_LEAF,
} from "@/components/machines/system-logo";
import type { MachineState, MachineSystem } from "@/lib/machines/store";
import { moveWhileSeen } from "@/lib/motion/while-seen";
import { onRailMotionChange, railsMoving } from "@/lib/tabs/canvas/rail-motion";

const parsePoly = (points: string): readonly [number, number][] =>
  points.split(" ").map((pair) => {
    const [x, y] = pair.split(",");
    return [Number(x), Number(y)];
  });

const FL_CLIP = parsePoly(FL_CLIP_POINTS);
const FL_CUT = parsePoly(FL_CUT_POINTS);
const FR_CLIP = parsePoly(FR_CLIP_POINTS);
const FR_CUT = parsePoly(FR_CUT_POINTS);

const FILLS: Record<MachineSystem, number> = { windows: 0.8, macos: 1, linux: 1 };
const STEPS: Record<MachineSystem, number> = { windows: 45, macos: 45, linux: 33 };
const BOXES: Record<MachineSystem, number> = { windows: 24, macos: 24, linux: 512 };
const BLEED = 3;
const WHOLE = 4;
const DEG = Math.PI / 180;

interface CachedPaths {
  macBody: Path2D;
  macLeaf: Path2D;
  linuxTux: Path2D;
  linuxFootL: Path2D;
  linuxFootR: Path2D;
  linuxHip: Path2D;
}

let cachedPaths: CachedPaths | null = null;
function getPaths(): CachedPaths {
  if (cachedPaths) return cachedPaths;
  cachedPaths = {
    macBody: new Path2D(MAC_BODY),
    macLeaf: new Path2D(MAC_LEAF),
    linuxTux: new Path2D(LINUX_TUX),
    linuxFootL: new Path2D(LINUX_FOOT_L),
    linuxFootR: new Path2D(LINUX_FOOT_R),
    linuxHip: new Path2D(LINUX_HIP_BASE),
  };
  return cachedPaths;
}

let canvasSupported: boolean | null = null;

/** True in real browsers where 2D canvas + Path2D can rasterize the strip;
 *  false in headless DOM environments (e.g. linkedom) so tests fall back to SVG. */
export function canRenderCanvas2D(): boolean {
  if (canvasSupported !== null) return canvasSupported;
  if (typeof document === "undefined" || typeof Path2D === "undefined") {
    canvasSupported = false;
    return false;
  }
  try {
    const probe = document.createElement("canvas");
    canvasSupported = typeof probe.getContext === "function" && probe.getContext("2d") !== null;
  } catch {
    canvasSupported = false;
  }
  return canvasSupported;
}

/** Test hook to reset memoized feature detection and sprite cache between cases. */
export function resetRailRunningLogoCache(): void {
  canvasSupported = null;
  cachedPaths = null;
  spriteCache.clear();
  cachedThemeInk = null;
  lastThemeFingerprint = null;
  if (themeRefreshRaf && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(themeRefreshRaf);
  }
  themeRefreshRaf = 0;
  themeObserver?.disconnect();
  themeObserver = null;
  themeListeners.clear();
}

const MAX_SPRITES = 24;
const spriteCache = new Map<string, HTMLCanvasElement>();

interface ThemeInk {
  rest: string;
  hover: string;
}

let cachedThemeInk: ThemeInk | null = null;
let lastThemeFingerprint: string | null = null;
const themeListeners = new Set<() => void>();
let themeObserver: MutationObserver | null = null;
let themeRefreshRaf = 0;

/** Fingerprint of ONLY theme-defining attributes on <html>. Unrelated `:root`
 *  inline styles such as `--sidebar-width` or `--connection-banner-offset` do
 *  NOT change this fingerprint, so sidebar drags/collapses never invalidate the
 *  cached theme colors. */
function themeFingerprint(): string {
  if (typeof document === "undefined" || !document.documentElement) return "";
  const root = document.documentElement;
  return [
    root.getAttribute("data-theme") ?? "",
    root.getAttribute("data-theme-mode") ?? "",
    root.getAttribute("data-theme-style") ?? "",
    root.getAttribute("data-custom-css") ?? "",
    root.className ?? "",
    root.style?.getPropertyValue?.("--tabrow-seed")?.trim() ?? "",
  ].join("|");
}

function resolveCanvasColor(raw: string, fallback: string): string {
  const value = raw.trim();
  if (!value) return fallback;
  if (!value.includes("var(")) return value;
  if (typeof document === "undefined" || !document.documentElement) return fallback;
  const probe = document.createElement("span");
  probe.style.color = value;
  probe.style.display = "none";
  document.documentElement.appendChild(probe);
  try {
    return getComputedStyle(probe).color || fallback;
  } finally {
    probe.remove();
  }
}

function ensureThemeObserver(): void {
  if (themeObserver || typeof MutationObserver === "undefined" || typeof document === "undefined" || !document.documentElement) {
    return;
  }
  lastThemeFingerprint = themeFingerprint();
  themeObserver = new MutationObserver(() => {
    const next = themeFingerprint();
    if (next === lastThemeFingerprint) return;
    lastThemeFingerprint = next;
    cachedThemeInk = null;
    if (themeListeners.size === 0) return;
    if (themeRefreshRaf) return;
    const flush = () => {
      themeRefreshRaf = 0;
      for (const fn of themeListeners) fn();
    };
    if (typeof requestAnimationFrame === "function") {
      themeRefreshRaf = requestAnimationFrame(flush);
    } else {
      flush();
    }
  });
  themeObserver.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["class", "data-theme", "data-theme-mode", "data-theme-style", "data-custom-css", "style"],
  });
}

function readThemeInk(): ThemeInk {
  if (cachedThemeInk) return cachedThemeInk;
  if (typeof window === "undefined" || typeof document === "undefined") {
    return { rest: "currentColor", hover: "currentColor" };
  }
  ensureThemeObserver();
  try {
    const rootStyle = getComputedStyle(document.documentElement);
    const fallback = rootStyle.color || "currentColor";
    const restRaw = rootStyle.getPropertyValue("--nav-color").trim()
      || rootStyle.getPropertyValue("--text-secondary").trim();
    const hoverRaw = rootStyle.getPropertyValue("--nav-color-hover").trim()
      || rootStyle.getPropertyValue("--text-bright").trim();
    const rest = resolveCanvasColor(restRaw, fallback);
    const hover = resolveCanvasColor(hoverRaw, rest);
    cachedThemeInk = { rest, hover };
  } catch {
    cachedThemeInk = { rest: "currentColor", hover: "currentColor" };
  }
  return cachedThemeInk;
}

/** Pre-cache resolved theme ink colors while the sidebar is open & idle so
 *  collapse Frame 0 performs zero getComputedStyle / UpdateLayoutTree calls. */
export function warmRailThemeInk(): void {
  if (!canRenderCanvas2D()) return;
  if (railsMoving()) return;
  readThemeInk();
}

function subscribeThemeInk(listener: () => void): () => void {
  themeListeners.add(listener);
  ensureThemeObserver();
  return () => {
    themeListeners.delete(listener);
  };
}

function tracePolygon(ctx: CanvasRenderingContext2D, points: readonly [number, number][]): void {
  ctx.beginPath();
  ctx.moveTo(points[0][0], points[0][1]);
  for (let i = 1; i < points.length; i += 1) {
    ctx.lineTo(points[i][0], points[i][1]);
  }
  ctx.closePath();
}

function fillRoundedRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number): void {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
  ctx.fill();
}

function drawWindowsFrame(ctx: CanvasRenderingContext2D, color: string, firstAlpha: number): void {
  ctx.fillStyle = color;
  ctx.save();
  ctx.globalAlpha = firstAlpha;
  fillRoundedRect(ctx, 1, 1, 10, 10, 1.8);
  ctx.restore();
  fillRoundedRect(ctx, 13, 1, 10, 10, 1.8);
  fillRoundedRect(ctx, 13, 13, 10, 10, 1.8);
  fillRoundedRect(ctx, 1, 13, 10, 10, 1.8);
}

function drawMacFrame(ctx: CanvasRenderingContext2D, color: string, leafAngleDeg: number | null): void {
  const { macBody, macLeaf } = getPaths();
  ctx.fillStyle = color;
  ctx.save();
  ctx.translate(0, -1);
  ctx.fill(macBody);
  if (leafAngleDeg !== null) {
    ctx.translate(12.05, 5.45);
    ctx.rotate(leafAngleDeg * DEG);
    ctx.translate(-12.05, -5.45);
  }
  ctx.fill(macLeaf);
  ctx.restore();
}

function drawLinuxFrame(
  ctx: CanvasRenderingContext2D,
  scratch: HTMLCanvasElement,
  scratchCtx: CanvasRenderingContext2D,
  color: string,
  cellPx: number,
  indexOffsetPx: number,
  placePx: number,
  scalePx: number,
  angles: { left: number; right: number } | null,
): void {
  const { linuxTux, linuxFootL, linuxFootR, linuxHip } = getPaths();
  if (!angles) {
    ctx.fillStyle = color;
    ctx.fill(linuxTux);
    return;
  }
  // Cut the moving feet out of the body silhouette on an isolated scratch cell
  // using destination-out (exact equivalent of WalkingTux's SVG mask).
  scratchCtx.setTransform(1, 0, 0, 1, 0, 0);
  scratchCtx.clearRect(0, 0, cellPx, cellPx);
  scratchCtx.setTransform(scalePx, 0, 0, scalePx, placePx, placePx);
  scratchCtx.globalCompositeOperation = "source-over";
  scratchCtx.fillStyle = color;
  scratchCtx.fill(linuxTux);
  scratchCtx.fill(linuxHip);

  scratchCtx.globalCompositeOperation = "destination-out";
  scratchCtx.fillStyle = color;
  tracePolygon(scratchCtx, FL_CUT);
  scratchCtx.fill();
  tracePolygon(scratchCtx, FR_CUT);
  scratchCtx.fill();

  scratchCtx.save();
  scratchCtx.translate(192, 436);
  scratchCtx.rotate(angles.left * DEG);
  scratchCtx.translate(-192, -436);
  scratchCtx.fill(linuxFootL);
  scratchCtx.restore();

  scratchCtx.save();
  scratchCtx.translate(338, 436);
  scratchCtx.rotate(angles.right * DEG);
  scratchCtx.translate(-338, -436);
  scratchCtx.fill(linuxFootR);
  scratchCtx.restore();

  // Blit masked body onto the cell, then draw the two clipped rotating feet.
  ctx.save();
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.drawImage(scratch, indexOffsetPx, 0);
  ctx.restore();

  ctx.fillStyle = color;
  ctx.save();
  ctx.translate(192, 436);
  ctx.rotate(angles.left * DEG);
  ctx.translate(-192, -436);
  tracePolygon(ctx, FL_CLIP);
  ctx.clip();
  ctx.fill(linuxTux);
  ctx.restore();

  ctx.save();
  ctx.translate(338, 436);
  ctx.rotate(angles.right * DEG);
  ctx.translate(-338, -436);
  tracePolygon(ctx, FR_CLIP);
  ctx.clip();
  ctx.fill(linuxTux);
  ctx.restore();
}

export function stripGeometry(system: MachineSystem, size: number) {
  const steps = STEPS[system];
  const positions = Math.ceil(steps / 2);
  const frameCount = 1 + positions;
  const cell = Math.ceil((size + 2 * BLEED) / WHOLE) * WHOLE;
  const room = (cell - size) / 2;
  const drawn = size - 2 * Math.round((size * (1 - FILLS[system])) / 2);
  const place = room + (size - drawn) / 2;
  return { steps, positions, frameCount, cell, room, drawn, place, box: BOXES[system] };
}

function getSprite(system: MachineSystem, size: number, color: string, dpr: number): HTMLCanvasElement | null {
  const key = `${system}|${size}|${color}|${dpr}`;
  const existing = spriteCache.get(key);
  if (existing) return existing;

  const { steps, frameCount, cell, drawn, place, box } = stripGeometry(system, size);
  const sprite = document.createElement("canvas");
  const widthPx = Math.round(frameCount * cell * dpr);
  const heightPx = Math.round(cell * dpr);
  sprite.width = widthPx;
  sprite.height = heightPx;
  const ctx = sprite.getContext("2d");
  if (!ctx) return null;

  const scale = drawn / box;
  const cellPx = Math.round(cell * dpr);
  let scratch: HTMLCanvasElement | null = null;
  let scratchCtx: CanvasRenderingContext2D | null = null;
  if (system === "linux") {
    scratch = document.createElement("canvas");
    scratch.width = cellPx;
    scratch.height = cellPx;
    scratchCtx = scratch.getContext("2d");
  }

  for (let index = 0; index < frameCount; index += 1) {
    const swing = index === 0 ? null : Math.cos((2 * Math.PI * (index - 0.5)) / steps);
    ctx.save();
    ctx.setTransform(dpr * scale, 0, 0, dpr * scale, (index * cell + place) * dpr, place * dpr);
    if (system === "windows") {
      drawWindowsFrame(ctx, color, swing === null ? 1 : 0.61 + 0.39 * swing);
    } else if (system === "macos") {
      drawMacFrame(ctx, color, swing === null ? null : -12 * swing);
    } else if (scratch && scratchCtx) {
      drawLinuxFrame(
        ctx,
        scratch,
        scratchCtx,
        color,
        cellPx,
        Math.round(index * cell * dpr),
        place * dpr,
        dpr * scale,
        swing === null ? null : { left: 6 - 12 * swing, right: -6 - 12 * swing },
      );
    }
    ctx.restore();
  }

  if (spriteCache.size >= MAX_SPRITES) {
    const oldest = spriteCache.keys().next().value;
    if (oldest !== undefined) spriteCache.delete(oldest);
  }
  spriteCache.set(key, sprite);
  return sprite;
}

/** Pre-rasterize a running machine's sprite strip while the sidebar is idle & open
 *  so Frame 0 of collapse only performs a single cached drawImage blit (<0.05ms). */
export function warmRailRunningLogo(system: MachineSystem, size = 20): void {
  if (!canRenderCanvas2D() || railsMoving()) return;
  const dpr = Math.min(3, Math.max(1, typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1));
  const ink = readThemeInk();
  getSprite(system, size, ink.rest, dpr);
  if (ink.hover !== ink.rest) getSprite(system, size, ink.hover, dpr);
}

/** Cached 2D canvas replacement for SystemLogo's 24-frame inline SVG strip on
 *  the collapsed rail. Preserves the exact 45/33-step moveWhileSeen animation
 *  and exact geometry/colors across all themes while mounting 1 <canvas> node.
 *
 *  Pass `active={false}` while the sidebar is open so the <canvas> stays
 *  pre-mounted and pre-blitted with zero running animation; on collapse Frame 0
 *  the bitmap is already ready with 0 DOM mounts, 0 canvas.width/height writes,
 *  and 0 canvas.getContext("2d") forced UpdateLayoutTree calls. */
export function RailRunningLogo({
  system,
  state,
  size = 20,
  hovered = false,
  active = true,
}: {
  system: MachineSystem;
  state: MachineState | null;
  size?: number;
  hovered?: boolean;
  /** When false (sidebar open, `.railSummary` at opacity 0), keeps the canvas
   *  pre-mounted and pre-blitted without running `moveWhileSeen`. */
  active?: boolean;
}) {
  const viewRef = useRef<HTMLSpanElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const ctxRef = useRef<CanvasRenderingContext2D | null>(null);
  const lastBlitRef = useRef("");
  const { steps, frameCount, cell, room } = stripGeometry(system, size);
  const dpr = Math.min(3, Math.max(1, typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1));
  const widthPx = Math.round(frameCount * cell * dpr);
  const heightPx = Math.round(cell * dpr);

  const blit = (color: string) => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const blitKey = `${system}|${size}|${color}|${dpr}`;
    if (lastBlitRef.current === blitKey) return;
    const sprite = getSprite(system, size, color, dpr);
    const ctx = ctxRef.current ?? (ctxRef.current = canvas.getContext("2d"));
    if (!sprite || !ctx) return;
    ctx.clearRect(0, 0, widthPx, heightPx);
    ctx.drawImage(sprite, 0, 0);
    lastBlitRef.current = blitKey;
  };

  // Start the exact same compositor-only stepped strip motion as SystemLogo
  // only while the collapsed rail is active. NEVER touch canvas.width/height,
  // canvas.getContext("2d"), or getComputedStyle() here: `.collapsed` was just
  // applied on Frame 0, so a 2D context lookup would force a full-document
  // UpdateLayoutTree synchronously inside the click/Tab handler.
  useLayoutEffect(() => {
    if (!active) return;
    const seen = viewRef.current;
    if (!seen) return;
    return moveWhileSeen(seen, () => [{
      target: seen.firstElementChild!,
      keyframes: Array.from({ length: steps + 1 }, (_, step) => {
        const moment = step % steps;
        return { transform: `translateX(${-(1 + Math.min(moment, steps - 1 - moment)) * cell}px)` };
      }),
      steps,
    }]);
  }, [active, system, size, cell, steps, frameCount]);

  // Pre-blit while open & idle, repaint from cache when hover state or theme
  // changes, and on a cold mount during an active rail move defer getContext/
  // drawImage past Frame 0 so collapse never forces a synchronous style recalc.
  useEffect(() => {
    let pendingMotion = false;
    let rafId = 0;
    const paintNow = () => {
      if (cachedThemeInk) {
        blit(hovered ? cachedThemeInk.hover : cachedThemeInk.rest);
        return;
      }
      if (railsMoving()) {
        pendingMotion = true;
        return;
      }
      const ink = readThemeInk();
      blit(hovered ? ink.hover : ink.rest);
    };
    const sync = () => {
      const targetColor = cachedThemeInk ? (hovered ? cachedThemeInk.hover : cachedThemeInk.rest) : null;
      const targetKey = targetColor ? `${system}|${size}|${targetColor}|${dpr}` : null;
      // Already pre-blitted while open & idle: Frame 0 of collapse is a no-op.
      if (targetKey && lastBlitRef.current === targetKey) return;
      if (railsMoving() && !ctxRef.current) {
        if (!cachedThemeInk) {
          pendingMotion = true;
          return;
        }
        if (!rafId && typeof requestAnimationFrame === "function") {
          rafId = requestAnimationFrame(() => {
            rafId = 0;
            paintNow();
          });
          return;
        }
      }
      paintNow();
    };
    sync();
    const offTheme = subscribeThemeInk(sync);
    const offMotion = onRailMotionChange(() => {
      if (!pendingMotion || railsMoving()) return;
      pendingMotion = false;
      const ink = readThemeInk();
      blit(hovered ? ink.hover : ink.rest);
    });
    return () => {
      if (rafId && typeof cancelAnimationFrame === "function") cancelAnimationFrame(rafId);
      offTheme();
      offMotion();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [system, size, dpr, widthPx, heightPx, hovered]);

  return (
    <span
      className="relative inline-flex shrink-0 items-center justify-center"
      aria-hidden="true"
      data-machine-state={state ?? undefined}
      data-machine-running={active ? "" : undefined}
    >
      <span
        data-machine-system={system}
        style={{ position: "relative", display: "inline-flex", width: size, height: size, alignItems: "center", justifyContent: "center" }}
      >
        <span ref={viewRef} style={{ position: "absolute", inset: -room, overflow: "hidden" }}>
          <span style={{ display: "block", width: frameCount * cell, height: cell }}>
            <canvas
              ref={canvasRef}
              width={widthPx}
              height={heightPx}
              aria-hidden="true"
              data-rail-logo-canvas={system}
              style={{ display: "block", width: frameCount * cell, height: cell }}
            />
          </span>
        </span>
      </span>
    </span>
  );
}
