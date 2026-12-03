"use client";

import { useContext } from "react";
import { AppRouterContext, type AppRouterInstance } from "next/dist/shared/lib/app-router-context.shared-runtime.js";

/**
 * The app router, without following the route.
 *
 * Next's `useRouter()` also reads the layout router context (for the
 * router's bfcache id), whose value changes on every navigation, so a part
 * that calls it renders again each time the route changes even when it
 * only pushes. Parts that stay mounted across routes (the sidebar, the tab
 * strip, the account menu) take the router from here: the same instance,
 * read from a context that does not change.
 */
export function useAppRouter(): AppRouterInstance {
  return useContext(AppRouterContext) ?? UNMOUNTED;
}

/** Static export renders the shell without the app router; nothing
 *  navigates there, and a call that did would load the page. */
const load = (href: string) => { if (typeof window !== "undefined") window.location.assign(href); };
const UNMOUNTED: AppRouterInstance = {
  back: () => window.history.back(),
  forward: () => window.history.forward(),
  refresh: () => window.location.reload(),
  push: load,
  replace: (href) => { if (typeof window !== "undefined") window.location.replace(href); },
  prefetch: () => {},
  bfcacheId: "_b_0_",
};
