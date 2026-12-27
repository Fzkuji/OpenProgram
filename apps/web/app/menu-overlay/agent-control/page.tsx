"use client";

/**
 * The control overlay over a desktop app window an Agent operates, drawn in
 * a transparent click-through window the desktop shell lays over it with a
 * margin (apps/desktop/main/worker/agent-control.js). A web page the Agent
 * operates gets the same overlay over its native view
 * (apps/desktop/main/windows/action-cues.js), without the lights, and a
 * display Live Control works on under Windows gets it with a border
 * (apps/desktop/main/worker/display-overlays.js):
 *
 * - an accent glow along the inside of the window's edge that breathes while
 *   the Agent holds it;
 * - the window's close, minimize and zoom lights in the accent, pulsing in turn;
 * - the agent cursor, which stays in the window between steps and glides
 *   along a gentle arc to the next one, pressing where it clicks.
 *
 * Windows in front of the controlled one are cut out of the glow, lights, and
 * annotations (including HTML text/cards via the SVG mask + occlusion check),
 * and the cursor hides while the point it goes to lies under one of them.
 */

import { Suspense, useEffect, useRef, useState } from "react";

import { AgentCursor } from "@/components/agent-cursor/agent-cursor";
import {
  clampAnnotationLabel,
  coveredPoint,
  coveredRect,
} from "@/components/agent-cursor/covered-point";
import styles from "./agent-control.module.css";

interface OverlayAnnotation {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
  x2?: number;
  y2?: number;
  label: string;
  text?: string;
  title?: string;
  fontSize?: number;
  color?: string;
  bg?: string;
  weight?: number;
  opacity?: number;
  anchor?: "center";
  kind: "box" | "pin" | "circle" | "arrow" | "text" | "card";
}

interface ControlUpdate {
  windowId?: number;
  margin: number;
  width: number;
  height: number;
  appName: string;
  buttons: number[] | null;
  occluders: number[][];
  annotations?: OverlayAnnotation[];
  companionState?: "idle" | "listening" | "thinking" | "working" | "confirming" | "paused" | "error" | "stopped";
  ending?: boolean;
  reducedMotion?: boolean;
  /** False while the cursor shows without the Agent holding the page. */
  glow?: boolean;
  /** The corner radius of what the glow follows; a macOS window's by default. */
  radius?: number;
  /** A line along the edge for as long as the session is on, also while it is paused or waits. */
  border?: boolean;
  /** Relative to the window's top left. */
  cursor: { x: number; y: number; action: string; seq: number } | null;
}

interface ControlBridge {
  ready(): void;
  onUpdate(cb: (payload: ControlUpdate) => void): () => void;
}

function controlBridge(): ControlBridge | null {
  return (window as unknown as { openprogramDesktop?: { agentControlOverlay?: ControlBridge } })
    .openprogramDesktop?.agentControlOverlay ?? null;
}

// The corner of a macOS window, which the glow follows.
const WINDOW_RADIUS = 10;
const CURSOR_BOX = 40;
const BORDER_WIDTH = 4;
// Steps that press something play the press and ripple when the cursor lands.
const PRESSES = /click|press(?!_key)|select|drag|toggle|perform|open/;

const easeInOut = (t: number) => (t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2);

function AgentControlPage() {
  const [update, setUpdate] = useState<ControlUpdate | null>(null);
  const [press, setPress] = useState(0);
  // The App's interface zoom reaches this page too; geometry comes in
  // screen points, so the stage is scaled back to points.
  const [viewportWidth, setViewportWidth] = useState(() => (typeof window === "undefined" ? 0 : window.innerWidth));
  const cursorRef = useRef<HTMLDivElement>(null);
  // Where the cursor's tip is now, in overlay coordinates.
  const at = useRef<{ x: number; y: number } | null>(null);
  const windowId = useRef<number | undefined>(undefined);
  const shownSeq = useRef<number | null>(null);
  const frame = useRef(0);

  useEffect(() => {
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
    const api = controlBridge();
    if (!api) return;
    const resize = () => setViewportWidth(window.innerWidth);
    window.addEventListener("resize", resize);
    const stop = api.onUpdate(setUpdate);
    api.ready();
    return () => { stop(); window.removeEventListener("resize", resize); };
  }, []);

  // Glide to each new step; follow the window when it moves.
  useEffect(() => {
    const node = cursorRef.current;
    if (!update || !node) return;
    const { margin, cursor, reducedMotion, occluders } = update;
    // The previous local point belongs to the previous window, even if
    // React batches the target change and the next step in a single paint.
    if (windowId.current !== update.windowId) {
      windowId.current = update.windowId;
      shownSeq.current = null;
      at.current = null;
      setPress(0);
    }
    if (!cursor) {
      cancelAnimationFrame(frame.current);
      node.style.opacity = "0";
      return;
    }
    const target = { x: margin + cursor.x, y: margin + cursor.y };
    const place = (p: { x: number; y: number }) => {
      at.current = p;
      node.style.transform = `translate(${p.x - CURSOR_BOX / 2}px, ${p.y - CURSOR_BOX / 2}px)`;
      node.style.opacity = coveredPoint(occluders, p.x, p.y) ? "0" : "1";
    };
    if (shownSeq.current === cursor.seq) {
      // Same step, the window moved: the cursor moves with it.
      cancelAnimationFrame(frame.current);
      place(target);
      return;
    }
    shownSeq.current = cursor.seq;
    const land = () => { if (PRESSES.test(cursor.action)) setPress(cursor.seq); };
    // The first step starts from the middle of the window.
    const start = at.current ?? { x: update.width / 2, y: update.height / 2 };
    const dx = target.x - start.x;
    const dy = target.y - start.y;
    const distance = Math.hypot(dx, dy);
    cancelAnimationFrame(frame.current);
    if (reducedMotion || distance < 2) {
      place(target);
      land();
      return;
    }
    place(start);
    // A gentle arc: the control point sits off the straight line, to its left.
    const bend = Math.min(distance * 0.16, 56);
    const control = { x: start.x + dx / 2 + (dy / distance) * bend, y: start.y + dy / 2 - (dx / distance) * bend };
    const duration = Math.min(680, Math.max(240, 200 + distance * 0.7));
    const began = performance.now();
    const step = (now: number) => {
      const t = easeInOut(Math.min(1, (now - began) / duration));
      const u = 1 - t;
      place({
        x: u * u * start.x + 2 * u * t * control.x + t * t * target.x,
        y: u * u * start.y + 2 * u * t * control.y + t * t * target.y,
      });
      if (t < 1) frame.current = requestAnimationFrame(step);
      else land();
    };
    frame.current = requestAnimationFrame(step);
  }, [update]);

  useEffect(() => () => cancelAnimationFrame(frame.current), []);

  if (!update) return null;
  const { margin, width, height, buttons, occluders, ending, reducedMotion, companionState } = update;
  const annotations = Array.isArray(update.annotations) ? update.annotations : [];
  const radius = update.radius ?? WINDOW_RADIUS;
  const cursorShown = update.cursor !== null && !coveredPoint(occluders, margin + update.cursor.x, margin + update.cursor.y);
  const w = width - 2 * margin;
  const h = height - 2 * margin;
  // The title-bar lights: three evenly spaced circles across the buttons' frame.
  const lights = buttons ? (() => {
    const [bx, by, bw, bh] = buttons;
    const r = bh / 2;
    return [0, 1, 2].map((i) => ({ cx: bx + r + (i * (bw - bh)) / 2, cy: by + r, r: r + 0.5 }));
  })() : [];

  // The words inside a box are a text of their own, in its middle.
  const htmlAnnotations = annotations.flatMap((ann): OverlayAnnotation[] => (ann.kind === "box" && ann.text ? [{ ...ann, text: undefined }, {
    ...ann, id: `${ann.id}-text`, kind: "text", label: "", x: ann.x + ann.width / 2, y: ann.y + ann.height / 2,
    fontSize: ann.fontSize ?? Math.max(14, Math.min(96, ann.height * 0.4, (ann.width * 0.85) / Math.max(1, ann.text.length))), // glyph: fit on-screen canvas text to the annotation bounds
  }] : [ann])).map((ann) => {
    if (ann.kind === "text") {
      const content = ann.text || ann.label;
      if (!content) return null;
      const fontSize = ann.fontSize ?? 96;
      const estW = ann.width > 0 ? ann.width : Math.min(width * 0.9, Math.max(fontSize, content.length * fontSize * 0.55));
      const estH = ann.height > 0 ? ann.height : fontSize * 1.1;
      if (coveredRect(occluders, { x: ann.x - estW / 2, y: ann.y - estH / 2, width: estW, height: estH })) {
        return null;
      }
      const hasBg = Boolean(ann.bg && ann.bg !== "none" && ann.bg !== "transparent");
      const isSurfacePill = ann.bg === "glass";
      return (
        <div
          key={ann.id}
          data-overlay-kind="text"
          data-overlay-id={ann.id}
          className={`${styles.overlayText} ${hasBg ? styles.overlayTextPill : ""} ${isSurfacePill ? styles.overlayTextSurface : ""}`}
          style={{
            left: `${ann.x}px`,
            top: `${ann.y}px`,
            fontSize: `${fontSize}px`, // glyph: dynamic on-screen canvas text size (12..420px)
            fontWeight: ann.weight ?? 700,
            color: ann.color || undefined,
            background: hasBg && !isSurfacePill ? ann.bg : undefined,
            opacity: ann.opacity ?? 1,
          }}
        >
          {content}
        </div>
      );
    }
    if (ann.kind === "card") {
      const content = ann.text || ann.label;
      if (!content && !ann.title) return null;
      const cardW = ann.width > 0 ? ann.width : 320;
      const cardH = ann.height > 0 ? ann.height : 96;
      const centered = ann.anchor === "center";
      const left = centered ? ann.x - cardW / 2 : ann.x;
      const top = centered ? ann.y - cardH / 2 : ann.y;
      if (coveredRect(occluders, { x: left, y: top, width: cardW, height: cardH })) {
        return null;
      }
      const hasCustomBg = Boolean(ann.bg && ann.bg !== "glass" && ann.bg !== "none" && ann.bg !== "transparent");
      return (
        <div
          key={ann.id}
          data-overlay-kind="card"
          data-overlay-id={ann.id}
          className={styles.overlayCard}
          style={{
            left: `${ann.x}px`,
            top: `${ann.y}px`,
            width: `${cardW}px`,
            minHeight: ann.height > 0 ? `${ann.height}px` : undefined,
            transform: centered ? "translate(-50%, -50%)" : undefined,
            fontSize: ann.fontSize ? `${ann.fontSize}px` : undefined, // glyph: dynamic on-screen overlay card size
            color: ann.color || undefined,
            background: hasCustomBg ? ann.bg : undefined,
            opacity: ann.opacity ?? 1,
          }}
        >
          {ann.title ? <div className={styles.overlayCardTitle}>{ann.title}</div> : null}
          {content ? <div className={styles.overlayCardBody}>{content}</div> : null}
        </div>
      );
    }
    if (!ann.label) return null;
    const layout = clampAnnotationLabel(ann, width, height);
    if (coveredPoint(occluders, layout.anchorX, layout.anchorY) || coveredPoint(occluders, layout.left, layout.top)) {
      return null;
    }
    return (
      <div
        key={ann.id}
        data-overlay-kind="label"
        data-overlay-id={ann.id}
        data-label-align={layout.align}
        className={styles.annotationLabel}
        style={{
          left: `${layout.left}px`,
          top: `${layout.top}px`,
          transform: layout.transform,
          maxWidth: `${layout.maxWidth}px`,
          borderColor: ann.color || undefined,
          opacity: ann.opacity ?? 1,
        }}
      >
        {ann.label}
      </div>
    );
  });

  return (
    <div className={styles.stage} data-ending={ending ? "true" : undefined} data-reduced-motion={reducedMotion ? "true" : undefined}
      style={{ width, height, transform: viewportWidth && width ? `scale(${viewportWidth / width})` : undefined }}>
      <svg className={styles.layer} width={width} height={height}>
        <defs>
          <mask id="agent-control-uncovered" maskUnits="userSpaceOnUse" x={0} y={0} width={width} height={height}>
            <rect x={0} y={0} width={width} height={height} fill="#fff" />
            {occluders.map(([x, y, ow, oh], i) => <rect key={i} x={x} y={y} width={ow} height={oh} fill="#000" />)}
          </mask>
          {/* The glow lives inside the window and fades toward its middle. */}
          <clipPath id="agent-control-window">
            <rect x={margin} y={margin} width={w} height={h} rx={radius} />
          </clipPath>
          <filter id="agent-control-glow" x="-10%" y="-10%" width="120%" height="120%">
            <feGaussianBlur stdDeviation={11} />
          </filter>
          <marker id="agent-control-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="context-stroke" />
          </marker>
        </defs>
        <g mask="url(#agent-control-uncovered)">
          {update.glow === false ? null : (
            <g className={styles.breathe} clipPath="url(#agent-control-window)">
              <rect className={styles.glow} x={margin} y={margin} width={w} height={h} rx={radius}
                filter="url(#agent-control-glow)" />
            </g>
          )}
          {update.border ? (
            <rect className={styles.border} data-agent-control-border="true" data-companion-state={companionState ?? undefined}
              x={margin + BORDER_WIDTH / 2} y={margin + BORDER_WIDTH / 2}
              width={w - BORDER_WIDTH} height={h - BORDER_WIDTH} strokeWidth={BORDER_WIDTH} />
          ) : null}
          {lights.length ? (
            <g data-agent-control-lights="true">
              {lights.map((light, i) => (
                <g key={i}>
                  <circle className={styles.light} cx={light.cx} cy={light.cy} r={light.r} />
                  <circle className={styles.lightPulse} cx={light.cx} cy={light.cy} r={light.r}
                    style={{ animationDelay: `${i * 0.2}s` }} />
                </g>
              ))}
            </g>
          ) : null}
          {annotations.length ? (
            <g data-agent-control-annotations="true">
              {annotations.map((ann) => {
                const strokeColor = ann.color || undefined;
                const opacity = ann.opacity ?? 1;
                if (ann.kind === "box") {
                  return (
                    <rect
                      key={ann.id}
                      className={styles.annotationBox}
                      x={ann.x}
                      y={ann.y}
                      width={ann.width}
                      height={ann.height}
                      rx={8}
                      style={{
                        stroke: strokeColor,
                        fill: strokeColor ? `color-mix(in srgb, ${strokeColor} 14%, transparent)` : undefined,
                        opacity,
                      }}
                    />
                  );
                }
                if (ann.kind === "circle") {
                  const r = Math.max(12, Math.max(ann.width, ann.height) / 2 || 36);
                  return (
                    <circle
                      key={ann.id}
                      className={styles.annotationCircle}
                      cx={ann.x}
                      cy={ann.y}
                      r={r}
                      style={{
                        stroke: strokeColor,
                        fill: strokeColor ? `color-mix(in srgb, ${strokeColor} 12%, transparent)` : undefined,
                        opacity,
                      }}
                    />
                  );
                }
                if (ann.kind === "arrow" && typeof ann.x2 === "number" && typeof ann.y2 === "number") {
                  return (
                    <line
                      key={ann.id}
                      className={styles.annotationArrow}
                      x1={ann.x}
                      y1={ann.y}
                      x2={ann.x2}
                      y2={ann.y2}
                      markerEnd="url(#agent-control-arrow)"
                      style={{ stroke: strokeColor, opacity }}
                    />
                  );
                }
                if (ann.kind === "text" || ann.kind === "card") {
                  return null;
                }
                return (
                  <g key={ann.id} style={{ opacity }}>
                    <circle className={styles.annotationPulse} cx={ann.x} cy={ann.y} r={14} style={{ stroke: strokeColor }} />
                    <circle className={styles.annotationPin} cx={ann.x} cy={ann.y} r={6} style={{ fill: strokeColor }} />
                  </g>
                );
              })}
            </g>
          ) : null}
          {annotations.length ? (
            <foreignObject x={0} y={0} width={width} height={height} data-agent-control-html-layer="true">
              <div className={styles.htmlLayer} style={{ width, height }}>
                {htmlAnnotations}
              </div>
            </foreignObject>
          ) : null}
        </g>
      </svg>
      <div
        ref={cursorRef}
        className={styles.cursor}
        data-companion-state={companionState ?? undefined}
        style={{ opacity: cursorShown ? 1 : 0 }}
      >
        <AgentCursor play={press && !reducedMotion ? "once" : "never"} playSeq={press} />
      </div>
    </div>
  );
}

export default function Page() {
  return (
    <Suspense>
      <AgentControlPage />
    </Suspense>
  );
}
