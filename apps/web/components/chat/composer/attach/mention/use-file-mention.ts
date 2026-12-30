/**
 * `@` mention state + behavior for the composer: files/folders, open web tabs,
 * running apps, and rich context mentions (`@symbol:`, `@diff`/`@staged`/`@git:`,
 * `@agent:`).
 *
 * Owns: the parsed `@` token under the caret, the debounced lookup query
 * result, the keyboard-driven highlight index, the popover position, and the
 * picker that inserts the chosen mention back into the draft.
 *
 * Pulled out of composer/index.tsx so the main file isn't carrying
 * six pieces of state + two effects that only matter to one feature.
 * The composer wires the returned handlers into ``onKeyDown`` and
 * passes ``items / position / selectedIndex / onPick`` straight to
 * ``<FileMenu />``.
 */
"use client";

import React, { useCallback, useEffect, useLayoutEffect, useState } from "react";

import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import type { SearchProblem } from "@/lib/files/search-problem";
import { findAtToken, mentionScopeParams, type MentionScope } from "./at-mention";
import type { FileMatch, MentionNote } from "./file-menu";
import {
  isPrefixMention,
  matchApps,
  matchContextShortcuts,
  matchTabs,
  matchWindows,
  mentionInsert,
  parseMentionMode,
  type FileMention,
  type MentionSources,
} from "./mention-sources";

/** Debounce delay (ms) before firing search endpoints after the
 *  partial token changes. 100 ms keeps typing-driven flicker low. */
const SEARCH_DEBOUNCE_MS = 100;
const SEARCH_LIMIT = 12;

interface UseFileMentionArgs {
  input: string;
  setInput: (s: string) => void;
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
  /** Open tabs and running apps listed above the files. */
  sources?: MentionSources;
  /** The chat whose working directory files/symbols/git are searched in. */
  scope?: MentionScope | null;
}

export interface UseFileMentionResult {
  /** Token under the caret, or null when not in an @ context. */
  atToken: ReturnType<typeof findAtToken>;
  /** Current caret index in the textarea — kept in sync by the
   *  composer's keyup/click handlers. */
  caretPos: number;
  setCaretPos: (n: number) => void;
  /** Latest matches from the active mention lookup. Empty when no
   *  query is active. */
  fileMatches: FileMatch[];
  /** Index of the keyboard-highlighted item in ``fileMatches``. */
  fileMenuIndex: number;
  setFileMenuIndex: (n: number | ((prev: number) => number)) => void;
  /** True while a debounced fetch is in flight. */
  fileMenuLoading: boolean;
  /** Why the matches are not from all files, or why there are none. */
  fileMenuProblem: SearchProblem | null;
  /** Category-specific status note (e.g. cold symbol index warming, non-git dir). */
  fileMenuNote: MentionNote | null;
  /** Where to render the popover (anchored to the textarea), or null
   *  when not shown. */
  fileMenuPos: { left: number; top: number; bottom?: number } | null;
  /** Pick a match — replaces the `@partial` slice with the inserted mention. */
  pickFile: (item: FileMatch) => void;
  /** Programmatically close the menu (Escape, blur, etc.). */
  closeMenu: () => void;
}

interface MentionSearchResult {
  key: string;
  matches: FileMatch[];
  loading: boolean;
  problem?: SearchProblem | null;
  note?: MentionNote | null;
}

export function useFileMention({
  input,
  setInput,
  textareaRef,
  sources,
  scope,
}: UseFileMentionArgs): UseFileMentionResult {
  const [caretPos, setCaretPos] = useState(0);
  /** The @ being typed, numbered so each new one is told apart. */
  const mention = React.useRef({ start: -1, n: 0 });
  const atToken = React.useMemo(
    () => findAtToken(input, caretPos),
    [input, caretPos],
  );
  const tokenKey = atToken ? JSON.stringify([atToken.start, atToken.partial]) : null;
  const [dismissedKey, setDismissedKey] = useState<string | null>(null);
  const activeToken = tokenKey !== null && tokenKey !== dismissedKey;
  const [result, setResult] = useState<MentionSearchResult | null>(null);
  const fileMatches = activeToken && result?.key === tokenKey ? result.matches : [];
  const fileMenuProblem = activeToken && result?.key === tokenKey ? result.problem ?? null : null;
  const fileMenuNote = activeToken && result?.key === tokenKey ? result.note ?? null : null;
  const fileMenuLoading = activeToken && (result?.key !== tokenKey || result.loading);
  const [fileMenuIndex, setFileMenuIndex] = useState(0);
  const [fileMenuPos, setFileMenuPos] =
    useState<{ left: number; top: number; bottom?: number } | null>(null);

  // Debounced fetch. Each token change starts a fresh timer; the
  // cleanup cancels the prior one so a fast typer doesn't run N
  // overlapping requests. ``cancelled`` is a per-effect closure flag
  // so a late response from a stale token can't clobber a newer one.
  const searchToken = useEffectEvent(() => {
    if (dismissedKey !== null && dismissedKey !== tokenKey) setDismissedKey(null);
    if (!atToken) {
      mention.current.start = -1;
      setDismissedKey(null);
      setFileMenuPos(null);
      return;
    }
    // A new @ (not the same one typed further) reads the running apps again.
    if (atToken.start !== mention.current.start) mention.current = { start: atToken.start, n: mention.current.n + 1 };
    const appsFor = String(mention.current.n);
    if (!activeToken || tokenKey === null) return;
    setResult({ key: tokenKey, matches: [], loading: true });
    let cancelled = false;
    let problem: SearchProblem | null = null;
    let note: MentionNote | null = null;
    const parsed = parseMentionMode(atToken.partial);
    const t = setTimeout(async () => {
      let matches: FileMatch[] = [];
      if (parsed.mode !== "default") {
        try {
          const { fetchRichMentions } = await import("./rich-mention-fetch");
          const fetched = await fetchRichMentions(parsed.mode, parsed.query, scope, SEARCH_LIMIT);
          matches = fetched.matches;
          note = fetched.note;
        } catch {
          problem = { code: "FAILED" };
        }
      } else {
        const searchFiles = async (): Promise<FileMention[]> => {
          try {
            const q = mentionScopeParams(scope, new URLSearchParams({
              q: atToken.partial,
              limit: String(SEARCH_LIMIT),
            }));
            const r = await fetch(`/api/file-search?${q.toString()}`);
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const data = (await r.json()) as { matches: FileMention[]; incomplete?: string; detail?: string };
            if (data.incomplete) problem = { code: data.incomplete, detail: data.detail };
            return data.matches || [];
          } catch {
            problem = { code: "FAILED" };
            return [];
          }
        };
        const [files, apps, pages] = await Promise.all([
          searchFiles(),
          sources ? sources.apps(appsFor).catch(() => []) : Promise.resolve([]),
          sources ? sources.pages().catch(() => []) : Promise.resolve([]),
        ]);
        if (cancelled) return;
        matches = [
          ...matchTabs(pages, atToken.partial),
          ...matchWindows(sources?.tabs() ?? [], atToken.partial),
          ...matchApps(apps, atToken.partial),
          ...matchContextShortcuts(atToken.partial),
          ...files,
        ];
      }
      if (cancelled) return;
      setResult({ key: tokenKey, matches, loading: false, problem, note });
      setFileMenuIndex(0);
    }, SEARCH_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      clearTimeout(t);
    };
  });
  useEffect(() => searchToken(), [tokenKey, activeToken]);

  // Open the popover upward from the field, starting at the "@" when the
  // field can report caret coordinates (the markdown editor can).
  useLayoutEffect(() => {
    if (!atToken || !activeToken) { setFileMenuPos(null); return; }
    const place = () => {
      const ta = textareaRef.current as (HTMLTextAreaElement & {
        coordsAt?: (pos: number) => { left: number; top: number } | null;
      }) | null;
      if (!ta) return;
      const rect = ta.getBoundingClientRect();
      const at = ta.coordsAt?.(atToken.start);
      const minW = Math.min(260, Math.max(160, window.innerWidth - 16));
      setFileMenuPos({
        left: Math.max(8, Math.min(at?.left ?? rect.left + 8, window.innerWidth - minW - 8)),
        top: 0,
        bottom: Math.max(8, window.innerHeight - rect.top + 6),
      });
    };
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, [atToken, activeToken, fileMatches.length, textareaRef]);

  const pickFile = useCallback(
    (item: FileMatch) => {
      if (!atToken || !activeToken || result?.key !== tokenKey || result.loading) return;
      const insert = mentionInsert(item);
      const next =
        input.slice(0, atToken.start)
        + insert
        + input.slice(caretPos);
      setInput(next);
      const newCaret = atToken.start + insert.length;
      const keepOpen = isPrefixMention(item);
      if (keepOpen) {
        setCaretPos(newCaret);
      }
      requestAnimationFrame(() => {
        const ta = textareaRef.current;
        if (!ta) return;
        ta.setSelectionRange?.(newCaret, newCaret);
        setCaretPos(newCaret);
      });
      if (!keepOpen) {
        setDismissedKey(tokenKey);
        setFileMenuPos(null);
      }
    },
    [atToken, activeToken, result, tokenKey, caretPos, input, setInput, textareaRef],
  );

  const closeMenu = useCallback(() => {
    setDismissedKey(tokenKey);
    setFileMenuPos(null);
  }, [tokenKey]);

  return {
    atToken,
    caretPos,
    setCaretPos,
    fileMatches,
    fileMenuIndex,
    setFileMenuIndex,
    fileMenuLoading,
    fileMenuProblem,
    fileMenuNote,
    fileMenuPos,
    pickFile,
    closeMenu,
  };
}
