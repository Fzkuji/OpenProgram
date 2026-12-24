"use client";

/**
 * The phone's first two pages. Projects (/chats): one row per project with
 * its chat count, latest chat and how many wait on the user, so the first
 * page stays short however many chats there are. A project
 * (/chats?project=<id>): its chats, newest first, a chat waiting on the
 * user first and saying so. Searching on Projects finds chats in every
 * project. A project's bottom bar starts a new chat in it. Projects come
 * from the same registry as the desktop sidebar's project groups
 * (lib/projects/).
 */

import { useCallback, useEffect, useId, useMemo, useRef, useState, type RefObject } from "react";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { Mic, Pin, SlidersHorizontal, SquarePen } from "lucide-react";
import {
  Actions,
  ActionsButton,
  ActionsGroup,
  Block,
  BlockTitle,
  Link,
  List,
  ListItem,
  Navbar,
  Page,
  Preloader,
  Searchbar,
  SwipeoutActions,
  SwipeoutButton,
  Toolbar,
} from "framework7-react";

import { useSessionActions } from "@/components/chat/pane/session-actions-menu";

import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { activityState, type ActivityState } from "@/components/sidebar/sessions/activity";
import { displayTitle, wsSend, type LegacyConv } from "@/components/sidebar/sessions/helpers";
import { decodeHtmlEntities, stripPreviewMarkdown } from "@/lib/format-utils/inline-text";
import { useTranslation } from "@/lib/i18n";
import { LOCAL_ID, projectMachineId, useMachines } from "@/lib/machines/store";
import { haptic, mobileBridge } from "@/lib/mobile/bridge";
import { armNativePress, nativeMenus } from "@/lib/mobile/native-menu";
import { navigate } from "@/lib/nav/navigate";
import { projectTitles } from "@/lib/projects/duplicate-names";
import { listSessionProjects } from "@/lib/projects/list-projects";
import { projectChatCount, projectGroups, type ProjectGroupSource } from "@/lib/projects/project-groups";
import { useSessionStore } from "@/lib/session-store";
import { conversationRows } from "@/lib/session-store/conversation-table";
import { openNewChat, prepareNewChat } from "@/lib/tabs/navigation/open-session";
import { SessionScopeProvider } from "@/lib/session-store/session-scope";
import { PhoneNewChatSettings } from "@/components/chat/composer/controls/phone-composer-bar";

import { PhoneComputerSwitcher, useLinkedComputers, useShownMachine } from "./phone-computer-switcher";
import { openSessionWhenReady, pushUrl } from "./phone-nav";
import { askDelete, askRename } from "./phone-dialogs";
import { PhonePortal } from "./phone-portal";
import { PhonePrivateChats } from "./phone-private-chats";
import { PhoneProjectMenu } from "./phone-project-menu";
import { ProjectIcon } from "@/components/projects/project-icon";
import { backTo } from "./phone-router";
import { pinnedProjectIds, useRecentsView } from "@/lib/prefs/recents-view";
import { cachedProjects, cacheProjects } from "@/lib/mobile/session-list-cache";
import { chatTime } from "@/lib/mobile/chat-time";
import { preloadSession, sessionHeld } from "@/lib/tabs/navigation/preload-session";
import { requestMoreSessions } from "@/lib/net/ws/session-list-requests";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { wsRequest } from "@/lib/net/ws/ws-request";

type Row = { conv: LegacyConv; state: ActivityState | null };
/** `registered`: `id` is a registry project's id, not a name from the
 *  chats before the registry answered. */
type Group = { id: string; name: string; displayName: string; rows: Row[]; waiting: number; latest: number; registered: boolean; machine: string; pinned: boolean; icon?: string; logoUrl?: string };

const time = (conv: LegacyConv) => conv.updated_at || conv.created_at || 0;


/** The project registry as last read. It outlives a page: going back to
 *  Projects remounts it, and starting from nothing regrouped the chats
 *  under their folder names until the registry answered again, so every
 *  return looked like a reload. The app also keeps it across starts. */
let knownProjects: ProjectGroupSource[] | null = null;

function sameProjectList(a: ProjectGroupSource[] | null, b: ProjectGroupSource[]): boolean {
  if (!a || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const x = a[i];
    const y = b[i];
    if (
      x.id !== y.id
      || x.name !== y.name
      || x.path !== y.path
      || x.is_default !== y.is_default
      || x.hidden !== y.hidden
      || x.icon !== y.icon
      || x.logo_url !== y.logo_url
      || x.logo_version !== y.logo_version
      || x.machine_id !== y.machine_id
    ) return false;
    const xs = x.session_ids ?? [];
    const ys = y.session_ids ?? [];
    if (xs.length !== ys.length) return false;
    for (let j = 0; j < xs.length; j++) if (xs[j] !== ys[j]) return false;
  }
  return true;
}

/** The project registry, read again when chats come or go, a binding
 *  changes (`project-changed`) or the connection opens. */
function useProjectsState(): { projects: ProjectGroupSource[]; loaded: boolean } {
  const [projects, setProjects] = useState<ProjectGroupSource[]>(() => {
    knownProjects ??= cachedProjects<ProjectGroupSource>();
    return knownProjects ?? [];
  });
  const [loaded, setLoaded] = useState<boolean>(() => knownProjects !== null);
  const membershipVersion = useSessionStore((s) => s.membershipVersion);
  const open = useSessionStore((s) => s.wsStatus === "open");
  const read = useCallback(() => {
    void listSessionProjects<{ projects: ProjectGroupSource[]; session_id?: string | null }>("")
      .then((data) => {
        const next = data?.projects;
        if (next) {
          if (!sameProjectList(knownProjects, next)) { knownProjects = next; cacheProjects(next); }
          // The same registry again changes nothing on screen.
          setProjects((shown) => sameProjectList(shown, next) ? shown : next);
        }
        setLoaded(true);
      })
      .catch(() => {
        setLoaded(true);
      });
  }, []);
  useEffect(() => { if (open) read(); }, [open, membershipVersion, read]);
  useEffect(() => {
    window.addEventListener("project-changed", read);
    return () => window.removeEventListener("project-changed", read);
  }, [read]);
  return { projects, loaded };
}

/** Chats grouped by project, waiting ones first in each. */
function useGroupsState(): { groups: Group[]; projects: ProjectGroupSource[]; projectsLoaded: boolean } {
  const conversations = useSessionStore((s) => conversationRows(s.conversations));
  const runningTasks = useSessionStore((s) => s.runningTasks);
  const appActive = useAppActivity((s) => s.bySession);
  const { projects, loaded: projectsLoaded } = useProjectsState();
  const machines = useMachines((s) => s.items);
  const view = useRecentsView();
  const groups = useMemo(() => {
    // Pinned as in the sidebar; the default project, where a chat with no
    // project goes, is pinned until unpinned there.
    const pinned = new Set(pinnedProjectIds(view, projects.find((project) => project.is_default)?.id));
    const convs = (conversations as readonly LegacyConv[]).filter((conv) => !conv.archived);
    const rank = (row: Row) => row.state === "needs_input" ? 0 : row.conv.pinned ? 1 : 2;
    const toGroup = (
      id: string,
      name: string,
      displayName: string,
      items: LegacyConv[],
      registered: boolean,
      machine = LOCAL_ID,
      icon?: string,
      logoUrl?: string,
    ): Group => {
      const rows = items.map((conv) => ({ conv, state: activityState(conv, !!runningTasks[conv.id] || !!appActive[conv.id]) }));
      rows.sort((a, b) => rank(a) - rank(b) || time(b.conv) - time(a.conv));
      return {
        id,
        name,
        displayName,
        rows,
        waiting: rows.filter((row) => row.state === "needs_input").length,
        latest: Math.max(0, ...items.map(time)),
        registered,
        machine,
        pinned: registered && pinned.has(id),
        icon,
        logoUrl,
      };
    };
    let groups: Group[];
    if (projects.length) {
      const byId = new Map(projects.map((project) => [project.id, project]));
      const titles = projectTitles(projects, machines);
      groups = projectGroups(projects, convs, [], { sort: "recency" })
        .map((g) => {
          const proj = byId.get(g.key);
          return toGroup(g.key, g.name, titles.get(g.key) ?? g.name, g.items, true, projectMachineId(proj), proj?.icon, proj?.logo_url);
        });
    } else {
      // Before the registry answers, the chats' own project names.
      const byName = new Map<string, LegacyConv[]>();
      for (const conv of convs) byName.set(conv.project || "", [...(byName.get(conv.project || "") ?? []), conv]);
      groups = [...byName.entries()].map(([name, items]) => toGroup(name, name, name, items, false));
    }
    return groups.sort((a, b) => Number(b.waiting > 0) - Number(a.waiting > 0) || Number(b.pinned) - Number(a.pinned) || b.latest - a.latest);
  }, [conversations, runningTasks, appActive, projects, machines, view]);
  return { groups, projects, projectsLoaded };
}

function stateWord(state: ActivityState | null, text: (en: string, zh: string) => string): string | null {
  if (state === "needs_input") return text("Waiting for you", "等你确认");
  if (state === "working") return text("Running", "运行中");
  if (state === "failed") return text("Failed", "失败");
  if (state === "unread") return text("Done", "已完成");
  return null;
}

/** Archive or pin a chat from its row, as the sidebar's menu does: the
 *  store at once, then the server. */
function setChatFlags(id: string, flags: { archived?: boolean; pinned?: boolean }) {
  const store = useSessionStore.getState();
  const prev = store.conversations[id];
  if (prev) store.upsertConversation({ ...prev, ...flags, id });
  wsSend({ action: "update_session_flags", session_id: id, ...flags });
}

const HOLD_MS = 450;

/** A long press on a row opens its chat's menu (Paseo, 450ms): iOS's own
 *  in the phone app, Framework7's action sheet in a browser. A swipe on
 *  the row is Framework7's swipeout. Returns whether the click that ends
 *  the press is the press's own. */
function useLongPress(row: RefObject<{ el: HTMLElement | null } | null>, conv: LegacyConv, onMenu: (id: string, run?: RowAction) => void) {
  const { t } = useTranslation();
  const swallow = useRef(false);
  const flags = useRef(conv);
  flags.current = conv;
  useEffect(() => {
    const el = row.current?.el;
    if (!el) return;
    let timer = 0;
    let x0 = 0;
    let y0 = 0;
    const cancel = () => { window.clearTimeout(timer); timer = 0; };
    const onStart = (event: TouchEvent) => {
      if (event.touches.length !== 1) return;
      x0 = event.touches[0].clientX;
      y0 = event.touches[0].clientY;
      swallow.current = false;
      cancel();
      // Read the chat while the finger is down: most are here by the tap.
      if (!sessionHeld(conv.id)) preloadSession(conv.id);
      if (nativeMenus()) {
        const run = (action: RowAction) => () => onMenu(conv.id, action);
        armNativePress(el, [
          { title: "", inline: true, children: [
            { title: flags.current.pinned ? t("sidebar.unpin") : t("sidebar.pin"), icon: flags.current.pinned ? "pin.slash" : "pin", run: run("p") },
            { title: t("sidebar.rename"), icon: "pencil", run: run("r") },
            { title: t("sidebar.copy_link"), icon: "link", run: run("c") },
            { title: flags.current.archived ? t("sidebar.unarchive") : t("sidebar.archive"), icon: "archivebox", run: run("a") },
          ] },
          { title: t("sidebar.delete"), icon: "trash", destructive: true, run: run("d") },
        ]);
        return;
      }
      timer = window.setTimeout(() => {
        timer = 0;
        swallow.current = true;
        haptic("medium");
        onMenu(conv.id);
      }, HOLD_MS);
    };
    const onMove = (event: TouchEvent) => {
      if (Math.hypot(event.touches[0].clientX - x0, event.touches[0].clientY - y0) <= 8) return;
      cancel();
      if (nativeMenus()) armNativePress(null);
    };
    const onEnd = () => {
      cancel();
      if (nativeMenus()) armNativePress(null);
    };
    el.addEventListener("touchstart", onStart, { passive: true });
    el.addEventListener("touchmove", onMove, { passive: true });
    el.addEventListener("touchend", onEnd);
    el.addEventListener("touchcancel", onEnd);
    return () => {
      cancel();
      el.removeEventListener("touchstart", onStart);
      el.removeEventListener("touchmove", onMove);
      el.removeEventListener("touchend", onEnd);
      el.removeEventListener("touchcancel", onEnd);
    };
  }, [row, conv.id, onMenu, t]);
  return swallow;
}

/** A chat's actions (Pin, Rename, Copy link, Archive, Delete). */
type RowAction = "p" | "r" | "c" | "a" | "d";

/** A chat's row: Framework7's media-list row, its title and time, its
 *  state and the latest message under it. A swipe right shows Pin, a
 *  swipe left Archive, as Mail and Telegram do. */
function ChatRow({ row, onMenu }: { row: Row; onMenu: (id: string, run?: RowAction) => void }) {
  const { t, text, locale } = useTranslation();
  const { conv, state } = row;
  // Framework7 hands its components' elements as `el`.
  const li = useRef<{ el: HTMLElement | null } | null>(null);
  const swallow = useLongPress(li, conv, onMenu);
  const word = stateWord(state, text);
  const rawPreview = conv.preview?.replace(/\[image\]\s*(?=\S)/g, `${text("Image", "图片")} · `).replace(/\[image\]/g, text("Image", "图片"));
  const preview = rawPreview ? stripPreviewMarkdown(decodeHtmlEntities(rawPreview)) : undefined;
  return (
    <ListItem
      ref={li as never}
      link="#"
      swipeout
      noChevron
      title={displayTitle(conv)}
      after={state === "working" || state === "needs_input" ? undefined : chatTime(time(conv), locale)}
      badge={state === "needs_input" ? text("Waiting", "等你") : undefined}
      badgeColor="orange"
      text={[word, preview].filter(Boolean).join(" · ")}
      onClick={() => {
        if (swallow.current) { swallow.current = false; return; }
        openSessionWhenReady(conv.id);
      }}
    >
      {conv.pinned ? <span slot="before-title"><Pin size={12} aria-hidden="true" /> </span> : null}
      {/* Telegram's avatar: the title's initial on a colour of its own. */}
      <span slot="media" className="phone-project-icon" style={{ background: projectTone(displayTitle(conv)) }} aria-hidden="true">
        {[...displayTitle(conv).trim()][0]?.toUpperCase() ?? "?"}
      </span>
      {conv.harness ? <span slot="after-start" className="phone-chat-mark" data-not-f7><AgentMark harness={conv.harness} size={13} fit="contain" /></span> : null}
      {state === "working" ? <span slot="after"><Preloader size={14} /></span> : null}
      <SwipeoutActions left>
        <SwipeoutButton color="orange" close onClick={() => { haptic("success"); setChatFlags(conv.id, { pinned: !conv.pinned }); }}>
          {conv.pinned ? t("sidebar.unpin") : t("sidebar.pin")}
        </SwipeoutButton>
      </SwipeoutActions>
      <SwipeoutActions right>
        <SwipeoutButton color="blue" close onClick={() => { haptic("success"); setChatFlags(conv.id, { archived: true }); }}>
          {text("Archive", "归档")}
        </SwipeoutButton>
      </SwipeoutActions>
    </ListItem>
  );
}

// Framework7's List puts its rows in its <ul> by their component's name.
ChatRow.displayName = "f7-list-item-chat";

/** A chat's menu from its row's long press: the same actions as the
 *  details page, for this chat (chat/pane/session-actions-menu.tsx), as
 *  Framework7's action sheet. */
function ChatRowMenu({ id, run }: { id: string; run?: RowAction }) {
  const { t, text } = useTranslation();
  const [open, setOpen] = useState(!run);
  const here = typeof window === "undefined" ? "" : window.location.pathname + window.location.search;
  const { conv, title, actions, rename, remove } = useSessionActions(() => {
    // Deleting it must not leave the list for another chat.
    setTimeout(() => { if (window.location.pathname + window.location.search !== here) window.history.replaceState(null, "", here); }, 0);
  }, id);
  const runs: Record<RowAction, () => void> = {
    ...actions,
    r: () => askRename(text, title, rename),
    d: () => askDelete(text, title, remove),
  };
  // Picked from iOS's menu: run it here.
  const ran = useRef(false);
  useEffect(() => {
    if (!run || ran.current) return;
    ran.current = true;
    runs[run]();
  });
  const button = (label: string, action: RowAction, color?: string) => (
    <ActionsButton color={color} onClick={runs[action]}>{label}</ActionsButton>
  );
  return (
    <PhonePortal>
      <Actions opened={open} onActionsClosed={() => setOpen(false)}>
        <ActionsGroup>
          {button(conv?.pinned ? t("sidebar.unpin") : t("sidebar.pin"), "p")}
          {button(t("sidebar.rename"), "r")}
          {button(t("sidebar.copy_link"), "c")}
          {button(conv?.archived ? t("sidebar.unarchive") : t("sidebar.archive"), "a")}
          {button(t("sidebar.delete"), "d", "red")}
        </ActionsGroup>
        <ActionsGroup>
          <ActionsButton strong>{text("Cancel", "取消")}</ActionsButton>
        </ActionsGroup>
      </Actions>
    </PhonePortal>
  );
}

/** Rows a page pushes in with: a screen and a little more. */
const FIRST_SCREEN = 14;
/** The push's length (Framework7's iOS page transition) and a frame. */
const PUSH_MS = 450;

/** A long list comes in with the rows a screen shows, and the rest join
 *  once the push has played, as Telegram's list lays out only what is in
 *  sight: every row at once held the push for its whole length on a
 *  project of sixty chats, so the page appeared without sliding. */
function useFirstScreen<T>(rows: T[]): T[] {
  const [all, setAll] = useState(rows.length <= FIRST_SCREEN);
  useEffect(() => {
    if (all) return;
    const timer = window.setTimeout(() => setAll(true), PUSH_MS);
    return () => window.clearTimeout(timer);
  }, [all]);
  return all ? rows : rows.slice(0, FIRST_SCREEN);
}

/** A project's chats in the order its list shows them: those running or
 *  waiting for the person, then the rest. */
function liveFirst(rows: Row[]): Row[] {
  const live = rows.filter((row) => row.state === "needs_input" || row.state === "working");
  return live.length ? [...live, ...rows.filter((row) => !live.includes(row))] : rows;
}

function ChatRows({ rows, sections }: { rows: Row[]; sections?: boolean }) {
  const { text } = useTranslation();
  const [menu, setMenu] = useState<{ id: string; n: number; run?: RowAction } | null>(null);
  const onMenu = useCallback((id: string, run?: RowAction) => setMenu((prev) => ({ id, run, n: (prev?.n ?? 0) + 1 })), []);
  const shown = useFirstScreen(sections ? liveFirst(rows) : rows);
  // Telegram's chat list: one plain list, no section titles.
  return (
    <>
      <List dividersIos mediaList className="phone-tg-list">
        {shown.map((row) => <ChatRow key={row.conv.id} row={row} onMenu={onMenu} />)}
      </List>
      {menu ? <ChatRowMenu key={menu.n} id={menu.id} run={menu.run} /> : null}
    </>
  );
}

/** A project's mark: its initial on a colour of its own, so projects are
 *  told apart at a glance rather than by a row of the same folder. */
const PROJECT_TONES = ["#2f6fe4", "#3d9a5b", "#8a63d2", "#c96442", "#c98a1a", "#2a9d9f", "#d4483b", "#5a6b7b"];
export function projectTone(name: string): string {
  let hash = 0;
  for (const ch of name) hash = (hash * 31 + ch.codePointAt(0)!) >>> 0;
  return PROJECT_TONES[hash % PROJECT_TONES.length];
}

/** Framework7's searchbar, in the page under the bar. */
function SearchField({ onChange }: { onChange: (value: string) => void }) {
  const { text } = useTranslation();
  return (
    <Searchbar
      customSearch
      disableButton={false}
      placeholder={text("Search chats", "搜索对话")}
      onSearchbarSearch={(_bar: unknown, query: string) => onChange(query)}
      onSearchbarClear={() => onChange("")}
    />
  );
}

/** Telegram's list opens scrolled past its search field, which a pull
 *  down brings out: once the list has rows, the page starts below the
 *  field. Returns the ref for the page (Framework7 hands it as `el`). */
function useSearchAside(ready: boolean) {
  const page = useRef<{ el: HTMLElement | null } | null>(null);
  const done = useRef(false);
  useEffect(() => {
    if (!ready || done.current) return;
    const content = page.current?.el?.querySelector<HTMLElement>(".page-content");
    const field = content?.querySelector<HTMLElement>(".searchbar");
    if (!content || !field) return;
    done.current = true;
    // The field's bottom (with its margin) to the top of the content under the bar.
    const below = field.getBoundingClientRect().bottom + parseFloat(getComputedStyle(field).marginBottom || "0");
    const top = content.getBoundingClientRect().top + parseFloat(getComputedStyle(content).paddingTop || "0");
    const hidden = below - top + content.scrollTop;
    content.scrollTop = hidden;
    // As Telegram's search content node, the field fades as it goes under the bar.
    const fade = () => {
      field.style.opacity = String(Math.max(0, Math.min(1, 1 - content.scrollTop / Math.max(1, hidden))));
    };
    fade();
    content.addEventListener("scroll", fade, { passive: true });
  }, [ready]);
  return page;
}

/** The bottom bar: the new chat's settings, the new chat, and voice, as
 *  Framework7's toolbar. */
function NewChatDock({ projectId, name }: { projectId?: string; name?: string; slot?: string }) {
  const { text } = useTranslation();
  // The draft the settings button set up: the next new chat opens it.
  const [prepared, setPrepared] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  // In a project: a fresh draft bound to it until its first message, as
  // the sidebar's ＋ on a project does (sessions-list.tsx).
  function bindProject(draftId: string) {
    const bind = (id: string) => {
      useSessionStore.getState().setPendingProject(draftId, id);
      window.dispatchEvent(new Event("project-changed"));
    };
    if (projectId) bind(projectId);
    else if (name) {
      // The registry had not answered when the page drew (it groups by
      // name until then): the project is found by its name now.
      void listSessionProjects<{ projects: ProjectGroupSource[]; session_id?: string | null }>("").then((data) => {
        const found = data?.projects?.find((project) => project.name === name);
        if (found) bind(found.id);
      });
    }
  }
  function newChat() {
    const draftId = openNewChat({ fresh: !!(projectId || name), draft: prepared });
    if (draftId !== prepared) bindProject(draftId);
    setPrepared(null);
    pushUrl("/chat");
  }
  // The settings open here, over the list, for the chat the bar starts.
  function openSettings() {
    const draftId = prepareNewChat(prepared);
    if (draftId !== prepared) {
      bindProject(draftId);
      setPrepared(draftId);
    }
    setSettingsOpen(true);
  }
  // Voice: the new chat's own mic, pressed once its page is up.
  function newChatByVoice() {
    newChat();
    const started = performance.now();
    const press = () => {
      const button = document.querySelector<HTMLButtonElement>(".phone-conversation [data-composer-mic]");
      if (button) button.click();
      else if (performance.now() - started < 2000) window.requestAnimationFrame(press);
    };
    window.requestAnimationFrame(press);
  }
  return (
    <Toolbar bottom>
      {/* Framework7 draws its toolbar's left, pane and right on glass. */}
      <div className="left">
        <Link iconOnly aria-label={text("New chat settings", "新对话设置")} onClick={openSettings}>
          <SlidersHorizontal size={22} aria-hidden="true" />
        </Link>
      </div>
      <div className="toolbar-pane phone-new-chat-pane">
        <Link className="phone-new-chat" onClick={newChat}>
          <span>{text("New chat", "新对话")}</span>
        </Link>
      </div>
      <div className="right">
        <Link iconOnly aria-label={text("New chat by voice", "语音开新对话")} onClick={newChatByVoice}>
          <Mic size={22} aria-hidden="true" />
        </Link>
      </div>
      <SessionScopeProvider sid={prepared ?? "__new__"}>
        <PhoneNewChatSettings open={settingsOpen} setOpen={setSettingsOpen} />
      </SessionScopeProvider>
    </Toolbar>
  );
}

export function PhoneHome({ projectId }: { projectId?: string | null }) {
  return projectId ? <PhoneProject projectId={projectId} /> : <PhoneProjects />;
}

type ServerSearchHit = {
  session_id: string;
  session_title?: string;
  preview?: string;
  archived?: boolean;
  project?: string;
  updated_at?: number;
  harness?: string;
  machine_id?: string;
};

function matchesLocalQuery(row: Row, q: string): boolean {
  if (!q) return true;
  if (displayTitle(row.conv).toLowerCase().includes(q)) return true;
  return (row.conv.preview ?? "").toLowerCase().includes(q);
}

/** Debounced FTS5 `search_messages` query for phone search views so mobile
 *  users find older conversations and message bodies beyond loaded rows. */
function usePhoneServerSearch(query: string, projectId?: string): Row[] {
  const [state, setState] = useState<{ query: string; projectId?: string; results: ServerSearchHit[] }>({
    query: "",
    projectId,
    results: [],
  });
  const conversations = useSessionStore((s) => conversationRows(s.conversations));
  const runningTasks = useSessionStore((s) => s.runningTasks);
  const trimmed = query.trim();
  // Names this field, so its newer query replaces one still waiting on the server.
  const searchScope = useId();

  useEffect(() => {
    if (trimmed.length < 2) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void wsRequest<{ results?: ServerSearchHit[] }>("search_messages", {
        query: trimmed,
        search_scope: searchScope,
        include_titles: true,
        include_archived: false,
        group_by_session: true,
        limit: 40,
        ...(projectId ? { project_id: projectId } : {}),
      }, "search_results", { requestId: true, signal: controller.signal })
        .then((res) => {
          if (controller.signal.aborted) return;
          setState({
            query: trimmed,
            projectId,
            results: (res?.results ?? []).filter((r) => typeof r?.session_id === "string" && !!r.session_id),
          });
        })
        .catch(() => {
          if (!controller.signal.aborted) setState({ query: trimmed, projectId, results: [] });
        });
    }, 180);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [trimmed, projectId, searchScope]);

  return useMemo(() => {
    if (trimmed.length < 2 || state.query !== trimmed || state.projectId !== projectId) return [];
    const held = useSessionStore.getState().conversations;
    return state.results.map((hit) => {
      const existing = held[hit.session_id] as LegacyConv | undefined;
      const conv: LegacyConv = existing
        ? { ...existing, preview: hit.preview || existing.preview, machine_id: existing.machine_id ?? hit.machine_id }
        : {
            id: hit.session_id,
            title: hit.session_title || hit.session_id,
            preview: hit.preview,
            project: hit.project,
            archived: Boolean(hit.archived),
            updated_at: hit.updated_at || 0,
            harness: hit.harness,
            machine_id: hit.machine_id,
          };
      return { conv, state: activityState(conv, Boolean(runningTasks[hit.session_id])) };
    });
    // `conversations` says when a row in the store changed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [trimmed, projectId, state, conversations, runningTasks]);
}

function mergeSearchRows(local: Row[], remote: Row[]): Row[] {
  if (!remote.length) return local;
  const seen = new Set(local.map((r) => r.conv.id));
  const merged = [...local];
  for (const row of remote) {
    if (seen.has(row.conv.id)) continue;
    seen.add(row.conv.id);
    merged.push(row);
  }
  return merged;
}

function PhoneProjects() {
  const { t, text, locale } = useTranslation();
  const { groups: all, projects } = useGroupsState();
  const socket = useSessionStore((s) => s.wsStatus);
  const [query, setQuery] = useState("");
  const computer = mobileBridge()?.computer;
  // One computer at a time: this one (with its SSH and Docker machines),
  // or a computer it is linked to (phone-computer-switcher.tsx).
  const shown = useShownMachine();
  const linked = useLinkedComputers();
  const groups = useMemo(() => all.filter((g) => shown === LOCAL_ID
    ? !linked.some((machine) => machine.id === g.machine)
    : g.machine === shown), [all, shown, linked]);
  const q = query.trim().toLowerCase();
  const serverHits = usePhoneServerSearch(query);
  const found = useMemo(() => {
    if (!q) return [];
    const local = groups.flatMap((g) => g.rows).filter((row) => matchesLocalQuery(row, q))
      .sort((a, b) => time(b.conv) - time(a.conv));
    const scopedServer = serverHits.filter((row) => {
      const mid = (row.conv as LegacyConv & { machine_id?: string }).machine_id;
      return shown === LOCAL_ID ? (!mid || !linked.some((m) => m.id === mid)) : mid === shown;
    });
    return mergeSearchRows(local, scopedServer);
  }, [groups, q, serverHits, shown, linked]);

  const projectRow = (group: (typeof groups)[number]) => {
    const title = group.displayName || text("Other", "其他");
    const baseName = group.name || title;
    const count = projectChatCount(
      group.registered ? projects.find((project) => project.id === group.id) : undefined, group.rows.length);
    return (
      <ListItem
        key={group.id}
        link="#"
        noChevron
        className={group.pinned ? "phone-tg-pinned" : undefined}
        onClick={() => pushUrl(`/chats?project=${encodeURIComponent(group.id)}`)}
        title={title}
        after={chatTime(group.latest, locale)}
        badge={group.waiting || undefined}
        text={`${text(`${count} ${count === 1 ? "chat" : "chats"}`, `${count} 个对话`)}${group.rows[0] ? ` · ${displayTitle(group.rows[0].conv)}` : ""}`}
      >
        <span slot="media" className="phone-project-icon" style={{ background: projectTone(baseName) }} aria-hidden="true">
          <ProjectIcon
            logoUrl={group.logoUrl}
            icon={group.icon}
            size={60}
            radius="lg"
            className="rounded-full"
            fallback={[...baseName.trim()][0]?.toUpperCase() ?? "?"}
          />
        </span>
        {group.pinned && !group.waiting ? <span slot="after" className="phone-tg-pin" aria-hidden="true"><Pin size={14} /></span> : null}
      </ListItem>
    );
  };
  const pinned = groups.filter((group) => group.pinned);
  const rest = groups.filter((group) => !group.pinned);
  const searchAside = useSearchAside(groups.length > 0);
  function newChat() {
    openNewChat({ fresh: true });
    pushUrl("/chat");
  }

  // Telegram's chat list: the pinned on top, then the rest, in one list.
  return (
    <Page className="phone-home" ref={searchAside as never}>
      {/* The title sits centred in the bar, between the computer and
          settings; a new chat starts inside a project. */}
      <Navbar title={text("Projects", "项目")}>
        {/* Framework7 places a bar's sides by their slot. */}
          <PhoneComputerSwitcher
            slot="left"
            online={socket === "open"}
            status={computer
              ? `${computer.name} · ${socket === "open"
                ? computer.via === "lan" ? text("Same Wi-Fi", "同一 Wi-Fi") : text("Anywhere", "远程")
                : text("Connecting…", "正在连接…")}`
              : socket === "open" ? text("Connected", "已连接") : text("Connecting…", "正在连接…")}
          />
          {/* Telegram's compose; Settings is the tab bar's. */}
          <Link slot="right" iconOnly className="phone-tg-compose" aria-label={text("New chat", "新对话")} onClick={newChat}>
            <SquarePen size={22} aria-hidden="true" />
          </Link>
      </Navbar>
      <SearchField onChange={setQuery} />
      {q ? null : <PhonePrivateChats />}
      {q ? (
        found.length ? <ChatRows rows={found} /> : <Block>{text("No matching chats", "没有匹配的对话")}</Block>
      ) : groups.length ? (
        <List dividersIos mediaList className="phone-tg-list">{[...pinned, ...rest].map(projectRow)}</List>
      ) : null}
      {groups.length === 0 && socket === "open" && !q ? (
        <Block>{text("No chats yet", "还没有对话")}</Block>
      ) : null}
      {!q ? (
        <>
          <BlockTitle>{text("Workspace", "工作区")}</BlockTitle>
          <List strong inset dividersIos>
            <ListItem link title={text("Tasks", "任务")} onClick={() => navigate("/tasks")} />
            <ListItem link title={t("nav.agents")} onClick={() => navigate("/agents")} />
            <ListItem link title={text("Programs, Skills & Knowledge", "程序、技能与知识库")} onClick={() => navigate("/programs")} />
            <ListItem link title={text("Applications", "应用")} onClick={() => navigate("/applications")} />
            <ListItem link title={text("Memory", "记忆")} onClick={() => navigate("/memory")} />
            {!mobileBridge() ? (
              <ListItem link title={t("user.settings")} onClick={() => navigate("/settings/general")} />
            ) : null}
          </List>
        </>
      ) : null}
    </Page>
  );
}

/** How many of a project's first chats are read as its list opens. */
const READ_AHEAD = 6;

/** A project's first chats are read once its list has drawn, as Telegram
 *  holds a chat's last messages before it is opened: the chat then opens
 *  on its messages, not on the wallpaper while the computer answers. */
function useReadAhead(rows: Row[] | undefined) {
  const ids = (rows ?? []).slice(0, READ_AHEAD).map((row) => row.conv.id).join("\n");
  useEffect(() => {
    if (!ids) return;
    const timer = window.setTimeout(() => {
      for (const id of ids.split("\n")) if (!sessionHeld(id)) requestSessionLoad({ action: "load_session", session_id: id });
    }, PUSH_MS * 2);
    return () => window.clearTimeout(timer);
  }, [ids]);
}

function PhoneProject({ projectId }: { projectId: string }) {
  const { text } = useTranslation();
  const { groups, projects, projectsLoaded } = useGroupsState();
  const group = groups.find((g) => g.id === projectId);
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(30);
  const q = query.trim().toLowerCase();
  const serverHits = usePhoneServerSearch(query, group?.registered ? group.id : undefined);
  const localRows = (group?.rows ?? []).filter((row) => matchesLocalQuery(row, q));
  const rows = q ? mergeSearchRows(localRows, serverHits) : localRows;
  const shown = q ? rows : rows.slice(0, limit);
  const loading = !projectsLoaded && !group;
  const name = loading ? "" : (group?.displayName || text("Other", "其他"));
  const project = projects.find((source) => group?.registered && source.id === group.id);
  const searchAside = useSearchAside(rows.length > 0);
  useReadAhead(group && liveFirst(group.rows));
  const serverUnloaded = q ? 0 : projectChatCount(project, rows.length) - rows.length;
  const hasMore = (!q && rows.length > shown.length) || serverUnloaded > 0;

  return (
    <Page className="phone-home phone-project" ref={searchAside as never}>
      <Navbar title={name} {...backTo(text("Projects", "项目"))}>
        {project ? <PhoneProjectMenu slot="right" project={project} /> : null}
      </Navbar>
      <NewChatDock slot="fixed" projectId={group?.registered ? group.id : undefined} name={group?.name} />
      <SearchField onChange={setQuery} />
      {shown.length ? (
        <>
          <ChatRows rows={shown} sections={!q} />
          {hasMore ? (
            <Block className="text-center">
              <Link
                onClick={() => {
                  setLimit((n) => n + 30);
                  if (rows.length <= limit && serverUnloaded > 0 && group?.registered) {
                    requestMoreSessions({ projectId: group.id, limit: 50 });
                  }
                }}
              >
                {text("Load more chats…", "加载更多对话…")}
              </Link>
            </Block>
          ) : null}
        </>
      ) : loading ? (
        <Block className="phone-app-fill-loading">
          <DelayedLoading
            loading
            delayMs={150}
            rows={4}
            label={text("Loading project chats…", "正在加载项目对话…")}
          />
        </Block>
      ) : (
        <Block>{q ? text("No matching chats", "没有匹配的对话") : text("No chats yet", "还没有对话")}</Block>
      )}
    </Page>
  );
}
