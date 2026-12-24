import { spawnSync } from 'child_process';
import { existsSync, readdirSync, realpathSync } from 'fs';
import { homedir } from 'os';
import { dirname, isAbsolute, join, posix, relative, resolve, sep } from 'path';
import { backendBase, backendFetch } from './backend.js';

export interface FileMatch {
  /** Path relative to cwd, e.g. "src/index.tsx". */
  path: string;
  /** True for directories so the caller can append / on insert. */
  isDir: boolean;
}

/** Data of version control, installed packages and caches: `SKIPPED_FOLDERS`
 *  of `openprogram/state/files/search_scope.py`. */
const SKIPPED_FOLDERS = new Set([
  '.git', '.hg', '.svn', '.jj', 'node_modules', '.venv', 'venv', '__pycache__', '.next', '.cache', '.tox',
  '.mypy_cache', '.pytest_cache', '.ruff_cache',
]);
const LISTING_KEPT_MS = 3000;
let listing: { cwd: string; at: number; entries: FileMatch[] } | null = null;

/** The files Git does not ignore, or null outside a repository and without Git. */
function gitFiles(cwd: string): string[] | null {
  const git = spawnSync('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard'], {
    cwd, encoding: 'utf8', maxBuffer: 256 * 1024 * 1024, timeout: 3000, windowsHide: true,
    stdio: ['ignore', 'pipe', 'ignore'],
  });
  return git.status === 0 ? git.stdout.split('\0').filter(Boolean) : null;
}

/** Breadth first, so a large folder still offers what is near its top. */
function walkedEntries(cwd: string, maxScan: number): FileMatch[] {
  // Hidden files belong to a project; in the home folder and the root of a drive they hold programs' data.
  const hidden = dirname(cwd) !== cwd && resolve(cwd) !== resolve(homedir());
  const out: FileMatch[] = [];
  const queue: string[] = [cwd];
  while (queue.length > 0 && out.length < maxScan) {
    const dir = queue.shift()!;
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (SKIPPED_FOLDERS.has(entry.name) || (!hidden && entry.name.startsWith('.')) || entry.isSymbolicLink()) continue;
      const full = join(dir, entry.name);
      out.push({ path: mentionPath(relative(cwd, full)), isDir: entry.isDirectory() });
      if (entry.isDirectory()) queue.push(full);
    }
  }
  return out;
}

function entriesOf(cwd: string, maxScan: number): FileMatch[] {
  if (listing && listing.cwd === cwd && Date.now() - listing.at < LISTING_KEPT_MS) return listing.entries;
  const files = gitFiles(cwd)?.filter((path) => !path.split('/').some((part) => SKIPPED_FOLDERS.has(part)));
  let entries: FileMatch[];
  if (files) {
    const folders = new Set<string>();
    for (const file of files) {
      for (let dir = posix.dirname(file); dir !== '.' && !folders.has(dir); dir = posix.dirname(dir)) folders.add(dir);
    }
    entries = [...[...folders].map((path) => ({ path, isDir: true })), ...files.map((path) => ({ path, isDir: false }))];
  } else {
    entries = walkedEntries(cwd, maxScan);
  }
  listing = { cwd, at: Date.now(), entries };
  return entries;
}

/**
 * The files and folders under `cwd` whose name or path contains the needle
 * (case-insensitive), at most `limit`: a match in the name before one in the
 * path, at its start before inside it, and of equal ones the nearest to the top,
 * as `/api/file-search` orders them. Ignored files are left out as there.
 */
export function fileCompletions(
  needle: string,
  cwd: string = process.cwd(),
  limit = 12,
  maxScan = 20_000,
): FileMatch[] {
  const lower = needle.toLowerCase();
  const found: { rank: number; depth: number; match: FileMatch }[] = [];
  for (const match of entriesOf(cwd, maxScan)) {
    const path = match.path.toLowerCase();
    const name = posix.basename(path);
    const rank = name.startsWith(lower) ? 0 : name.includes(lower) ? 1 : path.includes(lower) ? 2 : -1;
    if (rank >= 0) found.push({ rank, depth: path.split('/').length, match });
  }
  found.sort((a, b) => a.rank - b.rank || a.depth - b.depth || (a.match.path < b.match.path ? -1 : 1));
  const out: FileMatch[] = [];
  for (const { match } of found) {
    if (out.length >= limit) break;
    // Git also names tracked files that were deleted.
    if (existsSync(join(cwd, match.path))) out.push(match);
  }
  return out;
}

/** Whether two spellings name the same folder on this computer. */
function sameFolder(a: string, b: string): boolean {
  const real = (path: string) => {
    let name = resolve(path);
    try { name = realpathSync.native(path); } catch { /* a folder on another machine */ }
    return process.platform === 'win32' ? name.toLowerCase() : name;
  };
  return real(a) === real(b);
}

export interface FoundFiles {
  matches: FileMatch[];
  /** Why these are not all of them, or why there are none. */
  problem?: string;
}

/** `incomplete` of `/api/file-search`, in words. */
function searchProblem(code: string | undefined, detail = ''): string | undefined {
  switch (code) {
    case undefined: return undefined;
    case 'LIMIT_EXCEEDED': return 'too many files to list them all; type the path';
    case 'TIMEOUT': return 'the folder takes too long to list; type the path';
    case 'UNREACHABLE': return `the machine with this folder cannot be reached${detail ? `: ${detail}` : ''}`;
    case 'NOT_FOUND': return 'this folder is no longer there';
    default: return `the files could not be listed${detail ? `: ${detail}` : ''}`;
  }
}

/** The Worker stops listing a folder after 15 seconds and says so. */
const ANSWER_MS = 20_000;
/** The folder each conversation works in, with `/`: a folder picked before begins with it. */
const conversationRoots = new Map<string, string>();

/**
 * The matches in the folder a conversation works in, asked from the Worker:
 * that folder may be another one than the terminal's, on another machine
 * too, and then a match is a full path. Without a Worker the terminal's own
 * folder is searched.
 */
export async function conversationFiles(
  needle: string, conversationId: string, signal: AbortSignal, cwd: string = process.cwd(),
): Promise<FoundFiles> {
  const root = conversationRoots.get(conversationId);
  const typed = needle.replace(/\\/g, '/');
  const q = root && typed.toLowerCase().startsWith(`${root.toLowerCase()}/`) ? typed.slice(root.length + 1) : needle;
  const late = AbortSignal.timeout(ANSWER_MS);
  try {
    const query = new URLSearchParams({ q, session_id: conversationId, limit: '12' });
    const answer = await backendFetch(`${backendBase()}/api/file-search?${query}`, { signal: AbortSignal.any([signal, late]) });
    if (!answer.ok) return { matches: [], problem: searchProblem('FAILED', `HTTP ${answer.status}`) };
    const { root: folder, matches, incomplete, detail } = await answer.json() as {
      root: string; matches: { path: string; is_dir: boolean; reference?: boolean }[]; incomplete?: string; detail?: string;
    };
    const here = sameFolder(folder, cwd);
    const base = mentionPath(folder.replace(/[\\/]+$/, ''), folder.includes('\\') ? '\\' : '/');
    if (here) conversationRoots.delete(conversationId); else conversationRoots.set(conversationId, base);
    const problem = searchProblem(incomplete, detail);
    return {
      matches: matches.map(({ path, is_dir, reference }) => ({ path: here || reference ? path : `${base}/${path}`, isDir: is_dir })),
      ...(problem ? { problem } : {}),
    };
  } catch {
    // Files of another folder than the conversation's would be wrong ones.
    if (late.aborted) return { matches: [], problem: searchProblem('TIMEOUT') };
  }
  return { matches: signal.aborted ? [] : fileCompletions(needle, cwd) };
}

/** What a pick writes: a path with a space is quoted, as `/api/file-search`'s other client and
 *  `attachMentions` read it, and a folder stays open for the rest of the path. */
export function mentionText({ path, isDir }: FileMatch): string {
  const quote = /\s/.test(path) ? '"' : '';
  return isDir ? `@${quote}${path}/` : `@${quote}${path}${quote} `;
}

/**
 * Find an `@partial` token anywhere before the cursor and return the start
 * index + the partial text. Returns null if there's no `@` before cursor or
 * if the previous char is alnum (not a fresh @ trigger). `@"a b` is open
 * until its closing quote.
 */
export function findAtToken(
  value: string,
  cursor: number,
): { start: number; partial: string } | null {
  const plain = plainAtToken(value, cursor);
  if (plain) {
    if (!plain.partial.startsWith('"')) return plain;
    const inner = plain.partial.slice(1);
    return inner.includes('"') ? null : { start: plain.start, partial: inner };
  }
  const at = value.lastIndexOf('@"', cursor - 2);
  if (at < 0 || (at > 0 && !/\s/.test(value[at - 1]!))) return null;
  const inner = value.slice(at + 2, cursor);
  return /["\n]/.test(inner) ? null : { start: at, partial: inner };
}

function plainAtToken(value: string, cursor: number): { start: number; partial: string } | null {
  let i = cursor - 1;
  // Walk back over path-like chars to find the @ that starts this token.
  while (i >= 0) {
    const c = value[i];
    if (c === '@') {
      // The @ should not be part of an email-like token. Require start of
      // string or a whitespace char before it.
      const before = i > 0 ? value[i - 1] : ' ';
      if (before === undefined || /\s/.test(before)) {
        return { start: i, partial: value.slice(i + 1, cursor) };
      }
      return null;
    }
    if (c === ' ' || c === '\n' || c === '\t') return null;
    i--;
  }
  return null;
}

/**
 * A path as it is written after `@`: forward slashes on every platform, so
 * `@src/ind` finds `src\index.tsx` on Windows and the inserted mention reads
 * the same everywhere. Windows opens forward-slash paths as they are.
 */
export const mentionPath = (rel: string, separator: string = sep) =>
  separator === '/' ? rel : rel.split(separator).join('/');

type PathRules = { isAbsolute(path: string): boolean; resolve(...parts: string[]): string };

/** Where `/export <name>` writes: the name itself when it is a full path
 *  (`C:\notes\a.md`, `\\server\share\a.md`, `/tmp/a.md`), otherwise under cwd. */
export const exportTarget = (
  name: string,
  cwd: string = process.cwd(),
  rules: PathRules = { isAbsolute, resolve },
) => (rules.isAbsolute(name) ? name : rules.resolve(cwd, name));
