import { useEffect, useRef, useState } from "react";
import type { CSSProperties, HTMLAttributes } from "react";

interface Place { key: string; from: number; to: number }
interface Drag { key: string; pointerId: number; element: HTMLElement; start: number; places: Place[]; active: boolean }
interface Carried { key: string; by: number; at: number; to: number; step: number }

/**
 * Rows of one short list put in another order with the mouse: the row goes with
 * the pointer, the others make room, and the new order is told once, on release.
 * The page keeps its order until then, so nothing is drawn anew under the
 * pointer. `across`: they stand in a line instead of a column.
 */
export function useRowDrag(keys: readonly string[], across: boolean, onOrder: (keys: string[]) => void) {
  const drag = useRef<Drag | null>(null);
  const [carried, setCarried] = useState<Carried | null>(null);
  const swallow = useRef(false);

  function stop() {
    const was = drag.current;
    drag.current = null;
    if (was?.element.hasPointerCapture(was.pointerId)) was.element.releasePointerCapture(was.pointerId);
    setCarried(null);
  }
  useEffect(() => {
    if (!carried) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") stop(); };
    window.addEventListener("keydown", onKey);
    window.addEventListener("blur", stop);
    return () => { window.removeEventListener("keydown", onKey); window.removeEventListener("blur", stop); };
  }, [carried]);

  const along = (event: { clientX: number; clientY: number }) => across ? event.clientX : event.clientY;
  const rowProps = (key: string): HTMLAttributes<HTMLElement> & { "data-row-key": string; "data-dragging"?: "" } => {
    const index = keys.indexOf(key);
    const by = !carried ? 0 : carried.key === key ? carried.by
      : index > carried.at && index <= carried.to ? -carried.step
        : index < carried.at && index >= carried.to ? carried.step : 0;
    const style: CSSProperties | undefined = by || carried?.key === key
      ? { transform: across ? `translateX(${by}px)` : `translateY(${by}px)` } : undefined;
    return {
      "data-row-key": key,
      "data-dragging": carried?.key === key ? "" : undefined,
      style,
      onDragStart: (event) => event.preventDefault(),
      onPointerDown: (event) => {
        swallow.current = false;
        // A finger scrolls the sidebar from here.
        if (drag.current || event.button !== 0 || event.pointerType === "touch" || (event.target as Element).closest("button")) return;
        const places = Array.from(event.currentTarget.parentElement!.querySelectorAll<HTMLElement>(":scope > [data-row-key]"), (row): Place => {
          const box = row.getBoundingClientRect();
          return { key: row.dataset.rowKey!, from: across ? box.left : box.top, to: across ? box.right : box.bottom };
        });
        drag.current = { key, pointerId: event.pointerId, element: event.currentTarget, start: along(event), places, active: false };
      },
      onPointerMove: (event) => {
        const now = drag.current;
        if (!now || now.pointerId !== event.pointerId) return;
        const { places } = now;
        const at = places.findIndex((place) => place.key === key);
        if (!now.active) {
          if (Math.abs(along(event) - now.start) < 6 || places.length < 2 || at < 0) return;
          now.active = true;
          now.element.setPointerCapture(now.pointerId);
        }
        // It stays within the list it is in.
        const wish = along(event) - now.start;
        const moved = Math.max(places[0].from - places[at].from, Math.min(places[places.length - 1].to - places[at].to, wish));
        const step = at + 1 < places.length ? places[at + 1].from - places[at].from : places[at].from - places[at - 1].from;
        const to = Math.max(0, Math.min(places.length - 1, at + Math.round(moved / step)));
        setCarried({ key, by: moved, at, to, step });
      },
      onPointerUp: (event) => {
        const now = drag.current;
        if (!now || now.pointerId !== event.pointerId) return;
        const to = now.active ? carried?.to : undefined;
        swallow.current = now.active;
        stop();
        const at = keys.indexOf(key);
        if (to === undefined || to === at) return;
        const next = keys.filter((other) => other !== key);
        next.splice(to, 0, key);
        onOrder(next);
      },
      onPointerCancel: stop,
      onClickCapture: (event) => {
        if (!swallow.current) return;
        swallow.current = false;
        event.preventDefault();
        event.stopPropagation();
      },
    };
  };
  return { carrying: !!carried, rowProps };
}
