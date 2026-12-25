"use client";

/**
 * User-menu footer for the legacy sidebar.
 *
 * Replaces the inline-onclick `.sidebar-footer` + `#userMenu` block
 * that lived in `apps/web/public/html/_sidebar.html`. Mounted by AppShell
 * via a portal into the legacy sidebar's container so the chat-page
 * layout (which still uses _sidebar.html) gets a working footer
 * without touching the rest of that legacy markup.
 *
 * No legacy globals (`toggleUserMenu` / `openSettings`) are used —
 * everything is local React state + Next.js router.
 */

import { useEffect, useRef, useState } from "react";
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
  ChevronsUpDownIcon,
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
import styles from "./user-menu-footer.module.css";

const menuItemClass = cn(itemCls(false), MENU_ITEM_STATES, styles.item);

export function UserMenuFooter() {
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
  const chevronIconRef = useRef<AnimatedNavIconHandle>(null);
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
    <div className={`${styles.footer} user-menu-footer`}>
      <DropdownMenu open={open} onOpenChange={setOpen}>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            className={`${styles.trigger} user-menu-footer-trigger`}
            aria-label={profile.name || text("Account menu", "账户菜单")}
            data-rail-tip={profile.name || text("Account", "账户")}
            onMouseEnter={() => chevronIconRef.current?.startAnimation?.()}
            onMouseLeave={() => chevronIconRef.current?.stopAnimation?.()}
          >
            {/* Avatar — DiceBear-generated SVG by default, seeded by the
                profile name so the same user always gets the same glyph.
                Pass ``profile.avatar`` through directly: when undefined
                (existing users with no avatar config) the Avatar
                component defaults to DiceBear ``shapes``, which is the
                visual upgrade. The outer CSS-module ``avatar`` class
                still owns sizing and hover state. */}
            <Avatar
              className={`${styles.avatar} user-menu-footer-avatar`}
              size={36}
              name={profile.name}
              config={profile.avatar}
            />
            <span className={`[flex:1_1_auto] min-w-0 flex flex-col items-start ml-[12px] pr-[4px] user-menu-footer-info`}>
              <span className={styles.name}>{profile.name}</span>
              <span className={styles.subtitle}>{hidePersonal
                ? text("Personal information hidden", "个人信息已隐藏") : t("user.local_instance")}</span>
            </span>
            <ChevronsUpDownIcon
              ref={chevronIconRef}
              size={14}
              // user-menu-footer-chevron: the collapsed sidebar fades it
              // (styles/base/sidebar.css).
              className={`${styles.chevron} user-menu-footer-chevron`}
              aria-hidden="true"
            />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          side="top"
          align="start"
          sideOffset={8}
          className={cn(MENU_PANEL, "w-[min(272px,calc(100vw-16px))] max-w-none")}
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
    </div>
  );
}
