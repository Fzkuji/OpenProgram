"use client";

/**
 * PermissionBadge — top-bar chip + radix-nova DropdownMenu for the per-session
 * permission mode. Uses shared `DropdownMenu` + `MenuRow` + `MenuKey` for full
 * roving keyboard focus, ARIA menu semantics, and live `1–5` numeric shortcut
 * selection while the menu is open.
 */
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { ShieldAlert } from "lucide-react";

import { useTranslation } from "@/lib/i18n";

import { type AnimatedNavIconHandle } from "@/components/animated-icons";
import { SolarIcon } from "@/components/solar-icons";
import { FillIcon } from "@/components/ui/fill-icon";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { buttonVariants } from "@/components/ui/button";
import { cn } from "@/lib/utils";

import {
  usePermissionMode,
  type PermissionMode,
} from "../../composer/controls/toggles/use-permission-mode";
import {
  GROUP_LABEL,
  ITEM_TWO_LINE,
  MENU_ITEM_STATES,
  MENU_PANEL,
  itemCls,
} from "@/components/ui/menu/menu-styles";

export function PermissionBadge() {
  const { text } = useTranslation();
  const { mode, options, set, pending, error, refresh } = usePermissionMode();
  const [open, setOpen] = useState(false);
  const iconRef = useRef<AnimatedNavIconHandle>(null);

  // A `topbar-close-menus` event (fired by another top-bar dropdown)
  // closes this menu, so only one is ever open.
  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  function onOpenChange(next: boolean) {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
      refresh();
    }
    setOpen(next);
  }

  const current = options.find((o) => o.value === mode);
  const label = current?.label ?? mode;
  const isDanger = Boolean(current?.danger);

  function pick(value: PermissionMode) {
    if (pending) return;
    set(value);
    setOpen(false);
  }

  function onMenuKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.metaKey || event.ctrlKey || event.altKey || event.nativeEvent?.isComposing) return;
    const match = options.find((o) => o.key === event.key);
    if (!match) return;
    event.preventDefault();
    event.stopPropagation();
    pick(match.value);
  }

  return (
    <>
      <DropdownMenu open={open} onOpenChange={onOpenChange} modal={false}>
        <HoverTip
          label={
            <TipBody
              title={text(`Permissions: ${label}`, `权限：${label}`)}
              detail={current?.description ?? text("What the agent may do without asking. Click to change.", "agent 不经询问可以做什么。点击更改。")}
            />
          }
        >
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              id="permissionBadge"
              data-danger={isDanger ? "true" : undefined}
              className={cn(
                buttonVariants({ variant: "elevated", size: "sm" }),
                "runtime-badge permission-badge",
                isDanger && "text-[color:var(--accent-red)] hover:text-[color:var(--accent-red)]",
              )}
              onMouseEnter={() => iconRef.current?.startAnimation?.()}
              onMouseLeave={() => iconRef.current?.stopAnimation?.()}
            >
              {isDanger ? (
                <FillIcon ref={iconRef} className="badge-glyph shrink-0">
                  <ShieldAlert size={16} aria-hidden="true" />
                </FillIcon>
              ) : (
                <SolarIcon
                  name="shield-check"
                  ref={iconRef}
                  size={16}
                  fit="fill"
                  className="badge-glyph shrink-0"
                  aria-hidden="true"
                />
              )}
              <span className="badge-details" aria-live="polite">{pending ? text("Updating permissions…", "正在更新权限…") : label}</span>
            </button>
          </DropdownMenuTrigger>
        </HoverTip>
        <DropdownMenuContent
          align="start"
          side="top"
          /* 9 = 10px band gap − 1px：输入框的 ring 画在盒外 1px，弹层
             再下沉 1px 才与可见边缘完全贴合（底部一排弹层统一规则）。 */
          sideOffset={9}
          onCloseAutoFocus={(e) => e.preventDefault()}
          onKeyDown={onMenuKeyDown}
          className={cn(MENU_PANEL, "text-text-primary")}
        >
          <div className={GROUP_LABEL}>{text("Mode", "模式")}</div>
          {options.map((o) => (
            <DropdownMenuItem
              key={o.value}
              disabled={pending}
              className={cn(
                itemCls(false),
                MENU_ITEM_STATES,
                o.description && ITEM_TWO_LINE,
              )}
              onSelect={() => pick(o.value)}
            >
              <MenuRow
                label={o.label}
                tag={o.tag ?? (o.isDefault ? text("Default", "默认") : undefined)}
                description={o.description}
                keys={o.key ? { key: o.key } : undefined}
                checked={o.value === mode}
              />
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>

      {error ? <span role="alert" className="text-fs-xs text-danger">{error}</span> : null}
    </>
  );
}
