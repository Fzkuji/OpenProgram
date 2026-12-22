/**
 * Returns the keycap tokens shown in the CommandPalette footer for switching
 * categories, matching `handleInputKeyDown` (`!search || event.altKey`).
 */
export function categoryShortcutKeys(hasSearch: boolean, platform: string): string[] {
  if (!hasSearch) return ["←", "→"];
  return [platform === "mac" ? "⌥" : "Alt", "←", "→"];
}
