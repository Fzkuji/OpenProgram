/**
 * Records a new key for one action from the /keybindings list.
 *
 * The next key press is the shortcut; a key held with Ctrl, Alt or Super
 * waits a moment for a second one (a chord), as the Web settings page
 * records them. Esc cancels. A key another action has shows who has it:
 * Enter takes it, Esc cancels. The key is written to keybindings.json,
 * the file every surface reads, and the REPL reloads it.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Box, Text, useInput } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';
import {
  actionDef,
  clashesWith,
  formatTerminal,
  hasModifier,
  sameStroke,
  takesChord,
  type KeySequence,
  type KeyStroke,
} from '../../../web/lib/keybindings/core';
import { assignKeys, type ResolvedBindings } from '../keybindings/resolve.js';
import { RESERVED_STROKES, strokeOf } from '../keybindings/table.js';
import { tr } from '../i18n.js';

const CHORD_WAIT_MS = 1000;

export interface KeyRecorderProps {
  actionId: string;
  bindings: ResolvedBindings;
  /** Called with the line to show once the key is saved, or the problem. */
  onDone: (message: string) => void;
  onCancel: () => void;
}

export function KeyRecorder({ actionId, bindings, onDone, onCancel }: KeyRecorderProps): React.ReactElement {
  const colors = useColors();
  const width = usePanelWidth();
  const action = actionDef(actionId);
  const [first, setFirst] = useState<KeyStroke | null>(null);
  const [clash, setClash] = useState<{ sequence: KeySequence; others: string[] } | null>(null);
  const [problem, setProblem] = useState('');
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);

  const save = (sequence: KeySequence) => {
    try {
      assignKeys(bindings, actionId, [sequence]);
      onDone(`${actionId} = ${formatTerminal(sequence)}`);
    } catch (error) {
      onDone(`keybindings: ${(error as Error).message}`);
    }
  };

  const finish = (sequence: KeySequence) => {
    setFirst(null);
    if (sequence.some((s) => RESERVED_STROKES.some((r) => sameStroke(s, r)))) {
      setProblem(tr(`${formatTerminal([sequence[0]!])} is reserved; press another key`, `${formatTerminal([sequence[0]!])} 已被保留，请按其他键`));
      return;
    }
    const others = clashesWith(bindings, actionId, sequence);
    if (others.length) setClash({ sequence, others });
    else save(sequence);
  };

  useInput((input, key) => {
    if (clash) {
      if (key.return) save(clash.sequence);
      else if (key.escape) onCancel();
      return;
    }
    if (key.escape && !first) { onCancel(); return; }
    const stroke = strokeOf(input, key);
    if (!stroke) return;
    setProblem('');
    if (first) {
      if (timer.current) clearTimeout(timer.current);
      finish([first, stroke]);
      return;
    }
    if (action && takesChord(action) && hasModifier(stroke)) {
      setFirst(stroke);
      timer.current = setTimeout(() => finish([stroke]), CHORD_WAIT_MS);
      return;
    }
    finish([stroke]);
  });

  const title = action ? action.title.en : actionId;
  const current = (bindings.byAction[actionId] ?? []).map(formatTerminal).join(' / ') || 'off';
  const owners = clash?.others.map((id) => actionDef(id)?.title.en ?? id).join(', ');
  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.primary}
      backgroundColor={colors.surface.subtle}
      paddingX={1}
      marginBottom={1}
      width={width}
      flexShrink={0}
    >
      <Text color={colors.primary} bold>{title}</Text>
      <Text color={colors.muted}>{actionId}{tr(' · now ', ' · 当前 ')}{current}</Text>
      <Text> </Text>
      {clash ? (
        <>
          <Text color={colors.warning}>{formatTerminal(clash.sequence)}{tr(' is used by ', ' 已用于 ')}{owners}</Text>
          <Text color={colors.muted}>{tr('enter take it · esc cancel', 'enter 采用 · esc 取消')}</Text>
        </>
      ) : (
        <>
          <Text>{first ? tr(`${formatTerminal([first])} … press a second key for a chord`, `${formatTerminal([first])} … 再按一个键组成组合键`) : tr('Press the new key', '请按新的按键')}</Text>
          {problem ? <Text color={colors.warning}>{problem}</Text> : null}
          <Text color={colors.muted}>{tr('esc cancel', 'esc 取消')}</Text>
        </>
      )}
    </Box>
  );
}
