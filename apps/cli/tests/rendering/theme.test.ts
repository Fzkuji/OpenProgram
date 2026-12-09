import { describe, expect, it } from 'vitest';
import { readFileSync, readdirSync, statSync } from 'fs';
import { themeFromRgb } from '../../src/theme/oscQuery.js';
import { getTheme } from '../../src/theme/themes.js';

const listFiles = (dir: string): string[] => {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const path = `${dir}/${entry}`;
    if (statSync(path).isDirectory()) {
      out.push(...listFiles(path));
    } else if (/\.[tj]sx?$/.test(path)) {
      out.push(path);
    }
  }
  return out;
};

const hexLuminance = (hex: string): number => {
  const n = parseInt(hex.slice(1), 16);
  const chan = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * chan[0]! + 0.7152 * chan[1]! + 0.0722 * chan[2]!;
};

const contrastRatio = (a: string, b: string): number => {
  const l1 = hexLuminance(a);
  const l2 = hexLuminance(b);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
};

describe('theme palettes', () => {
  it('uses balanced, distinct semantic palettes for dark and light modes', () => {
    const dark = getTheme('dark');
    const light = getTheme('light');
    expect(dark).toMatchObject({
      primary: '#d97757',
      accent: '#c6613f',
      text: undefined,
      muted: '#8b949e',
      user: { bg: '#222630', glyph: '#d97757' },
      surface: {
        subtle: '#1c2028',
        raised: '#262b36',
        selectionBg: '#2b313e',
      },
      diff: {
        addedBg: '#1c3326',
        removedBg: '#3c2020',
      },
      welcome: {
        appTitle: '#d97757',
        sectionCount: '#d97757',
        sectionTitle: undefined,
      },
      bottomBar: {
        effortXhigh: '#f85149',
      },
    });
    expect(light).toMatchObject({
      primary: '#a6421d',
      accent: '#a84725',
      muted: '#57606a',
      text: undefined,
      user: { bg: '#eef1f6', glyph: '#a6421d' },
      surface: {
        subtle: '#f3f5f8',
        raised: '#e6eaf0',
        selectionBg: '#dce2ec',
      },
      diff: {
        addedBg: '#dafbe1',
        removedBg: '#ffebe9',
      },
      welcome: {
        appTitle: '#a6421d',
        sectionCount: '#a6421d',
        sectionTitle: undefined,
      },
      bottomBar: {
        effortXhigh: '#cf222e',
      },
    });
    expect(dark.surface.subtle).not.toBe(light.surface.subtle);
    expect(dark.markdown.codeBg).not.toBe(light.markdown.codeBg);
    expect(dark.syntax.keyword).not.toBe(light.syntax.keyword);
    expect(dark.shimmer.highlight).not.toBe(light.shimmer.highlight);
    expect(dark.effort.low).not.toBe(dark.effort.xhigh);
  });

  it('meets WCAG contrast thresholds across all four themes', () => {
    for (const name of ['dark', 'dark-dim', 'light', 'light-dim'] as const) {
      const t = getTheme(name);
      expect(contrastRatio(String(t.primary), String(t.surface.subtle))).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(String(t.primary), String(t.surface.raised))).toBeGreaterThanOrEqual(4.3);
      expect(contrastRatio(String(t.primary), String(t.surface.selectionBg))).toBeGreaterThanOrEqual(4.0);
      expect(contrastRatio(String(t.diff.gutterFg), String(t.diff.addedBg))).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(String(t.diff.gutterFg), String(t.diff.removedBg))).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('resolves auto to dim variants on non-extreme terminal backgrounds', () => {
    expect(themeFromRgb({ r: 0, g: 0, b: 0 })).toBe('dark');
    expect(themeFromRgb({ r: 0.25, g: 0.25, b: 0.25 })).toBe('dark-dim');
    expect(themeFromRgb({ r: 0.7, g: 0.7, b: 0.7 })).toBe('light-dim');
    expect(themeFromRgb({ r: 1, g: 1, b: 1 })).toBe('light');
  });

  it('refreshes the resolved auto theme after startup', () => {
    const source = readFileSync('src/theme/ThemeProvider.tsx', 'utf8');
    expect(source).toContain("activeSetting !== 'auto'");
    expect(source).toContain('detectAutoTheme(querier)');
    expect(source).toContain('setCachedSystemTheme(bg)');
    expect(source).not.toContain('setInterval');
  });

  it('keeps normal UI component colors in theme tokens', () => {
    const files = [
      ...listFiles('src/components'),
      ...listFiles('src/screens'),
      ...listFiles('src/ui'),
    ];
    const offenders = files.flatMap((file) => {
      const source = readFileSync(file, 'utf8');
      return /#[0-9a-fA-F]{3,8}|(?:backgroundColor|color)="ansi:/.test(source) ? [file] : [];
    });
    expect(offenders).toEqual([]);
  });

  it('does not require theme tokens to be hex colors', () => {
    const files = [
      ...listFiles('src/components'),
      ...listFiles('src/screens'),
      ...listFiles('src/ui'),
    ];
    const offenders = files.flatMap((file) => {
      const source = readFileSync(file, 'utf8');
      return /chalk\.(?:hex|bgHex)\(\s*colors\./.test(source) ? [file] : [];
    });
    expect(offenders).toEqual([]);
  });
});
