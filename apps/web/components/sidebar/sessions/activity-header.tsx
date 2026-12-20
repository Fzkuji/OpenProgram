"use client";

/**
 * The size of the buttons at the end of the line over the list, and the ⋯
 * menu that line has while it shows the unread chats (list-toolbar.tsx).
 */

import { useState } from "react";
import * as DM from "@radix-ui/react-dropdown-menu";
import { MoreHorizontal } from "lucide-react";

import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";

// One box for the list's buttons: what cards show, the filter, the ⋯.
export const HEADER_ACTION_BUTTON =
  "relative flex size-(--ui-button-h-xs) items-center justify-center rounded-sm" +
  " transition-colors hover:bg-bg-hover outline-none";

const surface =
  MENU_PANEL +
  " z-(--z-popover) text-text-primary" +
  " data-[state=open]:animate-in data-[state=closed]:animate-out" +
  " data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0" +
  " data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95";

/** The unread chats' ⋯: "Mark all as read". */
export function ActivityMenu({ unread, onMarkAllRead }: { unread: number; onMarkAllRead: () => void }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <DM.Root open={open} onOpenChange={setOpen} modal={false}>
      <DM.Trigger asChild>
        <button
          type="button"
          aria-label={text("Unread chats", "未读会话")}
          onClick={(event) => event.stopPropagation()}
          className={HEADER_ACTION_BUTTON + (open ? " bg-bg-hover text-text-secondary" : " text-text-muted")}
        >
          <MoreHorizontal size={16} aria-hidden="true" />
        </button>
      </DM.Trigger>
      <DM.Portal>
        <DM.Content align="end" sideOffset={6} className={surface + " min-w-[176px]"} onClick={(event) => event.stopPropagation()}>
          <DM.Item className={itemCls(false) + " " + MENU_ITEM_STATES} disabled={!unread} onSelect={onMarkAllRead}>
            <MenuRow glyph="check-circle" label={text("Mark all as read", "全部标为已读")} />
          </DM.Item>
        </DM.Content>
      </DM.Portal>
    </DM.Root>
  );
}
