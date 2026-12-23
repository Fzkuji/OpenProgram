"use client";

import { memo, useEffect } from "react";
import { BellIcon } from "../animated-icons";
import { MachineIcon } from "@/components/machines/machine-icon";
import { useTranslation } from "@/lib/i18n";
import { activateOnKey } from "@/lib/utils";
import { LOCAL_ID, ensureMachines, useMachines } from "@/lib/machines/store";
import { getRecentsView, setRecentsView } from "@/lib/prefs/recents-view";
import { useSessionStore } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { sidebarNavIconClass, sidebarNavItemClass } from "./nav-classes";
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
  useEffect(() => { void ensureMachines(); }, []);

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
    <div key={key} role="button" tabIndex={0} aria-label={tip} data-rail-tip={tip} data-rail-item={key} data-flip={`rail:${key}`}
      className={sidebarNavItemClass + " rail-row relative"} onClick={onPick} onKeyDown={activateOnKey(onPick)}>
      <span className={sidebarNavIconClass + " relative"} data-flip={flip} data-flip-carry="over">
        {icon}
        {count ? <span aria-hidden="true" className={styles.railBadge} style={{ background: tone }}>{count > 99 ? "99+" : count}</span> : null}
      </span>
    </div>
  );
  return (
    <div className="relative z-[1] h-0 shrink-0">
      <div className={styles.railSummary} data-rail-summary="" inert={open}>
        <span aria-hidden="true" data-flip="rail:line" className="mx-auto my-[5px] block h-px w-[22px] bg-border" />
        {item("attention", "waiting", attention ? text(`${attention} need you`, `${attention} 个需要处理`) : text("Nothing needs you", "没有要处理的对话"),
          () => { setRecentsView({ show: attention ? "attention" : "all" }); onOpen(); },
          <BellIcon size={20} aria-hidden="true" />, attention, "var(--status-needs-input)")}
        {machines.filter((machine) => machine.enabled !== false && (machine.id === LOCAL_ID || used.has(machine.id))).map((machine) => {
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
            <MachineIcon machine={local ? null : machine} size={20} running={!open && !away && running > 0} quiet />, 0, "var(--status-working)");
        })}
      </div>
    </div>
  );
});
