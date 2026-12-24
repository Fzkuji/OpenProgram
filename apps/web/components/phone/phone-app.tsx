"use client";

/**
 * OpenProgram on a touch phone: a phone app's structure instead of the
 * desktop's window. AppShell renders it in place of the sidebar, tab strip
 * and right panel when `useTouchPhone()` holds (lib/layout/phone.ts).
 *
 *   Projects (/chats) → a project's chats (/chats?project=<id>)
 *     → a conversation (/s/<id>, a new one at /chat)
 *     → its details (?details) → a panel of the details (?details=files …)
 *   every other route: a page with Back over the list
 *
 * The app is Framework7's (framework7.io, its iOS theme): its View holds
 * the pages and plays their push, Back and swipe back; the pages are its
 * Page, Navbar, List, Sheet and the rest, drawn as it draws them. The
 * View follows the address (phone-router.ts). The chat page's shell stays
 * mounted out of sight: it owns the connection and the load of the
 * conversation in the address (page-shell.tsx), as it does for the split
 * view. Peers: Happy, Paseo, the Claude and ChatGPT apps
 * (docs/reference/design/ui/phone-app.html).
 */
import { createContext, useContext, useEffect, useRef, useState, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import { usePathname } from "next/navigation";
import Framework7 from "framework7/lite-bundle";
import Framework7React, { App, Navbar, Page, View, f7ready } from "framework7-react";

import { PageShell } from "@/components/page-shell";
import { useTranslation } from "@/lib/i18n";
import { prefetchAgents } from "@/lib/agents/agents-query";
import { PICKER_QUERY_KEY } from "@/lib/models/provider-state";
import { api } from "@/lib/net/api";
import { navigate } from "@/lib/nav/navigate";
import { callMobile, mobileBridge } from "@/lib/mobile/bridge";
import { getQueryClient } from "@/lib/query-client";
import { reopenRails, railChosenFrom } from "@/components/ui/secondary-rail";
import { PhoneRouteContext, type PhoneRouteBack } from "@/lib/layout/phone-route";

import { PhoneConversation } from "./phone-conversation";
import { PhoneDetails } from "./phone-details";
import { PhoneHome } from "./phone-home";
import { type DetailsPage } from "./phone-nav";
import { attachRouter, backTo, goBack, here, pageKind, startPhoneRouter, stopPhoneRouter, usePageUrl } from "./phone-router";
// After the app's own components, whose rules it follows in the sheet.
import "framework7/css/bundle";

// Framework7's React plugin, installed once (`use` here is Framework7's
// plugin call, not a React hook).
const installFramework7 = Framework7.use.bind(Framework7);
installFramework7(Framework7React);

const DETAILS_PAGES: DetailsPage[] = ["changes", "pulls", "files", "commands", "activity", "resources", "step"];

type RouteProps = { f7route: { url: string } };

/** The page Next's router drew for the address (Settings, Agents …). */
const RouteChildren = createContext<ReactNode>(null);

function HomeRoute({ f7route }: RouteProps) {
  const url = new URL(usePageUrl(f7route), "http://x");
  return <PhoneHome projectId={url.searchParams.get("project")} />;
}

function SessionRoute({ f7route }: RouteProps) {
  const url = new URL(usePageUrl(f7route), "http://x");
  const match = url.pathname.match(/^\/s\/([^/]+)/);
  const sessionId = match ? decodeURIComponent(match[1]) : null;
  const details = url.searchParams.get("details");
  if (sessionId && details !== null) {
    return <PhoneDetails sessionId={sessionId} page={DETAILS_PAGES.includes(details as DetailsPage) ? details as DetailsPage : null} />;
  }
  return <PhoneConversation sessionId={sessionId} />;
}

/** The first pages of the tab bar's Settings and Agents tabs. */
const TAB_ROOT = /^\/(settings|agents)(\/|$)/;

/** Settings, Agents and the other pages: Framework7's bar over the page,
 *  whose own header leaves out its bar (lib/layout/phone-route.ts). On a
 *  list's content page, Back names the list and goes back to it. */
function NextRoute() {
  const { text } = useTranslation();
  // Next's page for the address, kept while the address is one of the
  // View's own pages (Projects, a chat): leaving Settings for Projects,
  // Next draws its /chats page here for a frame before the View turns.
  const latest = useContext(RouteChildren);
  const pathname = usePathname();
  const ownPage = pageKind(pathname ?? "/") === "route";
  const [kept, setKept] = useState(latest);
  if (ownPage && kept !== latest) setKept(latest);
  const children = ownPage ? latest : kept;
  const [back, setBack] = useState<PhoneRouteBack | null>(null);
  // Settings and Agents keep one address for their list and the content
  // page a row opens; the tab bar (native, TelegramShell.swift) shows on
  // the list only, as Telegram's does on a tab's first page.
  useEffect(() => {
    callMobile("tabContent", { open: !!back });
    return () => callMobile("tabContent", { open: false });
  }, [back]);
  const toList = () => {
    if (!back) return;
    const from = railChosenFrom();
    if (from && from !== here()) goBack();
    else back.open();
  };
  const { body, holding, onClick, onPageAfterIn, onPageBeforeOut } = useHeldPage();
  // The bar stays as it was too while the list is held.
  const [heldBack, setHeldBack] = useState(back);
  if (!holding && heldBack !== back) setHeldBack(back);
  const shownBack = holding ? heldBack : back;
  const isSettingsIndex = !shownBack && Boolean(pathname?.startsWith("/settings"));
  return (
    <Page
      pageContent={false}
      className="phone-route-page"
      onPageAfterIn={onPageAfterIn}
      onPageBeforeOut={onPageBeforeOut}
    >
      {shownBack ? (
        // Back to the list is the page's own: the View stays on this page.
        <Navbar backLink={shownBack.label} backLinkUrl="#" onBackClick={toList} />
      ) : Boolean(mobileBridge()) && TAB_ROOT.test(window.location.pathname) ? (
        // A tab's first page in the native iOS shell (Settings, Agents):
        // the native tab bar is the way out, as in Telegram, so no Back.
        // Phone Web has no native tab bar and always shows Back.
        <Navbar />
      ) : (
        <Navbar {...backTo(text("Projects", "项目"))} />
      )}
      <PhoneRouteContext.Provider value={setBack}>
        <div
          className="phone-route-body"
          data-not-f7
          data-phone-settings-index={isSettingsIndex ? "" : undefined}
          ref={body}
          onClickCapture={onClick}
        >{children}</div>
      </PhoneRouteContext.Provider>
    </Page>
  );
}

/** A list page (Settings, Agents) stays as it was under the page a row
 *  pushes, as a pushed controller's parent does in Telegram. Its content
 *  is Next's page for the address, which turns to the row's page at once,
 *  so the list is held as a still copy from the tap until the page is
 *  back on top. */
function useHeldPage() {
  const body = useRef<HTMLDivElement>(null);
  const held = useRef<HTMLElement | null>(null);
  const [holding, setHolding] = useState(false);
  const release = () => {
    held.current?.remove();
    held.current = null;
    setHolding(false);
  };
  const hold = (): HTMLElement | null => {
    const live = body.current;
    if (!live || held.current) return null;
    const copy = live.cloneNode(true) as HTMLElement;
    copy.removeAttribute("data-not-f7");
    copy.classList.add("phone-route-held");
    copy.setAttribute("aria-hidden", "true");
    copy.style.background = getComputedStyle(live).backgroundColor;
    copy.style.pointerEvents = "none";
    live.after(copy);
    // Scrolled boxes keep their place in the copy.
    const from = live.querySelectorAll<HTMLElement>("*");
    const into = copy.querySelectorAll<HTMLElement>("*");
    from.forEach((node, i) => { if (node.scrollTop && into[i]) into[i].scrollTop = node.scrollTop; });
    if (live.scrollTop) copy.scrollTop = live.scrollTop;
    held.current = copy;
    setHolding(true);
    return copy;
  };
  const onClick = (event: ReactMouseEvent) => {
    const link = (event.target as HTMLElement).closest?.("a[href]") as HTMLAnchorElement | null;
    if (!link) return;
    const to = new URL(link.href, window.location.href);
    if (to.origin !== window.location.origin || to.pathname === window.location.pathname) return;
    const copy = hold();
    // A tap that pushes no page lets the list go again.
    if (copy) window.setTimeout(() => { if (held.current === copy && !copy.closest(".page-previous")) release(); }, 1000);
  };
  // Going back, the page leaves as it was: its address is already the
  // page under it, which Next draws here at once.
  const onPageBeforeOut = (page: { direction?: string }) => {
    if (page?.direction === "backward") hold();
  };
  return { body, holding, onClick, onPageAfterIn: release, onPageBeforeOut };
}

const ROUTES = [
  { path: "/", component: HomeRoute },
  { path: "/chats", component: HomeRoute },
  { path: "/chat", component: SessionRoute },
  { path: "/s/:id", component: SessionRoute },
  { path: "(.*)", component: NextRoute },
];

/** The app's theme mode, which Framework7 takes as its `dark` class. Its
 *  iOS theme reads that class on <html> beside `ios` (`.ios.dark`: the
 *  glass, the searchbar, the bar's links), where Framework7 itself puts it. */
function useDarkMode(): boolean {
  const read = () => document.documentElement.dataset.themeMode === "dark";
  const [dark, setDark] = useState(read);
  useEffect(() => {
    const observer = new MutationObserver(() => setDark(read()));
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme-mode"] });
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
    return () => document.documentElement.classList.remove("dark");
  }, [dark]);
  return dark;
}

/** The app opens on the list: the address a browser or the app starts at
 *  (/chat, a New chat) becomes /chats once, before anything else. */
let opened = false;
function openOnce(): string {
  if (!opened) {
    opened = true;
    if (window.location.pathname === "/chat") window.history.replaceState(null, "", "/chats");
    startPhoneRouter();
    // What the composer's settings sheet names (models, Agents) is read
    // at start, so a sheet opened at once shows names and every row
    // instead of ids and blanks.
    void getQueryClient().prefetchQuery({ queryKey: PICKER_QUERY_KEY, queryFn: api.listPickerModels }).catch(() => {});
    void prefetchAgents();
  }
  return here();
}

export function PhoneApp({ children }: { children: ReactNode }) {
  const [url] = useState(openOnce);
  const dark = useDarkMode();

  // Going back in history (Back, or the edge swipe) returns a page to its
  // list. Listened for here, not by the page: going back remounts the page
  // during the event, and a listener removed then is not called.
  // The native tab bar's turns (apps/mobile/ios/OpenProgram/WebShell.swift):
  // Next's router draws the page for the address, Framework7's View follows.
  // A tab takes the page's place at once, with no slide and no Back to the
  // tab before, as Telegram's tabs do (phone-router.ts: a replace of
  // another kind of page reloads the View's page without animating).
  useEffect(() => {
    const w = window as Window & { openprogramNavigate?: (url: string, replace: boolean) => void };
    w.openprogramNavigate = (target, replace) => navigate(target, replace);
    return () => { delete w.openprogramNavigate; };
  }, []);

  useEffect(() => {
    window.addEventListener("popstate", reopenRails);
    return () => {
      window.removeEventListener("popstate", reopenRails);
      opened = false;
      stopPhoneRouter();
    };
  }, []);

  return (
    <>
      <div className="phone-app-engine" aria-hidden="true">
        <PageShell page="chat" />
      </div>
      <RouteChildren.Provider value={children}>
        <App
          theme="ios"
          dark={dark}
          className={dark ? "phone-app dark" : "phone-app"}
          routes={ROUTES}
          // Links the app draws itself (the transcript's, Next's own
          // pages', menus outside the app) are left to the browser and to
          // React; Framework7 routes only its own.
          clicks={{ externalLinks: "a.external, [data-not-f7] a, a:not(.framework7-root a)" }}
        >
          <View
            main
            url={url}
            browserHistory={false}
            onViewInit={(view) => { if (view) f7ready(() => attachRouter(view.router)); }}
          />
        </App>
      </RouteChildren.Provider>
    </>
  );
}
