"use client";

/**
 * The size of the buttons at the end of the line over the list, and the ⋯
 * menu that line has while it shows the unread chats (list-toolbar.tsx).
 */

import { useState } from "react";
import { MoreHorizontal } from "lucide-react";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";

// One box for the list's buttons: what cards show, the filter, the ⋯.
export const HEADER_ACTION_BUTTON =
  "relative flex size-(--ui-button-h-xs) items-center justify-center rounded-sm" +
  " transition-colors hover:bg-bg-hover outline-none";

const surface = MENU_PANEL + " text-text-primary";

/** The unread chats' ⋯: "Mark all as read". */
export function ActivityMenu({ unread, onMarkAllRead }: { unread: number; onMarkAllRead: () => void }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <DropdownMenu open={open} onOpenChange={setOpen} modal={false}>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={text("Unread chats", "未读对话")}
          onClick={(event) => event.stopPropagation()}
          className={HEADER_ACTION_BUTTON + (open ? " bg-bg-hover text-text-secondary" : " text-text-muted")}
        >
          <MoreHorizontal size={16} aria-hidden="true" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" sideOffset={6} className={surface + " min-w-[176px]"} onClick={(event) => event.stopPropagation()}>
        <DropdownMenuItem className={itemCls(false) + " " + MENU_ITEM_STATES} disabled={!unread} onSelect={onMarkAllRead}>
          <MenuRow glyph="check-circle" label={text("Mark all as read", "全部标为已读")} />
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
