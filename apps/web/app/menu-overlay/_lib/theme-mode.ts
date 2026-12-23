import type { ResolvedThemeMode, ThemeId } from "@/lib/prefs/appearance/theme-pref";

const LIGHT_THEMES: ReadonlySet<ThemeId> = new Set<ThemeId>([
  "beige-light",
  "light",
  "aurora-light",
  "vivid-light",
  "custom-light",
]);

/** Derive the light/dark surface mode for any canonical ThemeId so popover
 *  elevation tokens (`:root[data-theme-mode="dark"]`) always stay in sync. */
export function themeModeForId(theme: ThemeId): ResolvedThemeMode {
  return LIGHT_THEMES.has(theme) ? "light" : "dark";
}
