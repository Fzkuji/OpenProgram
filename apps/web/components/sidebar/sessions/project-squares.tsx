"use client";

import { memo, useContext, type ContextType, type KeyboardEvent, type MouseEvent } from "react";
import { useTranslation } from "@/lib/i18n";
import type { ConvSummary } from "@/lib/session-store/types";
import styles from "../sidebar.module.css";
import { activityState } from "./activity";
import { labelFor, type LegacyConv } from "./helpers";
import { ListContext } from "./list-context";

/** The most squares a card draws before "Show more". */
export const SQUARES_PREVIEW = 240;

const idOf = (target: EventTarget) => (target as Element).closest<HTMLElement>("[data-square]")?.dataset.square;

/** A project's chats as one small square each, coloured by state: the whole
 *  project at a glance. One set of handlers for all of them, and one tab
 *  stop; the arrow keys move between the squares. */
export function ProjectSquares({ rows, pending }: {
  rows: readonly ConvSummary[];
  /** Chats on their way: each has its place, so the card does not grow as they come. */
  pending: number;
}) {
  const { currentId, running, actions } = useContext(ListContext);
  // Only what is in this project: opening a chat, or a run that starts, draws
  // the squares of the projects it concerns and of no other.
  const current = rows.some((row) => row.id === currentId) ? currentId : null;
  const runs = rows.filter((row) => running.has(row.id)).map((row) => row.id).join("\n");
  return <Squares rows={rows} pending={pending} current={current} runs={runs} actions={actions} />;
}

const Squares = memo(function Squares({ rows, pending, current, runs, actions }: {
  rows: readonly ConvSummary[];
  pending: number;
  current: string | null;
  /** The ids of those that run, a line each. */
  runs: string;
  actions: ContextType<typeof ListContext>["actions"];
}) {
  const { t, text } = useTranslation();
  const running = new Set(runs.split("\n"));
  const words = {
    needs_input: t("sidebar.needs_input"), working: t("sidebar.running"), failed: t("sidebar.failed"), unread: t("sidebar.unread"),
  };
  const open = (event: MouseEvent<HTMLElement>) => {
    const id = idOf(event.target);
    if (id) actions.click(id, event);
  };
  const move = (event: KeyboardEvent<HTMLElement>) => {
    if (!["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    const currentButton = (event.target as Element).closest<HTMLButtonElement>("button[data-square]");
    if (!currentButton) return;
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button[data-square]"));
    const idx = buttons.indexOf(currentButton);
    if (idx < 0) return;
    let targetIdx = idx;
    if (event.key === "ArrowRight") targetIdx = Math.min(buttons.length - 1, idx + 1);
    else if (event.key === "ArrowLeft") targetIdx = Math.max(0, idx - 1);
    else if (event.key === "Home") targetIdx = 0;
    else if (event.key === "End") targetIdx = buttons.length - 1;
    else {
      const firstTop = buttons[0]?.getBoundingClientRect().top ?? 0;
      let cols = 1;
      for (let i = 1; i < buttons.length; i += 1) {
        if (Math.abs(buttons[i].getBoundingClientRect().top - firstTop) <= 2) cols += 1;
        else break;
      }
      targetIdx = event.key === "ArrowDown"
        ? Math.min(buttons.length - 1, idx + cols)
        : Math.max(0, idx - cols);
    }
    if (targetIdx === idx) return;
    event.preventDefault();
    buttons[targetIdx]?.focus();
  };
  return (
    <div role="group" aria-label={text("Chats by state", "按状态显示的会话")}
      className={`${styles.squares} grid grid-cols-[repeat(auto-fill,11px)] justify-between gap-[3px] px-[8px] pt-[4px] pb-[8px]`}
      onClick={open} onKeyDown={move}
      onAuxClick={(event) => {
        const id = event.button === 1 ? idOf(event.target) : undefined;
        if (id) actions.openInNewTab(id);
      }}>
      {rows.map((row, index) => {
        const state = activityState(row as LegacyConv, running.has(row.id));
        const name = labelFor(row as LegacyConv, t("sidebar.untitled"));
        return (
          <button
            key={row.id}
            type="button"
            data-square={row.id}
            data-state={state ?? undefined}
            aria-label={state ? `${name}, ${words[state]}` : name}
            aria-current={row.id === current ? "true" : undefined}
            tabIndex={index ? -1 : 0}
            data-flip={`chat:${row.id}`}
          >{row.id === current ? <i aria-hidden="true" className={styles.ring} data-flip="current" data-flip-size="" data-flip-carry="" /> : null}</button>
        );
      })}
      {Array.from({ length: pending }, (_, index) => <i key={`pending:${index}`} aria-hidden="true" className={styles.pendingSquare} />)}
    </div>
  );
});
