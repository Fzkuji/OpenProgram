import { execFileSync } from 'child_process';
import { EventEmitter } from 'events';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import path from 'path';
import { describe, expect, it, vi } from 'vitest';

import { browserOpenCommand, openInBrowser } from '../src/utils/backend.js';
import { clipboardInput } from '../src/utils/clipboard.js';
import { conversationFiles, exportTarget, fileCompletions, mentionPath } from '../src/utils/fileCompletions.js';

describe('opening the browser', () => {
  it('uses a program that exists on each platform', () => {
    const url = 'http://127.0.0.1:18200/#a=1&b=2';
    expect(browserOpenCommand(url, 'darwin')).toEqual(['open', [url]]);
    expect(browserOpenCommand(url, 'linux')).toEqual(['xdg-open', [url]]);
    // `start` is a cmd.exe builtin: spawning it fails with ENOENT.
    expect(browserOpenCommand(url, 'win32'))
      .toEqual(['rundll32', ['url.dll,FileProtocolHandler', url]]);
  });

  it('survives a missing opener, which Node reports after spawn returns', async () => {
    const child = Object.assign(new EventEmitter(), { unref: () => undefined });
    const seen: unknown[] = [];
    openInBrowser('http://127.0.0.1:18200/', (command, args, options) => {
      seen.push(command, args, options);
      return child;
    }, 'win32');
    await new Promise((resolve) => setImmediate(resolve));
    expect(seen).toEqual([
      'rundll32',
      ['url.dll,FileProtocolHandler', 'http://127.0.0.1:18200/'],
      { stdio: 'ignore', detached: true, windowsHide: true },
    ]);
    // An EventEmitter with no 'error' listener throws on emit.
    expect(() => child.emit('error', new Error('spawn xdg-open ENOENT'))).not.toThrow();
  });
});

describe('clipboard helper input', () => {
  it('gives clip.exe UTF-16 with a byte order mark so CJK survives', () => {
    for (const binary of ['clip', 'clip.exe']) {
      const input = clipboardInput(binary, '你好 ok');
      expect(Buffer.isBuffer(input)).toBe(true);
      const bytes = input as Buffer;
      expect([...bytes.subarray(0, 2)]).toEqual([0xff, 0xfe]);
      expect(bytes.subarray(2).toString('utf16le')).toBe('你好 ok');
    }
  });

  it('leaves UTF-8 helpers alone', () => {
    for (const binary of ['pbcopy', 'wl-copy', 'xclip', 'xsel']) {
      expect(clipboardInput(binary, '你好 ok')).toBe('你好 ok');
    }
  });
});

describe('paths typed and shown in the prompt', () => {
  it('writes an @ mention with forward slashes on Windows', () => {
    expect(mentionPath('src\\screens\\REPL.tsx', '\\')).toBe('src/screens/REPL.tsx');
    expect(mentionPath('src/screens/REPL.tsx', '/')).toBe('src/screens/REPL.tsx');
  });

  it('finds a nested file by the path the user types', async () => {
    const root = mkdtempSync(path.join(tmpdir(), 'openprogram-cli-'));
    try {
      mkdirSync(path.join(root, 'src', 'screens'), { recursive: true });
      writeFileSync(path.join(root, 'src', 'screens', 'REPL.tsx'), '');
      for (const typed of ['src\\screens\\re', '.\\src\\screens\\re', './src/screens/re']) {
        expect(await fileCompletions(typed, root)).toEqual(await fileCompletions('src/screens/re', root));
      }
      expect(await fileCompletions('src/screens/re', root))
        .toEqual({ matches: [{ path: 'src/screens/REPL.tsx', isDir: false }] });
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it('leaves out what Git ignores, and offers hidden files', async () => {
    const root = mkdtempSync(path.join(tmpdir(), 'openprogram-cli-'));
    try {
      for (const name of ['.github/x-ci.yml', 'out/x-made.js', 'node_modules/x-left/i.js', 'src/deep/x-a.ts', 'src/ax-b.ts']) {
        mkdirSync(path.dirname(path.join(root, name)), { recursive: true });
        writeFileSync(path.join(root, name), '');
      }
      writeFileSync(path.join(root, '.gitignore'), '/out/\n');
      execFileSync('git', ['init', '-q', root]);
      expect((await fileCompletions('x-', root)).matches.map((match) => match.path))
        .toEqual(['.github/x-ci.yml', 'src/deep/x-a.ts', 'src/ax-b.ts']);
      expect((await fileCompletions('deep', root)).matches).toEqual([
        { path: 'src/deep', isDir: true }, { path: 'src/deep/x-a.ts', isDir: false }]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it('reads a folder in the background, once for the letters typed meanwhile, and says when it is cut', async () => {
    const root = mkdtempSync(path.join(tmpdir(), 'openprogram-cli-'));
    try {
      for (let index = 0; index < 300; index += 1) writeFileSync(path.join(root, `m${index}.txt`), '');
      let answered = false;
      const first = fileCompletions('m', root).then((found) => { answered = true; return found; });
      await new Promise((resolve) => setImmediate(resolve));
      expect(answered, 'the terminal goes on while Git runs').toBe(false);
      const second = fileCompletions('m29', root);
      expect((await first).matches.map((match) => match.path).slice(0, 3)).toEqual(['m0.txt', 'm1.txt', 'm10.txt']);
      // Written after the listing began: the second answer comes from the same one.
      writeFileSync(path.join(root, 'm29-new.txt'), '');
      expect((await second).matches.map((match) => match.path)).toHaveLength(11);
      const other = path.join(root, 'more');
      mkdirSync(path.join(other, 'deep'), { recursive: true });
      for (const name of ['a1', 'a2', 'deep/a3']) writeFileSync(path.join(other, name), '');
      const cut = await fileCompletions('a', other, 12, 2);
      expect(cut.matches.map((match) => match.path)).toEqual(['a1', 'a2']);
      expect(cut.problem).toContain('too many files');
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it('asks the Worker for the files of a conversation, and searches here without one', async () => {
    const root = mkdtempSync(path.join(tmpdir(), 'openprogram-cli-'));
    const asked: string[] = [];
    const answers = (folder: string) => vi.stubGlobal('fetch', async (url: string) => {
      asked.push(url);
      return new Response(JSON.stringify({ root: folder, matches: [{ path: 'src/a.ts', is_dir: false }] }));
    });
    const ask = () => conversationFiles('a', 'c1', new AbortController().signal, root);
    try {
      answers(root);
      expect(await ask()).toEqual({ matches: [{ path: 'src/a.ts', isDir: false }] });
      expect(asked[0]).toContain('/api/file-search?q=a&session_id=c1');
      answers('/srv/app/');
      expect(await ask()).toEqual({ matches: [{ path: '/srv/app/src/a.ts', isDir: false }] });
      // A folder picked from it stays open for more, which is asked for from that folder again.
      await conversationFiles('/srv/app/src/a', 'c1', new AbortController().signal, root);
      expect(asked.at(-1)).toContain('/api/file-search?q=src%2Fa&session_id=c1');
      vi.stubGlobal('fetch', async () => new Response(JSON.stringify({
        root: '/srv/docs', matches: [{ path: 'docs/a.md', is_dir: false, reference: true }],
      })));
      expect(await ask()).toEqual({ matches: [{ path: 'docs/a.md', isDir: false }] });
      vi.stubGlobal('fetch', async () => new Response(JSON.stringify({
        root: '/srv/app', matches: [], incomplete: 'UNREACHABLE', detail: 'machine box is off',
      })));
      expect(await ask()).toEqual({ matches: [], problem: 'the machine with this folder cannot be reached: machine box is off' });
      vi.stubGlobal('fetch', async () => new Response('', { status: 403 }));
      expect((await ask()).problem).toContain('HTTP 403');
      answers('D:\\work');
      expect(await ask()).toEqual({ matches: [{ path: 'D:/work/src/a.ts', isDir: false }] });
      vi.stubGlobal('fetch', async () => { throw new TypeError('fetch failed'); });
      writeFileSync(path.join(root, 'main.ts'), '');
      expect(await ask()).toEqual({ matches: [{ path: 'main.ts', isDir: false }] });
    } finally {
      vi.unstubAllGlobals();
      rmSync(root, { recursive: true, force: true });
    }
  });

  it('keeps a full Windows path given to /export', () => {
    const cwd = 'C:\\Users\\me\\proj';
    expect(exportTarget('C:\\notes\\a.md', cwd, path.win32)).toBe('C:\\notes\\a.md');
    expect(exportTarget('\\\\server\\share\\a.md', cwd, path.win32)).toBe('\\\\server\\share\\a.md');
    expect(exportTarget('out\\a.md', cwd, path.win32)).toBe('C:\\Users\\me\\proj\\out\\a.md');
    expect(exportTarget('/tmp/a.md', '/home/me', path.posix)).toBe('/tmp/a.md');
    expect(exportTarget('a.md', '/home/me', path.posix)).toBe('/home/me/a.md');
  });
});
