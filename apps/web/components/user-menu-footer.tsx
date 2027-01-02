"use client";

/**
 * Compact bottom bar of the left sidebar:
 *   [Avatar + Name]                            [Update icon button]
 *
 * The account button opens the account / settings / view menu; the Update
 * button appears at the trailing edge whenever a desktop update is available,
 * downloading, or ready.
 */

import { memo, useEffect, useRef, useState } from "react";
import { Bug, EyeOff, LayoutList, Radio } from "lucide-react";
import { toggleHidePersonal, toggleSimpleView } from "@/lib/interface-view/save";
import { useHidePersonal, useSimpleView } from "@/lib/interface-view/store";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useUserProfile } from "@/lib/prefs/user-profile";
import { useTranslation } from "@/lib/i18n";
import { useLiveControlBar } from "@/lib/live-control/use-live-control-bar";
import { openReportProblem } from "@/lib/support/report-problem";
import { Avatar } from "@/components/avatar/avatar";
import {
  type AnimatedNavIconHandle,
  BookTextIcon,
  CircleHelpIcon,
  MonitorIcon,
  SettingsIcon,
} from "@/components/animated-icons";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { UpdateBadge } from "@/components/sidebar/update-badge";
import styles from "./user-menu-footer.module.css";

const menuItemClass = cn(itemCls(false), MENU_ITEM_STATES, styles.item);

export const UserMenuFooter = memo(function UserMenuFooter() {
  const [open, setOpen] = useState(false);
  const router = useAppRouter();
  const { t, text } = useTranslation();
  const liveControl = useLiveControlBar(open);
  // The footer is the local account chip → show the User profile
  // (name + avatar from /settings/general → User), not the agent's.
  const profile = useUserProfile();
  const simple = useSimpleView();
  const hidePersonal = useHidePersonal();
  const escapeCloseRef = useRef(false);
  const settingsIconRef = useRef<AnimatedNavIconHandle>(null);
  const docsIconRef = useRef<AnimatedNavIconHandle>(null);
  const fsIconRef = useRef<AnimatedNavIconHandle>(null);
  const aboutIconRef = useRef<AnimatedNavIconHandle>(null);
  // Real (F11-style) fullscreen state — the Fullscreen API. Separate from the
  // PWA "install as app" path (manifest.ts); this is an on-demand toggle for
  // users who don't install. Must be user-gesture-triggered.
  const [isFullscreen, setIsFullscreen] = useState(false);

  // Keep the label in sync however fullscreen is left — our button, Esc, or
  // the browser exiting on its own. Read the live state on mount (not just on
  // events) so a remount lands on the correct label, and listen with the
  // webkit-prefixed event too (Safari).
  useEffect(() => {
    const d = document as Document & { webkitFullscreenElement?: Element };
    const sync = () =>
      setIsFullscreen(!!(document.fullscreenElement || d.webkitFullscreenElement));
    sync();
    document.addEventListener("fullscreenchange", sync);
    document.addEventListener("webkitfullscreenchange", sync);
    return () => {
      document.removeEventListener("fullscreenchange", sync);
      document.removeEventListener("webkitfullscreenchange", sync);
    };
  }, []);

  function goSettings() {
    router.push("/settings/general");
  }

  function toggleFullscreen() {
    if (document.fullscreenElement) {
      document.exitFullscreen?.();
    } else {
      document.documentElement.requestFullscreen?.();
    }
  }

  return (
    <div
      className={cn(
        styles.footer,
        "user-menu-footer relative mt-auto flex shrink-0 items-center gap-2 p-2",
      )}
    >
      <DropdownMenu open={open} onOpenChange={setOpen}>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            className={cn(
              styles.trigger,
              "user-menu-footer-trigger flex h-(--ui-list-h) min-w-0 flex-1 items-center gap-2 overflow-hidden rounded-md py-[3px] pr-2 pl-[3px] text-left select-none",
            )}
            aria-label={profile.name || text("Account menu", "账户菜单")}
            data-rail-tip={profile.name || text("Account", "账户")}
          >
            {/* 24px avatar sits 11px from the card left edge (8px footer padding
                + 3px trigger padding), centered directly on the 46px collapsed
                card's 23px vertical axis (11 + 24 + 11 = 46px) with zero shift
                between open and collapsed states. */}
            <Avatar
              className={cn(
                styles.avatar,
                "user-menu-footer-avatar flex size-6 shrink-0 items-center justify-center rounded-full",
              )}
              size={24}
              name={profile.name}
              config={profile.avatar}
            />
            <span className="user-menu-footer-info min-w-0 flex-1 truncate">
              <span className={cn(styles.name, "block truncate")}>{profile.name}</span>
            </span>
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          side="top"
          align="start"
          sideOffset={8}
          className={cn(MENU_PANEL, "min-w-[272px] w-max max-w-[min(320px,calc(100vw-16px))]")}
          onEscapeKeyDown={() => { escapeCloseRef.current = true; }}
          onCloseAutoFocus={(event) => {
            if (escapeCloseRef.current) {
              escapeCloseRef.current = false;
              return;
            }
            event.preventDefault();
          }}
        >
          <DropdownMenuItem
            className={menuItemClass}
            onSelect={goSettings}
            onMouseEnter={() => settingsIconRef.current?.startAnimation?.()}
            onMouseLeave={() => settingsIconRef.current?.stopAnimation?.()}
          >
            <MenuRow
              icon={<SettingsIcon ref={settingsIconRef} size={16} />}
              label={t("user.settings")}
            />
          </DropdownMenuItem>
          <DropdownMenuItem className={menuItemClass} onSelect={() => { void toggleSimpleView(); }}>
            <MenuRow
              icon={<LayoutList size={16} aria-hidden="true" />}
              label={text("Simple view", "简洁视图")}
              checked={simple}
            />
          </DropdownMenuItem>
          <DropdownMenuItem className={menuItemClass} onSelect={() => { void toggleHidePersonal(); }}>
            <MenuRow
              icon={<EyeOff size={16} aria-hidden="true" />}
              label={text("Hide personal information", "隐藏个人信息")}
              keys={hidePersonal ? undefined : "app.hidePersonal"}
              checked={hidePersonal}
            />
          </DropdownMenuItem>
          {liveControl.available ? (
            <DropdownMenuItem
              className={menuItemClass}
              onSelect={liveControl.toggle}
            >
              <MenuRow
                icon={<Radio size={16} aria-hidden="true" />}
                label={liveControl.open ? text("Stop Live Control", "结束实时控制") : text("Live Control", "实时控制")}
              />
            </DropdownMenuItem>
          ) : null}
          <DropdownMenuItem
            asChild
            className={menuItemClass}
            onMouseEnter={() => docsIconRef.current?.startAnimation?.()}
            onMouseLeave={() => docsIconRef.current?.stopAnimation?.()}
          >
            <a href="/docs" target="_blank" rel="noopener">
              <MenuRow
                icon={<BookTextIcon ref={docsIconRef} size={16} />}
                label={text("Docs", "文档")}
              />
            </a>
          </DropdownMenuItem>
          <DropdownMenuItem
            className={menuItemClass}
            onSelect={toggleFullscreen}
            onMouseEnter={() => fsIconRef.current?.startAnimation?.()}
            onMouseLeave={() => fsIconRef.current?.stopAnimation?.()}
          >
            <MenuRow
              icon={<MonitorIcon ref={fsIconRef} size={16} />}
              label={isFullscreen ? text("Exit Full Screen", "退出全屏") : text("Full Screen", "全屏")}
            />
          </DropdownMenuItem>
          <DropdownMenuSeparator className={MENU_SEPARATOR} />
          <DropdownMenuItem className={menuItemClass} onSelect={openReportProblem}>
            <MenuRow
              icon={<Bug size={16} aria-hidden="true" />}
              label={text("Report a problem…", "报告问题…")}
            />
          </DropdownMenuItem>
          <DropdownMenuItem
            asChild
            className={menuItemClass}
            onMouseEnter={() => aboutIconRef.current?.startAnimation?.()}
            onMouseLeave={() => aboutIconRef.current?.stopAnimation?.()}
          >
            <a href="https://github.com/Fzkuji/OpenProgram" target="_blank" rel="noopener">
              <MenuRow
                icon={<CircleHelpIcon ref={aboutIconRef} size={16} />}
                label={t("user.about")}
              />
            </a>
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>

      <UpdateBadge />
    </div>
  );
});
