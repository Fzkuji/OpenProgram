import React, { useEffect, useState, useMemo, useRef } from 'react';
import { Box, Text, useDeclaredCursor, useInput } from '../../runtime/index';
import { PromptInputHelpMenu } from './PromptInputHelpMenu.js';
import { FileMenu } from './FileMenu.js';
import { allSlashCommands, SlashCommand } from '../../commands/registry.js';
import { conversationFiles, fileCompletions, findAtToken, mentionText, type FileMatch, type FoundFiles } from '../../utils/fileCompletions.js';
import { usePanelWidth } from '../../utils/useTerminalWidth.js';
import { useColors } from '../../theme/ThemeProvider.js';
import type { ColorTheme } from '../../theme/themes.js';
import { stringWidth } from '../../runtime/ink/stringWidth.js';
import {
  firstGrapheme,
  getGraphemeSegmenter,
  nextGraphemeBoundary,
  previousGraphemeBoundary,
} from '../../runtime/utils/intl.js';
import { clearDraft, getDraft, setDraft, type EditorDrafts } from '../../utils/draftStore.js';
import { useKeybindings } from '../../keybindings/KeybindingsContext.js';
import { QueuedMessages } from './QueuedMessages.js';
import { beforeDraft, type QueuedMessage } from '../../utils/messageQueue.js';
import {
  attachmentFromBytes,
  attachmentFromPath,
  nextAttachmentNumber,
  pastedAttachmentPaths,
  readClipboardImage,
  type PendingAttachment,
} from '../../utils/attachments.js';
import {
  createVimState,
  resetVimState,
  terminalVimKeys,
  vimInsertBaseline,
  vimKey,
  vimModeLabel,
  type VimMode,
} from '../../utils/vim.js';
import { tr } from '../../i18n.js';

export interface PromptInputProps {
  /** Send now; `attachments` are the images and files whose placeholder
   *  is still in the text. */
  onSubmit: (text: string, attachments?: PendingAttachment[]) => void;
  /** Enter while busy: hold the message until the turn ends. */
  onQueue?: (text: string, attachments: PendingAttachment[]) => void;
  /** Messages waiting for the running turn, oldest first. */
  queued?: QueuedMessage[];
  /** Take a queued row out of the queue (to edit it). */
  onTakeQueued?: (index: number) => QueuedMessage | undefined;
  onRemoveQueued?: (index: number) => void;
  /** A file that could not be attached, with the reason. */
  onAttachError?: (message: string) => void;
  /** Clipboard image reader; replaced in tests. */
  readClipboard?: () => Promise<Buffer | null>;
  busy?: boolean;
  /** Called when the user hits esc while busy — REPL sends a stop. */
  onCancel?: () => void;
  /** Past submissions for ↑/↓ recall (newest last). */
  history?: string[];
  /** Text injected by an external picker, then consumed into local input state. */
  initialDraft?: string;
  onDraftApplied?: () => void;
  /** Messages that were not sent, oldest first: they go before what is typed. */
  returned?: QueuedMessage[];
  onReturnedApplied?: () => void;
  /** Holds what is typed now: the stored draft follows it with a delay. */
  typedText?: React.MutableRefObject<string>;
  /** Open cross-session context search. Receives the current draft. */
  onContextSearch?: (draft: string) => void;
  /** Empty prompt + `?` opens the keyboard shortcut reference. */
  onShowShortcuts?: () => void;
  /** Conversation and branch. Text persists, attachment bytes stay in this REPL. */
  draftKey?: string | null;
  drafts?: EditorDrafts;
  /** The conversation, whose folder `@` lists files of. */
  conversationId?: string;
  /** Vim keybindings (the `editor.vim_mode` setting, utils/vim.ts). */
  vim?: boolean;
}

export const filterCommands = (filter: string): SlashCommand[] => {
  // Arguments are not part of command completion. Keeping them in the
  // filter made valid input such as `/memory status` display the misleading
  // "no matching commands" message even though Enter executed it correctly.
  const needle = filter.replace(/^\//, '').trimStart().split(/\s/, 1)[0].toLowerCase();
  const commands = allSlashCommands();
  if (!needle) return commands;
  // Enter runs the first one, so the command typed whole comes before those that only contain it.
  const rank = ({ name }: SlashCommand) => (name.toLowerCase() === needle ? 0 : name.toLowerCase().startsWith(needle) ? 1 : 2);
  return commands.filter((c) => c.name.toLowerCase().includes(needle)).sort((a, b) => rank(a) - rank(b));
};

const visibleInput = (text: string): string => text.replace(/\n/g, '↵ ');

const clamp = (n: number, min: number, max: number): number =>
  Math.min(max, Math.max(min, n));

const sliceCells = (text: string, start: number, end: number): string => {
  if (end <= start) return '';
  let position = 0;
  let out = '';

  for (const { segment } of getGraphemeSegmenter().segment(text)) {
    const width = Math.max(0, stringWidth(segment));
    const next = position + width;
    if (next <= start) {
      position = next;
      continue;
    }
    if (position < start) {
      position = next;
      continue;
    }
    if (position >= end) break;
    if (next > end) break;
    out += segment;
    position = next;
  }

  return out;
};

const ATTACHMENT_PILL_RE = /(\[(?:Image|PDF) #\d+\])/g;

const renderInputText = (
  chunk: string,
  highlightAttachments: boolean,
  colors: ColorTheme,
): React.ReactNode => {
  if (!chunk || !highlightAttachments || !chunk.includes('[')) return chunk;
  const parts = chunk.split(ATTACHMENT_PILL_RE);
  if (parts.length <= 1) return chunk;
  return parts.map((part, idx) =>
    idx % 2 === 1 ? (
      <Text key={idx} color={colors.primary} backgroundColor={colors.surface.raised} bold>
        {part}
      </Text>
    ) : (
      part
    ),
  );
};

interface InputViewport {
  prefix: boolean;
  before: string;
  cursor: string;
  after: string;
  suffix: boolean;
}

export const buildInputViewport = (
  value: string,
  cursor: number,
  maxColumns: number,
): InputViewport => {
  const before = visibleInput(value.slice(0, cursor));
  const cursorGrapheme = firstGrapheme(value.slice(cursor));
  const rawCursor = visibleInput(cursorGrapheme);
  const cursorText = firstGrapheme(rawCursor) || ' ';
  const after = visibleInput(value.slice(cursor + cursorGrapheme.length));
  const cursorCol = stringWidth(before);
  const cursorWidth = Math.max(1, stringWidth(cursorText));
  const afterStart = cursorCol + cursorWidth;
  const totalWidth = afterStart + stringWidth(after);
  const columns = Math.max(1, maxColumns);

  if (totalWidth <= columns) {
    return { prefix: false, before, cursor: cursorText, after, suffix: false };
  }

  let markerColumns = 2;
  let start = 0;
  let end = columns;

  for (let i = 0; i < 4; i++) {
    const contentColumns = Math.max(cursorWidth, columns - markerColumns);
    start = clamp(
      cursorCol - Math.floor(contentColumns * 0.75),
      0,
      Math.max(0, totalWidth - contentColumns),
    );
    end = Math.min(totalWidth, start + contentColumns);
    const nextMarkerColumns = (start > 0 ? 1 : 0) + (end < totalWidth ? 1 : 0);
    if (nextMarkerColumns === markerColumns) break;
    markerColumns = nextMarkerColumns;
  }

  return {
    prefix: start > 0,
    before: sliceCells(before, start, cursorCol),
    cursor: cursorText,
    after: sliceCells(after, Math.max(0, start - afterStart), Math.max(0, end - afterStart)),
    suffix: end < totalWidth,
  };
};

export interface MultilineViewportLine {
  lineIndex: number;
  isActive: boolean;
  viewport: InputViewport;
}

export interface MultilineViewport {
  lines: MultilineViewportLine[];
  aboveCount: number;
  belowCount: number;
  activeRowInView: number;
  activeViewport: InputViewport;
}

export const buildMultilineViewport = (
  value: string,
  cursor: number,
  maxColumns: number,
  maxVisibleLines = 5,
): MultilineViewport => {
  const rawLines = value.split('\n');
  let remaining = clamp(cursor, 0, value.length);
  let cursorLineIndex = 0;
  let cursorOffset = 0;
  for (let i = 0; i < rawLines.length; i++) {
    const len = rawLines[i]!.length;
    if (remaining <= len || i === rawLines.length - 1) {
      cursorLineIndex = i;
      cursorOffset = clamp(remaining, 0, len);
      break;
    }
    remaining -= len + 1;
  }

  const cap = Math.max(1, maxVisibleLines);
  let startLine = Math.max(0, cursorLineIndex - Math.floor(cap / 2));
  const endLine = Math.min(rawLines.length, startLine + cap);
  if (endLine - startLine < cap) {
    startLine = Math.max(0, endLine - cap);
  }

  const columns = Math.max(1, maxColumns);
  const lines: MultilineViewportLine[] = [];
  let activeViewport: InputViewport = {
    prefix: false,
    before: '',
    cursor: ' ',
    after: '',
    suffix: false,
  };

  for (let i = startLine; i < endLine; i++) {
    const lineText = rawLines[i] ?? '';
    const isActive = i === cursorLineIndex;
    let viewport: InputViewport;
    if (isActive) {
      viewport = buildInputViewport(lineText, cursorOffset, columns);
      activeViewport = viewport;
    } else if (stringWidth(lineText) <= columns) {
      viewport = { prefix: false, before: lineText, cursor: '', after: '', suffix: false };
    } else {
      const clipped = sliceCells(lineText, 0, Math.max(0, columns - 1));
      viewport = { prefix: false, before: clipped, cursor: '', after: '', suffix: true };
    }
    lines.push({ lineIndex: i, isActive, viewport });
  }

  return {
    lines,
    aboveCount: startLine,
    belowCount: rawLines.length - endLine,
    activeRowInView: cursorLineIndex - startLine,
    activeViewport,
  };
};

export const PromptInput: React.FC<PromptInputProps> = ({
  onSubmit,
  busy,
  onCancel,
  history,
  initialDraft,
  onDraftApplied,
  returned,
  onReturnedApplied,
  typedText,
  onContextSearch,
  onShowShortcuts,
  draftKey,
  drafts,
  conversationId,
  onQueue,
  queued = [],
  onTakeQueued,
  onRemoveQueued,
  onAttachError,
  readClipboard = readClipboardImage,
  vim = false,
}) => {
  const colors = useColors();
  const keys = useKeybindings();
  const [value, setValue] = useState('');
  const [cursor, setCursor] = useState(0);
  // Images and PDFs placed in this draft; each has a placeholder in the text.
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const attachmentsRef = useRef(attachments);
  attachmentsRef.current = attachments;
  // Which queued row ↑ has selected; null while the input has the keys.
  const [queueIndex, setQueueIndex] = useState<number | null>(null);
  useEffect(() => {
    if (queueIndex !== null && queueIndex >= queued.length) {
      setQueueIndex(queued.length ? queued.length - 1 : null);
    }
  }, [queued.length, queueIndex]);
  // The text and cursor also change between keys, by an image read from the
  // clipboard or a returned message, so handlers read them from refs.
  const ownText = useRef(value);
  const valueRef = typedText ?? ownText;
  const inputCursorRef = useRef(cursor);
  inputCursorRef.current = cursor;
  const replaceInput = (next: string, nextCursor = next.length) => {
    valueRef.current = next;
    inputCursorRef.current = nextCursor;
    setValue(next);
    setCursor(nextCursor);
  };
  const moveCursor = (next: number) => {
    inputCursorRef.current = next;
    setCursor(next);
  };
  // Vim mode: the shared machine's state, and the mode shown on the input.
  const vimRef = useRef(createVimState());
  const [vimMode, setVimMode] = useState<VimMode>('insert');
  const resetVim = () => {
    vimRef.current = resetVimState(vimRef.current);
    setVimMode('insert');
  };
  useEffect(() => {
    vimRef.current = createVimState();
    setVimMode('insert');
  }, [vim]);
  const [menuIndex, setMenuIndex] = useState(0);
  // -1 means we're not browsing history. 0..history.length-1 picks an entry.
  const [historyIndex, setHistoryIndex] = useState<number>(-1);
  const width = usePanelWidth();
  const inSlashMode = value.startsWith('/');
  const matches = useMemo(() => (inSlashMode ? filterCommands(value) : []), [value, inSlashMode]);

  // Fish-shell style autosuggest: when the current input is a prefix of
  // a past submission, show the rest in dim gray after the cursor.
  // → / End / ctrl-e accepts. New keystrokes that don't match the
  // suggestion silently update / drop it.
  const suggestion = useMemo<string | null>(() => {
    if (!value || !history || history.length === 0) return null;
    if (cursor !== value.length) return null;
    if (inSlashMode) return null; // slash menu has its own popup
    for (let i = history.length - 1; i >= 0; i--) {
      const h = history[i] ?? '';
      if (h !== value && h.startsWith(value)) return h.slice(value.length);
    }
    return null;
  }, [value, cursor, history, inSlashMode]);

  // Detect an "@partial" token before the cursor — when present we open
  // the file completion menu and drive it with ↑↓/tab/enter.
  const atToken = useMemo(() => findAtToken(value, cursor), [value, cursor]);
  const partial = atToken?.partial;
  const [answered, setAnswered] = useState<FoundFiles & { partial: string; of?: string } | null>(null);
  useEffect(() => {
    if (partial === undefined) return;
    const asked = new AbortController();
    const timer = setTimeout(() => {
      // Before the first message: the folder the terminal is in.
      const found = conversationId ? conversationFiles(partial, conversationId, asked.signal) : fileCompletions(partial);
      void found.then((files) => {
        if (!asked.signal.aborted) setAnswered({ partial, of: conversationId, ...files });
      });
    }, 60);
    return () => { clearTimeout(timer); asked.abort(); };
  }, [partial, conversationId]);
  const held = answered?.of === conversationId ? answered : null;
  const searchingFiles = partial !== undefined && held?.partial !== partial;
  // Until the answer comes, those of the letters before that still match.
  const fileMatches = useMemo<FileMatch[]>(() => {
    if (partial === undefined || !held) return [];
    const typed = partial.replace(/\\/g, '/').toLowerCase();
    return held.partial === partial ? held.matches : held.matches.filter(({ path }) => path.toLowerCase().includes(typed));
  }, [partial, held]);
  const [fileIndex, setFileIndex] = useState(0);
  useEffect(() => {
    if (fileIndex >= fileMatches.length) setFileIndex(0);
  }, [fileMatches.length, fileIndex]);
  const inFileMode = atToken !== null && fileMatches.length > 0;

  useEffect(() => {
    if (menuIndex >= matches.length) setMenuIndex(0);
  }, [matches.length, menuIndex]);

  useEffect(() => {
    if (initialDraft === undefined) return;
    replaceInput(initialDraft);
    setHistoryIndex(-1);
    onDraftApplied?.();
  }, [initialDraft, onDraftApplied]);

  // Per-session draft persistence. On draftKey change (session
  // switch) we hydrate the textarea with whatever the user left
  // there last time. On every value change we write back through a
  // debounce so we don't hammer the disk on every keystroke. The
  // initial-load effect skips writes via the ``hydratedRef`` guard
  // so a stale ref doesn't immediately re-persist the hydrated
  // value as if the user had just typed it.
  const hydratedRef = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    const draft = draftKey && drafts ? drafts.open(draftKey) : { text: getDraft(draftKey), files: [] };
    hydratedRef.current = draftKey;
    attachmentsRef.current = draft.files;
    setAttachments(attachmentsRef.current);
    replaceInput(initialDraft ?? draft.text);
    setHistoryIndex(-1);
    resetVim();
    return () => {
      // A checkout can unmount before the debounced write. Never persist file bytes.
      if (draftKey) drafts?.save(draftKey, valueRef.current, attachmentsRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftKey, drafts]);
  // After the stored draft was read, which would replace the message again.
  useEffect(() => {
    if (!returned?.length) return;
    let draft = { text: valueRef.current, attachments: attachmentsRef.current };
    for (const message of [...returned].reverse()) draft = beforeDraft(message, draft.text, draft.attachments);
    attachmentsRef.current = draft.attachments;
    setAttachments(draft.attachments);
    replaceInput(draft.text);
    setHistoryIndex(-1);
    onReturnedApplied?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [returned]);
  useEffect(() => {
    // Don't write until hydration for the current key has settled —
    // the first render after a draftKey switch still has the old
    // value; the hydrate-effect above will replace it next tick.
    if (hydratedRef.current !== draftKey) return;
    const t = setTimeout(() => setDraft(draftKey, value), 250);
    return () => clearTimeout(t);
  }, [value, draftKey]);

  const submitText = (text: string) => {
    if (!text.trim()) return;
    if (busy && !onQueue) return;
    const placed = attachmentsRef.current.filter((a) => text.includes(a.label));
    replaceInput('');
    attachmentsRef.current = [];
    setAttachments([]);
    setMenuIndex(0);
    setHistoryIndex(-1);
    // The next message starts in INSERT.
    if (vim) resetVim();
    // Submitted text leaves the draft slot empty so reopening the
    // session lands on a clean prompt instead of replaying the last
    // message.
    clearDraft(draftKey);
    // While a turn runs the message waits in the queue above the input.
    if (busy) onQueue!(text, placed);
    else onSubmit(text, placed);
  };

  const insertMatch = (pick: FileMatch) => {
    if (!atToken) return;
    const currentValue = valueRef.current;
    const before = currentValue.slice(0, atToken.start);
    const insertText = mentionText(pick);
    replaceInput(before + insertText + currentValue.slice(inputCursorRef.current), before.length + insertText.length);
  };

  // Enter or Tab came before the files were listed: carried out when they are.
  const [keyWaits, setKeyWaits] = useState<{ text: string; cursor: number; sends: boolean } | null>(null);
  useEffect(() => {
    if (!keyWaits || searchingFiles) return;
    setKeyWaits(null);
    if (!atToken || valueRef.current !== keyWaits.text || inputCursorRef.current !== keyWaits.cursor) return;
    const pick = fileMatches[fileIndex] ?? fileMatches[0];
    if (pick) insertMatch(pick);
    // Without a full list nothing is sent by itself: the menu says why.
    else if (keyWaits.sends && !held?.problem) submitText(keyWaits.text);
  }, [keyWaits, searchingFiles]); // eslint-disable-line react-hooks/exhaustive-deps

  const insertAtCursor = (text: string) => {
    const currentValue = valueRef.current;
    const currentCursor = inputCursorRef.current;
    const next = currentValue.slice(0, currentCursor) + text + currentValue.slice(currentCursor);
    replaceInput(next, currentCursor + text.length);
  };

  /** Attach files and put their placeholders at the cursor. */
  const attachPaths = (paths: string[]) => {
    const added: PendingAttachment[] = [];
    for (const path of paths) {
      const made = attachmentFromPath(path, nextAttachmentNumber([...attachmentsRef.current, ...added]));
      if ('error' in made) onAttachError?.(made.error);
      else added.push(made);
    }
    if (!added.length) return;
    attachmentsRef.current = [...attachmentsRef.current, ...added];
    setAttachments(attachmentsRef.current);
    insertAtCursor(added.map((a) => a.label).join(' ') + ' ');
  };

  const pasteClipboardImage = () => {
    void readClipboard().then((bytes) => {
      if (!bytes) {
        onAttachError?.(tr('No image in the clipboard.', '剪贴板中没有图片。'));
        return;
      }
      const made = attachmentFromBytes(bytes, nextAttachmentNumber(attachmentsRef.current));
      if ('error' in made) {
        onAttachError?.(made.error);
        return;
      }
      attachmentsRef.current = [...attachmentsRef.current, made];
      setAttachments(attachmentsRef.current);
      insertAtCursor(`${made.label} `);
    });
  };

  /** One keypress through the vim machine; true when it took the key. */
  const runVim = (input: string, key: Parameters<typeof terminalVimKeys>[1], menuOpen: boolean): boolean => {
    const names = terminalVimKeys(input, key);
    if (!names) return false;
    let state = vimRef.current;
    let buffer = { text: valueRef.current, cursor: inputCursorRef.current };
    let took = false;
    for (const name of names) {
      if (state.mode === 'insert') {
        // The INSERT session's starting point, for one-step undo.
        state = vimInsertBaseline(state, buffer);
        if (name !== 'Escape' || menuOpen) break;
      }
      const result = vimKey(state, buffer, name);
      state = result.state;
      // A quiet Escape in NORMAL stops a running turn; idle, it does
      // nothing, rather than clearing the draft as Esc does without vim.
      if (!result.handled && name === 'Escape' && !busy) {
        took = true;
        break;
      }
      if (!result.handled) break;
      buffer = result.buffer;
      took = true;
    }
    vimRef.current = state;
    setVimMode(state.mode);
    if (!took) return false;
    if (buffer.text !== valueRef.current) {
      replaceInput(buffer.text, buffer.cursor);
      setHistoryIndex(-1);
    } else {
      moveCursor(buffer.cursor);
    }
    return true;
  };

  useInput((input, key, event) => {
    const currentValue = valueRef.current;
    const currentCursor = inputCursorRef.current;

    if (keyWaits) {
      setKeyWaits(null);
      if (key.escape) return;
    }

    // A queued row is selected: its own keys, and esc goes back.
    if (queueIndex !== null) {
      if (keys.matches('queue.leave', input, key)) { setQueueIndex(null); return; }
      if (keys.matches('queue.prev', input, key)) { setQueueIndex(Math.max(0, queueIndex - 1)); return; }
      if (keys.matches('queue.next', input, key)) {
        setQueueIndex(queueIndex + 1 >= queued.length ? null : queueIndex + 1);
        return;
      }
      if (keys.matches('queue.remove', input, key)) {
        onRemoveQueued?.(queueIndex);
        setQueueIndex(queued.length > 1 ? Math.min(queueIndex, queued.length - 2) : null);
        return;
      }
      if (keys.matches('queue.edit', input, key)) {
        const row = onTakeQueued?.(queueIndex);
        setQueueIndex(null);
        if (row) {
          attachmentsRef.current = row.attachments;
          setAttachments(row.attachments);
          replaceInput(row.text);
          setHistoryIndex(-1);
        }
        return;
      }
      // Anything else types into the input again.
      setQueueIndex(null);
    }

    // Vim mode: NORMAL mode takes printable keys and Escape leaves INSERT
    // (an open menu gets that Escape first); a key the machine declines,
    // Enter or a quiet Escape among them, falls through to the bindings below.
    if (vim && !event?.keypress?.isPasted && runVim(input, key, inFileMode || (inSlashMode && matches.length > 0))) {
      return;
    }

    // While the agent is busy, esc stops the in-flight turn; typing goes on.
    if (busy && keys.matches('app.interrupt', input, key)) {
      onCancel?.();
      return;
    }

    // A paste: a path (or a drag) of images / PDFs attaches them; an empty
    // paste is how some terminals hand over a copied image.
    if (event?.keypress?.isPasted) {
      if (input.trim() === '') {
        pasteClipboardImage();
        return;
      }
      const paths = pastedAttachmentPaths(input);
      if (paths) {
        attachPaths(paths);
        return;
      }
    }
    if (keys.matches('input.pasteImage', input, key)) {
      pasteClipboardImage();
      return;
    }

    // Ctrl-R opens saved-context search. The old input-history search
    // remains covered by ↑/↓ recall and autosuggest.
    if (keys.matches('app.contextSearch', input, key)) {
      onContextSearch?.(currentValue);
      return;
    }

    if (keys.matches('app.help', input, key) && currentValue.length === 0) {
      onShowShortcuts?.();
      return;
    }
    // ↑ on an empty input with messages queued selects the newest one.
    if (queued.length > 0 && currentValue.length === 0 && keys.matches('input.historyPrev', input, key)) {
      setQueueIndex(queued.length - 1);
      return;
    }
    // Readline-compatible editing works consistently in PowerShell, cmd,
    // Windows Terminal and POSIX shells. Handle these before menu routing so
    // editing an incomplete slash command never triggers the picker.
    if (keys.matches('input.lineStart', input, key)) {
      moveCursor(0);
      return;
    }
    if (keys.matches('input.lineEnd', input, key)) {
      if (suggestion && currentCursor === currentValue.length) {
        replaceInput(currentValue + suggestion);
        setHistoryIndex(-1);
      } else {
        moveCursor(currentValue.length);
      }
      return;
    }
    if (keys.matches('input.deleteWord', input, key)) {
      let start = currentCursor;
      while (start > 0 && /\s/.test(currentValue[start - 1]!)) start--;
      while (start > 0 && !/\s/.test(currentValue[start - 1]!)) start--;
      const next = currentValue.slice(0, start) + currentValue.slice(currentCursor);
      replaceInput(next, start);
      setHistoryIndex(-1);
      return;
    }

    // The files are still searched: Enter and Tab wait for them, the second time not.
    const submits = keys.matches('input.submit', input, key);
    if (atToken && searchingFiles && !keyWaits && (submits || (key.tab && !key.shift))) {
      setKeyWaits({ text: currentValue, cursor: currentCursor, sends: submits });
      return;
    }

    // File-completion navigation: when an @partial is at the cursor and
    // we have matches, ↑↓/tab/enter drive the file menu.
    if (inFileMode && atToken) {
      if (key.upArrow) {
        setFileIndex((i) => (i - 1 + fileMatches.length) % fileMatches.length);
        return;
      }
      if (key.downArrow) {
        setFileIndex((i) => (i + 1) % fileMatches.length);
        return;
      }
      if ((key.tab && !key.shift) || key.return) {
        insertMatch(fileMatches[fileIndex] ?? fileMatches[0]!);
        return;
      }
      if (key.escape) {
        // Drop the @partial so the menu closes.
        const before = currentValue.slice(0, atToken.start);
        const after = currentValue.slice(currentCursor);
        replaceInput(before + after, before.length);
        return;
      }
    }

    // Slash-menu navigation has priority when active.
    if (inSlashMode && matches.length > 0) {
      if (key.upArrow) {
        setMenuIndex((i) => (i - 1 + matches.length) % matches.length);
        return;
      }
      if (key.downArrow) {
        setMenuIndex((i) => (i + 1) % matches.length);
        return;
      }
      if (key.tab && !key.shift) {
        const cmd = matches[menuIndex]!;
        const next = `/${cmd.name} `;
        replaceInput(next);
        return;
      }
      if (key.return) {
        const cmd = matches[menuIndex]!;
        // If the user has only typed `/foo` (no trailing space/args), running
        // the command means submitting `/foo`. If they've typed `/foo bar`,
        // submit the whole line.
        const trimmed = currentValue.trim();
        const exactMatch = trimmed === `/${cmd.name}` || trimmed.startsWith(`/${cmd.name} `);
        const toSend = exactMatch ? currentValue : `/${cmd.name}`;
        submitText(toSend);
        return;
      }
    }

    // alt+enter inserts a newline; plain enter submits.
    if (keys.matches('input.newline', input, key)) {
      const next = currentValue.slice(0, currentCursor) + '\n' + currentValue.slice(currentCursor);
      replaceInput(next, currentCursor + 1);
      return;
    }
    if (submits) {
      submitText(currentValue);
      return;
    }
    if (!busy && keys.matches('input.clear', input, key)) {
      replaceInput('');
      attachmentsRef.current = [];
      setAttachments([]);
      setMenuIndex(0);
      setHistoryIndex(-1);
      return;
    }
    // History recall: ↑ on an empty/inactive line walks backwards through
    // past submissions, ↓ walks forward toward the live input.
    if (keys.matches('input.historyPrev', input, key) && history && history.length > 0) {
      const next = historyIndex < 0 ? history.length - 1 : Math.max(0, historyIndex - 1);
      setHistoryIndex(next);
      const v = history[next] ?? '';
      replaceInput(v);
      return;
    }
    if (keys.matches('input.historyNext', input, key) && history && historyIndex >= 0) {
      const next = historyIndex + 1;
      if (next >= history.length) {
        setHistoryIndex(-1);
        replaceInput('');
      } else {
        setHistoryIndex(next);
        const v = history[next] ?? '';
        replaceInput(v);
      }
      return;
    }
    if (key.leftArrow) {
      moveCursor(previousGraphemeBoundary(currentValue, currentCursor));
      return;
    }
    if (key.rightArrow) {
      // At end-of-line with a suggestion, → accepts the rest.
      if (currentCursor === currentValue.length && suggestion) {
        const next = currentValue + suggestion;
        replaceInput(next);
        setHistoryIndex(-1);
        return;
      }
      moveCursor(nextGraphemeBoundary(currentValue, currentCursor));
      return;
    }
    if (key.backspace) {
      if (currentCursor === 0) return;
      const previous = previousGraphemeBoundary(currentValue, currentCursor);
      const next = currentValue.slice(0, previous) + currentValue.slice(currentCursor);
      replaceInput(next, previous);
      return;
    }
    if (key.delete) {
      if (currentCursor >= currentValue.length) return;
      const following = nextGraphemeBoundary(currentValue, currentCursor);
      const next = currentValue.slice(0, currentCursor) + currentValue.slice(following);
      replaceInput(next, currentCursor);
      return;
    }
    // Plain character insert. Filter out control chars.
    if (input && !key.ctrl && !key.meta) {
      setHistoryIndex(-1);
      const next = currentValue.slice(0, currentCursor) + input + currentValue.slice(currentCursor);
      replaceInput(next, currentCursor + input.length);
    }
  });

  const lineCount = value.length > 0 ? value.split('\n').length : 1;
  const stopKey = keys.label('app.interrupt').split(' / ')[0];
  const stopHint = stopKey ? tr(`${stopKey} stop`, `${stopKey} 停止`) : null;
  const firstKey = (action: string) => keys.label(action).split(' / ')[0];
  const rightHint =
    queueIndex !== null ? tr(`${firstKey('queue.edit')} edit · ${firstKey('queue.remove')} remove`, `${firstKey('queue.edit')} 编辑 · ${firstKey('queue.remove')} 移除`)
    : busy && queued.length > 0 && value.length === 0
      ? [tr(`${firstKey('input.historyPrev')} queued`, `${firstKey('input.historyPrev')} 已排队`), stopHint].filter(Boolean).join(' · ')
    : busy ? stopHint
    : inFileMode ? tr('tab insert', 'tab 插入')
    : inSlashMode ? tr('tab fill', 'tab 补全')
    : suggestion ? tr('→ accept', '→ 接受')
    : lineCount > 1 ? tr(`${lineCount} lines`, `${lineCount} 行`)
    : null;
  // Vim mode's only mark: the mode, at the right end of the input.
  const vimLabel = vim ? vimModeLabel(vimMode) : null;
  const rightText = [rightHint, vimLabel].filter(Boolean).join(' · ');
  const innerWidth = Math.max(8, width - 4);
  const showRightHint = rightText !== '' && innerWidth - (stringWidth(rightText) + 2) >= 12;
  const placeholder =
    busy ? tr('waiting for response', '等待回复')
    : 'message, /command, @file';
  const borderColor =
    busy ? colors.warning
    : inFileMode || inSlashMode ? colors.accent
    : colors.primary;
  const rightHintWidth = showRightHint ? stringWidth(rightText) + 2 : 0;
  const inputAreaWidth = Math.max(8, innerWidth - rightHintWidth);
  const valueViewportWidth = Math.max(1, inputAreaWidth - 2);
  const isMultiline = lineCount > 1;
  const inputViewport = buildInputViewport(value, cursor, valueViewportWidth);
  const multilineViewport = isMultiline
    ? buildMultilineViewport(value, cursor, valueViewportWidth, 5)
    : null;
  const inputViewportCells =
    (inputViewport.prefix ? 1 : 0) +
    stringWidth(inputViewport.before) +
    stringWidth(inputViewport.cursor) +
    stringWidth(inputViewport.after) +
    (inputViewport.suffix ? 1 : 0);
  const suggestionCells = Math.max(0, valueViewportWidth - inputViewportCells);
  const suggestionPreview = (() => {
    if (!suggestion || suggestionCells <= 1) return '';
    const visible = visibleInput(suggestion);
    if (stringWidth(visible) <= suggestionCells) return visible;
    return `${sliceCells(visible, 0, suggestionCells - 1)}…`;
  })();
  const cursorRef = useDeclaredCursor({
    line: multilineViewport
      ? (multilineViewport.aboveCount > 0 ? 1 : 0) + multilineViewport.activeRowInView
      : 0,
    column: multilineViewport
      ? 2 +
        (multilineViewport.activeViewport.prefix ? 1 : 0) +
        stringWidth(multilineViewport.activeViewport.before)
      : 2 +
        (inputViewport.prefix ? 1 : 0) +
        stringWidth(inputViewport.before),
    active: queueIndex === null,
  });

  return (
    <Box flexDirection="column" width={width} flexShrink={0}>
      {inFileMode || partial || keyWaits ? (
        <FileMenu items={fileMatches} selectedIndex={fileIndex} searching={searchingFiles} waiting={!!keyWaits}
          problem={searchingFiles ? undefined : held?.problem} />
      ) : inSlashMode ? (
        <PromptInputHelpMenu items={matches} selectedIndex={menuIndex} />
      ) : null}
      <QueuedMessages queued={queued} selected={queueIndex} width={width} />
      <Box
        borderStyle="round"
        borderColor={borderColor}
        backgroundColor={colors.surface.subtle}
        paddingX={1}
        justifyContent="space-between"
        flexShrink={0}
        width={width}
        tabIndex={0}
        autoFocus
        onKeyDownCapture={(event) => {
          if (event.key === 'tab' && !event.ctrl && !event.meta) {
            event.preventDefault();
          }
        }}
      >
        {multilineViewport ? (
          <Box ref={cursorRef} flexDirection="column" flexShrink={0} width={inputAreaWidth}>
            {multilineViewport.aboveCount > 0 ? (
              <Text color={colors.muted}>{tr(`  ↑ ${multilineViewport.aboveCount} more`, `  ↑ 另有 ${multilineViewport.aboveCount} 行`)}</Text>
            ) : null}
            {multilineViewport.lines.map((row) => (
              <Box key={row.lineIndex}>
                <Box flexShrink={0}>
                  <Text color={row.lineIndex === 0 ? (busy ? colors.warning : colors.primary) : colors.border}>
                    {row.lineIndex === 0 ? '> ' : '· '}
                  </Text>
                </Box>
                {row.viewport.prefix ? <Text color={colors.border}>…</Text> : null}
                <Text>{renderInputText(row.viewport.before, attachments.length > 0, colors)}</Text>
                {row.viewport.cursor ? <Text>{row.viewport.cursor}</Text> : null}
                <Text>{renderInputText(row.viewport.after, attachments.length > 0, colors)}</Text>
                {row.viewport.suffix ? <Text color={colors.border}>…</Text> : null}
              </Box>
            ))}
            {multilineViewport.belowCount > 0 ? (
              <Text color={colors.muted}>{tr(`  ↓ ${multilineViewport.belowCount} more`, `  ↓ 另有 ${multilineViewport.belowCount} 行`)}</Text>
            ) : null}
          </Box>
        ) : (
          <Box ref={cursorRef} flexShrink={0} width={inputAreaWidth}>
            <Box flexShrink={0}>
              <Text color={busy ? colors.warning : colors.primary}>{'> '}</Text>
            </Box>
            {value.length === 0 ? (
              <>
                <Text>{' '}</Text>
                <Text color={colors.muted} wrap="truncate-end">{placeholder}</Text>
              </>
            ) : (
              <>
                {inputViewport.prefix ? <Text color={colors.border}>…</Text> : null}
                <Text>{renderInputText(inputViewport.before, attachments.length > 0, colors)}</Text>
                <Text>{inputViewport.cursor}</Text>
                <Text>{renderInputText(inputViewport.after, attachments.length > 0, colors)}</Text>
                {inputViewport.suffix ? <Text color={colors.border}>…</Text> : null}
                {suggestionPreview ? (
                  <Text color={colors.muted}>
                    {suggestionPreview}
                  </Text>
                ) : null}
              </>
            )}
          </Box>
        )}
        {showRightHint ? (
          <Box flexShrink={0} marginLeft={2}>
            {rightHint ? (
              <Text color={busy ? colors.warning : colors.muted}>
                {rightHint}
              </Text>
            ) : null}
            {rightHint && vimLabel ? <Text color={colors.muted}>{' · '}</Text> : null}
            {vimLabel ? (
              <Text color={vimMode === 'normal' ? colors.accent : colors.muted}>{vimLabel}</Text>
            ) : null}
          </Box>
        ) : null}
      </Box>
    </Box>
  );
};
