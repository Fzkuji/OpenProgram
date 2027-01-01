"use client";

import { memo, useEffect, useState } from "react";
import { BellIcon } from "../animated-icons";
import { MachineIcon } from "@/components/machines/machine-icon";
import { useTranslation } from "@/lib/i18n";
import { activateOnKey } from "@/lib/utils";
import { LOCAL_ID, ensureMachines, useMachines } from "@/lib/machines/store";
import { getRecentsView, setRecentsView } from "@/lib/prefs/recents-view";
import { useSessionStore } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { sidebarNavIconClass, sidebarNavItemClass } from "./nav-classes";
import { canRenderCanvas2D, RailRunningLogo, warmRailRunningLogo, warmRailThemeInk } from "./rail-running-logo";
import { machineAway, useMachineLoad } from "./use-machine-load";
import styles from "./sidebar.module.css";

/** What the closed sidebar still tells, under its links: how many chats need
 *  the user, and each computer with its connection and running activity: this
 *  one and those that have chats, the same the open list shows. A running
 *  computer animates its own monochrome platform logo (no corner bubble); a
 *  remote computer shows full ink when connected, a neutral spinner while
 *  connecting, and a dimmed slashed glyph when not connected. Exact counts
 *  remain in tooltips. A press opens the sidebar on just that: the bell on the
 *  chats that need the user. It is laid over the faded list, so neither moves
 *  the other, and stays mounted like the rail's other parts
 *  (styles/base/layout.css). While the sidebar is open it is transparent, so
 *  no logo moves in it. */
export const RailSummary = memo(function RailSummary({ open, onOpen }: { open: boolean; onOpen: () => void }) {
  const { text } = useTranslation();
  const machines = useMachines((s) => s.items);
  const loaded = useMachines((s) => s.loaded);
  const load = useMachineLoad();
  const attention = useSessionStore((s) => conversationTotals(s.conversations).attention.size);
  const used = useSessionStore((s) => conversationTotals(s.conversations).machines);
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  useEffect(() => {
    void ensureMachines();
    // Pre-cache theme ink colors on mount while open & idle so collapse Frame 0
    // never calls getComputedStyle() synchronously after `.collapsed` mutates DOM.
    warmRailThemeInk();
  }, []);

  const visibleMachines = machines.filter((machine) => machine.enabled !== false && (machine.id === LOCAL_ID || used.has(machine.id)));
  const runningSystemsKey = visibleMachines
    .map((machine) => {
      const local = machine.id === LOCAL_ID;
      const away = loaded && machineAway(machine);
      const connecting = !local && loaded && machine.status?.state === "connecting";
      return !away && !connecting && load(machine.id).running > 0 && machine.system ? machine.system : "";
    })
    .filter(Boolean)
    .join(",");

  // Pre-rasterize running platform canvas strips while open & idle so collapse
  // Frame 0 only copies a cached bitmap (<0.05ms, 0 SVG DOM nodes).
  useEffect(() => {
    if (!open || !runningSystemsKey || !canRenderCanvas2D()) return;
    const warm = () => {
      for (const system of new Set(runningSystemsKey.split(","))) {
        if (system === "macos" || system === "windows" || system === "linux") {
          warmRailRunningLogo(system, 20);
        }
      }
    };
    const ric = (window as Window & { requestIdleCallback?: (cb: () => void) => number; cancelIdleCallback?: (id: number) => void }).requestIdleCallback;
    if (typeof ric === "function") {
      const id = ric(warm);
      return () => (window as Window & { cancelIdleCallback?: (id: number) => void }).cancelIdleCallback?.(id);
    }
    const timer = window.setTimeout(warm, 0);
    return () => window.clearTimeout(timer);
  }, [open, runningSystemsKey]);

  function showMachine(id: string) {
    const key = `project-machine:${id}`;
    const view = getRecentsView();
    // Pinned, it stands in the Pinned list, which has to be open for it.
    const shut = view.pinnedMachines.includes(id) ? [key, "project-section:__pinned__"] : [key];
    setRecentsView({
      groupBy: "project", show: "all",
      collapsedGroups: view.collapsedGroups.filter((group) => !shut.includes(group)),
      openedOldBuckets: view.openedOldBuckets.includes(key) ? view.openedOldBuckets : [...view.openedOldBuckets, key],
    });
    onOpen();
    // The section is drawn with the change above; the list may still be opening.
    requestAnimationFrame(() => requestAnimationFrame(() =>
      document.querySelector(`[data-machine-lane="${CSS.escape(id)}"]`)?.scrollIntoView({ block: "start" })));
  }

  // Each icon is the open sidebar's own, gone to the rail (moves.tsx).
  const item = (key: string, flip: string, tip: string, onPick: () => void, icon: React.ReactNode, count: number, tone: string) => (
    <div key={key} role="button" tabIndex={open ? -1 : 0} aria-label={tip} data-rail-tip={tip} data-rail-item={key} data-flip={`rail:${key}`}
      className={sidebarNavItemClass + " rail-row relative"} onClick={onPick} onKeyDown={activateOnKey(onPick)}
      onPointerEnter={() => setHoveredId(key)} onPointerLeave={() => setHoveredId((prev) => (prev === key ? null : prev))}>
      <span className={sidebarNavIconClass + " relative"} data-flip={flip} data-flip-carry="over">
        {icon}
        {count ? <span aria-hidden="true" className={styles.railBadge} style={{ background: tone }}>{count > 99 ? "99+" : count}</span> : null}
      </span>
    </div>
  );
  // Keep the running canvas strip mounted in both open and collapsed states
  // (matching layout.css's zero-mount-on-toggle invariant) with `active={!open}`
  // pausing its animation while open: collapse Frame 0 then performs 0 DOM
  // mounts, 0 canvas.width/height writes, and 0 getContext("2d") forced recalcs.
  const useCanvasLogo = canRenderCanvas2D();
  return (
    <div className="relative z-[1] h-0 shrink-0">
      <div className={styles.railSummary} data-rail-summary="" aria-hidden={open || undefined}>
        <span aria-hidden="true" data-flip="rail:line" className="mx-auto my-[5px] block h-px w-[22px] bg-border" />
        {item("attention", "waiting", attention ? text(`${attention} need you`, `${attention} 个需要处理`) : text("Nothing needs you", "没有要处理的对话"),
          () => { setRecentsView({ show: attention ? "attention" : "all" }); onOpen(); },
          <BellIcon size={20} aria-hidden="true" />, attention, "var(--status-needs-input)")}
        {visibleMachines.map((machine) => {
          const local = machine.id === LOCAL_ID;
          const away = loaded && machineAway(machine);
          const connecting = !local && loaded && machine.status?.state === "connecting";
          const running = load(machine.id).running;
          const name = local ? text("This computer", "这台电脑") : machine.name;
          const state = away
            ? text("not connected", "未连接")
            : connecting
              ? text("connecting…", "连接中…")
              : running
                ? text(`${running} running`, `${running} 个运行中`)
                : !local && loaded
                  ? text("connected", "已连接")
                  : "";
          return item(machine.id, `system:${machine.id}`, state ? `${name} · ${state}` : name, () => showMachine(machine.id),
            useCanvasLogo && !away && !connecting && running > 0 && machine.system
              ? <RailRunningLogo system={machine.system} state={local ? null : machine.status?.state ?? "connecting"} size={20} hovered={hoveredId === machine.id} active={!open} />
              : <MachineIcon machine={local ? null : machine} size={20} running={!open && !away && running > 0} quiet />, 0, "var(--status-working)");
        })}
      </div>
    </div>
  );
});
