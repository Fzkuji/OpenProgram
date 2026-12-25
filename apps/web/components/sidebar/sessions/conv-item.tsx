"use client";
/** One conversation row in the Recents list: title, status marker, inline
 *  rename (double-click or the menu), drag handles and its context / ⋯ menu. */

import { memo, useEffect, useRef, useState } from "react";
import { MoreHorizontal } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { activateOnKey } from "@/lib/utils";
import { DropdownMenu, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { ActivePill } from "@/components/ui/active-pill";
import { BulkConvMenu, ConvMenu } from "./conv-menu";
import { useSidebarMenu } from "../use-sidebar-menu";
import { keyFocus, SIDEBAR_ROW_ACTION_ICON } from "../nav-classes";
import styles from "../sidebar.module.css";
import type { ChatRowProps } from "./use-chat-drag";
import { type LegacyConv } from "./helpers";
import type { MoveTarget } from "./list-context";
import { RowMachine } from "./row-machine";
import { RunningGlow } from "./running-glow";
import { StatusMarker } from "./status-marker";
import { ChannelLogo } from "@/components/channels/channel-logo";
import { channelBrand } from "@/lib/channels/channel-brands";
import type { ExportFormat } from "@/lib/chat/export-conversation";
import type { ActivityState } from "./activity";
import { AgentMark } from "@/components/chat/top-bar/chips/model-mark";
import { agentName } from "@/lib/models/harnesses";

/** What an Activity row adds to the chat row: a second line with the
 *  project and the status word, and the time of its last activity on the
 *  right. */
export interface ConvRowActivity {
  project?: string;
  status?: { label: string; tone: ActivityState };
  time: string;
}

/** The hover marquee's mask while the title scrolls (list-row.css). */
const MASK_SCROLLING = "title-fade-scrolling";
/** The title at rest; the marquee returns it here. */
const TITLE_REST = { transform: "translateX(0)", transition: "transform 200ms ease" } as const;

function ConvItem({
  conv,
  label,
  active,
  selected,
  bulk,
  running,
  groups,
  onClick,
  onOpenInNewTab,
  onRename,
  onAutoRename,
  onTogglePin,
  onToggleArchive,
  onMoveToGroup,
  projects,
  onMoveToProject,
  dragProps,
  onCopyLink,
  onExport,
  onShare,
  onSaveRoutine,
  onDelete,
  activity,
  machineId,
  machineName,
}: {
  conv: LegacyConv;
  label: string;
  active: boolean;
  /** Part of a multi-chat selection. */
  selected?: boolean;
  /** Set while this row belongs to a selection of several chats: its menu acts on all of them. */
  bulk?: Omit<React.ComponentProps<typeof BulkConvMenu>, "groups" | "onClose">;
  running: boolean;
  groups: string[];
  onClick: (event?: React.MouseEvent<HTMLElement>) => void;
  /** Middle click: open the chat in a tab of its own. */
  onOpenInNewTab?: () => void;
  onRename: (title: string) => void;
  onAutoRename: () => void;
  onTogglePin: () => void;
  onToggleArchive: () => void;
  onMoveToGroup: (group: string) => void;
  /** The other projects the chat can move to, for its menu. */
  projects?: MoveTarget[];
  onMoveToProject?: (projectId: string) => void;
  /** Pointer handlers that let the row be dragged onto a project. */
  dragProps?: ChatRowProps;
  onCopyLink: () => void;
  onExport: (format: ExportFormat) => void;
  onShare?: () => void;
  /** Ask the chat to write its work down as a routine. */
  onSaveRoutine?: () => void;
  onDelete: () => void;
  /** Set on Activity rows (the bell's list). */
  activity?: ConvRowActivity;
  /** The other computer the chat is on, where the list does not already say it. */
  machineId?: string;
  /** What to call that computer where Settings does not list it. */
  machineName?: string;
}) {
  const { t, text } = useTranslation();
  // What a screen reader hears for the row: the logo is decorative, so a
  // channel chat names its app in words ("WeChat: title").
  const spoken = conv.channel ? `${channelBrand(conv.channel)}: ${label}` : label;
  const menu = useSidebarMenu();
  const menuOpen = menu.open;
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState(label);
  const inputRef = useRef<HTMLInputElement>(null);
  const rowRef = useRef<HTMLDivElement>(null);

  // `ui-list-item` (global) carries the row box — height, corner, padding,
  // gap-[12px] (which + the 16px marker slot aligns titles to the nav rows'
  // icon-slot), colour-transition, and the hover --bg-hover tint. Only the
  // chat-row extras stay here.
  // select-none: a press that becomes a drag onto a project must not
  // start selecting the title.
  // reflow / chatDragging: the row itself slides with the pointer when
  // carried onto another project, other rows ease aside to make room,
  // and all of them ease back if the drag is dropped.
  const base =
    "ui-list-item group relative shrink-0 select-none" +
    " leading-[20px] whitespace-nowrap " + styles.reflow +
    (dragProps?.["data-dragging"] ? " " + styles.chatDragging : "");
  // Selected row: rendered via shared Framer Motion <ActivePill> so switching
  // sessions glides smoothly behind row text/icons. `.hasPill` hands off the
  // row's :hover tint cleanly as the spring arrives without flashing dark.
  const colorCls = selected ? "bg-bg-selected text-text-primary"
    : active ? styles.hasPill + " text-text-primary"
    : menuOpen ? "bg-bg-hover text-text-primary" : "text-text-primary";
  // 右缘渐隐的三个状态（静止约 8px / 悬停 70%→92% / 滚动中）都在
  // styles/base/list-row.css 的 .title-fade 里，过渡也在那儿——渐变值本身不可插值，
  // 靠注册过的 --fade-a / --fade-b 百分比属性做动画。
  // Where the row ends in something of its own, the ⋯ stands in that place and
  // the title keeps its full width on hover.
  const hasEnd = !!(conv.harness || machineId || activity);
  const maskHover = hasEnd ? "title-fade title-fade-clear" : "title-fade";

  // running → finishing edge animation (unchanged from before).
  const prevRunning = useRef(running);
  const [finishing, setFinishing] = useState(false);
  useEffect(() => {
    if (prevRunning.current && !running) {
      setFinishing(true);
      const t = setTimeout(() => setFinishing(false), 1200);
      prevRunning.current = running;
      return () => clearTimeout(t);
    }
    prevRunning.current = running;
  }, [running]);
  const stateCls = running ? "convRunning" : finishing ? "convFinishing" : "";

  // 长标题悬停跑马灯（claude.ai 同款）：悬停 1s 后把溢出部分匀速滚出来，
  // 移开立刻弹回。溢出量在 mouseenter 时实测，短标题 shift=0 不动。
  const labelOuterRef = useRef<HTMLSpanElement | null>(null);
  const labelInnerRef = useRef<HTMLSpanElement | null>(null);
  const marqueeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // The scroll is set on the two spans directly, not through React state: a
  // hover is no reason to re-render the row (and the pointer resting on a
  // row for a second would otherwise commit the sidebar twice).
  // 悬停 1s 后开滚（延迟放 JS 定时器里，让左缘渐隐罩和滚动同帧切换）。
  function measureMarquee() {
    if (marqueeTimer.current) clearTimeout(marqueeTimer.current);
    marqueeTimer.current = setTimeout(() => {
      const outer = labelOuterRef.current;
      const inner = labelInnerRef.current;
      // A row being carried to another project keeps the pointer over
      // it the whole way; its title stays put.
      if (!outer || !inner || outer.closest("[data-dragging]")) return;
      const w = outer.clientWidth;
      const sw = inner.scrollWidth;
      // 行尾没有别的内容时，右缘要给 ⋮ 按钮 + 渐隐留 36px（有则只留渐隐）：尾巴会撞进这个保留区的标题
      // 都滚，滚到尾巴正好停在保留区左侧（不与按钮重叠，也不钻进
      // 渐隐），不再多滚。
      const reserve = hasEnd ? 10 : 36;
      const shift = sw - (w - reserve);
      if (shift <= 4) return;
      outer.classList.add(MASK_SCROLLING);
      // 速度约 40px/s（延迟已在定时器里）。
      inner.style.transition = `transform ${Math.max(600, shift * 25)}ms linear`;
      inner.style.transform = `translateX(-${shift}px)`;
    }, 1000);
  }
  function stopMarquee() {
    if (marqueeTimer.current) clearTimeout(marqueeTimer.current);
    marqueeTimer.current = null;
    const outer = labelOuterRef.current;
    const inner = labelInnerRef.current;
    if (!outer || !inner || !outer.classList.contains(MASK_SCROLLING)) return;
    outer.classList.remove(MASK_SCROLLING);
    inner.style.transition = TITLE_REST.transition;
    inner.style.transform = TITLE_REST.transform;
  }
  useEffect(() => stopMarquee, []);
  const carried = dragProps?.["data-dragging"] === true;
  useEffect(() => { if (carried) stopMarquee(); }, [carried]);

  function startRename() {
    setDraft(conv.title || label);
    setRenaming(true);
    requestAnimationFrame(() => {
      inputRef.current?.focus();
      inputRef.current?.select();
    });
  }
  function commitRename() {
    setRenaming(false);
    const v = draft.trim();
    if (v && v !== (conv.title || "")) onRename(v);
  }

  function openMenu(event: React.MouseEvent<HTMLElement>) {
    if (bulk) {
      menu.show(event, [
        ...(bulk.projects && bulk.onMoveToProject && bulk.projects.length > 0
          ? [{
              id: "bulk-project",
              label: t("sidebar.move_to_project"),
              children: bulk.projects.map((project) => ({
                id: `bulk-project:${project.id}`,
                label: project.name,
                onSelect: () => bulk.onMoveToProject?.(project.id),
              })),
            }]
          : []),
        { id: "bulk-archive", label: t("sidebar.archive"), separatorBefore: !!(bulk.projects && bulk.projects.length > 0), onSelect: bulk.onArchive },
        ...(bulk.onDelete
          ? [{ id: "bulk-delete", label: t("sidebar.delete"), onSelect: bulk.onDelete }]
          : []),
        { id: "bulk-clear", label: text("Clear selection", "取消选择"), separatorBefore: true, onSelect: bulk.onClear },
      ]);
      return;
    }
    menu.show(event, [
      { id: "rename", label: t("sidebar.rename"), onSelect: startRename },
      { id: "auto-rename", label: t("sidebar.auto_rename"), onSelect: onAutoRename },
      { id: "pin", label: t(conv.pinned ? "sidebar.unpin" : "sidebar.pin"), onSelect: onTogglePin },
      ...(projects && onMoveToProject && projects.length > 0
        ? [{
            id: "project",
            label: t("sidebar.move_to_project"),
            separatorBefore: true,
            children: projects.map((project) => ({
              id: `project:${project.id}`,
              label: project.name,
              onSelect: () => onMoveToProject(project.id),
            })),
          }]
        : []),
      { id: "copy", label: t("sidebar.copy_link"), separatorBefore: true, onSelect: onCopyLink },
      ...(onShare ? [{ id: "share", label: t("sidebar.share"), onSelect: onShare }] : []),
      { id: "export", label: t("sidebar.export"), children: [
        { id: "export-md", label: t("sidebar.export_markdown"), onSelect: () => onExport("md") },
        { id: "export-html", label: t("sidebar.export_html"), onSelect: () => onExport("html") },
        { id: "export-pdf", label: t("sidebar.export_pdf"), onSelect: () => onExport("pdf") },
      ] },
      ...(onSaveRoutine ? [{ id: "routine", label: t("sidebar.save_routine"), onSelect: onSaveRoutine }] : []),
      { id: "archive", label: t(conv.archived ? "sidebar.unarchive" : "sidebar.archive"), separatorBefore: true, onSelect: onToggleArchive },
      { id: "delete", label: t("sidebar.delete"), onSelect: onDelete },
    ]);
  }

  const title = (
    <span
      ref={labelOuterRef}
      className={`min-w-0 flex-1 overflow-hidden whitespace-nowrap text-fs-base leading-[20px] ${maskHover}`}
    >
      <span
        ref={labelInnerRef}
        className="inline-block whitespace-nowrap"
        style={TITLE_REST}
      >
        {label}
      </span>
    </span>
  );
  const agent = conv.harness ? agentName(conv.harness) ?? conv.harness : null;

  return (
    <DropdownMenu open={menuOpen} onOpenChange={menu.onOpenChange} modal={false}>
      <div
        ref={rowRef}
        data-conv-row={conv.id}
        data-flip={`chat:${conv.id}`}
        // The middle of the state mark's slot in a card: 8px in, 16px wide.
        data-flip-mark="16"
        className={`${base} ${colorCls} ${stateCls}`}
        // Two lines: the row grows to fit them.
        style={activity ? { height: "auto", alignItems: "flex-start" } : undefined}
        /* The row is a div (the marquee/mask layering and the nested ⋮
           trigger rule out a real <button>), so it needs the button role
           plus explicit keyboard activation to be reachable at all.
           While renaming, the inner <input> owns the keyboard — drop the
           role and the tab stop so Tab/Enter go to the text field. */
        role={renaming ? undefined : "button"}
        tabIndex={renaming ? undefined : 0}
        aria-current={active ? "true" : undefined}
        data-selected={selected ? "true" : undefined}
        // list-row.css: the title fades early while the row's menu is open.
        data-menu-open={menuOpen ? "" : undefined}
        onKeyDown={renaming ? undefined : event => { if (event.target === event.currentTarget) activateOnKey(onClick)(event); }}
        {...keyFocus}
        {...(renaming ? {} : dragProps)}
        onClick={renaming ? undefined : (event) => {
          // A release that ended a drag is not a click on the chat.
          dragProps?.onClick?.(event);
          if (!event.defaultPrevented) {
            onClick(event);
          }
        }}
        // A middle press would start autoscroll; its click opens a new tab.
        onMouseDown={renaming || !onOpenInNewTab ? dragProps?.onMouseDown : (event) => {
          if (event.button === 1) event.preventDefault();
          dragProps?.onMouseDown?.(event);
        }}
        onAuxClick={renaming || !onOpenInNewTab ? undefined : (event) => {
          if (event.button !== 1) return;
          event.preventDefault();
          onOpenInNewTab();
        }}
        onMouseEnter={renaming ? undefined : measureMarquee}
        onMouseLeave={stopMarquee}
        // Double-click renames in place, as Finder and the Claude app do;
        // the two clicks before it have already opened the chat.
        onDoubleClick={renaming ? undefined : (event) => {
          if (event.button > 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
          event.preventDefault();
          startRename();
        }}
        onContextMenu={openMenu}
        /* 不给 title：悬停时标题自己滚动（measureMarquee 起的 marquee），
           原生 tooltip 会浮在相邻行上盖住列表，两者只留滚动这一种。 */
      >
        {active && !selected ? (
          <ActivePill
            layoutId="sidebar-session-active"
            className={running ? "bg-transparent" : "bg-bg-selected"}
          >
            {running ? <RunningGlow /> : null}
          </ActivePill>
        ) : null}
        {/* Leading status marker (Claude-Code-style). Priority:
            needs_input → live running task → unread (red when the turn
            failed) → idle. Pinned or not, a chat has the same mark: the
            Pinned group says that it is. Until the
            server sends them, rows simply show working or idle.
            The marker's 16px-wide slot is the SAME width as the
            nav rows' icon slot (sidebarNavIconClass) — so with the row's
            12px gap the conversation title lines up at the exact same
            left indent as New chat / Functions / … above. */}
          {wrapMarker(!!activity, <StatusMarker
            state={
              // needs_input outranks working: a session waiting on the user
              // shows amber even while its run is technically still active.
              conv.status === "needs_input"
                ? "needs_input"
                : running
                  ? "working"
                  : conv.unread
                    ? conv.status === "failed" ? "failed" : "unread"
                    : "idle"
            }
            labels={{
              working: t("sidebar.running"),
              needsInput: t("sidebar.needs_input"),
              failed: t("sidebar.failed"),
              unread: t("sidebar.unread"),
            }}
          />)}

        {renaming ? (
          <input
            ref={inputRef}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onClick={(e) => e.stopPropagation()}
            onBlur={commitRename}
            onKeyDown={(e) => {
              if (e.key === "Enter") { e.preventDefault(); commitRename(); }
              else if (e.key === "Escape") { e.preventDefault(); setRenaming(false); }
            }}
            className="flex-1 min-w-0 rounded-md border border-accent-orange
              bg-bg-input px-[6px] py-[2px] text-fs-base leading-[18px]
              text-text-bright outline-none"
          />
        ) : (
          // A channel chat's brand logo stands where the title starts and
          // the title follows 6px later; the logo stays put while a long
          // title scrolls.
          withDetail(activity, conv.channel ? <span className="flex min-w-0 flex-1 items-center gap-[6px]">
            <span className="sr-only">{channelBrand(conv.channel)}: </span>
            <ChannelLogo channel={conv.channel} size={14} />
            {title}
          </span> : title, machineId, machineName)
        )}
        {machineId && !activity && !renaming ? (
          <RowMachine id={machineId} name={machineName} />
        ) : null}
        {/* The ⋯ takes the place of the agent's mark, so nothing beside it moves.
            A row with a computer and no agent keeps that place free. */}
        {machineId && !agent && !activity && !renaming ? <span aria-hidden="true" className="w-[14px] shrink-0" data-action-place="" /> : null}
        {agent && !activity ? (
          // The agent the chat runs in, by its own logo at the row's end
          // (T3 Code's provider mark); it steps aside for the ⋯ button on hover.
          <AgentMark
            harness={conv.harness}
            size={14}
            fit="contain"
            attributes={{ "data-flip-end": "" }}
            className={`transition-opacity duration-150 group-hover:opacity-0 group-data-[key-focus]:opacity-0${menuOpen ? " opacity-0" : ""}`}
          />
        ) : null}
        {activity ? (
          // The time steps aside for the ⋯ button on hover.
          <span data-flip-end="" className="shrink-0 self-center text-fs-xs leading-[16px] text-text-muted
            transition-opacity duration-150 group-hover:opacity-0 group-data-[key-focus]:opacity-0"
            style={menuOpen ? { opacity: 0 } : undefined}>
            {activity.time}
          </span>
        ) : null}

        {/* The real button below stays keyboard accessible. Only an open
            menu needs a second anchor at its click point inside the row. */}
        {menuOpen ? (
          <DropdownMenuTrigger asChild>
            <span
              aria-hidden="true"
              tabIndex={-1}
              className="pointer-events-none absolute size-0"
              style={menuAnchorStyle(menu.point, rowRef.current)}
            />
          </DropdownMenuTrigger>
        ) : null}
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              if (menuOpen) menu.close(); else openMenu(e);
            }}
            /* Was "Filter & sort" — that's the Recents header's button,
               not this row's. This one opens the conversation menu. */
            aria-label={text(`Options for ${spoken}`, `${spoken} 的操作`)}
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            /* 4px from the visible row edge on every side (a 22px button in a
               30px row, accounting for .ui-list-item's 1px transparent border),
               and 6px concentric corners (10px outer - 4px inset). */
            className="ui-list-item-action ui-list-item-action-slot absolute top-1/2 flex size-(--ui-list-action-size) -translate-y-1/2
              items-center justify-center text-text-muted
              opacity-0 pointer-events-none transition-[opacity,background-color,color] duration-150 ease-out
              group-hover:opacity-100 group-hover:pointer-events-auto
              group-data-[key-focus]:opacity-100 group-data-[key-focus]:pointer-events-auto
              focus-visible:opacity-100 focus-visible:pointer-events-auto focus-visible:outline-none
              data-[state=open]:opacity-100 data-[state=open]:pointer-events-auto
              data-[state=open]:bg-bg-selected data-[state=open]:text-text-bright
              hover:bg-bg-selected hover:text-text-bright"
            data-state={menuOpen ? "open" : "closed"}
          >
            {/* The same ⋯ at the same size as the project row's. */}
            <MoreHorizontal size={SIDEBAR_ROW_ACTION_ICON} aria-hidden="true" />
          </button>
      </div>

        {bulk ? <BulkConvMenu {...bulk} groups={groups} onClose={menu.close} /> : <ConvMenu
          conv={conv}
          groups={groups}
          onRename={startRename}
          onAutoRename={onAutoRename}
          onTogglePin={onTogglePin}
          onToggleArchive={onToggleArchive}
          onMoveToGroup={onMoveToGroup}
          projects={projects}
          onMoveToProject={onMoveToProject}
          onCopyLink={onCopyLink}
          onExport={onExport}
          onShare={onShare}
          onSaveRoutine={onSaveRoutine}
          onDelete={onDelete}
          onClose={menu.close}
        />}
    </DropdownMenu>
  );
}

/** An Activity row's marker sits on the title line, not between the lines. */
function wrapMarker(activity: boolean, marker: React.ReactNode) {
  return activity ? <span className="mt-[2px] flex shrink-0">{marker}</span> : marker;
}

const STATUS_TONE: Record<ActivityState, string> = {
  needs_input: "text-text-secondary",
  failed: "text-[color:var(--status-failed)]",
  working: "",
  unread: "",
};

/** The title, with an Activity row's project and status word under it. */
function withDetail(activity: ConvRowActivity | undefined, title: React.ReactNode, machineId?: string, machineName?: string) {
  if (!activity) return title;
  const { project, status } = activity;
  return (
    <span className="flex min-w-0 flex-1 flex-col">
      {title}
      {/* Always there: the rows of a list are equally high (list-window.ts). */}
      <span className="min-h-[16px] truncate text-fs-xs leading-[16px] text-text-muted">
        {project}
        {machineId ? <>{project ? " · " : null}<RowMachine id={machineId} name={machineName} inline /></> : null}
        {(project || machineId) && status ? " · " : null}
        {status ? <span className={STATUS_TONE[status.tone]}>{status.label}</span> : null}
      </span>
    </span>
  );
}

/** Where a row's context-menu anchor goes: the click point, relative to
 *  the row it sits in. */
function menuAnchorStyle(point: { x: number; y: number }, row: HTMLElement | null): React.CSSProperties {
  const rect = row?.getBoundingClientRect();
  return rect ? { left: point.x - rect.left, top: point.y - rect.top } : { left: 0, top: 0 };
}

type ConvItemProps = React.ComponentProps<typeof ConvItem>;

/** The conversation fields a row and its menu draw. */
const DRAWN_FIELDS = ["id", "title", "pinned", "archived", "group", "status", "unread", "channel",
  "harness", "model"] as const;

const sameList = <T,>(a: readonly T[] | undefined, b: readonly T[] | undefined, same: (x: T, y: T) => boolean) =>
  a === b || (!!a && !!b && a.length === b.length && a.every((item, index) => same(item, b[index])));
const sameProject = (a: MoveTarget, b: MoveTarget) => a.id === b.id && a.name === b.name && a.parent === b.parent
  && a.machine_id === b.machine_id && a.machine_name === b.machine_name;

function sameActivity(a: ConvRowActivity | undefined, b: ConvRowActivity | undefined): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.project === b.project && a.time === b.time
    && a.status?.label === b.status?.label && a.status?.tone === b.status?.tone;
}

function sameDragProps(a: ChatRowProps | undefined, b: ChatRowProps | undefined): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length || !keys.every((key) => key in b)) return false;
  if (a["data-dragging"] !== b["data-dragging"] || a["data-chat-row"] !== b["data-chat-row"]) return false;
  const x = (a.style ?? {}) as Record<string, unknown>;
  const y = (b.style ?? {}) as Record<string, unknown>;
  const styleKeys = Object.keys(x);
  return styleKeys.length === Object.keys(y).length && styleKeys.every((key) => x[key] === y[key]);
}

/** Whether two renders of the list draw this row the same. Handlers are
 *  left out: a row's are the same for as long as it is there (session-row.tsx). */
export function sameConvRow(a: ConvItemProps, b: ConvItemProps): boolean {
  return DRAWN_FIELDS.every((field) => a.conv[field] === b.conv[field])
    && a.label === b.label && a.active === b.active && !!a.selected === !!b.selected && a.running === b.running
    && sameList(a.groups, b.groups, Object.is)
    && sameList(a.projects, b.projects, sameProject)
    && !a.onOpenInNewTab === !b.onOpenInNewTab && !a.onMoveToProject === !b.onMoveToProject
    && sameActivity(a.activity, b.activity) && a.machineId === b.machineId && a.machineName === b.machineName
    && !a.bulk === !b.bulk
    && (!a.bulk || !b.bulk || (a.bulk.count === b.bulk.count && sameList(a.bulk.projects, b.bulk.projects, sameProject)))
    && sameDragProps(a.dragProps, b.dragProps);
}

/** A conversation row that renders only when what it draws changes. */
export const ConvRow = memo(ConvItem, sameConvRow);
