"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "@/lib/i18n";
import { copiedCells, type PlaceModel } from "@/lib/documents/document-places";
import type { OfficeSheet } from "@/lib/documents/office-preview";
import { cn } from "@/lib/utils";
import { PlaceRequest, type DocumentRequests } from "./place-request";
import styles from "./document-places.module.css";

interface Picked { model: PlaceModel; from: string; to: string; /** Selected words of the places. */ selection?: string; /** The pointer is still down. */ dragging?: boolean; /** Picked by a finger. */ touch?: boolean }

const ARROWS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);
/** A pointer that went further than this scrolled or selected; it did not click. */
const CLICK = 6;

const idOf = (node: Node | null): string | null =>
  (node instanceof Element ? node : node?.parentElement)?.closest<HTMLElement>("[data-pick]")?.dataset.pick ?? null;

/** Lets the user pick what carries `data-pick`: a click, Shift and a click for all up to there, a selection of words,
 *  a drag over cells, or the arrow keys, Shift and Enter. The marks are set on the elements directly: a sheet has
 *  tens of thousands of cells, and a drag passes many of them. */
export function PlacePicker({ model, sheet, requests, className, children }: {
  /** null: nothing can be picked. */
  model: PlaceModel | null;
  /** The sheet whose cells are shown. */
  sheet?: OfficeSheet;
  requests?: DocumentRequests;
  className?: string;
  children: ReactNode;
}) {
  const { text } = useTranslation();
  const hintId = useId();
  const root = useRef<HTMLDivElement>(null);
  const elements = useRef(new Map<string, HTMLElement>());
  const press = useRef<{ id: string; x: number; y: number } | null>(null);
  const [state, setState] = useState<Picked | null>(null);
  const [writing, setWriting] = useState(false);
  // On a touch screen: the next tap ends the range.
  const [ranging, setRanging] = useState(false);
  const enabled = Boolean(model && requests);
  const picked = enabled && state?.model === model ? state : null;

  useEffect(() => {
    const map = elements.current;
    map.clear();
    if (!enabled || !model) return;
    for (const element of root.current?.querySelectorAll<HTMLElement>("[data-pick]") ?? []) {
      if (!map.has(element.dataset.pick!)) map.set(element.dataset.pick!, element);
      element.tabIndex = -1;
    }
    const first = map.get(model.ids[0] ?? "");
    if (first) first.tabIndex = 0;
    return () => { for (const element of map.values()) element.removeAttribute("tabindex"); };
  }, [enabled, model]);

  useEffect(() => {
    if (!picked) return;
    const held = picked.model.between(picked.from, picked.to).map((id) => elements.current.get(id)).filter((element) => element !== undefined);
    for (const element of held) element.setAttribute("data-picked", "");
    return () => { for (const element of held) element.removeAttribute("data-picked"); };
  }, [picked]);

  const at = useMemo(() => {
    if (!picked || picked.dragging) return null;
    const place = picked.model.pick(picked.from, picked.to);
    // All words of the places are the places.
    return picked.selection && picked.selection !== place.words.trim() ? { ...place, selection: picked.selection } : place;
  }, [picked]);
  const last = picked?.to;
  const anchor = useCallback(() => last === undefined ? null : elements.current.get(last)?.getBoundingClientRect() ?? null, [last]);
  const bounds = () => {
    // The nearest scrolled ancestor clips what is shown.
    for (let element = root.current as HTMLElement | null; element; element = element.parentElement) {
      if (element.scrollHeight > element.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(element).overflowY)) return element.getBoundingClientRect();
    }
    return root.current?.getBoundingClientRect() ?? null;
  };

  function pick(from: string, to: string, more: Partial<Picked> = {}) {
    if (model) setState({ model, from, to, ...more });
  }
  function clear() { setState(null); setWriting(false); setRanging(false); }
  function focus(id: string) {
    for (const element of root.current?.querySelectorAll<HTMLElement>('[data-pick][tabindex="0"]') ?? []) element.tabIndex = -1;
    const element = elements.current.get(id);
    if (!element) return;
    element.tabIndex = 0;
    element.focus({ preventScroll: true });
    element.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }

  if (!enabled || !model || !requests) return <div ref={root} className={className}>{children}</div>;
  return <><div ref={root} className={cn(styles.pickable, className)} role="group" aria-describedby={hintId} aria-label={text("Document content", "文档内容")}
    onPointerDown={(event) => {
      const id = idOf(event.target as Node);
      press.current = event.button === 0 && id !== null && !(event.target as Element).closest("button, a, input") ? { id, x: event.clientX, y: event.clientY } : null;
    }}
    onPointerMove={(event) => {
      if (!sheet || !press.current || event.pointerType === "touch" || !(event.buttons & 1)) return;
      const id = idOf(document.elementFromPoint(event.clientX, event.clientY));
      if (id === null || (id === press.current.id && !picked?.dragging) || (picked?.dragging && id === picked.to)) return;
      window.getSelection()?.removeAllRanges();
      pick(press.current.id, id, { dragging: true });
    }}
    onPointerUp={(event) => {
      const start = press.current;
      press.current = null;
      if (picked?.dragging) return pick(picked.from, picked.to);
      if (!start) { if (!idOf(event.target as Node) && !writing) clear(); return; }
      const touch = event.pointerType === "touch";
      if ((event.shiftKey || ranging) && picked) {
        window.getSelection()?.removeAllRanges();
        focus(start.id);
        setRanging(false);
        return pick(picked.from, start.id, { touch });
      }
      const selected = window.getSelection();
      const words = selected && !selected.isCollapsed ? selected.toString().trim() : "";
      if (words) {
        const [from, to] = [idOf(selected!.anchorNode), idOf(selected!.focusNode)];
        if (from !== null && to !== null && root.current?.contains(selected!.anchorNode) && root.current.contains(selected!.focusNode)) pick(from, to, { selection: words });
        return;
      }
      if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > CLICK) return;
      if (picked && picked.from === start.id && picked.to === start.id && !picked.selection) return clear();
      focus(start.id);
      pick(start.id, start.id, { touch });
    }}
    onPointerCancel={() => { press.current = null; if (picked?.dragging) clear(); }}
    onKeyDown={(event) => {
      if (event.key === "Escape" && picked) { event.preventDefault(); event.stopPropagation(); clear(); return; }
      const id = event.target instanceof HTMLElement && !event.altKey && !event.metaKey && !event.ctrlKey ? event.target.dataset.pick : undefined;
      if (id === undefined) return;
      if (event.key === "Enter") {
        event.preventDefault();
        if (!picked || !model.between(picked.from, picked.to).includes(id)) pick(id, id);
        setWriting(true);
      } else if (ARROWS.has(event.key)) {
        const next = model.step(id, event.key);
        event.preventDefault();
        if (next === null) return;
        focus(next);
        if (event.shiftKey) pick(picked?.from ?? id, next); else setState(null);
      }
    }}
    onCopy={(event) => {
      if (!sheet || !picked || !window.getSelection()?.isCollapsed) return;
      event.preventDefault();
      event.clipboardData.setData("text/plain", copiedCells(picked.model, sheet, picked.from, picked.to));
    }}>
    <span id={hintId} className="sr-only">{text("The arrow keys go from one place to the next, Shift adds what lies between, and Enter asks for a change there.",
      "用方向键在各处之间移动，按住 Shift 可选中一段，按 Enter 请求修改该处。")}</span>
    {children}
  </div>
  <PlaceRequest at={at} anchor={anchor} bounds={bounds} writing={writing} onWriting={setWriting} onDone={clear} requests={requests}
    range={picked?.touch ? { waiting: ranging, start: () => setRanging(true) } : undefined} onClosed={() => { if (last !== undefined) focus(last); }} /></>;
}
