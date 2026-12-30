import assert from 'node:assert/strict';
import test from 'node:test';
import React, { act, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { parseHTML } from 'linkedom';
import { installLoader } from '../../../_support/load.mjs';

const rootURL = new URL('../../../../', import.meta.url);
installLoader({
  stubs: {
    '@/lib/i18n': 'export const useTranslation=()=>({text:x=>x}); export const translateText=(en)=>en;',
    '@/components/files/file-type-icon': 'export const FileTypeIcon=()=>null;',
    '@/components/solar-icons': 'export const SolarIcon=({name})=>name;',
    '@/components/center-tabs/strip/tab-favicon': 'export const TabFavicon=()=>null;',
  },
});

const { expandAtMentions, isRichMentionToken } = await import(
  new URL('components/chat/composer/attach/mention/at-mention.ts', rootURL)
);
const {
  matchContextShortcuts,
  mentionInsert,
  mentionKey,
  parseMentionMode,
} = await import(new URL('components/chat/composer/attach/mention/mention-sources.ts', rootURL));
const { inlineChips } = await import(new URL('lib/chat/markdown/markdown-live-preview.ts', rootURL));
const { useFileMention } = await import(new URL('components/chat/composer/attach/mention/use-file-mention.ts', rootURL));
const { useComposerKeyDown } = await import(new URL('components/chat/composer/input/use-composer-keydown.ts', rootURL));
const { FileMenu } = await import(new URL('components/chat/composer/attach/mention/file-menu.tsx', rootURL));

test('parseMentionMode and matchContextShortcuts filter rich categories cleanly', () => {
  assert.deepEqual(parseMentionMode('symbol:calc'), { mode: 'symbol', query: 'calc' });
  assert.deepEqual(parseMentionMode('SYM:Tax'), { mode: 'symbol', query: 'Tax' });
  assert.deepEqual(parseMentionMode('git:main'), { mode: 'git', query: 'main' });
  assert.deepEqual(parseMentionMode('agent:ver'), { mode: 'agent', query: 'ver' });
  assert.deepEqual(parseMentionMode('src/main.py'), { mode: 'default', query: 'src/main.py' });

  // Bare @ offers all 5 shortcuts
  const all = matchContextShortcuts('');
  assert.equal(all.length, 5);
  assert.deepEqual(all.map(mentionKey), [
    'category:symbol',
    'git:@diff',
    'git:@staged',
    'category:git',
    'category:agent',
  ]);

  // 1-char queries and path queries stay pure file searches
  assert.deepEqual(matchContextShortcuts('a'), []);
  assert.deepEqual(matchContextShortcuts('src/diff'), []);

  // 2+ char prefix matches narrow cleanly
  assert.deepEqual(matchContextShortcuts('sy').map(mentionKey), ['category:symbol']);
  assert.deepEqual(matchContextShortcuts('di').map(mentionKey), ['git:@diff']);
  assert.deepEqual(matchContextShortcuts('st').map(mentionKey), ['git:@staged']);
  assert.deepEqual(matchContextShortcuts('ag').map(mentionKey), ['category:agent']);
  assert.deepEqual(matchContextShortcuts('gi').map(mentionKey), ['git:@diff', 'git:@staged', 'category:git']);
});

test('mentionInsert and mentionKey format symbol, git, agent, and category items', () => {
  const sym = {
    kind: 'symbol',
    name: 'calculate_tax',
    qualname: 'Tax.calculate_tax',
    symbolKind: 'method',
    file: 'src/tax.py',
    line: 10,
    end_line: 20,
    signature: '(amount)',
  };
  assert.equal(mentionInsert(sym), '@symbol:src/tax.py#Tax.calculate_tax ');
  assert.equal(mentionKey(sym), 'symbol:src/tax.py:Tax.calculate_tax:10');

  const spacedSym = { ...sym, file: 'docs/my file.py' };
  assert.equal(mentionInsert(spacedSym), '@"symbol:docs/my file.py#Tax.calculate_tax" ');

  const gitItem = { kind: 'git', ref: 'main', token: '@git:main', label: 'main', description: 'Main branch', gitKind: 'ref' };
  assert.equal(mentionInsert(gitItem), '@git:main ');
  assert.equal(mentionKey(gitItem), 'git:@git:main');

  const agentItem = {
    kind: 'agent',
    id: 'verifier',
    name: 'Verifier',
    description: 'Read-only auditor',
    builtin: true,
    readOnly: true,
    source: 'builtin',
  };
  assert.equal(mentionInsert(agentItem), '@agent:verifier ');
  assert.equal(mentionKey(agentItem), 'agent:verifier');

  const cat = matchContextShortcuts('sy')[0];
  assert.equal(mentionInsert(cat), '@symbol:');
});

test('expandAtMentions skips rich context mentions while resolving ordinary @file paths', async () => {
  assert.equal(isRichMentionToken('symbol:tax.py#calculate_tax'), true);
  assert.equal(isRichMentionToken('diff'), true);
  assert.equal(isRichMentionToken('diff，顺便问'), true);
  assert.equal(isRichMentionToken('staged.'), true);
  assert.equal(isRichMentionToken('git:HEAD~1'), true);
  assert.equal(isRichMentionToken('agent:verifier'), true);
  assert.equal(isRichMentionToken('agent:explorer。'), true);
  assert.equal(isRichMentionToken('symbol:'), false);
  assert.equal(isRichMentionToken('src/main.py'), false);

  const originalFetch = globalThis.fetch;
  const asked = [];
  globalThis.fetch = async (url) => {
    asked.push(new URL(url, 'http://worker').searchParams.get('path'));
    return { ok: true, json: async () => ({ path: '/repo/src/main.py', size: 2048 }) };
  };
  try {
    const src = 'Check @src/main.py with @symbol:tax.py#calculate_tax @diff @staged @git:log @agent:verifier';
    const out = await expandAtMentions(src, { sessionId: 's1' });
    assert.deepEqual(asked, ['src/main.py']);
    assert.deepEqual(out.expanded, ['src/main.py']);
    assert.deepEqual(out.missing, []);
    assert.match(out.text, /\[attachment: main\.py \(py, 2 KB\) @ \/repo\/src\/main\.py\]/);
    assert.ok(out.text.includes('@symbol:tax.py#calculate_tax'));
    assert.ok(out.text.includes('@diff @staged @git:log @agent:verifier'));

    // CJK punctuation immediately following rich mentions must NOT fall through to /api/file-resolve
    asked.length = 0;
    const cjk = '帮我看下 @diff，顺便问 @agent:explorer。并看 @src/main.py';
    const cjkOut = await expandAtMentions(cjk, { sessionId: 's1' });
    assert.deepEqual(asked, ['src/main.py']);
    assert.deepEqual(cjkOut.missing, []);
    assert.ok(cjkOut.text.includes('@diff，顺便问'));
    assert.ok(cjkOut.text.includes('@agent:explorer。'));
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('inlineChips classifies finished symbol, git, agent, and file mentions', () => {
  const src =
    'See @symbol:src/tax.py#Tax.rate and @"symbol:my dir/a.py#fn" with @diff @staged @git:HEAD~1 @agent:verifier @src/app/page.tsx end';
  const chips = inlineChips(src);
  assert.deepEqual(
    chips.map((c) => [c.kind, c.label, c.detail ?? null]),
    [
      ['symbol', 'Tax.rate', 'src/tax.py#Tax.rate'],
      ['symbol', 'fn', 'my dir/a.py#fn'],
      ['git', 'diff', null],
      ['git', 'staged', null],
      ['git', 'git:HEAD~1', null],
      ['agent', 'verifier', null],
      ['file', '…/app/page.tsx', null],
    ],
  );

  // CJK punctuation immediately terminating rich mentions renders clean chips
  const cjkChips = inlineChips('帮我看下 @diff，顺便问 @agent:explorer。还有 @symbol:src/tax.py#rate，结束');
  assert.deepEqual(
    cjkChips.map((c) => [c.kind, c.label, c.detail ?? null]),
    [
      ['git', 'diff', null],
      ['agent', 'explorer', null],
      ['symbol', 'rate', 'src/tax.py#rate'],
    ],
  );
});

async function fixture(t, run) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const keys = ['window', 'document', 'HTMLElement', 'fetch', 'requestAnimationFrame', 'IS_REACT_ACT_ENVIRONMENT', 'innerWidth', 'innerHeight'];
  const previous = Object.fromEntries(keys.map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)]));
  const { window, document } = parseHTML('<html><body></body></html>');
  window.innerWidth = 1280;
  window.innerHeight = 800;
  const requests = [];
  let latest;
  let submits = 0;
  Object.assign(globalThis, {
    window,
    document,
    HTMLElement: window.HTMLElement,
    IS_REACT_ACT_ENVIRONMENT: true,
    requestAnimationFrame: (fn) => fn(),
    fetch: (url) => new Promise((resolve) => requests.push({ url: String(url), resolve })),
  });
  function Probe() {
    const [input, setInput] = useState('');
    const ref = useRef(null);
    const mention = useFileMention({ input, setInput, textareaRef: ref, scope: { sessionId: 's1' } });
    const keydown = useComposerKeyDown({
      input,
      setInput,
      fileMention: mention,
      historyRecall: { historyIndex: -1, recallPrevious: () => false },
      slash: { visible: false },
      selectSlashCommand: () => { throw Error('unexpected slash'); },
      submit: () => { submits++; },
    });
    latest = { mention, input, setInput, keydown };
    return React.createElement(
      React.Fragment,
      null,
      React.createElement('textarea', { ref, value: input, onChange: (e) => setInput(e.target.value), onKeyDown: keydown }),
      React.createElement(FileMenu, {
        items: mention.fileMatches,
        selectedIndex: mention.fileMenuIndex,
        position: mention.fileMenuPos,
        onHover: mention.setFileMenuIndex,
        onPick: mention.pickFile,
        loading: mention.fileMenuLoading,
        query: mention.atToken?.partial ?? '',
        problem: mention.fileMenuProblem,
        note: mention.fileMenuNote,
      }),
    );
  }
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(() => root.render(React.createElement(Probe)));
    await run({
      requests,
      submits: () => submits,
      read: () => latest,
      set: async (input) => act(() => { latest.setInput(input); latest.mention.setCaretPos(input.length); }),
      tick: async () => act(() => t.mock.timers.tick(100)),
      replyJson: async (i, body) => act(() => requests[i].resolve(Response.json(body))),
      key: async (key, extra = {}) => {
        let prevented = false;
        await act(() => latest.keydown({
          key,
          nativeEvent: {},
          currentTarget: host.querySelector('textarea'),
          preventDefault() { prevented = true; },
          ...extra,
        }));
        return prevented;
      },
      document,
    });
  } finally {
    await act(() => root.unmount());
    host.remove();
    t.mock.timers.reset();
    for (const k of keys) {
      if (previous[k]) Object.defineProperty(globalThis, k, previous[k]);
      else delete globalThis[k];
    }
  }
}

test('category shortcut transitions into @symbol: search, shows warming state, and picks with keyboard', (t) =>
  fixture(t, async (f) => {
    await f.set('@sy');
    await f.tick();
    assert.match(f.requests[0].url, /\/api\/file-search\?/);
    await f.replyJson(0, { matches: [] });
    // Selecting @symbol: prefix keeps menu open and transitions to /api/symbol-search
    assert.equal(f.read().mention.fileMatches[0].kind, 'category');
    await f.key('Enter');
    assert.equal(f.read().input, '@symbol:');
    assert.equal(f.submits(), 0);

    // Cold warming response shows friendly background indexing status
    await f.tick();
    assert.match(f.requests[1].url, /\/api\/symbol-search\?/);
    await f.replyJson(1, { symbols: [], warm: false, warming: true });
    assert.match(f.document.querySelector('[role=listbox]').textContent, /Indexing symbols in the background/);

    // Typing query returns warm symbols; ArrowDown + Tab picks second symbol
    await f.set('@symbol:calc');
    await f.tick();
    assert.match(f.requests[2].url, /\/api\/symbol-search\?.*q=calc/);
    await f.replyJson(2, {
      warm: true,
      warming: false,
      symbols: [
        { name: 'calc_a', qualname: 'calc_a', kind: 'function', file: 'a.py', line: 1, end_line: 3, signature: '()' },
        { name: 'calc_b', qualname: 'Tax.calc_b', kind: 'method', file: 'src/tax.py', line: 5, end_line: 9, signature: '(x)' },
      ],
    });
    assert.equal(f.read().mention.fileMatches.length, 2);
    await f.key('ArrowDown');
    assert.equal(f.read().mention.fileMenuIndex, 1);
    await f.key('Tab');
    assert.equal(f.read().input, '@symbol:src/tax.py#Tax.calc_b ');
    assert.equal(f.submits(), 0);
  }),
);

test('@git: and @agent: modes fetch their endpoints and support keyboard selection + Escape', (t) =>
  fixture(t, async (f) => {
    await f.set('@git:ma');
    await f.tick();
    assert.match(f.requests[0].url, /\/api\/git-mentions\?.*q=ma/);
    await f.replyJson(0, {
      is_git: true,
      items: [
        { ref: 'main', token: '@git:main', label: 'main', description: 'Initial commit', git_kind: 'ref' },
      ],
    });
    await f.key('Enter');
    assert.equal(f.read().input, '@git:main ');

    // Non-git repo explains cleanly
    await f.set('@git:');
    await f.tick();
    await f.replyJson(1, { is_git: false, items: [] });
    assert.match(f.document.querySelector('[role=listbox]').textContent, /Not a Git repository/);
    assert.equal(await f.key('Escape'), true);
    assert.equal(f.document.querySelector('[role=listbox]'), null);

    // @agent: lists explorer/verifier and inserts cleanly
    await f.set('@agent:ver');
    await f.tick();
    assert.match(f.requests[2].url, /\/api\/agent-mentions\?.*q=ver/);
    await f.replyJson(2, {
      agents: [
        { id: 'explorer', name: 'Explorer', description: 'Scout', builtin: true, read_only: true, source: 'builtin' },
        { id: 'verifier', name: 'Verifier', description: 'Auditor', builtin: true, read_only: true, source: 'builtin' },
      ],
    });
    await f.key('ArrowDown');
    await f.key('ArrowUp');
    await f.key('ArrowDown');
    await f.key('Enter');
    assert.equal(f.read().input, '@agent:verifier ');
    assert.equal(f.submits(), 0);
  }),
);
