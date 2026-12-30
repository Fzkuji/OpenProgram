import type { Color } from '../runtime/index';

export type ThemeColor = Color | undefined;

export interface ColorTheme {
  // Common roles
  primary: Color;
  secondary: ThemeColor;
  success: Color;
  warning: Color;
  error: Color;
  muted: ThemeColor;
  accent: Color;
  text: ThemeColor;
  border: ThemeColor;

  // Elevated / tinted surfaces
  surface: {
    subtle: Color;
    raised: Color;
    selectionBg: Color;
  };

  // Diff tint & intra-line highlight colors
  diff: {
    addedBg: Color;
    removedBg: Color;
    addedWordBg: Color;
    removedWordBg: Color;
    addedFg: Color;
    removedFg: Color;
    gutterFg: Color;
  };

  // Markdown element tokens
  markdown: {
    heading: Color;
    headingRule: Color;
    quoteBar: Color;
    codeBg: Color;
    codeHeaderBg: Color;
    codeBorder: Color;
    inlineCodeFg: Color;
    inlineCodeBg: Color;
    link: Color;
    tableBorder: Color;
    hr: Color;
  };

  // Code syntax highlighting tokens
  syntax: {
    keyword: Color;
    string: Color;
    number: Color;
    comment: Color;
    type: Color;
    fn: Color;
    operator: Color;
  };

  // Activity spinner shimmer sweep
  shimmer: {
    base: Color;
    highlight: Color;
    accent: Color;
  };

  // Collapsible thinking / reasoning block
  thinking: {
    glyph: Color;
    bar: Color;
    text: Color;
  };

  // 9-level thinking effort ramp (off .. persistent)
  effort: {
    off: Color;
    minimal: Color;
    low: Color;
    medium: Color;
    high: Color;
    xhigh: Color;
    max: Color;
    ultra: Color;
    persistent: Color;
  };

  // App surface
  welcome: {
    appTitle: Color;
    sectionCount: Color;
    sectionOverflow: Color;
    sectionTitle: ThemeColor;
  };
  bottomBar: {
    effortXhigh: Color;
  };
  channelQr: {
    hint: ThemeColor;
    status: Color;
  };

  // Chat-turn roles
  user: { bg: ThemeColor; fg: ThemeColor; glyph: Color };
  assistant: { bg: ThemeColor; fg: ThemeColor; glyph: Color };
  system: { bg: ThemeColor; fg: ThemeColor; glyph: Color };

  // Tool-call rendering
  tool: { running: Color; done: ThemeColor; error: Color };
}

export const THEME_NAMES = ['dark', 'dark-dim', 'light', 'light-dim'] as const;
/** A renderable palette. Always resolvable. */
export type ThemeName = (typeof THEME_NAMES)[number];

/**
 * What the user can save as a setting. `auto` is resolved at runtime to
 * one of the concrete ThemeName values via `getSystemThemeName()`.
 */
export const THEME_SETTINGS = ['auto', ...THEME_NAMES] as const;
export type ThemeSetting = (typeof THEME_SETTINGS)[number];

export const THEME_LABELS: Record<ThemeSetting, string> = {
  auto: 'Auto — detect dark/light terminal background via OSC 11',
  dark: 'Dark — crisp contrast surfaces with warm orange accent',
  'dark-dim': 'Dark dim — softer low-glare surfaces for tinted terminals',
  light: 'Light — daylight surfaces with high-contrast ink & pastels',
  'light-dim': 'Light dim — muted daylight surfaces for warm/gray terminals',
};

const CLAUDE_ORANGE = '#d97757';
const CLAUDE_CLAY = '#c6613f';
const TERMINAL_TEXT: ThemeColor = undefined;

const dark: ColorTheme = {
  primary: CLAUDE_ORANGE,
  secondary: '#8b949e',
  success: '#56d364',
  warning: '#e3b341',
  error: '#f85149',
  muted: '#8b949e',
  accent: CLAUDE_CLAY,
  text: TERMINAL_TEXT,
  border: '#484f58',
  surface: {
    subtle: '#1c2028',
    raised: '#262b36',
    selectionBg: '#2b313e',
  },
  diff: {
    addedBg: '#1c3326',
    removedBg: '#3c2020',
    addedWordBg: '#2b593c',
    removedWordBg: '#6b2c2c',
    addedFg: '#7ee787',
    removedFg: '#ff7b72',
    gutterFg: '#919ba6',
  },
  markdown: {
    heading: '#e8906f',
    headingRule: '#52403a',
    quoteBar: '#6e7681',
    codeBg: '#181b22',
    codeHeaderBg: '#222631',
    codeBorder: '#3a404d',
    inlineCodeFg: '#f0b27a',
    inlineCodeBg: '#262b36',
    link: '#79c0ff',
    tableBorder: '#454c59',
    hr: '#3b404d',
  },
  syntax: {
    keyword: '#ff7b72',
    string: '#a5d6ff',
    number: '#79c0ff',
    comment: '#8b949e',
    type: '#ffa657',
    fn: '#d2a8ff',
    operator: '#c9d1d9',
  },
  shimmer: {
    base: '#8b949e',
    highlight: '#f0f6fc',
    accent: '#f09474',
  },
  thinking: {
    glyph: '#8b949e',
    bar: '#484f58',
    text: '#8b949e',
  },
  effort: {
    off: '#6e7681',
    minimal: '#8b949e',
    low: '#79c0ff',
    medium: '#e3b341',
    high: CLAUDE_ORANGE,
    xhigh: '#f85149',
    max: '#f85149',
    ultra: '#d2a8ff',
    persistent: '#d2a8ff',
  },
  welcome: {
    appTitle: CLAUDE_ORANGE,
    sectionCount: CLAUDE_ORANGE,
    sectionOverflow: CLAUDE_CLAY,
    sectionTitle: TERMINAL_TEXT,
  },
  bottomBar: {
    effortXhigh: '#f85149',
  },
  channelQr: {
    hint: '#8b949e',
    status: CLAUDE_ORANGE,
  },
  user: { bg: '#222630', fg: TERMINAL_TEXT, glyph: CLAUDE_ORANGE },
  assistant: { bg: undefined, fg: TERMINAL_TEXT, glyph: '#56d364' },
  system: { bg: undefined, fg: '#8b949e', glyph: '#6e7681' },
  tool: { running: '#e3b341', done: '#56d364', error: '#f85149' },
};

const darkDim: ColorTheme = {
  ...dark,
  primary: '#e48d6f',
  accent: CLAUDE_CLAY,
  muted: '#8f98a3',
  border: '#4d5560',
  surface: {
    subtle: '#232731',
    raised: '#2c313d',
    selectionBg: '#303644',
  },
  diff: {
    addedBg: '#20372b',
    removedBg: '#3f2526',
    addedWordBg: '#2f5e41',
    removedWordBg: '#6c3132',
    addedFg: '#8ae092',
    removedFg: '#f58c84',
    gutterFg: '#96a0ac',
  },
  markdown: {
    ...dark.markdown,
    heading: '#dd8e70',
    codeBg: '#1e222b',
    codeHeaderBg: '#272c38',
    codeBorder: '#434a58',
    inlineCodeBg: '#2c313d',
  },
  welcome: {
    appTitle: '#e48d6f',
    sectionCount: '#e48d6f',
    sectionOverflow: CLAUDE_ORANGE,
    sectionTitle: TERMINAL_TEXT,
  },
  channelQr: {
    hint: '#8f98a3',
    status: '#e48d6f',
  },
  user: { bg: '#272b36', fg: TERMINAL_TEXT, glyph: '#e48d6f' },
};

const light: ColorTheme = {
  primary: '#a6421d',
  secondary: '#57606a',
  success: '#1a7f37',
  warning: '#9a6700',
  error: '#cf222e',
  muted: '#57606a',
  accent: '#a84725',
  text: TERMINAL_TEXT,
  border: '#8c959f',
  surface: {
    subtle: '#f3f5f8',
    raised: '#e6eaf0',
    selectionBg: '#dce2ec',
  },
  diff: {
    addedBg: '#dafbe1',
    removedBg: '#ffebe9',
    addedWordBg: '#aceebb',
    removedWordBg: '#ffcecb',
    addedFg: '#116329',
    removedFg: '#82071e',
    gutterFg: '#5c646d',
  },
  markdown: {
    heading: '#b54a26',
    headingRule: '#dfc3b8',
    quoteBar: '#8c959f',
    codeBg: '#f4f6f8',
    codeHeaderBg: '#e7ebf0',
    codeBorder: '#c8d1da',
    inlineCodeFg: '#a84220',
    inlineCodeBg: '#eaeef2',
    link: '#0969da',
    tableBorder: '#c8d1da',
    hr: '#d0d7de',
  },
  syntax: {
    keyword: '#cf222e',
    string: '#0a3069',
    number: '#0550ae',
    comment: '#6e7781',
    type: '#953800',
    fn: '#8250df',
    operator: '#24292f',
  },
  shimmer: {
    base: '#656d76',
    highlight: '#1f2328',
    accent: '#a6421d',
  },
  thinking: {
    glyph: '#656d76',
    bar: '#afb8c1',
    text: '#57606a',
  },
  effort: {
    off: '#6e7781',
    minimal: '#57606a',
    low: '#0969da',
    medium: '#9a6700',
    high: '#a6421d',
    xhigh: '#cf222e',
    max: '#cf222e',
    ultra: '#8250df',
    persistent: '#8250df',
  },
  welcome: {
    appTitle: '#a6421d',
    sectionCount: '#a6421d',
    sectionOverflow: '#a84725',
    sectionTitle: TERMINAL_TEXT,
  },
  bottomBar: {
    effortXhigh: '#cf222e',
  },
  channelQr: {
    hint: '#57606a',
    status: '#a6421d',
  },
  user: { bg: '#eef1f6', fg: TERMINAL_TEXT, glyph: '#a6421d' },
  assistant: { bg: undefined, fg: TERMINAL_TEXT, glyph: '#1a7f37' },
  system: { bg: undefined, fg: '#57606a', glyph: '#8c959f' },
  tool: { running: '#9a6700', done: '#1a7f37', error: '#cf222e' },
};

const lightDim: ColorTheme = {
  ...light,
  primary: '#993b18',
  accent: '#8f3b1d',
  muted: '#5c6570',
  surface: {
    subtle: '#eceff4',
    raised: '#dfe4ec',
    selectionBg: '#d4dce8',
  },
  diff: {
    ...light.diff,
    addedBg: '#d5f5dc',
    removedBg: '#fbe3e1',
  },
  markdown: {
    ...light.markdown,
    codeBg: '#eceff4',
    codeHeaderBg: '#e1e6ed',
    inlineCodeBg: '#e2e7ee',
  },
  welcome: {
    appTitle: '#993b18',
    sectionCount: '#993b18',
    sectionOverflow: '#8f3b1d',
    sectionTitle: TERMINAL_TEXT,
  },
  channelQr: {
    hint: '#5c6570',
    status: '#993b18',
  },
  user: { bg: '#e6eaf0', fg: TERMINAL_TEXT, glyph: '#993b18' },
};

export const THEMES: Record<ThemeName, ColorTheme> = {
  dark,
  'dark-dim': darkDim,
  light,
  'light-dim': lightDim,
};

export const DEFAULT_THEME: ThemeName = 'dark';
/**
 * First-launch default. `auto` means we ask the terminal what its bg is
 * via OSC 11 and resolve to a concrete dark/light or dim variant. Falls
 * back to dark if the terminal doesn't reply.
 */
export const DEFAULT_SETTING: ThemeSetting = 'auto';

export function getTheme(name: ThemeName): ColorTheme {
  return THEMES[name] ?? THEMES[DEFAULT_THEME];
}

export function isThemeSetting(s: string): s is ThemeSetting {
  return (THEME_SETTINGS as readonly string[]).includes(s);
}
