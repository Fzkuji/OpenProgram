/**
 * What an MCP App view is told about where it is drawn (`hostContext`):
 * the theme, the App's colours and fonts under the spec's standard style
 * variable names, the card's width and height limit, locale and time zone.
 */
import { MAX_HEIGHT } from "./bridge.ts";

/** Spec style variable ← the App token it is read from. */
export const STYLE_TOKENS: Array<[string, string]> = [
  ["--color-background-primary", "--bg-primary"],
  ["--color-background-secondary", "--bg-secondary"],
  ["--color-background-tertiary", "--bg-tertiary"],
  ["--color-background-ghost", "--bg-hover"],
  ["--color-text-primary", "--text-primary"],
  ["--color-text-secondary", "--text-secondary"],
  ["--color-text-tertiary", "--text-muted"],
  ["--color-text-info", "--accent-fill"],
  ["--color-text-danger", "--accent-red"],
  ["--color-text-success", "--accent-green"],
  ["--color-text-warning", "--accent-yellow"],
  ["--color-border-primary", "--border"],
  ["--color-border-secondary", "--border-light"],
  ["--color-ring-primary", "--accent-fill"],
  ["--font-sans", "--font-sans"],
  ["--font-mono", "--font-mono"],
];

export function themeScheme(): "light" | "dark" {
  return getComputedStyle(document.documentElement).colorScheme.includes("dark") ? "dark" : "light";
}

/** The App's current tokens as the spec's style variables. */
export function styleVariables(): Record<string, string> {
  const style = getComputedStyle(document.documentElement);
  const out: Record<string, string> = {};
  for (const [name, token] of STYLE_TOKENS) {
    const value = style.getPropertyValue(token).trim();
    if (value && !/[<>{};]/.test(value)) out[name] = value;
  }
  return out;
}

export function hostContext(width: number): Record<string, unknown> {
  let timeZone = "UTC";
  try {
    timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    // Keep UTC.
  }
  return {
    theme: themeScheme(),
    styles: { variables: styleVariables() },
    displayMode: "inline",
    availableDisplayModes: ["inline"],
    containerDimensions: { width: Math.max(0, Math.round(width)), maxHeight: MAX_HEIGHT },
    locale: typeof navigator === "undefined" ? "en" : navigator.language || "en",
    timeZone,
    platform: "web",
  };
}
