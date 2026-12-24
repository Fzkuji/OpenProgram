/**
 * Routines on the web side: the saved ones as the Worker lists them
 * (`/api/routines`, routes/catalog/routines.py), what is done with them, and
 * the message that asks a conversation to save its work as one.
 *
 * A routine is a skill below `routines/`, so the notice that a skill changed
 * (`skills:changed`) is also theirs.
 */
import { create } from "zustand";

import { answered, isPermanent, readKept, retrySoon } from "@/lib/abilities/kept-read";
import { queueComposerPrompt } from "@/lib/chat/composer-inbox";
import { enqueueMessage, useSendQueue } from "@/lib/chat/send/send-queue";
import { translateText } from "@/lib/i18n";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { navigate } from "@/lib/nav/navigate";
import { useSessionStore } from "@/lib/session-store";
import { openNewChat, openSession } from "@/lib/tabs/navigation/open-session";

export interface RoutineInput {
  name: string;
  description: string;
  default: string;
}

export interface RoutineSchedule {
  task_id: string;
  cron: string;
  enabled: boolean;
  inputs: Record<string, string>;
  /** Inputs without a default that no scheduled run has a value for. */
  missing: string[];
  in_conversation: boolean;
  next: string | null;
}

export interface Routine {
  slug: string;
  name: string;
  title: string;
  description: string;
  inputs: RoutineInput[];
  step_count: number;
  path: string;
  schedule: RoutineSchedule | null;
  enabled: boolean;
}

export interface RoutineDetail extends Routine {
  steps: string[];
  checks: string[];
  corrections: string[];
  other: string;
  /** Lines of the file the form cannot show; it is changed as text then. */
  unread: string[];
  text: string;
  sha256: string;
  file: string;
  /** What in it looks like a key, a token or a password, by kind. */
  secrets: string[];
  /** The text before the last change is kept (`restoreRoutine`). */
  previous: boolean;
}

export type RoutineParts = Pick<RoutineDetail, "title" | "description" | "inputs" | "steps" | "checks" | "corrections">;

export interface RoutinePreview extends RoutineParts {
  other: string;
  text: string;
  /** Lines that belong to no part of a routine and are not saved. */
  unread: string[];
  /** How many characters nobody would have seen were taken out of the text. */
  hidden: number;
  /** A routine of this name is saved here already. */
  saved_already: boolean;
}

const KEY = "/api/routines";
const of = (slug: string, rest = "") => `${KEY}/${encodeURIComponent(slug)}${rest}`;

/** What went wrong in the language of the interface: the Worker says it in English and in Chinese (`error_zh`). */
export function problem(cause: unknown): Error {
  if (!(cause instanceof HttpError)) {
    return new Error(translateText("Could not reach the Worker. Nothing was changed.", "无法连接 Worker，没有做任何更改。"));
  }
  if (cause.status === 403) {
    cause.message = translateText("Only the owner of this computer can see and change its routines.", "只有这台电脑的所有者可以查看和修改 routine。");
    return cause;
  }
  try {
    const { error_zh: chinese } = JSON.parse(cause.body ?? "") as { error_zh?: unknown };
    if (typeof chinese === "string" && chinese) cause.message = translateText(cause.message, chinese);
  } catch { /* the message stays as it came */ }
  return cause;
}

const send = <T,>(method: string, url: string, body?: unknown) =>
  jsonFetch<T>(url, { method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) })
    .catch((cause: unknown) => { throw problem(cause); });

interface RoutinesState {
  routines: Routine[];
  /** The list has come from the Worker at least once. */
  ready: boolean;
  /** Why the Worker does not show them to this device; empty otherwise. */
  refused: string;
  /** What another part of the App asked the Routines tab to show; null once it does. */
  asked: { slug: string } | null;
  /** The recording of a task in the App's browser was asked for from elsewhere. */
  showOnce: boolean;
  fetch: () => Promise<void>;
  setAsked: (asked: RoutinesState["asked"]) => void;
  setShowOnce: (showOnce: boolean) => void;
}

export const useRoutines = create<RoutinesState>((set, get) => ({
  routines: [],
  ready: false,
  refused: "",
  asked: null,
  showOnce: false,
  // A failed read keeps the last list and is asked again shortly.
  fetch: async () => {
    try {
      const reply = await readKept(KEY, () => jsonFetch<{ routines?: Routine[] }>(KEY));
      answered(KEY);
      set({ routines: Array.isArray(reply.routines) ? reply.routines : [], ready: true, refused: "" });
    } catch (cause) {
      if (isPermanent(cause)) set({ refused: problem(cause).message });
      retrySoon(KEY, () => { void get().fetch(); }, cause);
    }
  },
  setAsked: (asked) => set({ asked }),
  setShowOnce: (showOnce) => set({ showOnce }),
}));

export const readRoutine = (slug: string) => send<RoutineDetail>("GET", of(slug));

async function changed<T>(work: Promise<T>): Promise<T> {
  const result = await work;
  void useRoutines.getState().fetch();
  return result;
}

export const changeRoutine = (slug: string, sha256: string, change: { routine: RoutineParts } | { text: string }) =>
  changed(send<RoutineDetail>("PUT", of(slug), { sha256, ...change }));
/** Bring back the text before the last change; again, and the change returns. */
export const restoreRoutine = (slug: string) => changed(send<RoutineDetail>("POST", of(slug, "/restore")));
export const deleteRoutine = (slug: string) => changed(send<unknown>("DELETE", of(slug)));
export const scheduleRoutine = (slug: string, plan: { cron: string; inputs: Record<string, string>; enabled: boolean }) =>
  changed(send<RoutineDetail>("PUT", of(slug, "/schedule"), plan));
export const unscheduleRoutine = (slug: string) => changed(send<RoutineDetail>("DELETE", of(slug, "/schedule")));
export const previewRoutine = (text: string, file: string) =>
  send<RoutinePreview>("POST", `${KEY}/import`, { text, file });
export const importRoutine = (text: string, options: { file: string; title?: string; replace?: boolean }) =>
  changed(send<RoutineDetail>("POST", `${KEY}/import`, { text, save: true, ...options }));
/** Where the file to share is downloaded from. */
export const routineFileUrl = (slug: string) => of(slug, "/file");

/** Run a routine in a new conversation. Throws what the Worker refuses it for. */
export async function runRoutine(slug: string, inputs: Record<string, string>): Promise<void> {
  const { message } = await send<{ message: string }>("POST", of(slug, "/run"), { inputs });
  const draft = openNewChat({ fresh: true });
  queueComposerPrompt(draft, { text: message, autoSend: true });
}

/** Ask a conversation to write its work down as a routine; during a run, once that has ended. */
export function saveAsRoutine(sessionId: string): void {
  const text = "/routine save";
  if (useSessionStore.getState().runningTasks[sessionId]) {
    enqueueMessage(sessionId, { text, thinking: "", webSearchEnabled: false, background: false });
    useSendQueue.getState().drain(sessionId);
  } else {
    queueComposerPrompt(sessionId, { text, autoSend: true });
  }
  openSession(sessionId);
}

/** Show the Routines tab of the Skills page, and in it one routine when `slug` names it. */
export function openRoutines(slug = ""): void {
  useRoutines.getState().setAsked({ slug });
  navigate("/skills");
}

/** Record a task in the App's browser, from anywhere in the App. */
export function showOnce(): void {
  useRoutines.getState().setShowOnce(true);
  openRoutines();
}
