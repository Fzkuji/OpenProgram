import { execFile } from 'child_process';
import { realpathSync } from 'fs';
import { access, readdir } from 'fs/promises';
import { homedir } from 'os';
import { dirname, isAbsolute, join, posix, relative, resolve, sep } from 'path';
import { backendBase, backendFetch } from './backend.js';
import { tr } from '../i18n.js';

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
/** A listing serves the letters typed meanwhile; one that took longer than that is kept longer. */
const LISTING_KEPT_MS = 3000;
const SLOW_LISTING_KEPT_MS = 60_000;
const GIT_MS = 10_000;
const WALK_MS = 5_000;
/** Entries handled before a key or a frame gets its turn. */
const ENTRIES_AT_ONCE = 20_000;
/** Matches ordered first; more are ordered only when too many of these are deleted files. */
const NEAREST = 200;

interface Entry { path: string; isDir: boolean; lower: string; depth: number }
interface Listing { entries: Entry[]; incomplete?: 'LIMIT_EXCEEDED' | 'TIMEOUT' }
let listing: { cwd: string; until: number; read: Promise<Listing> } | null = null;

const turn = () => new Promise<void>((resolve) => setImmediate(resolve));
const entryOf = (path: string, isDir: boolean): Entry =>
  ({ path, isDir, lower: path.toLowerCase(), depth: path.split('/').length });

/** The files Git does not ignore, or null outside a repository and without Git. */
function gitFiles(cwd: string): Promise<{ files: string[] | null; late: boolean }> {
  return new Promise((resolve) => {
    execFile('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard'], {
      cwd, encoding: 'utf8', maxBuffer: 256 * 1024 * 1024, timeout: GIT_MS, windowsHide: true,
    }, (error, stdout) => resolve({ files: error ? null : stdout.split('\0').filter(Boolean), late: error?.killed === true }));
  });
}

/** Breadth first, so a large folder still offers what is near its top. */
async function walkedEntries(cwd: string, maxScan: number): Promise<Listing> {
  // Hidden files belong to a project; in the home folder and the root of a drive they hold programs' data.
  const hidden = dirname(cwd) !== cwd && resolve(cwd) !== resolve(homedir());
  const entries: Entry[] = [];
  const queue: string[] = [cwd];
  const end = Date.now() + WALK_MS;
  for (let next = 0; next < queue.length; next += 1) {
    if (entries.length >= maxScan) return { entries, incomplete: 'LIMIT_EXCEEDED' };
    if (Date.now() > end) return { entries, incomplete: 'TIMEOUT' };
    const dir = queue[next]!;
    for (const entry of await readdir(dir, { withFileTypes: true }).catch(() => [])) {
      if (SKIPPED_FOLDERS.has(entry.name) || (!hidden && entry.name.startsWith('.')) || entry.isSymbolicLink()) continue;
      const full = join(dir, entry.name);
      entries.push(entryOf(mentionPath(relative(cwd, full)), entry.isDirectory()));
      if (entry.isDirectory()) queue.push(full);
    }
  }
  return { entries };
}

async function listed(cwd: string, maxScan: number): Promise<Listing> {
  const { files, late } = await gitFiles(cwd);
  if (!files) {
    const walked = await walkedEntries(cwd, maxScan);
    return late ? { ...walked, incomplete: 'TIMEOUT' } : walked;
  }
  const folders = new Set<string>();
  const kept: Entry[] = [];
  for (const [index, file] of files.entries()) {
    if (index % ENTRIES_AT_ONCE === ENTRIES_AT_ONCE - 1) await turn();
    if (file.split('/').some((part) => SKIPPED_FOLDERS.has(part))) continue;
    for (let dir = posix.dirname(file); dir !== '.' && !folders.has(dir); dir = posix.dirname(dir)) folders.add(dir);
    kept.push(entryOf(file, false));
  }
  for (const folder of folders) kept.push(entryOf(folder, true));
  return { entries: kept };
}

/** One listing at a time: letters typed while a folder is read wait for the same one. */
function listingOf(cwd: string, maxScan: number): Promise<Listing> {
  if (listing?.cwd === cwd && Date.now() < listing.until) return listing.read;
  const began = Date.now();
  const mine = { cwd, until: Infinity, read: listed(cwd, maxScan) };
  listing = mine;
  void mine.read.finally(() => {
    mine.until = Date.now() + (Date.now() - began > LISTING_KEPT_MS ? SLOW_LISTING_KEPT_MS : LISTING_KEPT_MS);
  });
  return mine.read;
}

interface Found extends Entry { rank: number }
const nearestFirst = (a: Found, b: Found) => a.rank - b.rank || a.depth - b.depth || (a.path < b.path ? -1 : 1);

/** The first `count` in order, without ordering all of a large folder. */
function nearest(found: Found[], count: number): Found[] {
  const first: Found[] = [];
  for (const one of found) {
    if (first.length === count && nearestFirst(first[count - 1]!, one) < 0) continue;
    let at = first.length;
    while (at > 0 && nearestFirst(one, first[at - 1]!) < 0) at -= 1;
    first.splice(at, 0, one);
    if (first.length > count) first.pop();
  }
  return first;
}

/** Git also names tracked files that were deleted. */
async function existing(found: Found[], cwd: string, limit: number): Promise<FileMatch[]> {
  const out: FileMatch[] = [];
  for (const { path, isDir } of found) {
    if (out.length >= limit) break;
    if (await access(join(cwd, path)).then(() => true, () => false)) out.push({ path, isDir });
  }
  return out;
}

/**
 * The files and folders under `cwd` whose name or path contains the needle
 * (case-insensitive), at most `limit`: a match in the name before one in the
 * path, at its start before inside it, and of equal ones the nearest to the top,
 * as `/api/file-search` orders them. As there, ignored files are left out and
 * `.\src\ind` finds `src/index.tsx`. The folder is read in the background:
 * typing and the screen go on meanwhile.
 */
export async function fileCompletions(
  needle: string,
  cwd: string = process.cwd(),
  limit = 12,
  maxScan = 20_000,
): Promise<FoundFiles> {
  const lower = needle.replace(/\\/g, '/').replace(/^(?:\.\/)+/, '').toLowerCase();
  const { entries, incomplete } = await listingOf(cwd, maxScan);
  const found: Found[] = [];
  for (const entry of entries) {
    const at = entry.lower.lastIndexOf(lower);
    if (at < 0) continue;
    const name = entry.lower.lastIndexOf('/') + 1;
    const rank = entry.lower.startsWith(lower, name) ? 0 : at >= name ? 1 : 2;
    found.push({ ...entry, rank });
  }
  let matches = await existing(nearest(found, NEAREST), cwd, limit);
  if (matches.length < limit && found.length > NEAREST) matches = await existing(found.sort(nearestFirst), cwd, limit);
  const problem = searchProblem(incomplete);
  return { matches, ...(problem ? { problem } : {}) };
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
    case 'LIMIT_EXCEEDED': return tr('too many files to list them all; type the path', '文件过多，无法全部列出；请输入路径');
    case 'TIMEOUT': return tr('the folder takes too long to list; type the path', '列出此文件夹耗时过长；请输入路径');
    case 'UNREACHABLE': return tr(`the machine with this folder cannot be reached${detail ? `: ${detail}` : ''}`, `无法连接到此文件夹所在的电脑${detail ? `: ${detail}` : ''}`);
    case 'NOT_FOUND': return tr('this folder is no longer there', '此文件夹已不存在');
    default: return tr(`the files could not be listed${detail ? `: ${detail}` : ''}`, `无法列出文件${detail ? `: ${detail}` : ''}`);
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
  return signal.aborted ? { matches: [] } : fileCompletions(needle, cwd);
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
