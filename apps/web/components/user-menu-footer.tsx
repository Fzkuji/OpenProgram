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
import { createPortal } from "react-dom";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useUserProfile } from "@/lib/prefs/user-profile";
import { useTranslation } from "@/lib/i18n";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { useLiveControlAvailable } from "@/lib/live-control/use-live-control-bar";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";
import { Avatar } from "@/components/avatar/avatar";
import {
  type AnimatedNavIconHandle,
  BookTextIcon,
  ChevronsUpDownIcon,
  CircleHelpIcon,
  MonitorIcon,
  SettingsIcon,
} from "@/components/animated-icons";
import { cn } from "@/lib/utils";
import { MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import styles from "./user-menu-footer.module.css";

export function UserMenuFooter() {
  const [open, setOpen] = useState(false);
  const router = useAppRouter();
  const { t, text } = useTranslation();
  const hasLiveControl = useLiveControlAvailable();
  // The footer is the local account chip → show the User profile
  // (name + avatar from /settings/general → User), not the agent's.
  const profile = useUserProfile();
  const ref = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const settingsIconRef = useRef<AnimatedNavIconHandle>(null);
  const docsIconRef = useRef<AnimatedNavIconHandle>(null);
  const fsIconRef = useRef<AnimatedNavIconHandle>(null);
  const aboutIconRef = useRef<AnimatedNavIconHandle>(null);
  const chevronIconRef = useRef<AnimatedNavIconHandle>(null);
  // Real (F11-style) fullscreen state — the Fullscreen API. Separate from the
  // PWA "install as app" path (manifest.ts); this is an on-demand toggle for
  // users who don't install. Must be user-gesture-triggered.
  const [isFullscreen, setIsFullscreen] = useState(false);
  // Viewport coords for the floating menu — recomputed when opening.
  // Used in collapsed sidebar so the menu can escape the sidebar's
  // ``overflow: hidden`` ancestor via a portal + ``position: fixed``.
  const [menuPos, setMenuPos] = useState<{
    left: number; bottom: number;
  } | null>(null);

  // True when the menu lives inside a collapsed sidebar — only then
  // we portal+fixed it out. Open sidebar keeps the original inline
  // popover anchored to the trigger's footer container.
  const [collapsed, setCollapsed] = useState(false);

  useEffect(() => {
    if (!open) return;
    const trig = triggerRef.current;
    const sidebar = trig?.closest(".sidebar");
    const isCollapsed = !!sidebar && sidebar.classList.contains("collapsed");
    setCollapsed(isCollapsed);
    if (trig && isCollapsed) {
      const r = trig.getBoundingClientRect();
      // EXACT same viewport position as the open-sidebar menu would
      // have: open sidebar is 288px (--sidebar-width), the menu sits
      // inside it with left:8 right:8 → viewport coords [8, 280].
      // Reproduce those coords here (left=8, width=272), and anchor
      // the menu's bottom 8px above the trigger so it sits exactly
      // where the open variant did.
      setMenuPos({
        left: 8,
        bottom: window.innerHeight - r.top + 8,
      });
    } else {
      setMenuPos(null);
    }
    function onDocClick(e: MouseEvent) {
      const tgt = e.target as Node;
      if (ref.current && ref.current.contains(tgt)) return;
      if (menuRef.current && menuRef.current.contains(tgt)) return;
      setOpen(false);
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
    }
    // Defer one tick so the click that opened us doesn't immediately close us.
    const t = setTimeout(() => {
      document.addEventListener("click", onDocClick);
      document.addEventListener("keydown", onKey);
    }, 0);
    return () => {
      clearTimeout(t);
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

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
    setOpen(false);
    router.push("/settings/general");
  }

  function toggleFullscreen() {
    setOpen(false);
    if (document.fullscreenElement) {
      document.exitFullscreen?.();
    } else {
      document.documentElement.requestFullscreen?.();
    }
  }

  return (
    <div className={`${styles.footer} user-menu-footer`} ref={ref}>
      <button
        ref={triggerRef}
        type="button"
        className={`${styles.trigger} user-menu-footer-trigger`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={profile.name || text("Account menu", "账户菜单")}
        data-rail-tip={profile.name || text("Account", "账户")}
        onClick={() => setOpen((v) => !v)}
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
          <span className={styles.subtitle}>{t("user.local_instance")}</span>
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
      {open && (() => {
        const menuBody = (
          <div
            ref={menuRef}
            className={cn(MENU_PANEL, styles.menu)}
            role="menu"
            style={collapsed && menuPos ? {
              position: "fixed",
              left: `${menuPos.left}px`,
              bottom: `${menuPos.bottom}px`,
              right: "auto",
              // 288px sidebar - 8px left - 8px right padding = 272.
              // Match the open variant's visible width exactly.
              width: "272px",
            } : undefined}
          >
            <button
              type="button"
              role="menuitem"
              className={cn(itemCls(false), styles.item)}
              onClick={goSettings}
              onMouseEnter={() => settingsIconRef.current?.startAnimation?.()}
              onMouseLeave={() => settingsIconRef.current?.stopAnimation?.()}
            >
              <SettingsIcon ref={settingsIconRef} size={16} />
              {t("user.settings")}
            </button>
            {hasLiveControl ? (
              <button
                type="button"
                role="menuitem"
                className={cn(itemCls(false), styles.item)}
                onClick={() => {
                  setOpen(false);
                  void useLiveControlStore.getState().toggle();
                }}
              >
                <MonitorIcon size={16} />
                {text("Live Control", "实时控制")}
              </button>
            ) : null}
            <a
              role="menuitem"
              className={cn(itemCls(false), styles.item)}
              href="/docs"
              target="_blank"
              rel="noopener"
              onClick={() => setOpen(false)}
              onMouseEnter={() => docsIconRef.current?.startAnimation?.()}
              onMouseLeave={() => docsIconRef.current?.stopAnimation?.()}
            >
              <BookTextIcon ref={docsIconRef} size={16} />
              {text("Docs", "文档")}
            </a>
            <button
              type="button"
              role="menuitem"
              className={cn(itemCls(false), styles.item)}
              onClick={toggleFullscreen}
              onMouseEnter={() => fsIconRef.current?.startAnimation?.()}
              onMouseLeave={() => fsIconRef.current?.stopAnimation?.()}
            >
              <MonitorIcon ref={fsIconRef} size={16} />
              {isFullscreen ? text("Exit Full Screen", "退出全屏") : text("Full Screen", "全屏")}
            </button>
            <div className={MENU_SEPARATOR} />
            <a
              role="menuitem"
              className={cn(itemCls(false), styles.item)}
              href="https://github.com/Fzkuji/OpenProgram"
              target="_blank"
              rel="noopener"
              onClick={() => setOpen(false)}
              onMouseEnter={() => aboutIconRef.current?.startAnimation?.()}
              onMouseLeave={() => aboutIconRef.current?.stopAnimation?.()}
            >
              <CircleHelpIcon ref={aboutIconRef} size={16} />
              {t("user.about")}
            </a>
          </div>
        );
        // Collapsed sidebar clips the menu via overflow:hidden — portal
        // it to document.body and use fixed coords so it escapes.
        // Open sidebar uses the original in-place absolute popover.
        return collapsed && typeof document !== "undefined"
          ? createPortal(menuBody, document.body)
          : menuBody;
      })()}
    </div>
  );
}
