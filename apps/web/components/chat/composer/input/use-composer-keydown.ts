"use client";

/**
 * Composer textarea key handling, in strict precedence order:
 *
 *   IME composing  → never hijacked (a Chinese/Japanese/Korean candidate
 *                    confirmation is not a send)
 *   @file mention  → its arrows / Enter / Tab / Esc steer the file menu
 *   ↑ / ↓ recall   → fish-shell history, only when the slash menu isn't
 *                    holding the arrows
 *   slash menu     → arrows move the highlight, Enter picks, Esc closes
 *   Esc            → stops the running turn, whatever the draft holds
 *                    (Claude Code / Codex); the draft is kept
 *   Enter          → submit; during a run Enter adds the message to the
 *                    current turn (steer) and ⌘/Ctrl+Enter queues it for
 *                    the next turn
 *
 * Esc, Enter, ⌘/Ctrl+Enter, the newline keys and ↑ / ↓ are the defaults of
 * app.interrupt, input.submit, input.queue, input.newline and
 * input.historyPrev / Next in the shortcut table (lib/keybindings); the
 * menus' own keys are fixed.
 */
import React from "react";

import { eventFires } from "../../../../lib/keybindings/registry.ts";

import type { SlashCommand } from "../slash/slash-commands";
import type { useFileMention } from "../attach/mention/use-file-mention";
import type { useHistoryRecall } from "./use-history-recall";
import type { useSlashMenu } from "../slash/use-slash-menu";
import type { RunningSendMode } from "../submit/use-chat-submit";

export interface ComposerKeyDownOptions {
  input: string;
  setInput(next: string): void;
  fileMention: ReturnType<typeof useFileMention>;
  historyRecall: ReturnType<typeof useHistoryRecall>;
  slash: ReturnType<typeof useSlashMenu>;
  selectSlashCommand(cmd: SlashCommand): void;
  submit(mode?: RunningSendMode): void | Promise<void>;
  /** A turn is running and can be stopped from here. */
  canStop?: boolean;
  stop?(): void;
}

export function useComposerKeyDown({
  input,
  setInput,
  fileMention,
  historyRecall,
  slash,
  selectSlashCommand,
  submit,
  canStop = false,
  stop,
}: ComposerKeyDownOptions) {
  const {
    atToken,
    fileMatches,
    fileMenuIndex,
    fileMenuLoading,
    fileMenuPos,
    setFileMenuIndex,
    pickFile,
    closeMenu: closeFileMenu,
  } = fileMention;
  const { historyIndex, setHistoryIndex, recallPrevious, recallNext } =
    historyRecall;

  return function onKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    // Don't hijack Enter while an IME is composing — the user is
    // confirming a Chinese / Japanese / Korean candidate, not
    // sending. ``isComposing`` is set during the IME session;
    // Chromium also reports keyCode 229 for the same window.
    // Reading off ``nativeEvent`` because React's synthetic event
    // type doesn't include the flag yet.
    const native = e.nativeEvent as KeyboardEvent;
    if (native.isComposing || native.keyCode === 229) {
      return;
    }
    // @file mention menu takes precedence — its arrows / enter / esc /
    // tab steer the menu, never fall through to history-recall or
    // the slash menu.
    if (atToken && e.key === "Escape"
        && (fileMenuLoading || fileMatches.length > 0 || fileMenuPos)) {
      e.preventDefault();
      closeFileMenu();
      return;
    }
    if (atToken && fileMenuLoading) {
      if ((e.key === "Enter" && !e.shiftKey) || e.key === "Tab") {
        e.preventDefault();
        return;
      }
    }
    if (atToken && fileMatches.length > 0) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setFileMenuIndex((i) => Math.min(fileMatches.length - 1, i + 1));
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setFileMenuIndex((i) => Math.max(0, i - 1));
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        const picked = fileMatches[fileMenuIndex] ?? fileMatches[0];
        if (picked) pickFile(picked);
        return;
      }
    }
    // Fish-shell-style history recall. Mirrors the TUI's PromptInput
    // logic (cli/src/components/PromptInput/PromptInput.tsx). Only fires
    // when the slash menu isn't holding the arrows and the caret is on
    // the first / last visual line of the textarea, so multi-line
    // editing still works naturally. A menu that is fading out (`closing`)
    // no longer holds the arrows: Up right after a space or a pick recalls.
    const menuHoldsArrows = slash.visible && !slash.closing;
    if (!menuHoldsArrows && eventFires("input.historyPrev", e)) {
      if (recallPrevious(e, input, setInput)) return;
    }
    if (!menuHoldsArrows && historyIndex >= 0 && eventFires("input.historyNext", e)
        && e.currentTarget.selectionStart === e.currentTarget.selectionEnd) {
      e.preventDefault();
      recallNext(setInput);
      return;
    }
    // Any typing (non-arrow key) drops out of history-recall mode so
    // editing a recalled entry doesn't re-snap when the user hits ↑
    // again.
    if (historyIndex >= 0 && e.key.length === 1) {
      setHistoryIndex(-1);
    }
    // While the slash menu is open it captures the arrow keys (move the
    // highlight), Enter (pick the highlighted command) and Escape.
    // `closing` is the 380ms fade-out: visible stays true so the list
    // can animate, but Enter must fall through to submit → runCommand.
    if (menuHoldsArrows) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        slash.move(1);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        slash.move(-1);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        slash.close();
        return;
      }
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        // activeIndex starts at -1 (no kbd nav yet); a fully typed name
        // runs that command, otherwise the first match, so ``/sp<Enter>``
        // runs ``/spawn`` without the user having to press ArrowDown first.
        // A bare ``/`` names nothing yet: Enter there picks nothing, or
        // opening the menu and pressing Enter would run whichever command
        // is listed first (``/compact``, which rewrites the history).
        const typed = input.trim().toLowerCase();
        if (slash.activeIndex < 0 && typed === "/") return;
        const cmd = slash.activeIndex >= 0
          ? slash.matches[slash.activeIndex]
          : slash.matches.find((c) => c.name.toLowerCase() === typed)
            // The command meant can be among those still being read.
            ?? (slash.loading ? undefined : slash.matches[0]);
        if (cmd) selectSlashCommand(cmd);
        return;
      }
    }
    if (canStop && stop && eventFires("app.interrupt", e)) {
      e.preventDefault();
      e.stopPropagation();
      stop();
      return;
    }
    if (eventFires("input.queue", e)) {
      e.preventDefault();
      void submit("queue");
      return;
    }
    if (eventFires("input.submit", e)) {
      e.preventDefault();
      void submit("steer");
      return;
    }
    // The editor makes Enter and Shift+Enter new lines itself; any other
    // newline key is inserted here.
    if (eventFires("input.newline", e) && !(e.key === "Enter" && !e.altKey && !e.ctrlKey && !e.metaKey)) {
      e.preventDefault();
      (e.currentTarget as unknown as { insertNewline?(): void }).insertNewline?.();
    }
  };
}
