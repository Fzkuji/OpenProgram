import {
  formatSequence,
  formatTerminal,
  type ActionDef,
  type KeySequence,
  type KeyStroke,
  type Platform,
} from "@/lib/keybindings/core";

const KEY_SEARCH_ALIASES: Record<string, readonly string[]> = {
  escape: ["esc", "escape"],
  enter: ["enter", "return", "↩"],
  tab: ["tab", "⇥"],
  space: ["space", "spacebar"],
  backspace: ["backspace", "delete", "⌫"],
  delete: ["del", "delete", "⌦"],
  up: ["up", "arrowup", "↑"],
  down: ["down", "arrowdown", "↓"],
  left: ["left", "arrowleft", "←"],
  right: ["right", "arrowright", "→"],
  pageup: ["pageup", "pgup"],
  pagedown: ["pagedown", "pgdn"],
};

const MAC_MOD_GLYPHS = { ctrl: "⌃", alt: "⌥", shift: "⇧", cmd: "⌘" } as const;

function strokeAliasTokens(stroke: KeyStroke): string[] {
  const mods: string[] = [];
  if (stroke.ctrl) mods.push("ctrl", "control", MAC_MOD_GLYPHS.ctrl);
  if (stroke.alt) mods.push("alt", "opt", "option", MAC_MOD_GLYPHS.alt);
  if (stroke.shift) mods.push("shift", MAC_MOD_GLYPHS.shift);
  if (stroke.cmd) mods.push("cmd", "command", "meta", "super", "win", MAC_MOD_GLYPHS.cmd);
  const keyNames = KEY_SEARCH_ALIASES[stroke.key] ?? [stroke.key];
  const terms: string[] = [...mods, ...keyNames];
  // Build common combinations so queries like "cmd+k", "opt+shift+space",
  // "command+enter", or "ctrl+tab" match on macOS as well as Windows/Linux.
  const primaryMods = [
    stroke.ctrl ? "ctrl" : null,
    stroke.alt ? "opt" : null,
    stroke.shift ? "shift" : null,
    stroke.cmd ? "cmd" : null,
  ].filter(Boolean) as string[];
  const fullMods = [
    stroke.ctrl ? "control" : null,
    stroke.alt ? "option" : null,
    stroke.shift ? "shift" : null,
    stroke.cmd ? "command" : null,
  ].filter(Boolean) as string[];
  for (const keyName of keyNames) {
    if (primaryMods.length) {
      terms.push([...primaryMods, keyName].join("+"));
      terms.push([...primaryMods, keyName].join(" "));
    }
    if (fullMods.length) {
      terms.push([...fullMods, keyName].join("+"));
      terms.push([...fullMods, keyName].join(" "));
    }
  }
  return terms;
}

/** Searchable representations of a key sequence across macOS glyphs and English
 *  modifier/key aliases (`cmd`, `opt`, `ctrl`, `shift`, `tab`, `enter`, `esc`). */
export function shortcutSearchTerms(sequence: KeySequence, platform: Platform): string[] {
  const terms = [
    formatSequence(sequence, platform),
    formatTerminal(sequence),
    ...sequence.flatMap(strokeAliasTokens),
  ];
  return terms;
}

export function matchesShortcutQuery(
  action: Pick<ActionDef, "id" | "title">,
  sequences: readonly KeySequence[],
  platform: Platform,
  query: string,
): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const haystacks = [
    action.title.en,
    action.title.zh,
    action.id,
    ...sequences.flatMap((seq) => shortcutSearchTerms(seq, platform)),
  ];
  return haystacks.some((value) => value.toLowerCase().includes(needle));
}
