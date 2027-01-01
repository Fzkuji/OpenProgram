"use client";

import { memo, useContext } from "react";
import { useTranslation } from "@/lib/i18n";
import type { ConversationGroup, ConversationView } from "@/lib/session-store/conversation-views";
import type { ConvSummary } from "@/lib/session-store/types";
import { layoutName } from "@/lib/projects/project-columns";
import type { EditableProject } from "../projects/project-editor";
import { ProjectMenu } from "../projects/project-menu";
import styles from "../sidebar.module.css";
import { ProjectGroupHeader } from "./project-group-header";
import { useListColumns } from "../use-wide-list";
import { ListContext } from "./list-context";
import { projectColumns } from "./project-columns";
import { ProjectSquares } from "./project-squares";
import { drawRun, GAP, INITIAL_ROWS, useRun, type Metrics } from "./list-window";
import { RowRun } from "./row-run";
import type { MarkedState } from "./state-dot";
import { standsFor, type UndrawnProject } from "./undrawn";
import {
  computeColumnWindow,
  computeGridRowWindow,
  useWideWindowBounds,
  WIDE_VIRTUAL_MIN_PROJECTS,
} from "./wide-window";

/** A project's chats before "Show more", and how many more each press adds. */
export const PROJECT_PREVIEW = 8;
export const PROJECT_STEP = 15;

export interface SidebarProject extends EditableProject {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  /** The machine the project's folder is on. */
  machine_id?: string;
  machine_name?: string;
  custom_name?: boolean;
  status?: string;
}

/** What a project's header and footer can do; the same functions for as
 *  long as the list is mounted. */
export interface ProjectActions {
  toggle: (projectId: string) => void;
  open: (projectId: string) => void;
  openBoard: (projectId: string) => void;
  newSession: (projectId: string) => void;
  saved: (project: EditableProject) => void;
  move: (projectId: string, direction: -1 | 1) => void;
  showMore: (projectId: string, load: boolean) => void;
  showLess: (projectId: string) => void;
  headerProps: (projectId: string) => React.HTMLAttributes<HTMLDivElement>;
}

/** The last shortened list of each group: the same one until the group,
 *  its length or the open chat in it changes. */
const shortened = new WeakMap<ConversationGroup, { cap: number; openId: string | null; rows: readonly ConvSummary[] }>();

/** The chats a project shows: the first `cap`, and past them the ones that
 *  are running, waiting or unread, and the open one. */
export function shownRows(view: ConversationView, group: ConversationGroup, cap: number, openId: string | null): readonly ConvSummary[] {
  if (group.rows.length <= cap) return group.rows;
  const open = openId && view.groupOf(openId) === group.key ? openId : null;
  const last = shortened.get(group);
  if (last && last.cap === cap && last.openId === open) return last.rows;
  const past = new Set<number>();
  for (let index = group.marked.length - 1; index >= 0; index--) {
    const at = view.indexIn(group.rows, group.marked[index].id);
    if (at < cap) break;
    past.add(at);
  }
  const openAt = open ? view.indexIn(group.rows, open) : -1;
  if (openAt >= cap) past.add(openAt);
  const rows = [...group.rows.slice(0, cap), ...[...past].sort((a, b) => a - b).map((index) => group.rows[index])];
  shortened.set(group, { cap, openId: open, rows });
  return rows;
}

export interface ProjectBodyProps {
  project: SidebarProject;
  /** Distinct group key when this project also has a pinned-only card in Pinned. */
  groupKey?: string;
  rows: readonly ConvSummary[];
  /** Rows of the list above this project's. */
  start: number;
  expanded: boolean;
  /** Chats of the project that `rows` leaves out: here, and on the server. */
  hidden: number;
  unloaded: number;
  /** Of those, the ones that are on their way: as squares they have their places already. */
  pending?: number;
  /** "Show less" folds the list back to its first rows. */
  canFold: boolean;
  /** The project's list ends in a footer: "Show more", "Show less". */
  footer: boolean;
  /** How far the header moved aside for a carried chat. */
  headerOffset: number;
  /** The project stands under its computer's heading, so its own header names none. */
  underMachine?: boolean;
  /** The folder it is in, when another project of this computer has its name. */
  parent?: string;
  /** The state that speaks for the project's chats. */
  state?: MarkedState;
  /** Running and needs-you counts among the project's chats. */
  running?: number;
  attention?: number;
  /** The chats as squares instead of rows. */
  squares?: boolean;
  actions: ProjectActions;
}

const ProjectGroupBody = memo(function ProjectGroupBody({
  project, groupKey, parent, rows, start, expanded, hidden, unloaded, pending = 0, canFold, footer, headerOffset, underMachine, state, running, attention, squares, actions,
}: ProjectBodyProps) {
  const { text } = useTranslation();
  const { id } = project;
  const key = groupKey ?? id;
  const header = actions.headerProps(key);
  const remaining = hidden + unloaded - pending;
  return (
    <>
      <ProjectMenu project={project}
        onOpen={() => actions.open(id)}
        onOpenBoard={() => actions.openBoard(id)}
        onNewSession={() => actions.newSession(id)}
        onSaved={actions.saved}>
        {(menuTrigger, menuOpen) => <ProjectGroupHeader
          menuTrigger={menuTrigger}
          menuOpen={menuOpen}
          icon={project.icon}
          logoUrl={project.logo_url}
          dragProps={headerOffset
            ? { ...header, style: { ...header.style, transform: `translateY(${headerOffset}px)` } } : header}
          onMove={(direction) => actions.move(key, direction)}
          reorderHint={text("Drag to reorder; Alt+Up/Down to move", "拖动排序；Alt+上下方向键移动")}
          name={project.name}
          parent={parent}
          path={project.path}
          machineId={underMachine || project.is_default ? undefined : project.machine_id}
          machineName={project.machine_name}
          collapsed={!expanded}
          onToggle={() => actions.toggle(key)}
          onNewSession={() => actions.newSession(id)}
          newSessionTitle={text("New session in this project", "在此项目新建对话")}
          count={rows.length + hidden + unloaded}
          running={running}
          attention={attention}
          state={state}
        />}
      </ProjectMenu>
      {/* Level-2 block: dense rows joined by the 1px vertical guide (see
          .convMarker in the module CSS). What it opens or folds moves with
          the rest of the list (moves.tsx). */}
      {expanded && rows.length > 0 ? (
        <div data-flip={`in:${key}`} data-flip-wipe="">
          {squares ? <ProjectSquares rows={rows} pending={pending} /> : <RowRun rows={rows} start={start} className={`${styles.projectKids} relative overflow-visible`} />}
        </div>
      ) : null}
      {/* Beside the chats, not among them: they are uncovered down to it. */}
      {expanded && rows.length > 0 && footer ? (
        <div
          data-project-more={key}
          data-flip={`more:${key}`}
          data-flip-wipe=""
          className={`${styles.more} flex items-center justify-between py-[4px] pl-[35px] pr-[8px] text-fs-xs text-text-muted`}
        >
          {remaining > 0 ? (
            <button
              type="button"
              onClick={() => actions.showMore(key, hidden === 0 && unloaded > 0)}
              className="text-left hover:text-text-primary transition-colors cursor-pointer"
            >
              {text(`Show ${remaining} more…`, `显示其余 ${remaining} 个…`)}
            </button>
          ) : <span />}
          {canFold ? (
            <button
              type="button"
              onClick={() => actions.showLess(key)}
              className="hover:text-text-primary transition-colors cursor-pointer"
            >
              {text("Show less", "收起")}
            </button>
          ) : null}
        </div>
      ) : null}
    </>
  );
}, (a, b) => (Object.keys(b) as (keyof ProjectBodyProps)[]).every((key) => key === "start" || a[key] === b[key]));

export interface ProjectGroupProps extends ProjectBodyProps {
  /** Px the box moved for a project being dragged. */
  offset: number;
  /** Px the carried box moved sideways, where projects stand in columns. */
  offsetX: number;
  /** In columns, the edge where the carried project would land. */
  dropSide?: "before" | "after";
  dragging: boolean;
  /** Set while a chat carried here would land in this project. */
  dropGrow: { top: number; bottom: number } | null;
  /** The list is laid out in columns: the project is a card. */
  wide: boolean;
  /** The card may go undrawn while it is out of view; `height` stands for it. */
  skip?: boolean;
}

/**
 * One project of the list: its header and chats. The box renders when its
 * place does; what is in it, only when that changed.
 */
const itemKey = (item: Pick<ProjectBodyProps, "project" | "groupKey">): string => item.groupKey ?? item.project.id;

const ProjectGroup = memo(function ProjectGroup({ offset, offsetX, dropSide, dragging, dropGrow, wide, skip: _skip, ...body }: ProjectGroupProps) {
  const key = itemKey(body);
  return (
    <div data-project-id={key} data-flip={`project:${key}`}
      // In a wide sidebar's columns each project is a card.
      // Do NOT apply `content-visibility: auto` / `contain: paint` here: it
      // creates a stacking context that traps `.card` (z-index: -1) above
      // `#convList`'s shared <HoverTrack /> (z-index: 0) and hard-clips
      // <ActivePill /> (z-index: 1) when switching sessions across cards.
      className={`${styles.projectGroup} relative flex flex-col gap-px`}
      style={{ zIndex: dragging ? 5 : undefined,
        transform: offset || offsetX || dragging ? `translate(${offsetX}px, ${offset}px)${dragging ? " scale(1.02)" : ""}` : undefined,
        // The drop frame (::after) reaches past the box to take in the gap the rows opened.
        ...(dropGrow ? { "--drop-grow-top": `${dropGrow.top}px`, "--drop-grow-bottom": `${dropGrow.bottom}px` } as React.CSSProperties : {}) }}
      data-dragging={dragging || undefined}
      data-drop-side={dropSide}
      data-drop-target={dropGrow ? true : undefined}
    >
      {wide ? <i aria-hidden="true" data-flip={`card:${key}`} data-flip-size="scale" className={styles.card} /> : null}
      <ProjectGroupBody {...body} />
    </div>
  );
});

/** How high a card is: its header (30px + 2*8px card pad = 46px), rows, footer and inset. */
const cardHeight = ({ rows, expanded, footer }: ProjectBodyProps): number =>
  46 + (expanded && rows.length ? rows.length * 31 + (footer ? 25 : 0) : 0);
/** About as many squares as stand side by side in a card, and the height of a line of them. */
const SQUARES_IN_LINE = 15;
const SQUARES_LINE_PX = 14;
/** What a card's column reckons with. */
const columnHeight = (item: ProjectGroupProps): number => 8 + (item.squares && item.expanded
  ? 46 + Math.ceil((item.rows.length + (item.pending ?? 0)) / SQUARES_IN_LINE) * SQUARES_LINE_PX + 10 + (item.footer ? 25 : 0)
  : cardHeight(item));

const heightOf = ({ rows, expanded, footer }: ProjectGroupProps, metrics: Metrics): number =>
  metrics.header + (expanded && rows.length ? rows.length * (metrics.row + GAP) + (footer ? metrics.footer + GAP : 0) : 0);

/** Where the projects of a run are: their order and what of each is open. */
const shapeOf = (items: readonly ProjectGroupProps[]): string =>
  items.map((item) => `${itemKey(item)}:${item.expanded ? item.rows.length : -1}:${item.footer ? 1 : 0}`).join(" ");

/** The card of the chats that are in no project here, among the projects' of its columns. */
const LOOSE_CHATS = "chats";

/** The projects of one section, of which those near the view are drawn (list-window.ts).
 *  `name` and `filter` say which section and what of it is shown; `chats`
 *  belong to no project here and stand before them: rows in a narrow list, in
 *  a wide one a card at the head of the first column. */
export function ProjectRun({ items, name, filter, chats }: {
  items: readonly ProjectGroupProps[]; name: string; filter: string; chats?: { rows: readonly ConvSummary[]; start: number };
}) {
  const { window: list, windowed, keep, view } = useContext(ListContext);
  const columns = useListColumns();
  const runShape = shapeOf(items);
  const [element, shown] = useRun(list, "data-project-id",
    () => items.filter((item, index) => item.start + index < INITIAL_ROWS).length,
    (run, metrics) => {
      // A drawn project is as high as it is now (one may be folding).
      const drawn = new Map(Array.from(run.children, (child) => [(child as HTMLElement).dataset.projectId, child]));
      const tops: number[] = [];
      let end = run.getBoundingClientRect().top;
      for (const item of items) {
        tops.push(end);
        end += (drawn.get(itemKey(item))?.getBoundingClientRect().height ?? heightOf(item, metrics)) + GAP;
      }
      tops.push(end);
      return (top, bottom) => {
        let from = 0;
        while (from < items.length && tops[from + 1] <= top) from += 1;
        let to = from;
        while (to < items.length && tops[to] < bottom) to += 1;
        return { from, to };
      };
    },
    runShape);
  const wideVirtual = columns > 0 && !windowed && items.length >= WIDE_VIRTUAL_MIN_PROJECTS;
  const wideBounds = useWideWindowBounds(
    wideVirtual,
    element,
    `${columns}:${items[0]?.squares ? "sq" : "st"}:${runShape}`,
  );
  const draw = (item: ProjectGroupProps) => <ProjectGroup key={itemKey(item)} {...item} />;
  const keepIds = new Set([shown.focused, ...keep.map((id) => view.groupOf(id))]);
  const isKeptItem = (item: ProjectGroupProps): boolean =>
    item.dragging || item.dropGrow !== null || item.dropSide !== undefined || keepIds.has(itemKey(item));
  const kept = () => items.flatMap((item, index) => (isKeptItem(item) ? [index] : []));
  const undrawnFor = (slice: readonly ProjectGroupProps[]): UndrawnProject[] => {
    const { header, row } = shown.metrics;
    return slice.map((item): UndrawnProject => ({
      id: itemKey(item),
      height: columnHeight(item) - 8,
      header,
      row,
      rows: item.expanded ? item.rows : [],
    }));
  };
  const loose = chats ? (
    <div key="chats" className={`${styles.projectGroup} ${styles.looseChats} relative`} data-flip="project:chats" data-loose-chats={items.length}>
      {columns ? <i aria-hidden="true" data-flip="card:pinned" data-flip-size="scale" className={styles.card} /> : null}
      <RowRun rows={chats.rows} start={chats.start} />
    </div>
  ) : null;
  if (columns && !windowed && items.length > 0 && items[0].squares) {
    // Compact squares cards have similar heights: lay them out in a strict
    // row-aligned CSS Grid so top edges stay level and columns never leave
    // single-column voids when switching from list view.
    const orderedIds = [...(chats ? [LOOSE_CHATS] : []), ...items.map(itemKey)];
    projectColumns().recordGrid(layoutName(name, columns, filter ? `${filter}&d=sq` : "d=sq"), columns, orderedIds);
    if (wideVirtual) {
      type GridCell = { kind: "loose"; height: number } | { kind: "project"; item: ProjectGroupProps; height: number };
      const cells: GridCell[] = [
        ...(chats ? [{ kind: "loose" as const, height: 16 + chats.rows.length * 31 }] : []),
        ...items.map((item) => ({ kind: "project" as const, item, height: columnHeight(item) - 8 })),
      ];
      const { from: fromRow, to: toRow, tops } = computeGridRowWindow(
        cells.map((cell) => cell.height),
        columns,
        wideBounds,
        8,
      );
      const rowCount = Math.ceil(cells.length / columns);
      const keptRows: number[] = [];
      for (let r = 0; r < rowCount; r += 1) {
        const start = r * columns;
        const end = Math.min(cells.length, start + columns);
        for (let i = start; i < end; i += 1) {
          const cell = cells[i];
          if (cell.kind === "loose" || isKeptItem(cell.item)) {
            keptRows.push(r);
            break;
          }
        }
      }
      return (
        <div
          ref={element}
          className="grid items-stretch gap-[8px]"
          style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` }}
          data-project-columns="grid"
        >
          {drawRun(
            rowCount,
            { from: fromRow, to: toRow },
            keptRows,
            (rowIndex) => {
              const start = rowIndex * columns;
              const end = Math.min(cells.length, start + columns);
              return cells.slice(start, end).map((cell) => (cell.kind === "loose" ? loose : draw(cell.item)));
            },
            (startRow, endRow) => {
              const firstCell = startRow * columns;
              const lastCell = Math.min(cells.length, endRow * columns);
              const skippedProjects = cells
                .slice(firstCell, lastCell)
                .filter((cell): cell is Extract<GridCell, { kind: "project" }> => cell.kind === "project")
                .map((cell) => cell.item);
              const projects = undrawnFor(skippedProjects);
              return (
                <div
                  key={`gbox:${startRow}`}
                  ref={(box) => standsFor(box, { projects })}
                  aria-hidden="true"
                  data-undrawn="projects"
                  data-count={lastCell - firstCell}
                  style={{ gridColumn: "1 / -1", height: Math.max(0, tops[endRow] - tops[startRow] - 8) }}
                />
              );
            },
          )}
        </div>
      );
    }
    return (
      <div
        ref={element}
        className="grid items-stretch gap-[8px]"
        style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` }}
        data-project-columns="grid"
      >
        {loose}
        {items.map(draw)}
      </div>
    );
  }
  if (columns && !windowed) {
    // Dragged wide in list mode, lay a section's projects out in balanced
    // masonry columns so tall and short projects pack cleanly without row voids.
    const byId = new Map(items.map((item) => [itemKey(item), item]));
    const stacks = projectColumns().arrange(layoutName(name, columns, filter), columns,
      [...(chats ? [{ id: LOOSE_CHATS, height: 16 + chats.rows.length * 31, column: 0 }] : []),
        ...items.map((item) => ({ id: itemKey(item), height: columnHeight(item) }))]);
    return (
      <div ref={element} className="flex items-start gap-[8px]" data-project-columns="stack">
        {stacks.map((ids, column) => {
          if (!wideVirtual) {
            return (
              <div key={column} className="flex min-w-0 flex-1 basis-0 flex-col">
                {ids.map((id) => (id === LOOSE_CHATS ? loose : draw(byId.get(id)!)))}
              </div>
            );
          }
          const heights = ids.map((id) =>
            id === LOOSE_CHATS ? 24 + (chats?.rows.length ?? 0) * 31 : columnHeight(byId.get(id)!));
          const { from, to, tops } = computeColumnWindow(heights, wideBounds);
          const keptInColumn = ids.flatMap((id, index) => {
            if (id === LOOSE_CHATS) return [index];
            const item = byId.get(id)!;
            return isKeptItem(item) ? [index] : [];
          });
          return (
            <div key={column} className="flex min-w-0 flex-1 basis-0 flex-col">
              {drawRun(
                ids.length,
                { from, to },
                keptInColumn,
                (index) => {
                  const id = ids[index];
                  return id === LOOSE_CHATS ? loose : draw(byId.get(id)!);
                },
                (a, b) => {
                  const skipped = ids
                    .slice(a, b)
                    .filter((id) => id !== LOOSE_CHATS)
                    .map((id) => byId.get(id)!);
                  const projects = undrawnFor(skipped);
                  return (
                    <div
                      key={`wbox:${column}:${a}`}
                      ref={(box) => standsFor(box, { projects })}
                      aria-hidden="true"
                      data-undrawn="projects"
                      data-count={b - a}
                      className="shrink-0"
                      style={{ height: Math.max(0, tops[b] - tops[a]) }}
                    />
                  );
                },
              )}
            </div>
          );
        })}
      </div>
    );
  }
  return (
    <>
    {loose}
    {/* A windowed run stays one column: its undrawn stretches are measured as a single stack. */}
    <div ref={element} className="flex flex-col gap-px">
      {windowed ? drawRun(items.length, shown, kept(), (index) => draw(items[index]), (from, to) => {
        const { header, row } = shown.metrics;
        const projects = items.slice(from, to).map((item): UndrawnProject => ({
          id: itemKey(item), height: heightOf(item, shown.metrics), header, row, rows: item.expanded ? item.rows : [],
        }));
        return (
          <div
            key={`box:${from}`}
            ref={(box) => standsFor(box, { projects })}
            aria-hidden="true"
            data-undrawn="projects"
            data-count={to - from}
            className="shrink-0"
            style={{ height: projects.reduce((total, project) => total + project.height + GAP, -GAP) }}
          />
        );
      }) : items.map(draw)}
    </div>
    </>
  );
}
