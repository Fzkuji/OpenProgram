"use client";

import { useMemo, useRef } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import { boundsOf, isGroupNode, PRESET_COLORS, type CanvasNode, type Point, type Rect } from "@/lib/workbench/json-canvas";
import styles from "./workbench.module.css";

const MAP_WIDTH = 192;
const MAP_HEIGHT = 124;
const MAP_PAD = 10;

export interface WorkbenchMinimapProps {
  nodes: CanvasNode[];
  selected: Set<string>;
  view: { x: number; y: number; zoom: number };
  size: { width: number; height: number };
  ariaLabel: string;
  onPanToWorld: (worldPoint: Point) => void;
}

function minimapColor(color: unknown): string | undefined {
  if (typeof color !== "string" || !color) return undefined;
  return (PRESET_COLORS as readonly string[]).includes(color) ? `var(--wb-color-${color})` : color;
}

export function WorkbenchMinimap({ nodes, selected, view, size, ariaLabel, onPanToWorld }: WorkbenchMinimapProps) {
  const svgRef = useRef<SVGSVGElement>(null);
  const dragging = useRef(false);

  const viewportWorld: Rect = useMemo(() => ({
    x: -view.x / view.zoom,
    y: -view.y / view.zoom,
    width: size.width / view.zoom,
    height: size.height / view.zoom,
  }), [view.x, view.y, view.zoom, size.width, size.height]);

  const frame = useMemo(() => {
    const allRects: Rect[] = [...nodes];
    if (viewportWorld.width > 0 && viewportWorld.height > 0) allRects.push(viewportWorld);
    const bounds = boundsOf(allRects) ?? { x: -400, y: -300, width: 800, height: 600 };
    const safeW = Math.max(bounds.width, 1);
    const safeH = Math.max(bounds.height, 1);
    const scale = Math.min((MAP_WIDTH - MAP_PAD * 2) / safeW, (MAP_HEIGHT - MAP_PAD * 2) / safeH);
    const offsetX = (MAP_WIDTH - safeW * scale) / 2 - bounds.x * scale;
    const offsetY = (MAP_HEIGHT - safeH * scale) / 2 - bounds.y * scale;
    return { scale, offsetX, offsetY };
  }, [nodes, viewportWorld]);

  const clientToWorld = (clientX: number, clientY: number): Point | null => {
    const el = svgRef.current;
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    const mx = clientX - rect.left;
    const my = clientY - rect.top;
    return {
      x: (mx - frame.offsetX) / frame.scale,
      y: (my - frame.offsetY) / frame.scale,
    };
  };

  const handlePointerDown = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (event.button !== 0) return;
    event.stopPropagation();
    event.preventDefault();
    dragging.current = true;
    event.currentTarget.setPointerCapture(event.pointerId);
    const pt = clientToWorld(event.clientX, event.clientY);
    if (pt) onPanToWorld(pt);
  };

  const handlePointerMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (!dragging.current) return;
    event.stopPropagation();
    const pt = clientToWorld(event.clientX, event.clientY);
    if (pt) onPanToWorld(pt);
  };

  const handlePointerUp = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (!dragging.current) return;
    event.stopPropagation();
    dragging.current = false;
  };

  const groups = nodes.filter(isGroupNode);
  const items = nodes.filter((n) => !isGroupNode(n));

  return (
    <div
      className={styles.minimap}
      style={{ width: MAP_WIDTH, height: MAP_HEIGHT }}
      data-chrome
      role="region"
      aria-label={ariaLabel}
    >
      <svg
        ref={svgRef}
        className="block size-full cursor-crosshair"
        viewBox={`0 0 ${MAP_WIDTH} ${MAP_HEIGHT}`}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
      >
        {groups.map((node) => {
          const stroke = minimapColor(node.color) ?? "var(--text-muted)";
          return (
            <rect
              key={node.id}
              x={frame.offsetX + node.x * frame.scale}
              y={frame.offsetY + node.y * frame.scale}
              width={Math.max(2, node.width * frame.scale)}
              height={Math.max(2, node.height * frame.scale)}
              rx={2}
              fill={stroke}
              fillOpacity={0.08}
              stroke={stroke}
              strokeOpacity={0.55}
              strokeWidth={1}
              strokeDasharray="2 2"
            />
          );
        })}
        {items.map((node) => {
          const isSelected = selected.has(node.id);
          const tone = minimapColor(node.color);
          return (
            <rect
              key={node.id}
              x={frame.offsetX + node.x * frame.scale}
              y={frame.offsetY + node.y * frame.scale}
              width={Math.max(2.5, node.width * frame.scale)}
              height={Math.max(2, node.height * frame.scale)}
              rx={1.5}
              fill={isSelected ? "var(--wb-accent)" : tone ?? "var(--text-muted)"}
              fillOpacity={isSelected ? 0.9 : tone ? 0.65 : 0.45}
            />
          );
        })}
        {viewportWorld.width > 0 && viewportWorld.height > 0 && (
          <rect
            x={frame.offsetX + viewportWorld.x * frame.scale}
            y={frame.offsetY + viewportWorld.y * frame.scale}
            width={Math.max(6, viewportWorld.width * frame.scale)}
            height={Math.max(6, viewportWorld.height * frame.scale)}
            rx={2}
            fill="var(--wb-accent)"
            fillOpacity={0.08}
            stroke="var(--wb-accent)"
            strokeWidth={1.25}
          />
        )}
      </svg>
    </div>
  );
}
