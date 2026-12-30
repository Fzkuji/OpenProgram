"use client";

/**
 * Chat-mode input row inside the composer wrapper.
 *
 * Stacks the markdown editor (a textarea-compatible facade,
 * see markdown-editor.tsx), and the @-mention file
 * popover into one cohesive block. Extracted from composer/index.tsx
 * so the main file stops growing every time a new chip kind or
 * caret-tracking handler lands on the textarea.
 *
 * Pure presentation — every piece of state (input, caret, paste store,
 * file menu) comes through props, owned by the composer.
 */
import { Badge } from "@/components/ui/badge";
import { Kbd } from "@/components/ui/kbd";
import { lazy, Suspense, useState } from "react";
import type React from "react";
import { vimModeLabel, type VimMode } from "@/lib/vim/vim";
import { useTranslation } from "@/lib/i18n";
import { useVimSetting } from "@/lib/vim/vim-setting";

import type { FileMatch } from "../attach/mention/file-menu";
import { useFileMention } from "../attach/mention/use-file-mention";
import { MarkdownEditor } from "./markdown-editor";
import styles from "./chat-input-row.module.css";

const LazyFileMenu = lazy(() =>
  import("../attach/mention/file-menu").then((mod) => ({ default: mod.FileMenu })),
);

interface ChatInputRowProps {
  /* ---- textarea ---------------------------------------------------- */
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
  input: string;
  setInput: (s: string) => void;
  onKeyDown: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  onPaste: (e: React.ClipboardEvent<HTMLTextAreaElement>) => void;
  onFocus: () => void;
  onBlur: () => void;
  setCaretPos: (n: number) => void;
  /** Placeholder hint (e.g. "type to steer the running task…" while busy). */
  placeholder: string;
  /** A suggested next message shown in the empty field; Tab takes it. */
  suggestion?: string | null;
  /** DOM id for the textarea. Defaults to the singleton
   *  "composer-chat-input"; a split-view pane passes a per-session id so
   *  two mounted composers don't collide on one id. */
  inputId?: string;
  autoFocus?: boolean;
  /** The chat whose draft this is; see MarkdownEditor's historyKey. */
  historyKey?: string;
  /** The slash menu is open (it takes Escape before Vim mode does). */
  slashMenuOpen?: boolean;

  /* ---- @-mention file popover -------------------------------------- */
  atToken: ReturnType<typeof useFileMention>["atToken"];
  fileMatches: FileMatch[];
  fileMenuIndex: number;
  setFileMenuIndex: (n: number | ((prev: number) => number)) => void;
  fileMenuLoading: boolean;
  fileMenuProblem: ReturnType<typeof useFileMention>["fileMenuProblem"];
  fileMenuNote?: ReturnType<typeof useFileMention>["fileMenuNote"];
  fileMenuPos: { left: number; top: number; bottom?: number } | null;
  pickFile: (item: FileMatch) => void;
}

export function ChatInputRow({
  textareaRef,
  input,
  setInput,
  onKeyDown,
  onPaste,
  onFocus,
  onBlur,
  setCaretPos,
  placeholder,
  suggestion,
  inputId = "composer-chat-input",
  autoFocus,
  historyKey,
  slashMenuOpen = false,
  atToken,
  fileMatches,
  fileMenuIndex,
  setFileMenuIndex,
  fileMenuLoading,
  fileMenuProblem,
  fileMenuNote,
  fileMenuPos,
  pickFile,
}: ChatInputRowProps) {
  const { text } = useTranslation();
  const vim = useVimSetting();
  const [vimMode, setVimMode] = useState<VimMode>("insert");
  return (
    <>
      <div key="top-half" className={styles.inputTopRow} data-composer-text-row>
        <div className={styles.inputField} data-composer-text>
          {input.length === 0 && (suggestion ? (
            <span className={`${styles.chatPlaceholder} ${styles.chatSuggestion}`} aria-hidden="true">
              <span className={styles.chatSuggestionText}>{suggestion}</span>
              <Kbd>Tab</Kbd>
            </span>
          ) : (
            <span className={styles.chatPlaceholder} aria-hidden="true">
              {placeholder}
            </span>
          ))}
          <MarkdownEditor
            textareaRef={textareaRef}
            id={inputId}
            autoFocus={autoFocus}
            historyKey={historyKey}
            ariaLabel={suggestion ? text(`Suggested: ${suggestion}. Press Tab to use it.`, `建议：${suggestion}。按 Tab 采用。`) : placeholder}
            className={styles.chatInput}
            value={input}
            onChange={(next, caret) => {
              setInput(next);
              setCaretPos(caret);
            }}
            onCaret={setCaretPos}
            onKeyDown={onKeyDown}
            onPaste={onPaste}
            // File drops are caught at the window level (see
            // useComposerAttachments), so the editor needs no drop handler.
            onFocus={onFocus}
            onBlur={onBlur}
            vim={vim}
            vimEscapeTaken={() => slashMenuOpen
              || (atToken != null && (fileMenuLoading || fileMatches.length > 0 || fileMenuPos != null))}
            onVimMode={setVimMode}
          />
        </div>
        {/* Vim mode's only mark: which mode the input is in. */}
        {vim ? (
          <Badge
            variant={vimMode === "normal" ? "accent" : "secondary"}
            className={styles.vimMode}
            data-vim-mode={vimMode}
          >
            {vimModeLabel(vimMode)}
          </Badge>
        ) : null}
        {atToken && fileMenuPos ? (
          <Suspense fallback={null}>
            <LazyFileMenu
              items={fileMatches}
              selectedIndex={fileMenuIndex}
              position={fileMenuPos}
              onHover={setFileMenuIndex}
              onPick={pickFile}
              loading={fileMenuLoading}
              query={atToken.partial}
              problem={fileMenuProblem}
              note={fileMenuNote}
            />
          </Suspense>
        ) : null}
      </div>
    </>
  );
}
