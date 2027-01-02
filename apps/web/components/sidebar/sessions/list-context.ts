"use client";

import { createContext, useContext } from "react";
import type { ConversationView } from "@/lib/session-store/conversation-views";
import type { ConvSummary } from "@/lib/session-store/types";
import type { ChatSelection } from "@/lib/sidebar/chat-selection";
import type { ChatRowProps } from "./use-chat-drag";
import type { ListWindow } from "./list-window";

/** What a row can do. The same functions for as long as the list is
 *  mounted; each acts on what is current when it runs. */
export interface RowActions {
  click: (id: string, event?: React.MouseEvent<HTMLElement>) => void;
  openInNewTab: (id: string) => void;
  rename: (id: string, title: string) => void;
  autoRename: (id: string) => void;
  togglePin: (id: string) => void;
  toggleArchive: (id: string) => void;
  moveToGroup: (id: string, group: string) => void;
  moveToProject: (id: string, projectId: string) => void;
  copyLink: (id: string) => void;
  remove: (id: string) => void;
  /** The same on every selected chat. */
  moveSelectionToProject: (projectId: string) => void;
  moveSelectionToGroup: (group: string) => void;
  archiveSelection: () => void;
  removeSelection: () => void;
  clearSelection: () => void;
}

/** A project a chat can be moved to, as the move menus list it. */
export interface MoveTarget {
  id: string;
  name: string;
  /** The parent folder that tells it from its like on the same computer. */
  parent?: string;
  is_default?: boolean;
  machine_id?: string;
  machine_name?: string;
}

/** Windowing slice read only by `RowRun` and `ProjectRun`. Kept separate from
 *  `ListContext` so flipping `windowed` across the 400px breakpoint never
 *  invalidates every mounted `<SessionRow>` or `<ProjectSquares>`. */
export interface ListWindowState {
  view: ConversationView;
  window: ListWindow;
  /** Only the rows near the view are drawn (list-window.ts). */
  windowed: boolean;
  /** Conversations drawn wherever they are. */
  keep: readonly string[];
}

/** What the list's rows read beside their own conversation. A change here
 *  reaches the rows that are drawn; a change of a conversation goes to its
 *  row alone, through the run it is in. */
export interface ListState {
  view?: ConversationView;
  window?: ListWindow;
  /** Only the rows near the view are drawn (list-window.ts). */
  windowed?: boolean;
  /** Conversations drawn wherever they are. */
  keep?: readonly string[];
  currentId: string | null;
  selection: ChatSelection;
  running: ReadonlySet<string>;
  /** The names of the user's groups, for a row's menu. */
  groups: readonly string[];
  /** Where chats can be moved; none with a single project. */
  projects?: readonly MoveTarget[];
  projectOf: (row: ConvSummary) => MoveTarget | undefined;
  /** The computer whose OpenProgram keeps a chat, "" for this one. */
  keeperOf: (id: string) => string;
  /** Set where rows are dragged between projects. */
  dragProps?: (id: string, projectId: string) => ChatRowProps;
  /** By state the rows have a second line and a time (epoch seconds: now). */
  activityAt: number | null;
  /** A row names the other computer its chat is on: the list is not by project,
   *  where the project's place already says it. */
  rowMachines: boolean;
  actions: RowActions;
}

export const ListContext = createContext<ListState>(null as unknown as ListState);
export const ListWindowContext = createContext<ListWindowState | null>(null);

/** Read the windowing slice, falling back to legacy combined `ListContext`
 *  providers (e.g. isolated component tests). */
export function useListWindowState(): ListWindowState {
  const win = useContext(ListWindowContext);
  const list = useContext(ListContext);
  return win ?? (list as ListWindowState);
}
