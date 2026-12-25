"use client";

import { useEffect, useLayoutEffect, type ReactNode } from "react";
import { startPersonalCover } from "@/lib/interface-view/personal-cover";
import { followOtherWindows } from "@/lib/interface-view/store";

const useIsomorphicLayoutEffect =
  typeof window !== "undefined" ? useLayoutEffect : useEffect;

/**
 * Minimal shell for the desktop menu/control overlay views. Each overlay is
 * loaded into its own top-layer WebContentsView (apps/desktop/main.js), so it
 * must NOT be wrapped by the app's (shell) chrome (sidebar, tab strip). This
 * layout strips the page to a transparent, non-scrolling stage and stamps
 * `data-menu-overlay=""` on both the SSR wrapper stage and `<html>` (before
 * paint via `useLayoutEffect`, cleaning up on unmount) so narrow desktop
 * overlays and their portalled popups are exempt from `phone.css` mobile
 * overrides without React hydration mismatches.
 */
export default function MenuOverlayLayout({
  children,
}: {
  children: ReactNode;
}) {
  useIsomorphicLayoutEffect(() => {
    const root = document.documentElement;
    root.setAttribute("data-menu-overlay", "");
    return () => {
      root.removeAttribute("data-menu-overlay");
    };
  }, []);

  // These small windows read no settings: they follow the App's windows
  // through localStorage, the names to cover included.
  useIsomorphicLayoutEffect(() => {
    const stopFollowing = followOtherWindows();
    const stopCover = startPersonalCover();
    return () => { stopCover(); stopFollowing(); };
  }, []);

  return (
    <div
      data-menu-overlay=""
      style={{
        background: "transparent",
        width: "100vw",
        height: "100vh",
        overflow: "hidden",
        margin: 0,
      }}
    >
      {children}
    </div>
  );
}
