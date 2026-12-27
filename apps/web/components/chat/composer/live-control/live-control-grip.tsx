"use client";

import { useCallback, useEffect, useRef, useState, type PointerEvent } from "react";
import { GripVertical } from "lucide-react";

import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function centre(button: HTMLButtonElement) {
  // layout-read: one measurement per grab, not on each move.
  const box = button.getBoundingClientRect();
  return { x: box.left + box.width / 2, y: box.top + box.height / 2 };
}

type Grab = {
  button: HTMLButtonElement;
  id: number;
  x: number;
  y: number;
  origin: { x: number; y: number };
  dx: number;
  dy: number;
  screenX: number;
  screenY: number;
};

/** The strip is a native drag region. This button captures the pointer instead
 * so that it can show feedback even when the pointer outruns the window. */
export function LiveControlGrip({ returning }: { returning: boolean }) {
  const { text } = useTranslation();
  const move = desktopBridge()?.liveControl?.moveBarBy;
  const grab = useRef<Grab | null>(null);
  const [dragging, setDragging] = useState(false);

  const release = useCallback((id?: number) => {
    const held = grab.current;
    if (!held || (id !== undefined && id !== held.id)) return;
    grab.current = null;
    if (held.button.hasPointerCapture(held.id)) held.button.releasePointerCapture(held.id);
    setDragging(false);
  }, []);

  useEffect(() => {
    const cancel = () => release();
    window.addEventListener("blur", cancel);
    return () => window.removeEventListener("blur", cancel);
  }, [release]);
  useEffect(() => { if (returning) release(); }, [returning, release]);

  // An older desktop shell can still drag the whole title strip.
  if (!move) return <GripVertical size={14} className="text-text-muted" aria-hidden="true" />;

  const track = (event: PointerEvent<HTMLButtonElement>) => {
    const held = grab.current;
    if (!held || held.id !== event.pointerId || returning) return;
    if (event.type === "pointermove" && !(event.buttons & 1)) return release(held.id);
    // Window-relative coordinates change as we drag. Screen coordinates do not.
    const dx = Math.round(event.screenX - held.screenX);
    const dy = Math.round(event.screenY - held.screenY);
    if (dx === held.dx && dy === held.dy) return;
    held.dx = dx;
    held.dy = dy;
    move(dx, dy, held.x, held.y, held.origin);
  };

  return (
    <HoverTip disabled={dragging || returning} label={text("Drag to move or use the arrow keys", "拖动浮窗，或用方向键移动")}>
      <Button
        variant="ghost" size="icon-xs" type="button"
        aria-label={text("Move floating window", "移动浮窗")}
        aria-keyshortcuts="ArrowUp ArrowDown ArrowLeft ArrowRight"
        data-live-control-grip="" data-dragging={dragging}
        className={cn(
          "touch-none motion-reduce:transition-none",
          dragging
            ? "cursor-grabbing bg-primary/20 text-primary hover:bg-primary/20 dark:hover:bg-primary/20 hover:text-primary duration-0"
            : "cursor-grab bg-foreground/6 text-text-secondary hover:bg-text-bright/12 dark:hover:bg-text-bright/12 hover:text-text-bright duration-100",
        )}
        onMouseDown={(event) => event.preventDefault()}
        onPointerDown={(event) => {
          if (returning || !event.isPrimary || event.button !== 0 || grab.current) return;
          const button = event.currentTarget;
          button.setPointerCapture(event.pointerId);
          grab.current = {
            button, id: event.pointerId, ...centre(button),
            origin: { x: window.screenX, y: window.screenY },
            screenX: event.screenX, screenY: event.screenY, dx: 0, dy: 0,
          };
          setDragging(true);
        }}
        onPointerMove={track}
        onPointerUp={(event) => { track(event); release(event.pointerId); }}
        onPointerCancel={(event) => release(event.pointerId)}
        onLostPointerCapture={(event) => release(event.pointerId)}
        onKeyDown={(event) => {
          if (returning || grab.current || event.ctrlKey || event.altKey || event.metaKey) return;
          const dx = event.key === "ArrowLeft" ? -8 : event.key === "ArrowRight" ? 8 : 0;
          const dy = event.key === "ArrowUp" ? -8 : event.key === "ArrowDown" ? 8 : 0;
          if (!dx && !dy) return;
          event.preventDefault();
          event.stopPropagation();
          const { x, y } = centre(event.currentTarget);
          move(dx, dy, x, y);
        }}
      >
        <GripVertical className="size-3.5" aria-hidden="true" />
      </Button>
    </HoverTip>
  );
}
