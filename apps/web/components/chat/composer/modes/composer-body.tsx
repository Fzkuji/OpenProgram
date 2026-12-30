"use client";

/**
 * Input-area body per composer mode.
 *
 * Function forms use FunctionForm; ordinary chat uses ChatInputRow.
 * User decisions are rendered in the conversation output.
 *
 * The outgoing fn-form crossfade layer rides along here because it must be
 * a sibling rendered AFTER the live form (see the comment at its JSX).
 */
import React from "react";

import { FunctionForm } from "./fn-form/fn-form";
import { ChatInputRow } from "../input/chat-input-row";
import type { useFnFormState } from "./fn-form/use-fn-form-state";
import type { useFileMention } from "../attach/mention/use-file-mention";
import type { useSlashMenu } from "../slash/use-slash-menu";
import type { usePasteTokens } from "../paste/use-paste-tokens";
import styles from "../composer.module.css";

const noop = () => {};

type FnFormFn = React.ComponentProps<typeof FunctionForm>["fn"];

export interface ComposerBodyProps {
  bound: string | null;
  composerMode: string;
  fnFormFunction: FnFormFn | null;
  fnForm: ReturnType<typeof useFnFormState>;
  handleFnFormClose(): void;
  submitFnForm(): void;
  outgoingFn: FnFormFn | null;
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
  input: string;
  setInput(next: string): void;
  isRunning: boolean;
  runningPlaceholder: string;
  /** Placeholder while idle. */
  idlePlaceholder: string;
  /** The chat whose draft the input holds. */
  draftOwner?: string;
  /** Suggested next message, taken with Tab (use-next-prompt.ts). */
  suggestion?: string | null;
  onKeyDown: React.KeyboardEventHandler<HTMLTextAreaElement>;
  onPaste: ReturnType<typeof usePasteTokens>["onPaste"];
  slash: ReturnType<typeof useSlashMenu>;
  fileMention: ReturnType<typeof useFileMention>;
}

export function ComposerBody({
  bound,
  composerMode,
  fnFormFunction,
  fnForm,
  handleFnFormClose,
  submitFnForm,
  outgoingFn,
  textareaRef,
  input,
  setInput,
  isRunning,
  runningPlaceholder,
  idlePlaceholder,
  draftOwner,
  suggestion,
  onKeyDown,
  onPaste,
  slash,
  fileMention,
}: ComposerBodyProps) {
  return (
    <>
        {composerMode === "fn-form" && fnFormFunction ? (
          <FunctionForm
            // `key` ties to fn name so React re-mounts on every
            // switch — the freshly mounted header/body run their own
            // fadeIn animation, completing the crossfade with the
            // outgoing overlay below.
            key={fnFormFunction.name}
            fn={fnFormFunction}
            values={fnForm.values}
            setValue={fnForm.setValue}
            errorParam={fnForm.error}
            closing={fnForm.closing}
            onClose={handleFnFormClose}
            onSubmit={submitFnForm}
          />
        ) : (
          <ChatInputRow
            textareaRef={textareaRef}
            input={input}
            setInput={setInput}
            inputId={bound ? `composer-chat-input-${bound}` : undefined}
            placeholder={isRunning ? runningPlaceholder : idlePlaceholder}
            historyKey={draftOwner}
            slashMenuOpen={slash.visible && !slash.closing}
            suggestion={isRunning ? null : suggestion}
            onKeyDown={onKeyDown}
            onPaste={onPaste}
            onFocus={() => slash.setFocused(true)}
            onBlur={() => slash.setFocused(false)}
            setCaretPos={fileMention.setCaretPos}
            atToken={fileMention.atToken}
            fileMatches={fileMention.fileMatches}
            fileMenuIndex={fileMention.fileMenuIndex}
            setFileMenuIndex={fileMention.setFileMenuIndex}
            fileMenuLoading={fileMention.fileMenuLoading}
            fileMenuProblem={fileMention.fileMenuProblem}
            fileMenuNote={fileMention.fileMenuNote}
            fileMenuPos={fileMention.fileMenuPos}
            pickFile={fileMention.pickFile}
          />
        )}
        {/* Outgoing fn-form overlay — only present during a fn → fn
            switch. Rendered AFTER the main form so that
            `querySelector('[data-fn-form-header]')` in the wrapper
            height measurement matches the main form first (the
            outgoing layer's cloned header/body would otherwise lock
            wrapper height to the previous form's size). Absolute +
            z-index 1 still puts it visually on top during the fade. */}
        {outgoingFn && (
          <div
            key={`${outgoingFn.name}-outgoing`}
            className={styles.outgoingLayer}
            aria-hidden="true"
          >
            <FunctionForm
              fn={outgoingFn}
              values={{}}
              setValue={noop}
              errorParam={null}
              onClose={noop}
              onSubmit={noop}
              // Outgoing crossfade copy — strip input `id`s so the
              // browser doesn't complain about duplicate-id form
              // fields while both the live and ghost forms are
              // mounted simultaneously during the fade.
              ghost
            />
          </div>
        )}
    </>
  );
}
