"use client";

import { memo, useContext } from "react";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { useTranslation } from "@/lib/i18n";
import type { ConversationGroup, ConversationView } from "@/lib/session-store/conversation-views";
import type { ConvSummary } from "@/lib/session-store/types";
import type { EditableProject } from "../projects/project-editor";
import { ProjectMenu } from "../projects/project-menu";
import styles from "../sidebar.module.css";
import { ProjectGroupHeader } from "./project-group-header";
import { ListContext } from "./list-context";
import { drawRun, GAP, INITIAL_ROWS, useRun, type Metrics } from "./list-window";
import { RowRun } from "./row-run";
import { standsFor, type UndrawnProject } from "./undrawn";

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
  session_count: number;
  unarchived_session_count?: number;
  session_ids?: string[];
  custom_name?: boolean;
  status?: string;
}

/** What a project's header and footer can do; the same functions for as
 *  long as the list is mounted. */
export interface ProjectActions {
  toggle: (projectId: string) => void;
  open: (projectId: string) => void;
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
 *  are pinned, running, waiting or unread, and the open one. */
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
  rows: readonly ConvSummary[];
  /** Rows of the list above this project's. */
  start: number;
  expanded: boolean;
  /** Chats of the project that `rows` leaves out: here, and on the server. */
  hidden: number;
  unloaded: number;
  /** "Show less" folds the list back to its first rows. */
  canFold: boolean;
  /** The project's list ends in a footer: "Show more", "Show less". */
  footer: boolean;
  /** How far the header moved aside for a carried chat. */
  headerOffset: number;
  actions: ProjectActions;
}

const ProjectGroupBody = memo(function ProjectGroupBody({
  project, rows, start, expanded, hidden, unloaded, canFold, footer, headerOffset, actions,
}: ProjectBodyProps) {
  const { text } = useTranslation();
  const reducedMotion = useReducedMotion();
  const { id } = project;
  const header = actions.headerProps(id);
  const remaining = hidden + unloaded;
  return (
    <>
      <ProjectMenu project={project}
        onOpen={() => actions.open(id)}
        onNewSession={() => actions.newSession(id)}
        onSaved={actions.saved}>
        {(menuTrigger, menuOpen) => <ProjectGroupHeader
          menuTrigger={menuTrigger}
          menuOpen={menuOpen}
          icon={project.icon}
          logoUrl={project.logo_url}
          dragProps={headerOffset
            ? { ...header, style: { ...header.style, transform: `translateY(${headerOffset}px)` } } : header}
          onMove={(direction) => actions.move(id, direction)}
          reorderHint={text("Drag to reorder; Alt+Up/Down to move", "拖动排序；Alt+上下方向键移动")}
          name={project.name}
          path={project.path}
          machineId={project.is_default ? undefined : project.machine_id}
          collapsed={!expanded}
          onToggle={() => actions.toggle(id)}
          onNewSession={() => actions.newSession(id)}
          newSessionTitle={text("New session in this project", "在此项目新建会话")}
        />}
      </ProjectMenu>
      <AnimatePresence initial={false}>
        {expanded && rows.length > 0 ? (
          // Level-2 block: dense rows joined by the 1px vertical
          // guide (see .convMarker in the module CSS).
          // Expands / collapses by height; clipped only while
          // moving, since the guide pokes 4px above the block.
          <motion.div
            key="kids"
            initial={{ height: 0, opacity: 0, overflow: "hidden" }}
            animate={{ height: "auto", opacity: 1, transitionEnd: { overflow: "visible" } }}
            exit={{ height: 0, opacity: 0, overflow: "hidden" }}
            transition={reducedMotion
              ? { duration: 0 }
              : { height: { duration: 0.24, ease: [0.2, 0.7, 0.2, 1] }, opacity: { duration: 0.16 } }}
          >
            <RowRun rows={rows} start={start} className={styles.projectKids} hasMore={footer}>
              {footer ? (
                <div
                  data-project-more={id}
                  className="flex items-center justify-between pl-[36px] pr-[8px] py-[4px] text-fs-xs text-text-muted"
                >
                  {remaining > 0 ? (
                    <button
                      type="button"
                      onClick={() => actions.showMore(id, hidden === 0 && unloaded > 0)}
                      className="text-left hover:text-text-primary transition-colors cursor-pointer"
                    >
                      {text(`Show ${remaining} more…`, `显示其余 ${remaining} 个…`)}
                    </button>
                  ) : <span />}
                  {canFold && rows.length + hidden > PROJECT_PREVIEW ? (
                    <button
                      type="button"
                      onClick={() => actions.showLess(id)}
                      className="hover:text-text-primary transition-colors cursor-pointer"
                    >
                      {text("Show less", "收起")}
                    </button>
                  ) : null}
                </div>
              ) : null}
            </RowRun>
          </motion.div>
        ) : null}
      </AnimatePresence>
    </>
  );
}, (a, b) => (Object.keys(b) as (keyof ProjectBodyProps)[]).every((key) => key === "start" || a[key] === b[key]));

export interface ProjectGroupProps extends ProjectBodyProps {
  /** What is above the box in the list. */
  place: string;
  /** Px the box moved for a project being dragged. */
  offset: number;
  dragging: boolean;
  /** Set while a chat carried here would land in this project. */
  dropGrow: { top: number; bottom: number } | null;
}

/**
 * One project of the list: its header and chats, in a box that slides to a
 * new place when the list around it changes. The box renders when its place
 * does; what is in it, only when that changed.
 */
const ProjectGroup = memo(function ProjectGroup({ place, offset, dragging, dropGrow, ...body }: ProjectGroupProps) {
  const reducedMotion = useReducedMotion();
  return (
    <motion.div layout="position" layoutDependency={place} data-project-id={body.project.id}
      className={`${styles.projectGroup} flex flex-col gap-px`}
      animate={{ y: offset, scale: dragging ? 1.02 : 1 }}
      transition={reducedMotion || dragging ? { duration: 0 } : { type: "spring", stiffness: 600, damping: 40 }}
      style={{ zIndex: dragging ? 5 : undefined,
        // The drop frame (::after) reaches past the box to take in the gap the rows opened.
        ...(dropGrow ? { "--drop-grow-top": `${dropGrow.top}px`, "--drop-grow-bottom": `${dropGrow.bottom}px` } as React.CSSProperties : {}) }}
      data-dragging={dragging || undefined}
      data-drop-target={dropGrow ? true : undefined}
    >
      <ProjectGroupBody {...body} />
    </motion.div>
  );
});

const heightOf = ({ rows, expanded, footer }: ProjectGroupProps, metrics: Metrics): number =>
  metrics.header + (expanded && rows.length ? rows.length * (metrics.row + GAP) + (footer ? metrics.footer + GAP : 0) : 0);

/** Where the projects of a run are: their order and what of each is open. */
const shapeOf = (items: readonly ProjectGroupProps[]): string =>
  items.map(({ project, rows, expanded, footer }) => `${project.id}:${expanded ? rows.length : -1}:${footer ? 1 : 0}`).join(" ");

/** The projects of one section, of which those near the view are drawn (list-window.ts). */
export function ProjectRun({ items }: { items: readonly ProjectGroupProps[] }) {
  const { window: list, windowed, keep, view } = useContext(ListContext);
  const [element, shown] = useRun(list, "data-project-id",
    () => items.filter((item, index) => item.start + index < INITIAL_ROWS).length,
    (run, metrics) => {
      // A drawn project is as high as it is now (one may be folding).
      const drawn = new Map(Array.from(run.children, (child) => [(child as HTMLElement).dataset.projectId, child]));
      const tops: number[] = [];
      let end = run.getBoundingClientRect().top;
      for (const item of items) {
        tops.push(end);
        end += (drawn.get(item.project.id)?.getBoundingClientRect().height ?? heightOf(item, metrics)) + GAP;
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
    shapeOf(items));
  const draw = (item: ProjectGroupProps) => <ProjectGroup key={item.project.id} {...item} />;
  const kept = () => {
    const ids = new Set([shown.focused, ...keep.map((id) => view.groupOf(id))]);
    return items.flatMap((item, index) => (item.dragging || ids.has(item.project.id) ? [index] : []));
  };
  return (
    <div ref={element} className="flex flex-col gap-px">
      {windowed ? drawRun(items.length, shown, kept(), (index) => draw(items[index]), (from, to) => {
        const { header, row } = shown.metrics;
        const projects = items.slice(from, to).map((item): UndrawnProject => ({
          id: item.project.id, height: heightOf(item, shown.metrics), header, row, rows: item.expanded ? item.rows : [],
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
  );
}
