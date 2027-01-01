// What stays in the sidebar moves to its new place; only what is new or gone fades.
import assert from 'node:assert/strict';
import test from 'node:test';
import { parseHTML } from 'linkedom';
import { readFileSync } from 'node:fs';
import { Moves } from '../../../lib/motion/moves.ts';
import { WIDE_LIST_PX, columnsFor, fieldPinnedCapFor, lineLayoutFor, lineRoomFor } from '../../../components/sidebar/use-wide-list.ts';

const VIEW = [0, 0, 300, 600];
const box = (key, rect, inner = '', more = '') => `<div data-flip="${key}" data-rect="${rect}" ${more}>${inner}</div>`;

/** A sidebar whose elements stand where `data-rect` says; `change` swaps its list and plays the moves. */
function sidebar(list, { reduced = false } = {}) {
  const { window } = parseHTML(`<html><body><div id="sidebar" data-rect="${VIEW}"><div class="rail-scroll" data-rect="${VIEW}"><div id="convList" data-wide-list="false" data-rect="${VIEW}">${list}</div></div></div></body></html>`);
  const calls = [];
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    reads.count += 1;
    const [left, top, width, height] = (this.dataset.rect ?? '0,0,0,0').split(',').map(Number);
    return { left, top, width, height, right: left + width, bottom: top + height };
  };
  const clock = { progress: 1 };
  const reads = { count: 0 };
  globalThis.DOMRect = class { constructor(left, top, width, height) { Object.assign(this, { left, top, width, height, right: left + width, bottom: top + height }); } };
  window.HTMLElement.prototype.animate = function (frames) {
    let finish;
    const animation = { finished: new Promise((done) => { finish = done; }), cancel() {}, effect: { getComputedTiming: () => clock } };
    calls.push({ el: this, key: this.dataset.flip ?? null, frames, finish });
    return animation;
  };
  for (const border of ['clientLeft', 'clientTop']) Object.defineProperty(window.HTMLElement.prototype, border, { configurable: true, value: 0 });
  Object.defineProperty(window.HTMLElement.prototype, 'clientHeight', { configurable: true, get() { return this.getBoundingClientRect().height; } });
  // Laid out as soon as it is watched.
  globalThis.ResizeObserver = class { constructor(told) { this.told = told; } observe() { queueMicrotask(() => { this.told?.(); this.told = null; }); } disconnect() { this.told = null; } };
  window.matchMedia = () => ({ matches: reduced });
  Object.assign(globalThis, { window, document: window.document, getComputedStyle: () => ({ contentVisibility: 'visible', position: 'static' }) });
  const moves = new Moves({ root: () => document.getElementById('sidebar'), view: '.rail-scroll', list: '#convList', skip: () => '', context: 'data-wide-list' });
  const convList = document.getElementById('convList');
  return {
    calls, clock, reads, moves,
    ghosts: () => convList.querySelector('[data-flip-ghosts]'),
    find: (key) => convList.querySelector(`[data-flip="${key}"]`),
    async change(apply) { moves.capture(); apply(convList); moves.play(); await Promise.resolve(); },
    async end() { for (const call of calls) call.finish(); await new Promise((done) => setTimeout(done)); },
  };
}
const place = (view, key, rect) => { view.find(key).dataset.rect = rect; };
const moved = (view, key) => view.calls.filter((call) => call.key === key && call.frames[0].translate).map((call) => call.frames[0].translate);

test('what stays is drawn from where it was', async () => {
  const view = sidebar(box('chat:a', '0,0,300,30') + box('chat:b', '0,31,300,30'));
  await view.change(() => { place(view, 'chat:a', '0,31,300,30'); place(view, 'chat:b', '0,0,300,30'); });
  assert.deepEqual(moved(view, 'chat:a'), ['0px -31px']);
  assert.deepEqual(moved(view, 'chat:b'), ['0px 31px']);
  assert.equal(view.calls.some((call) => 'opacity' in call.frames[0]), false, 'nothing that stays fades');
});

test('what is in a moving card moves with it, not twice', async () => {
  const view = sidebar(box('project:p', '0,0,300,100', box('chat:a', '0,40,300,30')));
  await view.change(() => { place(view, 'project:p', '0,200,300,100'); place(view, 'chat:a', '0,240,300,30'); });
  assert.deepEqual(moved(view, 'project:p'), ['0px -200px']);
  assert.deepEqual(moved(view, 'chat:a'), []);
});

test('what is in a card pushed out of view, or coming back, keeps its place in the card', async () => {
  const away = sidebar(box('project:p', '0,400,300,100', box('chat:a', '0,440,300,30')));
  await away.change(() => { place(away, 'project:p', '0,700,300,100'); place(away, 'chat:a', '0,740,300,30'); });
  assert.deepEqual(moved(away, 'project:p'), ['0px -300px']);
  assert.deepEqual(moved(away, 'chat:a'), []);
  const back = sidebar(box('project:p', '0,700,300,100', box('chat:a', '0,740,300,30')));
  await back.change(() => { place(back, 'project:p', '0,400,300,100'); place(back, 'chat:a', '0,440,300,30'); });
  assert.deepEqual(moved(back, 'project:p'), ['0px 300px']);
  assert.deepEqual(moved(back, 'chat:a'), []);
});

test('a chat in view that goes to a card out of view is seen leaving for its place in it', async () => {
  const view = sidebar(box('chat:a', '0,400,300,30') + box('project:p', '0,900,300,100'));
  globalThis.getComputedStyle = () => ({ contentVisibility: 'auto', position: 'static' });
  await view.change((list) => { list.innerHTML = box('project:p', '0,700,300,100', box('chat:a', '12,740,276,30')); });
  assert.deepEqual(moved(view, 'project:p'), [], 'the card is out of view before and after');
  assert.deepEqual(moved(view, 'chat:a'), ['-12px -340px']);
  assert.equal(view.find('project:p').style.contentVisibility, 'visible', 'what is in it is drawn on the way');
  await view.end();
  assert.equal(view.find('project:p').style.contentVisibility, '');
});

test('a thing drawn anew under the same key is the same thing', async () => {
  const view = sidebar(box('chat:a', '0,0,300,30'));
  await view.change((list) => { list.innerHTML = box('chat:a', '0,90,300,30'); });
  assert.deepEqual(moved(view, 'chat:a'), ['0px -90px']);
  assert.equal(view.ghosts(), null, 'no copy of it fades out');
});

test('a row that becomes a square morphs directly from the row\'s mark without fading in', async () => {
  const view = sidebar(box('chat:a', '0,0,300,30', '<span data-flip-point=""><i data-flip-glyph="dot"></i></span>', 'data-flip-mark="17"'));
  await view.change((list) => { list.innerHTML = box('chat:a', '100,200,11,11', '', 'data-square="a"'); });
  // The mark is at 17,15 and the square's middle at 105.5,205.5.
  assert.deepEqual(moved(view, 'chat:a'), ['-88.5px -190.5px']);
  const morph = view.calls.find((call) => call.key === 'chat:a' && call.frames[0].translate);
  assert.equal(morph.frames[0].borderRadius, '5.5px', 'starts as a circle matching the dot');
  assert.equal(morph.frames[1].borderRadius, '3px', 'ends as a rounded square');
  assert.equal(view.calls.some((call) => call.key === 'chat:a' && 'opacity' in call.frames[0]), false, 'square stays at full opacity');
  // The leaving row ghost hides its dot glyph so only the row words fade out.
  const ghostGlyph = view.ghosts().querySelector('[data-flip-glyph="dot"]');
  assert.equal(ghostGlyph.style.visibility, 'hidden');
});

test('a square that becomes a row morphs directly into the row\'s glyph; visible siblings fade in and hidden actions stay hidden', async () => {
  const view = sidebar(box('chat:a', '100,200,11,11', '', 'data-square="a"'));
  globalThis.getComputedStyle = (el) => ({
    contentVisibility: 'visible',
    position: 'static',
    opacity: el?.dataset?.hidden === '1' ? '0' : '1',
    width: el?.dataset?.flipGlyph === 'dot' ? '8px' : '11px',
    height: el?.dataset?.flipGlyph === 'dot' ? '8px' : '11px',
    borderRadius: el?.hasAttribute?.('data-square') ? '3px' : '4px',
    backgroundColor: el?.hasAttribute?.('data-square') ? 'rgb(140, 140, 148)' : 'rgb(120, 120, 128)',
  });
  await view.change((list) => {
    list.innerHTML = box(
      'chat:a',
      '0,0,300,30',
      '<span data-flip-point=""><span data-flip-glyph="dot"></span></span><span class="title">Title</span><button data-hidden="1"></button>',
      'data-flip-mark="17"',
    );
  });
  assert.deepEqual(moved(view, 'chat:a'), [], 'the row itself does not travel');
  assert.equal(view.ghosts(), null, 'no ghost square fades out');
  const glyph = view.find('chat:a').querySelector('[data-flip-glyph="dot"]');
  const morph = view.calls.find((call) => call.el === glyph && call.frames[0].translate);
  assert.equal(morph.frames[0].translate, '88.5px 190.5px', 'starts centered on the square');
  assert.equal(morph.frames[1].translate, '0px 0px', 'lands centered in the row mark');
  assert.equal(morph.frames[0].scale, '1.375 1.375', 'starts at square size (11/8)');
  assert.equal(morph.frames[1].borderRadius, '4px', 'ends as an 8px circle');
  assert.equal(view.calls.some((call) => call.el === glyph && 'opacity' in call.frames[0]), false, 'glyph never fades out or in');
  const title = view.find('chat:a').querySelector('.title');
  const hiddenBtn = view.find('chat:a').querySelector('[data-hidden="1"]');
  assert.ok(view.calls.some((call) => call.el === title && call.frames[0].opacity === 0), 'row title fades in');
  assert.equal(view.calls.some((call) => call.el === hiddenBtn), false, 'hover-only hidden action button is not faded to 1');
  const point = view.find('chat:a').querySelector('[data-flip-point]');
  assert.equal(point.getAttribute('data-flip-guide-enter'), '');
  // Back again half way: starts from the dot's exact mid-flight position.
  view.clock.progress = 0.5;
  view.calls.length = 0;
  await view.change((list) => { list.innerHTML = box('chat:a', '100,200,11,11', '', 'data-square="a"'); });
  assert.deepEqual(moved(view, 'chat:a'), ['-44.25px -95.25px']);
});

test('a row that becomes a square leaves its words, which fade where they stood', async () => {
  const view = sidebar(box('chat:a', '0,0,300,30', '<span data-flip-point=""><i data-flip-glyph="dot"></i></span>', 'data-flip-mark="17"'));
  await view.change((list) => { list.innerHTML = box('chat:a', '100,200,11,11', '', 'data-square="a"'); });
  const copy = view.ghosts().firstElementChild;
  assert.deepEqual([copy.style.left, copy.style.top, copy.style.width], ['0px', '0px', '300px']);
  assert.deepEqual(view.calls.filter((call) => call.el === copy).map((call) => call.frames[1]), [{ translate: '0px 0px' }, { opacity: 0 }]);
});

test('a growing project card clips its expanding edges with overflow:clip and counter-translate', async () => {
  const cardSq = box(
    'project:p',
    '0,0,200,120',
    box('card:p', '0,0,200,120', '', 'data-flip-size="scale"')
      + '<div class="hdr">p</div>'
      + box('in:p', '8,38,184,74', '<div class="squares">' + box('chat:a', '16,42,11,11', '', 'data-square="a"') + '</div>', 'data-flip-wipe=""'),
  );
  const view = sidebar(cardSq);
  await view.change((list) => {
    list.innerHTML = box(
      'project:p',
      '0,0,300,200',
      box('card:p', '0,0,300,200', '', 'data-flip-size="scale"')
        + '<div class="hdr">p</div>'
        + box('in:p', '8,38,284,130', '<div class="kids">' + box('chat:a', '8,38,284,30', '<span data-flip-point=""><i data-flip-glyph="dot"></i></span>', 'data-flip-mark="16"') + '</div>', 'data-flip-wipe=""')
        + box('more:p', '8,170,284,22', '<button>Show more</button>', 'data-flip-wipe=""'),
    );
  });
  const card = view.find('project:p');
  assert.equal(card.style.overflowX, 'clip');
  assert.equal(card.style.overflowY, 'clip');
  assert.deepEqual(moved(view, 'project:p'), ['-100px -80px'], 'card clips from old size to new size');
  assert.deepEqual(moved(view, 'card:p'), ['100px 80px'], 'card background counter-translates back to origin');
  assert.equal(view.find('in:p').style.overflowX, 'clip', 'row body preserves 8px right padding while widening');
  await view.end();
  assert.equal(card.style.overflowX, '');
  assert.equal(card.style.overflowY, '');
  assert.equal(view.find('in:p').style.overflowX, '');
});

test('only what is new fades in, and only what is gone fades out, where it stood', async () => {
  const view = sidebar(box('chat:a', '0,0,300,30') + box('chat:gone', '0,31,300,30'));
  await view.change((list) => { view.find('chat:gone').remove(); list.insertAdjacentHTML('beforeend', box('chat:new', '0,62,300,30')); });
  assert.deepEqual(view.calls.filter((call) => call.key === 'chat:new').map((call) => call.frames[0]), [{ opacity: 0 }]);
  const ghost = view.ghosts().querySelector('[data-flip="chat:gone"]').parentElement;
  assert.match(ghost.style.cssText, /top:\s*31px/);
  await view.end();
  assert.equal(view.ghosts(), null, 'the copies are gone once it has played');
});

test('what comes in right under something that moves comes in with it', async () => {
  const rows = (a, b) => box('project:p', '0,0,300,90', box('chat:a', `0,${a},300,30`) + b);
  const view = sidebar(rows(31, ''));
  await view.change((list) => { list.innerHTML = rows(0, box('chat:new', '0,31,300,30')); });
  assert.deepEqual(moved(view, 'chat:a'), ['0px 31px']);
  assert.deepEqual(moved(view, 'chat:new'), ['0px 31px'], 'they are never drawn over each other');
});

test('a chat that goes into a new group goes over the rest, and does not fade in with the group', async () => {
  const view = sidebar(box('section:b', '0,0,300,60', box('chat:a', '0,0,300,30') + box('chat:b', '0,31,300,30')));
  await view.change((list) => {
    list.innerHTML = box('section:pinned', '0,0,300,60', '<h3></h3>' + box('chat:b', '0,30,300,30')) + box('section:b', '0,70,300,30', box('chat:a', '0,70,300,30'));
  });
  const fades = view.calls.filter((call) => 'opacity' in call.frames[0]).map((call) => call.el.localName);
  assert.deepEqual(fades, ['h3'], 'only what is new in it');
  const lifted = () => ['section:pinned', 'chat:b', 'section:b', 'chat:a'].map((key) => view.find(key).getAttribute('data-flip-lifted'));
  assert.deepEqual(lifted(), ['host', '', null, null]);
  assert.equal(view.find('chat:b').style.zIndex, '1');
  await view.end();
  assert.deepEqual(lifted(), [null, null, null, null]);
  assert.equal(view.find('chat:b').style.zIndex, '');
});

test('a link of the line that becomes a row is carried over everything, from its left end', async () => {
  const view = sidebar(box('link:a', '40,0,30,30'));
  await view.change((list) => { list.innerHTML = box('link:a', '0,100,300,30', '', 'data-flip-carry="row"'); });
  const copy = document.querySelector('#sidebar > [data-flip-ghosts] > [data-flip-carried]');
  const frames = view.calls.filter((call) => call.el === copy).map((call) => call.frames[0]);
  assert.deepEqual(frames, [{ translate: '40px -100px' }, { clipPath: 'inset(0px 270px 0px 0px)' }]);
  assert.equal(view.calls.some((call) => call.el === copy && ('width' in call.frames[0] || 'height' in call.frames[0])), false, 'carried row reveals via GPU clip-path, not layout width/height');
  assert.equal(view.calls.some((call) => call.key === 'link:a' && call.frames[0].width), false, 'the row itself has its size');
});

test('a change in the middle of a move goes on from where things are, without measuring them', async () => {
  const view = sidebar(box('chat:a', '0,0,300,30') + box('chat:b', '0,100,300,30'));
  await view.change(() => place(view, 'chat:a', '0,200,300,30'));
  // Half way: it is drawn at 100.
  view.clock.progress = 0.5;
  view.calls.length = view.reads.count = 0;
  view.moves.capture('[data-flip="other"]');
  assert.equal(view.reads.count, 0);
  place(view, 'chat:a', '0,40,300,30');
  view.moves.play();
  await Promise.resolve();
  assert.deepEqual(moved(view, 'chat:a'), ['0px 60px']);
  assert.deepEqual(moved(view, 'chat:b'), [], 'what stood still stands still');
});

test('nothing is animated where nothing can be seen to move', async () => {
  const still = sidebar(box('chat:a', '0,0,300,30'));
  await still.change(() => {});
  assert.equal(still.calls.length, 0, 'nothing moved');
  const below = sidebar(box('chat:a', '0,900,300,30'));
  await below.change(() => place(below, 'chat:a', '0,1200,300,30'));
  assert.equal(below.calls.length, 0, 'out of view before and after');
  const reduced = sidebar(box('chat:a', '0,0,300,30'), { reduced: true });
  await reduced.change(() => place(reduced, 'chat:a', '0,90,300,30'));
  assert.equal(reduced.calls.length, 0, 'the system asks for less motion');
});

test('a wide list starts at 1.5x default sidebar width (400px list) and adds columns as 214px cards fit', () => {
  assert.equal(WIDE_LIST_PX, 400);
  assert.deepEqual([300, 399, 400, 520, 673, 674, 896].map(columnsFor), [0, 0, 2, 2, 2, 3, 4]);
  // At 400px+ two columns keep at least 188px per card; 3+ columns keep at least 214px per card.
  for (let width = 400; width < 1200; width += 1) {
    const columns = columnsFor(width);
    const minCard = columns === 2 ? 188 : 214;
    assert.ok((width - 16 - 8 * (columns - 1)) / columns >= minCard, `${width}px`);
  }
});

test('wide nav line keeps Search bounded, collapses it to a button before hiding pinned items, and preserves DOM order', () => {
  // Spacious wide line: Search is a field.
  assert.equal(lineLayoutFor(608, 1).searchField, true);
  // Tight boundary (5 pinned -> 11*32 + 8 + 120 = 480px): 480 stays field, 479 collapses to button.
  assert.equal(fieldPinnedCapFor(480), 5);
  assert.equal(lineLayoutFor(480, 5).searchField, true);
  assert.equal(lineLayoutFor(479, 5).searchField, false);
  // Once Search collapses to a 30px button at 479px, all 5 pinned items still fit without overflow.
  assert.ok(lineLayoutFor(479, 5).pinnedRoom >= 5);
  // At 400px (narrowest wide sidebar), Search-as-button leaves room for 5 pinned slots before `...`.
  assert.equal(lineRoomFor(400), 5);
  assert.equal(lineLayoutFor(400, 2).searchField, true);
  assert.equal(lineLayoutFor(400, 3).searchField, false);

  // CSS enforces natural DOM order (no order overrides), bounded Search width (180px),
  // and uniform 8px card-edge insets on header, navLine (+ button), and toolbar.
  const css = readFileSync(new URL('../../../components/sidebar/sidebar.module.css', import.meta.url), 'utf8');
  const navLineSection = css.slice(css.indexOf('.navLine {'), css.indexOf('/* Closing:'));
  assert.equal(/\border\s*:/.test(navLineSection), false, 'navLine relies on natural DOM order');
  assert.match(navLineSection, /padding:\s*8px 8px 2px/);
  assert.doesNotMatch(navLineSection, /#navNewChat[\s\S]*margin-left:\s*-/);
  assert.match(navLineSection, /#navSearch\[data-search-field\][\s\S]*flex:\s*0 1 180px/);
  assert.match(navLineSection, /\.rail-row:not\(\[data-search-field\]\)/);
  assert.doesNotMatch(css, /\.wideRail\s*:global\(\.rail-wordmark\)/);
  assert.doesNotMatch(css, /\.wideRail:not\(:global\(\.collapsed\)\)\s*:global\(\.rail-header\)/);
  assert.doesNotMatch(css, /\.list\[data-wide-list="true"\]\s*\.toolbar\s*\{[^}]*padding-right:\s*4px/);
});

test('the highlight goes to the opened chat by its place alone, and lands on it', async () => {
  const mark = (rect) => box('current', rect, '', 'data-flip-size data-flip-carry');
  const view = sidebar(box('chat:a', '0,0,300,30', mark('0,0,300,30')) + box('chat:b', '0,93,300,30'));
  await view.change(() => { view.find('current').remove(); view.find('chat:b').innerHTML = mark('0,93,300,30'); });
  const copy = view.ghosts().firstElementChild;
  assert.deepEqual([copy.style.left, copy.style.top, copy.style.width, copy.style.height], ['0px', '93px', '300px', '30px']);
  const frames = view.calls.filter((call) => call.el === copy).map((call) => call.frames);
  // A size in it would have the page draw each frame, and stop while the chat loads.
  assert.deepEqual(frames, [[{ translate: '0px -93px' }, { translate: '0px 0px' }]]);
  await view.end();
  assert.equal(view.ghosts(), null, 'the copy leaves nothing behind');
});

const held = (rect, inner) => box('in:p', rect, `<div data-run>${inner}</div>`, 'data-flip-wipe');
const ways = (view, el) => view.calls.filter((call) => call.el === el).map((call) => call.frames);

test('a section that opens uncovers what it holds with its lower edge, and nothing in it fades', async () => {
  const view = sidebar(box('project:p', '0,0,300,30') + box('project:q', '0,31,300,30'));
  await view.change(() => {
    view.find('project:p').innerHTML = held('0,31,300,60', box('chat:a', '0,31,300,30') + box('chat:b', '0,61,300,30'));
    place(view, 'project:p', '0,0,300,91'); place(view, 'project:q', '0,92,300,30');
  });
  const edge = view.find('in:p');
  // 61px are still covered at the start, none at the end; 8px past the edge may show.
  assert.deepEqual(ways(view, edge), [[{ translate: '0px -69px' }, { translate: '0px -8px' }]]);
  assert.deepEqual(ways(view, edge.firstElementChild), [[{ translate: '0px 69px' }, { translate: '0px 8px' }]], 'what it holds stands still');
  assert.equal(view.calls.some((call) => 'opacity' in call.frames[0]), false);
  assert.equal(edge.style.overflow, 'clip');
  await view.end();
  assert.ok(!edge.style.overflow);
});

test('a section that folds covers what it held, and opened again on the way it takes the copy away', async () => {
  const view = sidebar(box('project:p', '0,0,300,91', held('0,31,300,60', box('chat:a', '0,31,300,30'))) + box('project:q', '0,92,300,30'));
  const inside = view.find('in:p');
  await view.change(() => { inside.remove(); place(view, 'project:p', '0,0,300,30'); place(view, 'project:q', '0,31,300,30'); });
  const copy = view.ghosts().firstElementChild;
  assert.deepEqual(ways(view, copy), [[{ translate: '0px -8px' }, { translate: '0px -69px' }]]);
  assert.equal(view.calls.some((call) => 'opacity' in call.frames[0]), false);
  view.clock.progress = 0.5;
  await view.change(() => { view.find('project:p').append(inside); place(view, 'project:p', '0,0,300,91'); place(view, 'project:q', '0,92,300,30'); });
  assert.equal(copy.parentElement, null);
  // Half of it was covered: it goes on from there.
  assert.deepEqual(ways(view, inside).at(-1)[0], { translate: '0px -38.5px' });
});

test('more chats are uncovered by the edge of the chats, above the line under them', async () => {
  const more = (rect) => box('more:p', rect, '', 'data-flip-wipe');
  const view = sidebar(box('project:p', '0,0,300,86', held('0,31,300,30', box('chat:a', '0,31,300,30')) + more('0,62,300,24')));
  await view.change(() => {
    view.find('in:p').firstElementChild.insertAdjacentHTML('beforeend', box('chat:b', '0,62,300,30'));
    place(view, 'in:p', '0,31,300,61'); place(view, 'more:p', '0,93,300,24'); place(view, 'project:p', '0,0,300,117');
  });
  assert.deepEqual(ways(view, view.find('in:p')), [[{ translate: '0px -39px' }, { translate: '0px -8px' }]]);
  assert.deepEqual(moved(view, 'more:p'), ['0px -31px']);
});

test('a filter that takes chats from between others fades them in one copy, and the rest move up', async () => {
  const rows = ['a', 'b', 'c', 'd'].map((id, n) => box(`chat:${id}`, `0,${31 + n * 31},300,30`)).join('');
  const view = sidebar(box('project:p', '0,0,300,155', held('0,31,300,123', rows)) + box('project:q', '0,156,300,30'));
  await view.change(() => {
    for (const id of ['a', 'c']) view.find(`chat:${id}`).remove();
    place(view, 'chat:b', '0,31,300,30'); place(view, 'chat:d', '0,62,300,30');
    place(view, 'in:p', '0,31,300,61'); place(view, 'project:p', '0,0,300,93'); place(view, 'project:q', '0,94,300,30');
  });
  assert.equal(view.ghosts().children.length, 1);
  assert.equal(view.ghosts().querySelectorAll('[data-flip]').length, 2);
  assert.equal(view.calls.filter((call) => 'opacity' in call.frames[0]).length, 1);
  assert.deepEqual(moved(view, 'chat:b'), ['0px 31px']);
  assert.deepEqual(moved(view, 'chat:d'), ['0px 62px']);
});

test('a copy that fades does not draw what is still in the page', async () => {
  const view = sidebar(box('section:s', '0,0,300,100', box('project:p', '0,40,300,30')));
  await view.change((list) => { list.innerHTML = box('project:p', '0,0,300,30'); });
  assert.equal(view.ghosts().querySelector('[data-flip="project:p"]').style.visibility, 'hidden');
});
