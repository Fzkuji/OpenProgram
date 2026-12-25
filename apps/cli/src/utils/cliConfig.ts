import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'fs';
import { join, dirname } from 'path';
import { tuiStateDir } from './stateDir.js';

/** What the terminal interface remembers about itself, in `cli-config.json`. */
export interface CliConfig {
  theme?: string;
  /** Written by earlier versions; the setting `interface.language` has its place. */
  language?: string;
}

const configPath = (): string => join(tuiStateDir(), 'cli-config.json');

export const readCliConfig = (): CliConfig => {
  const path = configPath();
  if (!existsSync(path)) return {};
  try {
    const parsed: unknown = JSON.parse(readFileSync(path, 'utf8'));
    return typeof parsed === 'object' && parsed ? (parsed as CliConfig) : {};
  } catch {
    return {};
  }
};

/** Changes the named fields and keeps the others. */
export const writeCliConfig = (change: CliConfig): void => {
  const path = configPath();
  const dir = dirname(path);
  if (!existsSync(dir)) {
    try { mkdirSync(dir, { recursive: true }); } catch { /* best effort */ }
  }
  try {
    writeFileSync(path, JSON.stringify({ ...readCliConfig(), ...change }, null, 2) + '\n');
  } catch { /* best effort */ }
};
