import assert from 'node:assert/strict';
import test from 'node:test';

import {
  createVimState, resetVimState, vimInsertBaseline, vimKey, vimModeLabel,
} from '../../lib/vim/vim.ts';

/** "ab|c" is text "abc" with the cursor before "c". */
function parse(marked) {
  const cursor = marked.indexOf('|');
  return { text: marked.replace('|', ''), cursor };
}
function show(buffer) {
  return buffer.text.slice(0, buffer.cursor) + '|' + buffer.text.slice(buffer.cursor);
}
const NAMED = new Set(['Escape', 'Enter', 'Backspace', 'ctrl+r']);
/** Keys as a string ("dw"), or an array for named keys. */
function keysOf(keys) {
  return Array.isArray(keys) ? keys : [...keys];
}

/** A NORMAL-mode machine on `marked`, after running `keys`. */
function run(marked, keys, state = { ...createVimState(), mode: 'normal' }) {
  let buffer = parse(marked);
  let handled = [];
  for (const key of keysOf(keys)) {
    const result = vimKey(state, buffer, key);
    state = result.state;
    buffer = result.buffer;
    handled.push(result.handled);
  }
  return { state, buffer, shown: show(buffer), handled };
}

/** Type `text` in INSERT mode the way a host would: at the cursor. */
function type(session, text) {
  const { buffer } = session;
  const next = buffer.text.slice(0, buffer.cursor) + text + buffer.text.slice(buffer.cursor);
  return { ...session, buffer: { text: next, cursor: buffer.cursor + text.length } };
}
function press(session, keys) {
  let { state, buffer } = session;
  for (const key of keysOf(keys)) ({ state, buffer } = vimKey(state, buffer, key));
  return { state, buffer, shown: show({ ...buffer }) };
}

test('starts in INSERT and takes only Escape there', () => {
  const state = createVimState();
  assert.equal(state.mode, 'insert');
  assert.equal(vimModeLabel(state.mode), 'INSERT');
  const typed = vimKey(state, parse('ab|'), 'x');
  assert.equal(typed.handled, false);
  const esc = vimKey(state, parse('ab|'), 'Escape');
  assert.equal(esc.handled, true);
  assert.equal(esc.state.mode, 'normal');
  assert.equal(vimModeLabel(esc.state.mode), 'NORMAL');
  // Leaving INSERT steps back onto the last character.
  assert.equal(show(esc.buffer), 'a|b');
});

test('h l stay on the line; j k keep the column', () => {
  assert.equal(run('a|bc', 'l').shown, 'ab|c');
  assert.equal(run('ab|c', 'l').shown, 'ab|c');
  assert.equal(run('a|bc', 'hh').shown, '|abc');
  assert.equal(run('abc\nd|ef', 'k').shown, 'a|bc\ndef');
  assert.equal(run('a|bc\nx\ndef', 'j').shown, 'abc\n|x\ndef');
  assert.equal(run('a|bc\nx\ndef', '2j').shown, 'abc\nx\nd|ef');
  assert.equal(run('a|bc', 'j').shown, 'a|bc');
});

test('word motions w b e and their WORD forms', () => {
  assert.equal(run('|foo bar.baz qux', 'w').shown, 'foo |bar.baz qux');
  assert.equal(run('|foo bar.baz qux', 'ww').shown, 'foo bar|.baz qux');
  assert.equal(run('|foo bar.baz qux', 'wW').shown, 'foo bar.baz |qux');
  assert.equal(run('|foo bar', 'e').shown, 'fo|o bar');
  assert.equal(run('fo|o bar', 'e').shown, 'foo ba|r');
  assert.equal(run('foo bar|', 'b').shown, 'foo |bar');
  assert.equal(run('foo b|ar', '2b').shown, '|foo bar');
  assert.equal(run('|one\ntwo', 'w').shown, 'one\n|two');
  assert.equal(run('|一个 词', 'w').shown, '一个 |词');
});

test('line motions 0 ^ $ and buffer motions gg G with counts', () => {
  assert.equal(run('  ab|c', '0').shown, '|  abc');
  assert.equal(run('  ab|c', '^').shown, '  |abc');
  assert.equal(run('|abc', '$').shown, 'ab|c');
  assert.equal(run('a\nb\n|c', 'gg').shown, '|a\nb\nc');
  assert.equal(run('|a\nb\nc', 'G').shown, 'a\nb\n|c');
  assert.equal(run('|a\nb\nc', '2G').shown, 'a\n|b\nc');
  assert.equal(run('|abcdef', '3l').shown, 'abc|def');
});

test('f t F T and ; , repeat', () => {
  assert.equal(run('|a,b,c', 'f,').shown, 'a|,b,c');
  assert.equal(run('|a,b,c', 'f,;').shown, 'a,b|,c');
  assert.equal(run('|a,b,c', 't,;').shown, 'a,|b,c');
  assert.equal(run('a,b,|c', 'F,').shown, 'a,b|,c');
  assert.equal(run('a,b,|c', 'T,').shown, 'a,b,|c');
  assert.equal(run('|a,b,c', '2f,').shown, 'a,b|,c');
  assert.equal(run('|abc', 'fz').shown, '|abc');
});

test('d with motions, dd, D, x X and counts', () => {
  assert.equal(run('|foo bar', 'dw').shown, '|bar');
  assert.equal(run('|one two three', 'd2w').shown, '|three');
  assert.equal(run('|one two three', '2dw').shown, '|three');
  assert.equal(run('foo |bar', 'db').shown, '|bar');
  assert.equal(run('|foo bar', 'de').shown, '| bar');
  assert.equal(run('ab|cdef', 'd$').shown, 'a|b');
  assert.equal(run('ab|cdef', 'D').shown, 'a|b');
  assert.equal(run('abc|def', 'd0').shown, '|def');
  assert.equal(run('|a,b,c', 'dt,').shown, '|,b,c');
  assert.equal(run('|a,b,c', 'df,').shown, '|b,c');
  // dw on the last word keeps the line break.
  assert.equal(run('a |b\nc', 'dw').shown, 'a| \nc');
  assert.equal(run('one\n|two\nthree', 'dd').shown, 'one\n|three');
  assert.equal(run('one\ntwo\n|three', 'dd').shown, 'one\n|two');
  assert.equal(run('|one\ntwo\nthree', '2dd').shown, '|three');
  assert.equal(run('|one\ntwo\nthree', 'dj').shown, '|three');
  assert.equal(run('one\ntwo\n|three', 'dgg').shown, '|');
  assert.equal(run('|abc', 'x').shown, '|bc');
  assert.equal(run('|abc', '2x').shown, '|c');
  assert.equal(run('ab|c', 'x').shown, 'a|b');
  assert.equal(run('ab|c', 'X').shown, 'a|c');
});

test('c enters INSERT after deleting; cw changes to the end of the word', () => {
  const cw = run('|foo bar', 'cw');
  assert.equal(cw.state.mode, 'insert');
  assert.equal(cw.shown, '| bar');
  const cc = run('one\n  |two\nthree', 'cc');
  assert.equal(cc.shown, 'one\n|\nthree');
  assert.equal(cc.state.mode, 'insert');
  assert.equal(run('ab|cd', 'C').shown, 'ab|');
  assert.equal(run('|abc', 's').shown, '|bc');
  assert.equal(run('a|bc\nd', 'S').shown, '|\nd');
  assert.equal(run('foo b|ar baz', 'ciw').shown, 'foo | baz');
  assert.equal(run('foo b|ar baz', 'daw').shown, 'foo |baz');
});

test('y yy p P and the register', () => {
  assert.equal(run('|foo bar', 'ywP').shown, 'foo| foo bar');
  assert.equal(run('|foo bar', 'yw$p').shown, 'foo barfoo| ');
  assert.equal(run('|one\ntwo', 'yyp').shown, 'one\n|one\ntwo');
  assert.equal(run('one\n|two', 'yyP').shown, 'one\n|two\ntwo');
  assert.equal(run('|one\ntwo', 'ddp').shown, 'two\n|one');
  assert.equal(run('|ab', 'x2p').shown, 'ba|a');
  assert.equal(run('|ab', 'Y').shown, '|ab');
  assert.equal(run('|ab', 'Yp').shown, 'ab\n|ab');
});

test('i a I A o O enter INSERT at the right place', () => {
  assert.equal(run('a|bc', 'i').shown, 'a|bc');
  assert.equal(run('a|bc', 'a').shown, 'ab|c');
  assert.equal(run('  a|bc', 'I').shown, '  |abc');
  assert.equal(run('a|bc', 'A').shown, 'abc|');
  assert.equal(run('a|bc\nd', 'o').shown, 'abc\n|\nd');
  assert.equal(run('abc\n|d', 'O').shown, 'abc\n|\nd');
  for (const key of 'iaIAoO') assert.equal(run('abc', key).state.mode, 'insert');
});

test('r replaces under the cursor', () => {
  assert.equal(run('|abc', 'rx').shown, '|xbc');
  assert.equal(run('|abc', '2rx').shown, 'x|xc');
  assert.equal(run('|abc', '5rx').shown, '|abc');
});

test('u undoes and Ctrl-r redoes, one change at a time', () => {
  const r = run('|one two', ['d', 'w', 'x', 'u']);
  assert.equal(r.shown, '|two');
  const back = run('|one two', ['d', 'w', 'x', 'u', 'u']);
  assert.equal(back.buffer.text, 'one two');
  const redo = run('|one two', ['d', 'w', 'x', 'u', 'u', 'ctrl+r']);
  assert.equal(redo.buffer.text, 'two');
  const redo2 = run('|one two', ['d', 'w', 'x', 'u', 'u', 'ctrl+r', 'ctrl+r']);
  assert.equal(redo2.buffer.text, 'wo');
  assert.equal(run('|abc', 'u').shown, '|abc');
  assert.equal(run('|abcd', ['x', 'x', '2', 'u']).buffer.text, 'abcd');
});

test('an INSERT session is one undo step, including the one entered by the host', () => {
  let s = { state: { ...createVimState(), mode: 'normal' }, buffer: parse('|foo') };
  s = press(s, 'A');
  s = type(s, ' bar baz');
  s = press(s, ['Escape']);
  assert.equal(s.buffer.text, 'foo bar baz');
  s = press(s, 'u');
  assert.equal(s.buffer.text, 'foo');

  // Vim on, typing straight away: the host's INSERT mode has a baseline.
  let h = { state: createVimState(), buffer: parse('|') };
  h = { ...h, state: vimInsertBaseline(h.state, h.buffer) };
  h = type(h, 'hello');
  h = press(h, ['Escape', 'u']);
  assert.equal(h.buffer.text, '');
});

test('. repeats the last change, inserts and counts included', () => {
  assert.equal(run('|a b c d', 'dw.').shown, '|c d');
  assert.equal(run('|abcdef', 'x3.').shown, '|ef');
  assert.equal(run('one\ntwo\n|three\nfour', ['d', 'd', 'k', '.']).buffer.text, 'one\nfour');
  let s = { state: { ...createVimState(), mode: 'normal' }, buffer: parse('|foo bar') };
  s = press(s, 'cw');
  s = type(s, 'X');
  s = press(s, ['Escape', 'w', '.']);
  assert.equal(s.buffer.text, 'X X');
  s = press(s, 'u');
  assert.equal(s.buffer.text, 'X bar');
  // Motions, yanks and undo are not changes.
  assert.equal(run('|abc', ['x', 'l', 'y', 'l', '.']).buffer.text, 'b');
});

test('the keys a host keeps: Enter, a quiet Escape', () => {
  const enter = run('a|bc', ['Enter']);
  assert.deepEqual(enter.handled, [false]);
  const quiet = run('a|bc', ['Escape']);
  assert.deepEqual(quiet.handled, [false]);
  const cancel = run('a|bc', ['d', 'Escape', 'l']);
  assert.deepEqual(cancel.handled, [true, true, true]);
  assert.equal(cancel.shown, 'ab|c');
  assert.equal(cancel.state.pending.length, 0);
  // Enter also cancels a half-typed command, so it cannot eat the next key.
  const half = run('abc', ['d', 'Enter']);
  assert.equal(half.state.pending.length, 0);
});

test('NORMAL mode never types a printable key', () => {
  const r = run('a|bc', 'zq!');
  assert.equal(r.buffer.text, 'abc');
  assert.deepEqual(r.handled, [true, true, true]);
});

test('a reset returns to INSERT and keeps the register', () => {
  const yanked = run('|foo', 'yw').state;
  const reset = resetVimState(yanked);
  assert.equal(reset.mode, 'insert');
  assert.equal(reset.undo.length, 0);
  assert.equal(run('|', ['Escape', 'p'], reset).buffer.text, 'foo');
});

test('graphemes move as one character', () => {
  assert.equal(run('|👍🏽a', 'l').shown, '👍🏽|a');
  assert.equal(run('|👍🏽a', 'x').buffer.text, 'a');
});
