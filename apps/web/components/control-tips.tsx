"use client";

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";

import { HOVER_TIP_DELAY_MS } from "@/components/ui/tooltip";
import { Kbd } from "@/components/ui/kbd";

/** Names a control on hover with the app's own tip, never the system's.
 *  - A collapsed rail shows icons only, so each row names itself, as the
 *    Dock does: its own label (hidden while collapsed), or `data-rail-tip`.
 *    The rail toggles name themselves open too, and so does a wide
 *    sidebar's one line of destinations, which may be icons only.
 *  - Any other control with a `title` (or `data-tip`) shows that instead
 *    of the native tooltip: the title moves to `data-tip` on first hover,
 *    and becomes the aria-label when the control has none.
 *  A vertical strip puts `data-tip-side="right"` (or left) on its
 *  controls. A control with a key puts it in `data-tip-keys`
 *  (space-separated, e.g. "⇧1" or "⌘ Z"): the keys show as key caps at the
 *  end of the tip, after all of its text, never as text mixed into it. Only controls and glyph-only marks get tips; text keeps no hover tip,
 *  and no element carries a native `title`. Every tip waits
 *  `HOVER_TIP_DELAY_MS` before showing (no instant carry across controls),
 *  so passing a pointer across controls never flashes tips. */
const RAIL = ".sidebar.collapsed :is(.sidebar-nav-item, [data-rail-tip]), .sidebar .sidebar-toggle, [data-nav-line] .sidebar-nav-item:not([data-search-field])";
// An explicit `data-tip` opts any element in: a clickable row built from a
// div, or a glyph-only mark (a capability icon, a status dot) whose meaning
// is otherwise invisible.
const CONTROL = ":is(button, a[href], [role=button], [role=tab], [role=menuitem], [role=switch], summary):is([title], [data-tip]), [data-tip]";
const MARGIN = 8;

type Side = "left" | "right" | "top" | "bottom";
type Tip = { label: string; keys: string[]; x: number; y: number; side: Side };

/** Compute horizontal & vertical nudges so a tooltip box stays inside the
 *  viewport with at least `margin` px clearance on every edge. */
export function clampTipToViewport(
  rect: { left: number; right: number; top: number; bottom: number },
  viewport: { width: number; height: number },
  margin = MARGIN,
): { dx: number; dy: number } {
  const dx = rect.left < margin
    ? margin - rect.left
    : rect.right > viewport.width - margin
      ? viewport.width - margin - rect.right
      : 0;
  const dy = rect.top < margin
    ? margin - rect.top
    : rect.bottom > viewport.height - margin
      ? viewport.height - margin - rect.bottom
      : 0;
  return { dx, dy };
}

function findTipTarget(target: EventTarget | null): HTMLElement | null {
  const element = target as Element | null;
  if (!element || typeof element.closest !== "function") return null;
  // A chat of the sidebar shows its details at the sidebar's foot (sidebar/sessions/session-detail.tsx).
  if (element.closest("[data-conv-row], [data-square]")) return null;
  return element.closest<HTMLElement>(RAIL) ?? element.closest<HTMLElement>(CONTROL) ?? null;
}

function isKeyboardFocusVisible(el: HTMLElement): boolean {
  try {
    return el.matches(":focus-visible");
  } catch {
    return false;
  }
}

function labelOf(el: HTMLElement): string {
  if (el.matches(RAIL)) {
    return (el.dataset.railTip
      || (el.classList.contains("sidebar-toggle") ? el.getAttribute("aria-label") : null)
      || el.querySelector<HTMLElement>(".sidebar-nav-label")?.textContent
      || el.getAttribute("aria-label")
      || "").trim();
  }
  const title = el.getAttribute("title");
  if (title) {
    el.dataset.tip = title;
    el.removeAttribute("title");
    if (!el.hasAttribute("aria-label") && !el.textContent?.trim()) el.setAttribute("aria-label", title);
  }
  return (el.dataset.tip ?? "").trim();
}

function placeTip(el: HTMLElement, label: string): Tip {
  const keys = (el.dataset.tipKeys ?? "").split(/\s+/).filter(Boolean);
  return { ...anchor(el), label, keys };
}

function anchor(el: HTMLElement): Omit<Tip, "label" | "keys"> {
  const r = el.getBoundingClientRect();
  if (el.closest("[data-nav-line]")) return { x: r.left + r.width / 2, y: r.bottom + 6, side: "bottom" };
  if (el.closest(".sidebar")) {
    const right = !!el.closest(".right-sidebar");
    return { y: r.top + r.height / 2, x: right ? r.left - 10 : r.right + 10, side: right ? "left" : "right" };
  }
  // A vertical strip of controls names them beside it, where the tip
  // covers no neighbour: `data-tip-side`.
  const side = el.dataset.tipSide;
  if (side === "right" || side === "left") {
    return { y: r.top + r.height / 2, x: side === "right" ? r.right + 10 : r.left - 10, side };
  }
  // Below a control near the top of the window (the tab strip), above
  // anything else.
  const below = r.top < 120;
  return { x: r.left + r.width / 2, y: below ? r.bottom + 6 : r.top - 6, side: below ? "bottom" : "top" };
}

export function ControlTips() {
  const [tip, setTip] = useState<Tip | null>(null);
  useEffect(() => {
    let timer: number | undefined, current: HTMLElement | null = null;
    const place = (el: HTMLElement) => {
      const label = labelOf(el);
      if (!label) return;
      setTip(placeTip(el, label));
    };
    const hide = () => {
      window.clearTimeout(timer);
      current = null;
      setTip(null);
    };
    const canHover = window.matchMedia("(hover: hover)");
    const over = (e: PointerEvent) => {
      const el = findTipTarget(e.target);
      if (el === current) return;
      hide();
      // A touch screen has no hover: WebKit also sends a mouse-typed over
      // when a tap changes what lies under the finger (a submenu sheet
      // closing), so the device decides, not the event.
      if (!el || e.pointerType === "touch" || !canHover.matches) return;
      current = el;
      // Take the title now, so the system's own tip never comes up.
      if (!el.matches(RAIL)) labelOf(el);
      timer = window.setTimeout(() => { if (current === el && el.isConnected) place(el); }, HOVER_TIP_DELAY_MS);
    };
    const focusIn = (e: FocusEvent) => {
      const el = findTipTarget(e.target);
      if (!el) {
        hide();
        return;
      }
      if (!isKeyboardFocusVisible(el)) return;
      if (el.getAttribute("aria-expanded") === "true") return;
      if (el === current) return;
      hide();
      current = el;
      if (!el.matches(RAIL)) labelOf(el);
      place(el);
    };
    const focusOut = (e: FocusEvent) => {
      const el = findTipTarget(e.target);
      if (!el || el === current) hide();
    };
    const keyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") hide();
    };
    // A press acts on the control: its name is no longer needed.
    const press = () => { if (current) { window.clearTimeout(timer); setTip(null); } };
    const leave = (e: PointerEvent) => { if (!e.relatedTarget) hide(); };
    document.addEventListener("pointerover", over);
    document.addEventListener("pointerdown", press, true);
    document.addEventListener("pointerout", leave);
    document.addEventListener("focusin", focusIn);
    document.addEventListener("focusout", focusOut);
    document.addEventListener("keydown", keyDown);
    document.addEventListener("scroll", hide, true);
    window.addEventListener("blur", hide);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("pointerover", over);
      document.removeEventListener("pointerdown", press, true);
      document.removeEventListener("pointerout", leave);
      document.removeEventListener("focusin", focusIn);
      document.removeEventListener("focusout", focusOut);
      document.removeEventListener("keydown", keyDown);
      document.removeEventListener("scroll", hide, true);
      window.removeEventListener("blur", hide);
    };
  }, []);
  if (!tip) return null;
  const transform = tip.side === "left" ? "translate(-100%, -50%)"
    : tip.side === "right" ? "translate(0, -50%)"
    : tip.side === "bottom" ? "translate(-50%, 0)" : "translate(-50%, -100%)";
  return createPortal(
    <div
      role="tooltip"
      className="hover-tip rail-tip pointer-events-none fixed z-(--z-tooltip) w-max max-w-[min(320px,calc(100vw-16px))] whitespace-pre-line [overflow-wrap:anywhere] rounded-md px-3 py-1.5 text-fs-xs"
      data-side={tip.side}
      ref={node => {
        // Keep a tip near any window edge (horizontal & vertical) inside the window.
        if (!node) return;
        node.style.marginLeft = "";
        node.style.marginTop = "";
        const r = node.getBoundingClientRect();
        const { dx, dy } = clampTipToViewport(r, {
          width: window.innerWidth,
          height: window.innerHeight,
        });
        if (dx) node.style.marginLeft = `${dx}px`;
        if (dy) node.style.marginTop = `${dy}px`;
      }}
      style={{ top: tip.y, left: tip.x, transform }}
    >
      {tip.keys.length ? <TipWithKeys label={tip.label} keys={tip.keys} /> : tip.label}
    </div>,
    document.body,
  );
}

/** The whole text first, then the key caps at the end of its last line. */
function TipWithKeys({ label, keys }: { label: string; keys: string[] }) {
  return (
    <>
      {label}
      <span className="ml-2 inline-flex translate-y-[-1px] items-center gap-1 align-middle">
        {keys.map((key, index) => (
          <Kbd key={`${key}-${index}`} className="bg-[color-mix(in_srgb,var(--text-on-tooltip)_20%,transparent)] text-[var(--text-on-tooltip)]">{key}</Kbd>
        ))}
      </span>
    </>
  );
}
