"use client";

import { useEffect, useState } from "react";

import { MachineIcon, useMachineName } from "@/components/machines/machine-icon";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, itemCls } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { setMachinePinned, useRecentsView } from "@/lib/prefs/recents-view";
import { LOCAL_ID, ensureMachines, findMachine, useMachines } from "@/lib/machines/store";
import { machineAway, useMachineLoad } from "../use-machine-load";
import { GroupHeading } from "./group-heading";

/** How long a computer may take to answer before its row offers "Retry" again. */
const RETRY_WAIT_MS = 20_000;

/** "Not connected", and a press that tries again. The answer arrives as the
 *  computer's new state, which every client hears. */
function MachineAway({ machineId }: { machineId: string }) {
  const { text } = useTranslation();
  const [trying, setTrying] = useState(false);
  return (
    <button
      type="button"
      data-machine-away=""
      disabled={trying}
      data-tip={text("Try to connect again", "重新连接")}
      onKeyDown={(event) => event.stopPropagation()}
      onClick={(event) => {
        event.stopPropagation();
        setTrying(true);
        void wsRequest<{ id: string }>("test_machine", { id: machineId }, "machine_test",
          (d) => d?.id === machineId, RETRY_WAIT_MS, { requestId: true }).catch(() => null).finally(() => setTrying(false));
      }}
      className="shrink-0 cursor-pointer underline-offset-2 transition-colors hover:text-text-primary hover:underline disabled:cursor-default disabled:no-underline"
    >
      {trying ? text("Connecting…", "连接中…") : text("Not connected", "未连接")}
    </button>
  );
}

/** The heading of a computer's group: its system's logo, its name, and a menu that pins it. */
export function MachineSectionHeader({ machineId, name, count, collapsed, onToggle }: {
  machineId: string;
  /** What its projects call it, where Settings does not list it. */
  name?: string;
  /** The computer's chats, loaded or not. */
  count: number;
  collapsed: boolean;
  onToggle: () => void;
}) {
  const { text } = useTranslation();
  const machine = useMachines((s) => findMachine(s.items, machineId));
  const loaded = useMachines((s) => s.loaded);
  const nameOf = useMachineName();
  const { running, attention } = useMachineLoad()(machineId);
  const pinned = useRecentsView().pinnedMachines.includes(machineId);
  useEffect(() => { void ensureMachines(); }, []);
  const local = machineId === LOCAL_ID;
  // Until the list of machines arrives nothing is known about the connection.
  const away = !local && loaded && machineAway(machine);
  return (
    <GroupHeading
      machineId={machineId}
      icon={<MachineIcon machine={local ? null : machine} size={20} quiet />}
      iconFlip={`system:${machineId}`}
      name={local ? text("This computer", "这台电脑") : nameOf(machine, name ?? machineId)}
      count={count}
      running={running}
      attention={attention}
      away={away ? <MachineAway machineId={machineId} /> : undefined}
      collapsed={collapsed}
      onToggle={onToggle}
      menuItems={(
        <DropdownMenuItem className={itemCls(false) + " " + MENU_ITEM_STATES} onSelect={() => setMachinePinned(machineId, !pinned)}>
          <MenuRow glyph="pin" label={pinned ? text("Unpin", "取消置顶") : text("Pin", "置顶")} />
        </DropdownMenuItem>
      )}
    />
  );
}
